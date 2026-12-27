# 请求统计保存与恢复

## 当前服务返回的缓存与推理用量

`/usage` 和 `--metrics` 的 `token_details` 按当前提供商实例汇总三项可选计数，最近 128 条请求里也可看到已知值。明细仅在进程内保存，用户主动导出的数值报告会包含它们。私有会话与 `--session-usage` 仍用原有基础统计格式，不保留明细。

| 字段 | 解释 |
| --- | --- |
| `cache_read_input_tokens` | 供应商报告的缓存读取量，已含在输入总量内 |
| `cache_creation_input_tokens` | Messages 报告的缓存写入量，已含在输入总量内 |
| `reasoning_output_tokens` | 供应商报告的推理 token 数，已含在输出总量内 |

例如两次请求仅第一次报告命中 80 个 token，`reported_sum` 为 80，`known_requests` 和 `unknown_requests` 各为 1，`complete_sum` 为 `null`。如果第二次明确报告零，完整合计才是 80。不会根据[共同前缀](request-efficiency.md)推断命中量或费用，也不会保存供应商返回的推理文本和任意附加字段到这些统计中。

Chat Completions 读取 `prompt_tokens_details.cached_tokens` 或 `prompt_cache_hit_tokens`，同时出现时必须一致。提供命中与未命中两项时还要与输入总数吻合。Responses 使用 `input_tokens_details.cached_tokens`。推理量分别从 `completion_tokens_details` 和 `output_tokens_details` 中读取。Messages 在输入总数中计入读取、写入和未缓存部分，不会再加一次。字段范围、类型或流内重复计数冲突时，相关明细保持未知。参考 [OpenAI 缓存说明](https://developers.openai.com/api/docs/guides/prompt-caching)、[DeepSeek 用量字段](https://api-docs.deepseek.com/api/create-chat-completion) 与 [Messages 缓存计数](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)。

## 保存与恢复

启用 `--save-session NAME`、TUI 保存或已有的 `auto_save_session` 后，请求统计随私有会话一起保存。未启用保存时只在内存中记录。`/usage`、TUI 的请求统计按钮和 `--metrics` 将当前 Provider 的进程内统计与 `session_usage` 分列；查看统计不新增模型请求。

```sh
uv run --locked sprig --tui --save-session coding
uv run --locked sprig --tui --resume coding
uv run --locked sprig --session-usage coding
```

最后一条是独立离线入口：只输出数值、固定状态与本地标识，不选择原模型、不要求模型凭据、不输出对话或重新验收。可用 `--session-dir PATH` 指定已有私有存储；其他模型或工作目录下保存的数值也可检查，但恢复对话仍要求原有模型/端点/工作区绑定。占用中的会话拒绝跨进程读取，路径、隐私、文件大小和结构校验保持。这个入口沿用私有租约锁，不改写已有会话正文或统计，也不启动 MCP/LSP、后台命令、固定检查或模型。

每次 HTTP 尝试前保存开始标记，收到完整结果或确定失败后分别结算。配置允许的 HTTP 重试逐次记录，不按一次逻辑调用合并隐藏。原有请求数、重试规则、输出上限、总期限、独立检查和工具审批保持；统计不进入模型上下文。保存开始标记所用时间计入同一请求期限，过期后不会再开始网络操作。

CLI 和 TUI 在连接中断、网络空闲超时或请求期限耗尽时显示已观察到的传输阶段。`/usage` 在相应请求的明细中记录 `phase`，例如 `dns`、`tcp_connect`、`proxy_connect`、`tls_handshake`、`request_send`、`response_headers`、`response_body` 或 `retry_wait`。阶段描述本地停在哪一步，无法单独判定供应商故障、请求是否到达模型或是否计费。旧记录仍可读取，缺少已知阶段的记录省略该字段。

如果进程在开始与结算之间退出，恢复会把该请求列为 `uncertain_requests`。它可能尚未发出，也可能已到达供应商，不能由本地开始标记推断消费或服务端副作用。恢复和离线查看都不会重发。缺少旧统计的历史有 `coverage_gap=true`；有缺口、未结算请求或供应商缺失某类 token 时，相应字段的完整总量保持 `null`，已报告的部分和已知数量另列，不填成零或推算账单。

保存失败或同步结果不确定会阻止后续请求及该响应的待执行工具意图。当前 Provider 的原始成功/失败记录保留，显示 `persistence_blocked`；先明确恢复并核对实际保存状态，再继续。替换前失败可能留下开始标记，替换后同步失败也可能已留下完整结算，因此恢复以实际读到并校验的私有文件为准，不重放动作。新建对话仍需正常确认，原文件保留。

会话分支、编辑历史请求和模型切换为新会话建立独立计数，旧累计值作为 `inherited_snapshot` 保存来源标识和快照摘要，标记 `new_consumption=false`。不会把复制历史算作新调用，也不把继承快照加到当前会话的消费数。继承记录描述分支建立时原会话的累计观察，不按所截取的消息比例分摊；不同分支里的继承快照不能相加当作全局账单。审批期间源统计变化会使旧分支/切换提案失效。

每个会话最多保留 128 条已结算请求的明细，累计计数独立保存。只接受严格的数值、布尔值、允许列表状态和本地摘要/标识，拒绝多余字段、异常数字、过期计数和凭据冲突；保存沿用既有私有目录、会话租约、原子替换和 8 MiB 上限。统计字段不保存提示、正文、头、URL、工具参数或推理；已启用的私有会话仍按原规则保存对话。会话统计是本地观察，不是批准、文件版本、任务通过证明或供应商账单。

源码依据见 [OpenCode 阅读](research/opencode-request-measurements-20261029.md)。最终验证范围与首轮失败见[机器记录](benchmarks/request-usage-20261029.json)；没有追加外部模型请求，也不把统计可靠性等同于编码完成率提高。远程 CI 继续按 2026-11-01 前的冻结规则待验证。

本批完整本地回归：Windows Python 3.13.0 与 WSL Python 3.13.14 各 1746 项，均 1722 通过、24 跳过；Windows Python 3.11.14 的新增 23 项无跳过通过，两端 SDK 各 30 项无跳过通过。首轮两端仅旧 checkpoint 次数断言失败，改为核对历史内容变化并增加无部分正文/失败结算断言后，重新运行了相同完整命令。测试后只修正文档说明，全部应用和测试字节保持不变；这些本地结果不替代远程原生 CI。
