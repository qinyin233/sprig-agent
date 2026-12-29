# 用 OpenCode 原生 CLI 跑同一份仓库任务

实测见 [Windows 同模型对照及失败样本](live-evaluation-opencode-20261227.md)。

[Click 与 Commander.js 后续对照](live-evaluation-opencode-20261229.md)列出三组同版本运行、任务文字试验和六次未完成的复测。

沿用[客户端对照环境](client-comparison.md)和 npm 锁文件中的 OpenCode 1.18.34。Windows、macOS 和 Linux 的 x64 或 arm64 平台可使用锁定的原生包。安装依赖后，先在仓库根目录运行本地协议测试，不需要模型凭据。

```shell
uv run --locked python -I -B -m unittest discover -s benchmarks/clients/tests -p "test_opencode_task.py" -v
```

按[Flask 任务说明](flask-task-benchmark.md)准备固定夹具。实测需要在交互终端中使用已配置的服务地址、进程环境变量里的密钥和模型名，写入与测试命令都要逐项批准。以下示例使用已准备好的 `flask-fixture`。两个报告名必须尚不存在。

```shell
uv run --project benchmarks/repositories/flask --locked python -I -B scripts/benchmark-repository-task.py --run --repository flask-routes-v2 --fixture flask-fixture --client opencode --stream --max-steps 8 --max-tokens 4096 --max-context-bytes 524288 --request-timeout 120 --command-timeout 60 --independent-post-check --report opencode.json
uv run --project benchmarks/repositories/flask --locked python -I -B scripts/benchmark-repository-task.py --run --repository flask-routes-v2 --fixture flask-fixture --client sprig --model-commands checks-only --stream --max-steps 8 --max-tokens 4096 --max-context-bytes 524288 --request-timeout 120 --command-timeout 60 --independent-post-check --report sprig.json
```

### 测量范围

OpenCode 负责原生系统提示、模型循环、会话历史和 MCP 调度。Sprig 的对照脚本负责保留相同的起始文件、用户批准、真实请求字节限制和独立验收。原生 shell、外部目录、插件、自动更新、分享和后台索引均不属于本项对照。仅支持流式 Chat Completions，不要求供应商的额外思考开关，不在任务前运行固定检查。保留原生客户端发送的用量选项。模型名限无斜线的单段 ID。

