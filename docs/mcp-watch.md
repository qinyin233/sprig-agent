# 等待一次外部资源更新

配置并信任一个 MCP 服务后，可以在 TUI 或 chat 中监听资源变动。例如，构建系统维护了一份报告，Sprig 可以先等它更新，再由用户决定是否读取。使用服务目录中真实的 URI 替换示例。

```text
/mcp connect build
/mcp resources build
/mcp watch build reports://project/latest
/mcp read build reports://project/latest
```

输入一条命令并按 Enter，再核对审批中的服务、操作、参数和时限。连接和每条 RPC 都需要单独批准。监听结束不会自动执行最后一条命令。资源可能在监听返回后再次变化，读取内容以实际读到的版本为准。若只想知道是否有新工具或提示词，可以使用下面的命令。

|要等的事件|本地命令|模型 mcp 工具的参数|
|---|---|---|
|某个资源更新|`/mcp watch build reports://project/latest`|`action="watch", server="build", uri="reports://project/latest"`|
|可用资源列表变化|`/mcp watch build resources`|`action="watch", server="build", name="resources"`|
|工具目录变化|`/mcp watch build tools`|`action="watch", server="build", name="tools"`|
|提示词列表变化|`/mcp watch build prompts`|`action="watch", server="build", name="prompts"`|

## 如何看结果

收到匹配通知后，`watch` 为 `changed`。工具目录变化会使旧 `catalog_id` 失效。下一次调用工具前要重新发现并审批。结果只包含固定的事件名称、状态和 `content_fetched=false`。不会转发通知正文、资源地址或服务返回的任意元数据。监听提案里的地址本身仍会发送给获批的服务。模型提出的 URI 也会留在该轮对话中，不能在地址里填写凭据。

|状态|含义|
|---|---|
|`changed`|服务在这次监听期间报告了目标变动|
|`wait_expired`|服务确认监听后达到空闲或总时限，未收到匹配通知。不能由此断定资源没有变化|
|`unsupported`|服务确认时没有接受目标过滤条件|
|`ended` 或 `server_cancelled`|服务主动结束或取消了这次监听|
|`outcome="uncertain"`|连接或协议校验失败。不会自动重连、重试或重放|

每次只监听一个目标。默认空闲时限为 30 秒，总时限为 120 秒，服从该服务的 `timeout` 和 `deadline`。没有后台驻留或离线事件补发。只读模式、禁用 MCP、能力缺失、地址含已配置凭据等情况会在提交 RPC 前阻止操作。按 Ctrl+C 可以结束等待。stdio 的中途取消还会关闭受管进程，重新连接需要再次批准。

## 协议和实现边界

- 支持 [2026-07-28 订阅协议](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/subscriptions)。先检查 `resources.subscribe` 或对应的 `listChanged` 能力，再发送 `subscriptions/listen`。仅接受与请求 ID、过滤条件一致的确认与事件。错配、超范围、缺少确认及意外断流按失败处理。旧版连接仍可手动读取资源。
- [Streamable HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http) 在收到首个匹配事件后关闭该条 SSE 响应。[stdio](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio) 对仍在进行的监听发送与请求 ID 对应的 `notifications/cancelled`。正常收尾可以继续使用同一进程。服务端发送的迟到回复不能被下一项请求采用。
- 阅读 [OpenCode 的实验性事件接口](https://github.com/anomalyco/opencode/blob/95bd945aeb5bfb7e7276cf9baead7086185e711c/packages/core/src/mcp/index.ts#L281-L298)及其[订阅与退订实现](https://github.com/anomalyco/opencode/blob/95bd945aeb5bfb7e7276cf9baead7086185e711c/packages/core/src/mcp/index.ts#L1658-L1696)后，Sprig 这里选择按次批准的标准资源与目录通知。OpenCode 的实验性接口还描述了按事件名称和游标恢复的行为。Sprig 暂未实现这种持久订阅。

[回环与进程测试](../tests/test_mcp_watch.py)覆盖三种模型协议、流式和非流式请求、80×24 的 TUI 操作、两类取消、迟到回复及通知内容隔离。复核可运行 `uv run --locked python -m unittest tests.test_mcp_watch tests.test_mcp tests.test_mcp_stdio -v`。
