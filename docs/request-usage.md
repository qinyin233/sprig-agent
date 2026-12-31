# 请求统计保存与恢复

## 会话限额

[并行只读调查](exploration.md#并行调查不同问题)也使用同一本账。发出前把所有待结算请求计入次数和字节限额。通常各项独立推进，最近用量按结算顺序记录，同时就绪的请求按登记顺序结算。用户看到的调查报告始终按提议顺序排列。保存两个及以上待结算项时使用 v2，降至一个、完成或恢复后使用 v1。进程意外退出时，只把仍未结算的项标为不确定。启用字节上限后按整轮比较并登记，启用 token 停止阈值后改为串行。

可以给一个会话合计 20 次模型请求和 4 MiB 的请求体预算，累计收到 10 万个输入与输出 token 后暂停发送。将下面的字段加到个人配置已有的 `[agent]` 段，或放在选定的 `[profiles.NAME.agent]` 中。

```toml
[agent]
max_session_requests = 20
max_session_request_bytes = 4194304
stop_after_session_tokens = 100000
```

| 命令行覆盖项 | 检查时点 | 到达限额后 |
| --- | --- | --- |
| `--max-session-requests` | 每次发起 HTTP 前，包括重试、摘要和获批的只读子任务 | 阻止下一次尝试。即使网络失败，已启动的请求也计数 |
| `--max-session-request-bytes` | 发送前按完整 JSON 请求体的字节数计算，包括图片和工具定义 | 刚好用完允许发送。超出时保留余额，可缩短后续请求 |
| `--stop-after-session-tokens` | 每次发送前检查供应商已报告的累计用量 | 上一次响应可能越过阈值。用量未知时暂停后续发送 |

默认三项都不启用。每项接受 0 到 9007199254740991 的整数，0 会阻止会话模型请求。项目配置不能设置这些字段。TUI 和 `--chat` 的 `/usage limits` 显示当前已用、上限和剩余值。`/status` 也会显示已启用的限额。`/usage` 和 `--metrics` 的 `session_limits` 给出对应数值。本地拒绝不扣次数或字节。已准备发送的被拦请求会记录为 `session_limit`，计入 `not_attempted`。在批准摘要前发现的不足不会创建请求记录。

- **次数与轮次。** `max_steps` 限制每个任务的循环步数。新任务、排队项和 `/continue` 共用会话余额。只读子任务会为主任务留一次请求，多轮调查还要能完成读取和汇报。字节及 token 仍按实际请求检查。
- **token 缺失。** 优先用每次响应都报告的总数。总数不完整时，只有输入、输出计数各自覆盖全部尝试才相加。不会重复加上缓存和推理明细。部分流式服务需要启用 `--request-usage` 才报告用量。超时或未回传用量时，token 阈值可能让会话提前暂停。它无法精确限制账单。
- **重开和分支。** 保存后恢复沿用已有计数，按本次生效的限额核对。分支和切换模型采用创建时的累计快照，包含更早的祖先。平行分支不共享实时计数。新对话从零开始。要跨进程保留计数，需要保存会话。
- **中断和旧记录。** 已保存开始标记但没有结算的请求按一次计入，字节和 token 保持未知。旧会话缺少统计时无法核定已有用量，已启用的限额会阻止继续发送。可以先查看用量和历史，在可信配置中调整限额或开始新会话。
- **边界。** 列出可用模型、独立的 `/probe-model` 协议检查、命令和外部服务不计入。协议检查另行显示请求上限并要求批准。限额不会修改文件或命令的批准规则。

[mini-SWE-agent 的请求循环](https://mini-swe-agent.com/latest/reference/agents/default/)在发起查询前核对步数、费用和运行时间。[OpenCode 的费用计算](https://github.com/anomalyco/opencode/blob/87cd485637992196b3d4f6aafb283a675b739f9b/packages/core/src/session/usage.ts#L11-L36)分别处理缓存、输入、推理和输出。Sprig 在 HTTP 发送前按会话记录核对可确定的次数和字节，保留供应商报告的用量。自定义网关没有可信价格时不估算货币费用。

## 看模型在等什么

TUI 等待回复时每秒更新状态栏。除已接收的字节数外，支持的流会显示最近收到的信号，例如“推理中”“接收工具调用”“接收正文”。连接保活也会增加接收字节，所以看到字节增长时仍可能没有模型内容。用户输入、取消和审批提示优先显示。

`/usage` 和 `--metrics` 的进程统计在 `recent` 中按每次 HTTP 尝试分别记录毫秒数，从开始尝试时计时。

| 字段 | 观测时点 |
| --- | --- |
| `first_reasoning_ms` | Chat Completions 首个非空 `reasoning_content`，Messages 首个思考块或遮盖的思考块，Responses 首个推理项 |
| `first_tool_ms` | Chat Completions 首个带编号、名称或参数内容的工具片段，Messages 首个工具块，Responses 首个函数调用项 |
| `first_text_ms` | 首段非空正文或拒绝文本 |
| `elapsed_ms` | 本次 HTTP 尝试结束，包括传输与解析 |

前两项只在本进程已经发起的流式请求里记录。缺少相应信号时为 `null`。例如仅发出工具调用的回复可以有 `first_tool_ms`，同时 `first_text_ms` 为空。首段时间只反映客户端收到信号的时间，不能推算服务端推理时长。若流随后中断，统计保留已观察到的时间，残缺的工具调用不会执行。统计和状态栏都不会保存或展示推理正文、参数片段。

并行调查按每项实际请求结算，前两项计时和下述可选用量明细只用于当前进程。写入会话时使用传输层的原始结算记录，避免可选字段导致调查中断。恢复会话仍严格检查每条记录。[流式计时](../tests/test_metrics.py)和[并行调查](../tests/test_parallel_exploration.py)均有三协议测试。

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