- 原生进程使用空工作目录、临时主目录和本地服务地址。代码只在父进程管理的副本中。真实密钥和服务地址不会通过配置或环境传给 OpenCode。配置禁用其他提供商和内置工具。此处是对照环境，不能作为通用操作系统沙箱。
- 仅监听回环地址，每轮使用随机路径。自动标题请求由本地响应，记录在 `local_only`。模型菜单必须恰好是 `repo_list`、`repo_glob`、`repo_grep`、`repo_read`、`repo_edit`、`repo_write` 和 `repo_run_check`。发往服务的提示中使用 `/workspace` 代替本机临时路径。发送前核对字节预算与隐私限制。
- [OpenCode 1.18.34](https://github.com/anomalyco/opencode/blob/aec0b9a6d8898f68f923aaf08b7306d931fd9d76/packages/opencode/src/mcp/index.ts#L390-L414) 在连接时取得工具定义。[客户端 SDK](https://github.com/modelcontextprotocol/typescript-sdk/blob/v1.29.0/src/client/streamableHttp.ts#L558-L567) 初始化后还会探测独立事件流。这个本机端点只处理 POST，按 [MCP 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports#listening-for-messages-from-the-server) 对通过地址校验的 MCP GET 返回 405。
- 本机 MCP 的每次请求使用单独连接。如果初始化已开始、尚未列出工具，且 CLI 的第一条正文请求只带系统和用户消息、没有工具字段，驱动会阻止转发。在没有任何模型调用、审批或工具操作且验收器完整时，最多用全新的本机进程和目录再启动一次。查看 `local_only.catalog_retry` 和 `local_only.discarded_title` 可识别这次启动和丢弃的本地标题。再次缺少工具清单时结果为 `catalog_unavailable`。已有模型请求、工具列表被替换或参数不符均不会触发这次重启。
- 流式响应经过完整性校验后原样交给 CLI。MCP 调用名和参数必须与当次模型输出中的提案逐项匹配，仅能消费一次。读取上限 2000 行，结果最多 16000 字节。编辑和写入都需已读、未变的现有源文件，并完整审阅实际差异。无法修改测试、替换检查器或自定命令。固定检查不接收任何参数。
- 真实请求次数、请求字节、HTTP 耗时、操作类型、批准等待与独立验收分别记录。保留失败、拒绝和用尽预算的记录。报告含模型标识和服务地址，原始报告仅供本机使用。比较时核对任务、夹具和检查器摘要。独立复验通过也不等于客户端已在预算内交付。

### 同一文件的连续编辑

锁定版本的 [OpenCode 编辑器](https://github.com/anomalyco/opencode/blob/aec0b9a6d8898f68f923aaf08b7306d931fd9d76/packages/opencode/src/tool/edit.ts#L88-L159)按文件串行化编辑，重新读取当前文本并匹配换行符。对照工具同样允许一次回复中连续提出多处修改。首次修改需要读取文件，每次批准只针对一份差异。成功写入后，仅采用该提案获批的目标字节摘要。若外部修改或当前快照不符，在生成下一个差异前拒绝旧提案。Pi 和 OpenCode 对照共用这段提交逻辑。

对照只提供精确替换及换行适配。原生 OpenCode 还会[尝试多种近似匹配](https://github.com/anomalyco/opencode/blob/aec0b9a6d8898f68f923aaf08b7306d931fd9d76/packages/opencode/src/tool/edit.ts#L682-L729)。为便于审查，找不到唯一原文时对照客户端会收到固定原因，可读回文件再提案。早期对照会在首次成功后清空版本，导致未重新读取的后续修改被拒绝。应按驱动源码摘要分开统计。

### 读懂失败记录

单次请求的 `success` 只表示 HTTP 传输和响应体检查成功。流式响应必须完整结束，工具才有资格执行。若流解析失败，`outcome` 仍为 `provider_error`，对应请求的 `stream_error` 能区分输出上限 `output_limit`、提前断流 `incomplete_stream` 和其他已知错误。新一轮开始后，上一轮尚未消费的工具提案会失效。没有这些细分字段的历史报告无法追溯确定具体原因。

只记录白名单中的 `finish_reason`、供应商提供且通过数值检查的 `usage` 和 `token_details`。缺失或相互矛盾的数值视为未知。推理与缓存计数包含在相应的输出或输入中，不重复累加。没有报告用量也不会根据字节数倒推。

### 源码依据

本实现按版本 [v1.18.34](https://github.com/anomalyco/opencode/tree/aec0b9a6d8898f68f923aaf08b7306d931fd9d76) 阅读并验证。启动时由 [CLI](https://github.com/anomalyco/opencode/blob/aec0b9a6d8898f68f923aaf08b7306d931fd9d76/packages/opencode/src/cli/cmd/run.ts#L416-L447) 处理输入，通过[临时配置](https://github.com/anomalyco/opencode/blob/aec0b9a6d8898f68f923aaf08b7306d931fd9d76/packages/opencode/src/config/config.ts#L482-L489)接入兼容接口。[工具可见性](https://github.com/anomalyco/opencode/blob/aec0b9a6d8898f68f923aaf08b7306d931fd9d76/packages/opencode/src/permission/index.ts#L204-L220)和 [MCP 客户端](https://github.com/anomalyco/opencode/blob/aec0b9a6d8898f68f923aaf08b7306d931fd9d76/packages/opencode/src/mcp/index.ts)决定可调用的工具。[系统环境提示](https://github.com/anomalyco/opencode/blob/aec0b9a6d8898f68f923aaf08b7306d931fd9d76/packages/opencode/src/session/system.ts#L69-L84)会写入工作目录，因此在发出前替换。对照只反映此受控配置，不能推断默认 OpenCode 在任意项目中的表现。
