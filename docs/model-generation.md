# 模型输出与思考配置

`--max-tokens N` 请求服务为每次模型调用限制输出 token，范围 1–65,536。Chat Completions 使用所选 `token_limit_field`，Responses 使用 `max_output_tokens`；Messages 未选上限时仍发送协议必需的 `max_tokens=4096`。它与文件/命令输出字节限制 `--max-output`、请求体字节上限 `--max-context-bytes`、轮次上限 `--max-steps` 分开，不是总会话 token 或账单硬上限。服务支持的范围和思考用量计法由提供商决定。

`--thinking` / `thinking=true` 选择 Sprig 的协议预设：

| 协议 | 发送字段 |
| --- | --- |
| Chat Completions | `chat_template_kwargs: {"enable_thinking": true}` |
| Messages | `thinking: {"type": "adaptive"}` |
| Responses | `reasoning: {"effort": "medium"}`；配置 `reasoning_effort` 时采用该值 |

这些预设需要提供商和模型支持。`thinking=false` 或 `--no-thinking` 只取消预设，不发送关闭字段，也不清除显式配置的 `extra_body`；不能据此认定服务端思考已关闭。默认请求保留服务自己的策略，不按模型名称猜测参数，不因拒绝参数而自动重试或更换模型。

## 快速模式

如果长时间等不到首段文字，或者一轮工具提案频繁耗尽输出上限，可以在支持关闭推理的服务上试用 `--fast`。例如，已经配置 `USTC` 提供商的用户可运行

```sh
uv run --locked sprig --tui --preset coding --provider USTC --model deepseek-flash-2 --fast
```

TUI 标题中的“快速”表示 Sprig 已选用关闭推理的预设。网关是否执行该参数取决于服务。短任务可能主要耗时在网络和排队，复杂修改可能需要更多推理。对比时要看完整任务耗时和独立检查结果。快速模式保持原模型、输出上限、超时、审批和验收规则。

| 协议 | `--fast` 发送的字段 |
| --- | --- |
| 兼容 [DeepSeek 关闭思考格式](https://api-docs.deepseek.com/guides/thinking_mode/)的 Chat Completions、Messages | `"thinking": {"type": "disabled"}` |
| 支持 [none 推理强度](https://developers.openai.com/api/docs/guides/reasoning)的 Responses | `"reasoning": {"effort": "none"}` |

用 `--show-config` 可在请求前查看 `generation`。有些 Chat Completions 模型只支持 `--reasoning-effort none`，请按服务说明选择一项。配置了 `thinking=true`、`reasoning_effort` 或在 `extra_body` 指定思考开关或推理强度时，冲突会在调用前报错。若只继承了 `thinking=true`，可同时传 `--no-thinking --fast`。服务端拒绝字段时不会自动删除参数重试。

经常使用时，建议只给支持该格式的模型设置别名。在已有的 `config.toml` 中添加

```toml
[providers.USTC.models.quick]
id = "deepseek-flash-2"

[providers.USTC.models.quick.generation]
fast = true
```

启动时传 `--provider USTC --model quick`，也可从 TUI 的 `/model` 选择已配置的别名。传 `--no-fast` 可临时取消该预设。保存的会话会核对生成设置，变更设置后请新开会话。旧配置和未选择快速模式的请求保持原样。

| 想怎么用 | 选项 | 何时发出快速模式请求 |
| --- | --- | --- |
| 从头使用 | `--fast` | 第一轮起 |
| 先保留推理 | `--fast-after-seconds 120` | 累计模型请求耗时达标后的下一轮 |
| 遇到输出截断再切换 | `--recover-output-limit --fast-after-cutoff` | 首次丢弃超限回复并进入恢复时 |
| 只在推理阶段等待过长时中止一次 | `--stream --fast-if-reasoning 90` | 结束当次等待，使用原预算中的下一轮 |

### 推理阶段等待过长时切换

长时间流式输出推理信号却没有正文或工具调用时，可以明确允许 Sprig 中止一次等待，向同一模型请求快速模式。**两次请求都可能计费。** 快速模式可能降低复杂修复的成功率。默认不开启，示例中的秒数只用于说明设置方法。

```toml
[agent]
stream = true

[generation]
fast_if_reasoning = 90
```

从客户端收到[第一个推理信号](request-usage.md#看模型在等什么)开始计时。在下一次等待网络数据时检查经过的时间。服务从未发送该信号，或者已发出正文、拒绝文本或工具调用时，继续等待原请求。连接保活本身不会启动计时。网络空闲和请求总时限仍分别生效。不提供可识别推理信号的服务可以选择按任务累计耗时切换。

切换仅适用于主循环。原尝试结算为 `cancelled`，不执行其中的动作。新请求重新检查上下文与会话限额，写入和执行命令仍需逐次批准。每项任务最多中止一次，后续主循环优先请求快速模式。新任务从初始设置开始。停止和中途发送新要求优先。设置值绑定会话，命令行用 `--fast-if-reasoning 0` 临时关闭。

以下情形保留原请求。

- 已到最后一步，剩余请求次数不足，或者按当前上下文估算快速请求放不下。
- 设有会话 token 停止阈值。主动中止通常收不到最终用量。
- 正在处理一次性文件、原始 PDF、工具读取的图片，已有被拒绝的动作，或者有未结算的本地工作。

与 `fast` 互斥。和累计时长或截断恢复一起设置时，已开始使用快速模式的任务不会再中止等待。可用 `--show-config` 查 `fast_if_reasoning`，用工作摘要的 `reasoning_stop_step` 与 `fast_from_step` 分别确认中止步骤和首次实际请求快速模式的步骤。[本机 HTTP 三协议测试](../tests/test_reasoning_wait.py)

### 按累计耗时切换

如果希望前几轮保留推理，后几轮少等一些，可以为兼容快速模式的模型设置一个时间阈值。例如

```bash
uv run --locked sprig --tui --preset coding --provider USTC --model deepseek-flash-2 --fast-after-seconds 120
```

也可以写到自己的 `config.toml`。如果模型别名已有生成设置，请合并到同一张表。

```toml
[providers.USTC.models.balanced]
id = "deepseek-flash-2"

[providers.USTC.models.balanced.generation]
fast_after_seconds = 120
```

例如前三轮请求分别耗时 50、45、30 秒，累计达到 125 秒，第四轮开始请求快速模式。TUI 在对应的等待状态中显示“快速模式”。计时只累加本次任务主循环中已经发出的 HTTP 尝试，排除审批、工具运行、辅助摘要和重试退避。中途追加引导不清零，新任务重新计时。已发出的请求会继续，重试沿用相同请求体。若第一轮就很慢，请根据需求设置单次请求总时限 `--request-deadline` 和空闲超时 `--request-timeout`。

默认值 `0` 关闭切换。可设 1–86400 的整数秒，或传 `--fast-after-seconds 0` 临时关闭。可以用 `thinking` 或 `reasoning_effort` 指定前期设置，切换时由快速模式替换这些字段。请勿同时开启 `fast` 或在 `extra_body` 另行指定推理开关或强度。项目配置不能指定此阈值。用 `--show-config` 查看初始的 `generation` 和独立的 `fast_after_seconds`。

切换不会换模型或增加请求次数。若切换后的请求会超出预算或提前触发压缩，当前轮保留初始设置并给出提示。快速模式可能降低复杂任务的完成率，请用同一组检查验收结果。

### 手动配置提供商字段

若使用自定义参数，可以直接指定服务支持的格式。例如，对支持上述 Chat Completions 字段的服务，也可单独配置

```toml
[providers.YOUR_PROVIDER.generation]
thinking = false

[providers.YOUR_PROVIDER.generation.extra_body.thinking]
type = "disabled"
```

Messages 的原生字段可通过 `extra_body.thinking` 传入；Responses 的 `reasoning_effort="none"` 会编码为 `reasoning.effort="none"`。是否接受这些取值必须以服务文档为准；兼容网关不能仅凭协议名称推断。完整设置、优先级和扩展字段限制见[配置说明](configuration.md)。

PowerShell 的已有 Agnes 启动器原样传递这些选项：

```powershell
.\scripts\run-agnes.ps1 --tui --workdir . --max-tokens 2048
```

要显式尝试思考预设，在上面加 `--thinking`。它可能增加输出用量与延迟；未选预设不能推断服务的默认思考模式。输出上限过低可能截断较长的工具参数，需按任务调整，不能用短回复当作修复完成。

## 回复达到输出上限后如何继续

Sprig 只执行来自完整有效回复的工具调用。流式文字可以提前显示。服务报告输出截断时，历史只记录这次截断以及其中的工具均未执行。默认可用新消息或 `/continue` 恢复。Chat Completions 的 `reasoning_content` 处理见[推理历史兼容](reasoning-protocol.md)，Messages 和 Responses 的原生连续性字段见[三协议支持](provider-protocols.md)。

```toml
[agent]
recover_output_limit = true
```

开启后，只有服务明确报告输出 token 达到上限时才触发恢复。默认每轮任务最多恢复一次，且必须还有 `max_steps` 额度。应用丢弃截断的文字和工具参数，在下一步带上提示，请模型重新生成一个较小的提案。恢复请求沿用当前模型、生成上限和请求字节上限，也会接收期间排队的新引导。完整的新提案走正常审批和验收。该设置绑定保存的会话，可用 `--recover-output-limit` 或 `--no-recover-output-limit` 选择。

在已有固定验收的项目中，可以将 `[agent].max_output_recoveries` 设为 2 或 3，或传入 `--max-output-recoveries 2`。这只调整已开启的恢复上限。假设第 5 次请求被截断，第 6 次成功提交编辑，`check_after_edit` 获准执行后报错，第 7 次尝试修复又被截断。上限为 2 时可以把余下的第 8 次请求用于一项小修复。默认上限为 1 时会停在第 7 次。两种情况都不会额外增加请求步数或提高单次输出上限。

额外恢复要求刚完成的编辑后检查有确定的失败退出码。连续截断、查询后截断、后台任务状态改变、用户拒绝、受监视的文件改变或检查未可靠结束都不能提供额外机会。`/retry` 沿用已消耗的恢复次数。项目配置不能设置该上限。

如果截断记录仍是会话最后一条消息，自动重试和手动 `/continue` 都会暂时用简短提示替换常规的任务进度和批量修改建议。只读模式下提示模型简短报告发现和缺口。可编辑时，如果请求中仍有源码和对应的 `read_id`，Sprig 会在预算允许时提醒模型用 `edit_lines` 的 `edits[].lines` 提议小范围整行修改。写入前仍核对版本并逐次请求批准。

在 TUI 输入新要求并按 Enter 后，下一次请求以新要求为准。旧会话中的应用提示也只在发送时精简，保存的历史和用户输入原文保持不变。如果加入新要求后仍超过请求上限，Sprig 会按原有上下文策略处理。无法容纳时会在发出任务请求前停止。

[OpenCode 的步骤处理](https://github.com/anomalyco/opencode/blob/e654298e91eaaa9c7f85722807dbd5a3b9f2ac2d/packages/core/src/session/runner/step.ts#L420-L423)单独识别输出截断，[会话循环](https://github.com/anomalyco/opencode/blob/e654298e91eaaa9c7f85722807dbd5a3b9f2ac2d/packages/core/src/session/runner/llm.ts#L480-L507)检查最近三条用户或助手消息，连续三次截断后停止。Sprig 由用户开启恢复。默认每轮任务至多一次。上限提高到两次或三次时，只有紧接新的编辑检查失败才允许额外恢复。

在 Windows 的[本地 HTTP 回归测试](../tests/test_generation_options.py)中，将请求上限设为包含中文长文本的首个只读请求的实际字节数。三个协议分别测试 JSON 和 SSE。[旧版](https://github.com/qinyin233/sprig-agent/commit/444cd756db5f329b702bee7a94e9c42563d33711)的 6 次重试都因提示多占 373 或 376 字节而未发出。修复后 6 次均可发出，请求比首个请求少 71 或 74 字节，任务原文和工具列表完整。[最后一轮编辑测试](../tests/test_final_repair.py)另外核对了新提案的审批和验收。这些用例使用固定响应，不能据此推算真实模型在 Click 上的成绩。

### 截断后先读文件

这一改动在 v0.2.0 发布后加入。以 [Click 对照](live-evaluation-release-20261229.md#为什么两边都是-635642)为例，第 3 次回复被截断，第 4 次回复只查询代码。第 5 次请求仍会提醒模型，如果用户要求修改且现有证据足够，就先提交一个完整的小改动。符合[行号复查条件](work-progress.md)时，Sprig 会在预算内保留已核验的行段和对应的 `read_id`。只读或禁用编辑时，提示改为简短说明发现或缺失的证据。

这条提示只多保留一次。收到新的用户要求，或同一批调用中包含编辑、命令、更新计划等其他操作时，提示即失效。即使第 5 次再次截断，查询也不会增加自动重试机会。可用[本机 HTTP 测试](../tests/test_generation_options.py)、[按行编辑测试](../tests/test_inspection_ranges.py)和[固定回复重放](../benchmarks/repositories/click/tests/test_output_recovery.py)复核。真实模型成绩仍沿用当时的记录。

### 截断后切换到快速模式

有些模型把本轮输出额度花在推理上，交付的工具参数不完整。对支持快速模式的服务，可以保留正常推理，直到确实需要丢弃一次超限回复，再请求同一模型降低推理开销。

```toml
[agent]
recover_output_limit = true

[generation]
fast_after_cutoff = true
```

对应命令为 `uv run --locked sprig --tui --recover-output-limit --fast-after-cutoff`。默认不切换。使用 `--no-fast-after-cutoff` 可临时取消该策略。可信用户配置、profile、供应商及其模型均可设置，项目配置禁用。开启时要求同时允许截断恢复，与 `fast` 互斥。若同时设置 `fast_after_seconds`，先满足的条件触发切换。

第一次实际进入截断恢复后，本任务后续主循环请求沿用[快速模式](#快速模式)的协议字段。请求仍须符合会话与字节预算，工具审批、步数和输出上限不变。下一项用户任务重新采用初始设置。网络中断、流缺失结束标记、工具参数错误都不会单独触发切换。服务可能忽略或拒绝这些字段。用 `--show-config` 查看 `fast_after_cutoff`，用运行摘要的 `fast_from_step` 确认哪一步开始请求快速模式。

截断前若刚有一次编辑后检查失败，Sprig 会在恢复请求中重新核对改动范围和失败分组。若下一步全是未取得结果的文本检索，还可再核对一次。新引导、成功读取或改动版本失效会结束这种复用。授权发送[改动附近源码](edit-checks.md#检查没有给出报错行时)时，这些恢复请求也可能重新包含源码。所有截断的工具参数仍作废。[恢复测试](../tests/test_checked_output_recovery.py)和[快速模式测试](../tests/test_fast_after.py)覆盖三种协议和流式开关。

## 协议、会话和基准

三种协议共用流式事件解码器。遇到完整的 CR、LF 或 CRLF 空行即可处理事件，跨包的 CRLF 只算一次换行。仅有部分工具参数或缺少协议要求的结束标志时，Sprig 不执行工具。响应体限制仍为 2 MiB。

用 `uv run --locked python -I -B scripts/benchmark-stream-latency.py --rounds 11` 可在本地复测长行、短文本增量、工具参数、Messages 文本块和 Responses 最终事件。每项使用固定的内存数据，校验完整结果后报告中位数与第 95 百分位数。结果只计解码时间，不含网络或模型生成。

三种协议分别识别 Chat Completions 的 `finish_reason=length`、Messages 的 `stop_reason=max_tokens`，以及 Responses 的 `status=incomplete` 和 `incomplete_details.reason=max_output_tokens`。[Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) · [Messages](https://platform.claude.com/docs/en/build-with-claude/handling-stop-reasons#max_tokens) · [Responses](https://developers.openai.com/api/reference/resources/responses/methods/create)

选项进入统一的请求编码，因此 `/context`、压缩和 provider 发送前检查都计算它们的实际 JSON 字节。明确选择的 token 上限和思考模式也进入会话绑定；恢复时需传入相同参数，防止无意改变生成配置。未选择选项的旧会话保持原绑定格式。应用的逐次批准、只读、取消和路径限制继续独立执行。

基准驱动的 `generation_options` 记录选定的字段；mini 的固定 Chat Completions 适配器把标准生成字段交给原生 SDK，把提供商扩展交给 SDK 的 `extra_body`，保留上游 agent 循环。普通基准 CLI 只暴露它列出的参数，不自动读取用户的私有 `config.toml`。Python 驱动接收更多生成设置时也必须完整传递，不能只在报告中记录。mini 对照不支持 Messages/Responses，显式传入这两种协议会在加载 SDK 前报错。

本地测试使用真实 loopback HTTP，覆盖三协议 JSON/SSE 的显式关闭字段、字节预算、隐私、截断后不执行工具和会话绑定。mini 使用锁定的真实 SDK 核对实际请求中的输出上限、采样、推理强度及扩展字段。这些是实现和协议证据，不能证明服务端执行了思考开关或复杂任务成功率提高。历史报告不补写参数；`thinking:false` 只能说明当时未选 Sprig 预设，不能改写为服务端关闭思考的证据。

远程原生 OS 检查须以实际提交 SHA 和对应 Actions 作业为准。提交和 CI 规则见 [AGENTS.md](../AGENTS.md)。
