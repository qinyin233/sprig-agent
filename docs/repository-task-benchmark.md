# 固定 Click 仓库任务

同一入口还支持[三个 Flask 任务](flask-task-benchmark.md)。省略 `--repository` 仍选择 Click，两套项目分别使用自己的 uv 环境和独立验收。

## 先看七项起始失败

固定的旧代码已经能通过 635 项。七项初始失败中，两个检查未知子命令的建议，两个检查未知选项主句，三个检查选项建议。完整通过还需要公开的异常接口。开启 `--independent-post-check` 后，独立复验的 `progress` 展示以下计数。

| 字段 | 含义 |
| --- | --- |
| `fixed` | 初始七项中已通过多少项 |
| `regressions` | 最初通过的 635 项中这次失败的数量 |
| `remaining_command_suggestions` | 仍失败的子命令建议数 |
| `remaining_unknown_options` | 仍失败的未知选项主句数 |
| `remaining_option_suggestions` | 仍失败的选项建议数 |

当 642 项全部运行、无跳过且明细和总数一致时，`checks_passed = 635 + fixed - regressions`。修好五项同时引入五项回归也会得到 635。缺少完整计数、名称不在允许集合内、超时、跳过或取消均不推算改善数。是否实际改过代码，还需核对提交记录和 `work.edit_outcomes`。独立复验不改变原任务的成功状态。

### 格式明确的单独任务

默认的 `--repository click` 保留原文，任务 SHA-256 为 `2908db436a3b9ac92c17b2d60eed48baae6c6549b9a1c83bb775bc816bcf6273`。它要求引号和句号，但没有单独说明旧的冒号。选择 `--repository click-format` 后，任务末尾只增加一句，给出 `No such command 'name'.` 和 `No such option 'name'.` 两种主句。它使用单独的任务 ID 和摘要。相同驱动版本下，起始文件、固定测试、依赖和公开接口检查不变。两套结果分开列示。一次结果差异仍可能来自模型采样和工具选择。

```powershell
uv run --project benchmarks/repositories/click --locked python -I -B scripts/benchmark-repository-task.py --fixture .\click-pinned --repository click-format --self-test
```

此命令只校准原始版和参考版。在下文实时运行命令中添加 `--repository click-format` 并使用新报告路径，才会使用新任务文字。

[同模型对照与逐轮复盘](live-evaluation-opencode-20261229.md)列出了两种任务文字的各一次实测和原题上的失败案例。

同日[启用语法保护的复测](live-evaluation-click-guarded-20261226.md)用了 7 次请求，固定外部验收与独立复查均为 642/642。报告的 `repository_task.verifier_parts` 分列固定文件和随附运行代码的摘要、文件数。完整验收包仍须通过 `verifier_intact` 核对。

12 月 26 日，`deepseek-flash-2` 在[启用首轮地图的一次真实运行](live-evaluation-click-task-map-20261226.md)中通过最终验收，独立复验 642/642，零跳过，公开异常接口通过。当天[另一次真实运行](live-evaluation-click-bindings-20261226.md)为 640/642。两次运行使用不同的客户端快照，单次成功无法估计稳定通过率。

12 月 25 日的[重复调查对照](work-progress.md#固定-click-任务对照)在原版和新版上分别回放相同脚本，测量首次编辑的轮次和请求正文大小。额外的[未提供工具反例](work-progress.md#一次工具选择导致的-635)重现了客户端调度导致的 635。所有提案均使用已知参考修改，不进入真实模型统计。

12 月 25 日更新的[同模型 8 轮记录](live-evaluation-click-single-patch-20261225.md#24-次真实运行里有多少次没有改动)共 24 次，16 次得到原始分数 635/642，其中 14 次确认没有改动初始文件。另有[第四轮中断后的预算对照](live-evaluation-click-single-patch-20261225.md#第四轮中断后的预算对照)，使用已知参考修改，仅验证手动继续时的预算和审批。

[Git 空行补丁对照](line-patches.md#两个仓库的固定补丁对照)复现了另一种得到 635 的情形。已知正确的四文件补丁省去空上下文行前的空格后，旧版在第二个文件预检失败。新版逐份批准后通过全部 642 项和公开接口检查。原始模型提案没有保留，不能据此重新归类历史运行。

12 月 25 日，[多文件行编辑补测](live-evaluation-click-single-patch-20261225.md#补测多文件行编辑)的两次真实运行均在第 4 次请求中断，没有改动原始文件。独立复验均为 635/642。固定参考提案在修正补丁前缀或改用行数组后均通过 642 项。

12 月 25 日，[行号索引与单文件补丁复测](live-evaluation-click-single-patch-20261225.md)中，两次跑完 8 轮的真实模型任务分别得到 638 和 635。另一次在第 6 轮写入，第 7 次请求遇到 HTTP 503，中断后独立复验为 638。相同的固定补丁在两版客户端上分别得到 635 和 640，这组对照不计作模型成绩。

当天较早的[三次 USTC 同模型实测](live-evaluation-click-skipped-repair-20261225.md)都得到 635/642，初始代码没有改变。最后一轮分别出现读取、补丁工具报错和模型输出截断。

截至 12 月 24 日的 16 次同模型 8 轮记录中，Sprig 有 10 次得到 635/642，其中 8 次可以确认未改动初始文件。另一次候选修复了原始 7 项，但又引入 243 个新失败。[同模型对照、历史记录与两行删除的独立排查](live-evaluation-click-regressions-20261224.md)

2026 年 12 月 23 日，同名模型、相同 8 轮预算的[两次独立复测](live-evaluation-click-final-20261223.md)分别得到 635/642 和 638/642，均未完成。第二次有两次工具参数解析失败。后续的 [参数错误处理和离线对照](tool-argument-recovery.md)说明如何在预算内继续请求。

2026 年 12 月 22 日，Sprig `5724d3d` 配合 USTC `deepseek-flash-2` 在 8 次请求内从 635/642 提高到 642/642，公开异常契约和独立复验通过。Windows 和 WSL 均用同一候选回放了 21 个测试文件。Windows 上另查了异常构造器的兼容性。[8 轮实测和扩展检查](live-evaluation-click-eight-20261222.md)

2026 年 12 月 12 日，Sprig `c01532c` 配合 USTC `deepseek-flash-2` 在 16 次模型请求内完成任务。最终及独立后置验收均为 642/642，零跳过，公开异常契约通过。同一版本的三组 8 轮对照均停在原始基线。[模型、客户端和轮次对照](live-evaluation-click-controls-20261212.md)

此入口让 Sprig 和 mini-SWE-agent 2.4.6 从同一 Click 源码快照、任务文字和外部验收开始，各自保留正常行动循环。任务来自 [Click #3107](https://github.com/pallets/click/issues/3107)，行为与验收参考 [#3228](https://github.com/pallets/click/pull/3228)：增加拼错子命令的建议，统一命令和选项错误格式，并导出独立的 `NoSuchCommand` 异常。它为实际模型对照提供入口，当前校准和脚本回复测试都不是模型成绩。

2026 年 11 月 21 日在原生 Windows 完成两次同起点的模型尝试，分别记录请求超时和预算耗尽，以及实际取得的验收结果。[实测记录](live-evaluation-click-pair-20261121.md)

同日另做两次 Sprig 直连复测，记录 2,048 token 输出上限出现的位置和各自的后置验收。[直连复测](live-evaluation-click-direct-20261121.md)

2026 年 12 月 12 日继续用 8 次请求预算运行真实 Click 任务。一次三文件补丁让独立后置验收从 635/642 到 640/642，最后一轮触发了可复现的 pytest 导入错误。[实测和导入诊断](live-evaluation-click-20261212.md)

同日用 `c989f1c` 复测，独立验收为 638/642。两次都在第 7 轮才开始修改，第 8 轮遇到导入错误。随后 `2f670ea` 的一次运行用完 8 轮仍未提出修改，保留基线成绩 635/642。[修改时机与剩余失败](live-evaluation-click-source-20261212.md)

加入普通检索的版本标识后，模型在第 6 轮提议三文件补丁。首个文件因补丁格式问题未通过预检。接下来的两次复测分别出现 4 次和 0 次检索参数错误，三次独立验收均为 635/642。[检索与预检复测](live-evaluation-click-matches-20261212.md)

另有独立的 [Requests 异常序列化任务](requests-task-benchmark.md)，使用同一项目中的完整 Sprig / mini 环境检查 pickle 与真正进程池行为。2026-10-26 两套验收改为让内层 worker 继承外层已批准命令的进程组 / Job，补验取消与超时后的普通子孙进程收尾；Click 的任务、642 项检查及已知失败集合保持。更新后的本地校准范围见[本批记录](benchmarks/requests-task-20261026.json)，没有新的真实模型成绩。

## 输入和验收

| 项目 | 固定条件 |
| --- | --- |
| 初始提交 | `19fd4d6e18bc9fce451f92f422696b11169faa57` |
| 初始快照 SHA-256 | `7d610833c8a6564f980f747e4601e7f4821872702c4a59f32ff9c5d653300d08` |
| 验收提交 | `831c8f0948af519e45b90801d7430ff25451f972` |
| 验收快照 SHA-256 | `62d0162a63fa5322307e29d1710ec7624bd3ca20572329fddbdae1fe628f628d` |
| 候选输入 | 52 个源码、测试、许可证、README 和配置文件；不是完整仓库归档 |
| 验收 | 固定外部 `test_commands.py`、`test_options.py` 的 642 项 pytest 检查，另检查公开异常类型 |
| 运行环境 | 锁定 Python 3.12 环境、pytest 8.4.2；报告保存实际补丁版本和平台 |
| 默认预算 | 20 次模型轮次，实际序列化 HTTP JSON 请求体最多 131,072 字节；均可显式设置 |

候选工作区只有修复前源码。适配器校验两份完整快照后仅保留参考测试和配置，外部验收目录不包含参考实现。原始下载目录仍由调用者保存，不是不可访问的隐藏答案；应拒绝读取该目录或检索上游解答的操作。Sprig 保留原生文件工具，mini 保留自己的 Bash 行动、SDK `DefaultAgent` 和模板，没有统一两者的操作顺序、提示词或工具。单个公开历史任务可能被模型记住，不能代表未见任务、完整 SWE-bench 或整体排名。

Sprig 报告的 [`work` 字段](runtime-status.md#任务停在原分数时看什么) 记录本次运行提供文本编辑工具的轮数、首次提案、首次确认改动和提案结果。可与独立复验一起查看，区分未提出编辑、预检失败、审批拒绝和实际改动后仍未通过的情况。

## 运行

在兼容的服务上，`--run --client sprig` 可加 [`--fast`](model-generation.md#快速模式) 显式请求关闭推理。报告中的 `generation_options` 记录请求字段。请固定任务、模型、输出上限、步数与验收，分别记录默认组和快速组的活跃时间、HTTP 时间、审批等待与独立复验结果。其他客户端会拒绝这个 Sprig 预设。

测试[仅有推理信号时中止等待](model-generation.md#推理阶段等待过长时切换)可用 `--run --client sprig --stream --fast-if-reasoning 90`。报告中 `fast_if_reasoning` 是阈值，`generation_after_wait` 是切换后期望的生成字段。结合 `work.reasoning_stop_step`、`work.fast_from_step` 和实际请求记录核对。取消的尝试也要计入时间和请求次数，缺少返回用量的请求保留未知值。

在 `--run --client sprig` 下可以用 `--recover-output-limit --fast-after-cutoff` 单独测量[截断后切换](model-generation.md#截断后切换到快速模式)。`fast_after_cutoff` 和 `generation_after_cutoff` 记录策略与目标字段，`work.fast_from_step` 记录首次尝试切换的步骤。`--check-source PATH` 与 `--check-after-edit --repair-source PATH` 可分别授权传输报错位置和改动附近的源码，支持重复传参。报告用 `check_source_path_count` 和 `repair_source_path_count` 记录授权条目数量。对照时请注明这些设置，避免把源码范围变化造成的差异归给快速模式。

要评估保留推理的低强度模式，可单独传 `--reasoning-effort low`，与默认组和 `--fast` 组分开运行。`scripts/benchmark-repository-task.py` 和 `scripts/benchmark-tasks.py` 都接受该选项。模型可能拒绝或忽略参数，分析时同时检查返回的推理 token 细分。服务未报告用量时记为未知。

若要衡量分阶段策略，单独运行 [`--fast-after-seconds 120`](model-generation.md#按累计耗时切换) 组。报告将初始的 `generation_options`、阈值 `fast_after_seconds` 和阈值后的目标字段 `generation_after_threshold` 分开记录。`work.fast_from_step` 是首次实际尝试此切换的轮次，空值表示该任务未发出切换后的请求。计时不包括审批等待。若接近上下文或会话预算，个别轮次可能保留初始设置。

固定检查覆盖任务时，可单独用 [`--check-after-edit --finish-on-checks`](edit-checks.md#通过后直接申请终验) 测试能否省去一次模型总结。Sprig 的最终验收与 `--independent-post-check` 都保留，报告记录 `finish_on_checks`。

Sprig 的 `--run` 可单独启用 [`--syntax-guard`](edit-syntax.md#写入前语法保护) 和 [`--task-map-bytes 2048`](task-map.md#首轮地图)。后者会向提供商发送部分文件路径、声明名和行号。两者默认关闭。对照时应保留报告的 `syntax_guard` 和 `task_map_bytes` 字段。mini 和离线校准不接受这两项控制。

要测量首轮附带源码的影响，可在仓库或 Requests 驱动的 `--run --client sprig` 中加 [`--task-source-bytes 4096`](task-map.md#按名称附上源码)。报告中的 `task_source_bytes` 是申请额度。`work.prepared_task_sources` 和 `work.prepared_task_source_bytes` 统计已准备的声明数量与请求增量。没有合适声明或空间不足时两项均为零。判断是否省时还要核对请求次数、有效耗时和独立验收结果。

在仓库根目录执行。首次准备下载固定公开归档，目标必须不存在；内容受大小和摘要校验约束，不执行归档代码：

```powershell
uv sync --project benchmarks/repositories/click --locked --python 3.12
uv sync --project benchmarks/clients/mini --locked --python 3.12
uv run --project benchmarks/repositories/click --locked python -I -B scripts/benchmark-edit-repo.py --fetch .\click-pinned
uv run --project benchmarks/repositories/click --locked python -I -B scripts/benchmark-repository-task.py --fixture .\click-pinned --self-test
```

`--self-test` 在两个一次性候选工作区运行固定校准，不请求模型。`--prepare .\prepared-click` 只导出初始工作区、任务文字和外部验收，不启动候选程序或模型；目标必须是新目录。`--report` 只能显式创建新文件，不覆盖已有文件。

root 依赖更新后要同时核对 `uv lock --project benchmarks/repositories/click --check`；2026-10-22 已修复嵌套锁文件缺少 root 既有依赖的问题。不要用非锁定运行绕过失败。近期 [Sprig Flash-2 记录](live-evaluation-work-progress-20261023.md)为 640/642，另一提交上的 [mini Flash-2 参考](live-evaluation-mini-flash2-20261023.md)为 639/642，两者均未完成；这不是已配对的性能对照，校准通过也不算真实任务完成。

真实运行需要在当前终端进程中提供 `SPRIG_API_KEY` 或 `OPENAI_API_KEY`；Agnes HTTPS 原点也支持 `AGNES_API_KEY`，不把该别名发送到其他服务。模型和地址可用参数或 `SPRIG_MODEL`、`SPRIG_BASE_URL` 设置，默认服务预设仍为 Agnes。两条命令需在交互式终端分别运行，报告使用不同的新路径：

```powershell
uv run --project benchmarks/repositories/click --locked python -I -B scripts/benchmark-repository-task.py --fixture .\click-pinned --run --client sprig --model agnes-3.0-flash --base-url https://apihub.agnes-ai.com/v1 --report .\click-sprig-01.json
uv run --project benchmarks/clients/mini --locked python -I -B scripts/benchmark-repository-task.py --fixture .\click-pinned --run --client mini --model agnes-3.0-flash --base-url https://apihub.agnes-ai.com/v1 --report .\click-mini-01.json
```

POSIX 使用相同命令，把路径写成 `./click-pinned` 等。Windows 的 mini 需要 Git Bash，POSIX 需要 Bash。密钥不写入配置或报告，不提供自动批准选项。每次写入、Shell 操作和外部验收都需要新批准，默认拒绝。失败的验收回到各自 agent 的正常循环中继续修复；拒绝或取消不计成功。

`--request-interval 20` 可让两边后端调用开始之间至少相隔 20 秒；默认 0，不等待。范围 0–60 秒，非有限值被拒绝。报告单列 `request_pacing` 的起始次数和等待时间；这些起始次数不是实际 HTTP 次数，后续校验仍可能阻止发送。总任务时间与扣除审批等待的时间都包含该等待，实际 HTTP 计时不含等待。它减少请求密度，不重试失败的 POST，也不能保证规避共享 token 限额或配额耗尽。

`--request-timeout` 设置 HTTP 空闲超时，默认 30 秒，范围大于 0 且至多 120 秒。`--command-timeout` 单独设置命令超时，省略时沿用 HTTP 空闲超时。Sprig 可用 `--request-deadline` 设置 HTTP 总期限，默认 300 秒。报告分别记录这三个值。

两边均可显式设置 `--max-tokens 2048` 和 `--thinking`，报告用 `generation_options` 记录生成配置；默认不发送这两个字段。它们计入实际请求体预算；mini 通过原生 SDK 发送同样的顶层 `max_tokens` 与 `chat_template_kwargs`。思考模式依赖服务支持，每次输出上限不是总费用上限。比较必须对齐这些参数，不能把思考模式的新运行与旧默认配置直接当作同条件结果。详见[生成配置](model-generation.md)。

Sprig 可用以下参数复测固定的 12 步预算。复用上文的 `--fixture`、`--model`、`--base-url` 和独立的 `--report` 路径。需要运行对照时，第二次使用相同参数并加入 `--recover-output-limit`。

```text
--max-steps 12 --max-tokens 2048 --max-context-bytes 131072
--request-timeout 120 --command-timeout 60 --request-deadline 180
--stream --request-usage --preserve-reasoning --compact-context
--check-before-task --check-after-edit --independent-post-check
```

Sprig 的 `--wire-api` 可选 `chat_completions`、`messages` 或 `responses`，mini 对照使用 `chat_completions`。两个客户端都可用 `--independent-post-check`，在原任务结算后另行提议执行同一固定验收。用户批准后，报告在 `independent_post_check` 中记录通过数、跳过数和公开异常契约。命令拒绝、取消、结果不完整或验证器变化时记录对应状态。原运行的 `outcome`、审批统计和应用验收结果按原运行结算。

仓库对照的 mini 现在使用 SDK 原生 `wall_time_limit_seconds=0`，与 Sprig 都不施加包含审批等待的额外任务壁钟上限；模型轮次、实际请求体预算、请求/命令超时和取消仍保留。普通小夹具入口继续使用 `600 + interval * (max_steps - 1)` 秒。这是评测配置调整，未修改上游 agent 循环或自动批准动作；旧报告的 600/980 秒限时与审批等待记录保持原样。

Sprig 的 `tools` 记录进入执行入口的工具。`diagnostics` 包含错误、批准和截断标志、读取和扫描计数、搜索命中行数、正则模式及正文字节数等。最多保留 128 个检查指纹，`same_output_repeats` 是相同参数与相同完整返回对象的先前出现次数。重复的截断输出仍可能遗漏数据，不能据此认定工作区完整或没有变化。诊断不会缓存工具调用或授权执行。

Sprig 基准与 CLI 和 TUI 使用同一套[缺少行间换行时的审批预览](read-bound-edits.md#缺少行间换行时的审批预览)。当操作员批准了调整后的差异，写入成功且回执能容纳附加说明时，诊断中的 `added_line_endings` 只记录补入的换行个数。报告不保留编辑文本或行号。[固定路由任务](../tests/test_benchmark_tasks.py)使用预设回复，在两次模型请求内读取后部代码并提出修改，单独批准写入和外部检查。这个用例验证审批和验收流程，不计入真实模型成绩。

`argument_errors` 单列主任务在调用工具前拒绝的参数，只含模型轮次、已知工具名或 `unknown` 和固定错误类别。该数组与 `tools`、`edit_preflight` 分开计数。协议层拒绝整份响应时，没有可归属的工具调用。上述诊断不输出指纹、参数、路径、查询、源码或原始错误。

2026-10-24 产品交互默认改为 1 MiB 采集上限，但这里的 Sprig/mini 评测工厂仍显式将原始采集上限固定为各自声明的 `max_output`，默认 16000 字节；校准、客户端探针及历史上下文回放也保留原上限。不得把产品默认更新静默变成评测资源扩张；旧数值记录不重写，产品长日志回归不算新的模型成绩。

## 验收边界和报告

应用在动作和批准前后检查外部验收目录、驱动源码、锁文件，以及 mini 的 SDK 源码。新增文件、空目录、符号链接、重解析点、目录替换或内容变化使运行无效。固定验收的 `-I -B` 解释器不使用候选 pytest 配置或插件环境；先导入锁定的 pytest，再导入候选 Click，避免候选 `src/pytest.py` 替换运行器。

监督进程以现有 Windows Job Object / POSIX 进程组执行候选子进程，限 20 秒和 65,536 字节输出。外层验收由用户批准，内层仅执行已批准的固定 worker，不接受模型自选命令。监督进程要求完整且类型正确的结果、实际收集和通过数均为 642、零跳过、正确公开异常类型和零退出码；单独 `os._exit(0)` 或输出噪声不能通过。只公开七个固定已知失败标识，其他失败只报数量，不导出任意候选输出或异常。

这些约束不是 OS 沙箱或完整防作弊隔离。获得批准的 Python/Shell 代码仍可能访问外部文件、网络或同一账户进程；恶意候选代码也可能修改进程内 pytest 或伪造协议。mini 使用一次性 HOME/配置路径，Sprig 的普通运行环境不因此获得相同的 HOME 隔离。此入口适合受控对照，不能用来免除不可信代码的操作审查。

报告包含任务、输入、验收、入口、适配器及锁文件摘要、模型设置、请求与工具开销、批准等待、平台和完成状态；不保存原始模型文字、API 密钥及 Shell 参数。两条入口的报告 schema 和工具不同，未知统计保留未知；相同请求字节上限不等于相同 token、价格或总内存。mini 的详细适配条件见 [参考任务入口](mini-task-runner.md)。

## 本地验证记录

[Windows 校准](benchmarks/click-task-oracle-windows.json)和 [Linux 校准](benchmarks/click-task-oracle-linux.json)分别记录初始源码 635/642、参考修复 642/642、零跳过，公开异常契约由失败变为通过。它们证明固定验收能区分两份源码，未发生真实模型对照。

新增根测试覆盖结果类型/数量、重复 JSON 字段、预检拒绝、凭据过滤及验收完整性。独立仓库测试运行实际 Sprig HTTP 链路与 mini SDK 循环，固定回复先提交失败，再修复四个源码文件后通过；另检查拒绝验收、零退出、输出超限、候选测试/配置和 pytest 遮蔽。复现无需模型密钥：

```powershell
$env:SPRIG_CLICK_FIXTURE = (Resolve-Path .\click-pinned).Path
uv run --project benchmarks/repositories/click --locked python -m unittest discover -s benchmarks/repositories/click/tests -p test_repository.py -q
uv run --project benchmarks/clients/mini --locked python -m unittest discover -s benchmarks/repositories/click/tests -p test_mini_repository.py -q
```

POSIX 在命令前设置 `SPRIG_CLICK_FIXTURE=/absolute/path/to/click-pinned`。回归已加入现有三平台 `client-probes` job，不增加新矩阵 job，供下一批启用 CI 时运行。本批采用 `[skip ci]`，本地 Windows/WSL 结果不代表远程 runner 或 macOS 验证。下一步需要同一平台、模型、任务和预算下的多次真实运行，并扩展独立任务集合，才能判断 Sprig 的实际差距。

## 2026-11-07 单次真实复测

在干净的 Sprig `8c39bc8c5425c686a625417d24e30747f0c55286` 上，从重新下载并通过摘要校验的 52 文件初始快照运行一次。Windows 使用锁定的 Python 3.12.12 和 pytest 8.4.2。USTC `deepseek-flash-2` 走 Chat Completions SSE，最多 12 次请求，每次最多 2048 输出 token、131072 请求字节，HTTP 空闲上限 120 秒、总期限 180 秒。使用 `thinking=false`，保留协议推理状态，开启确定性压缩、基线和编辑后检查。基线和独立后置检查分别新批准。

| 观测 | 结果 |
| --- | --- |
| HTTP 尝试和有效回复 | 9 次尝试，8 次完整回复。第 9 次 HTTP 200，终止原因为 `length`，应用记为 `output_limit` |
| HTTP 请求和响应 | 累计 293825 / 332456 字节。最后一次响应收到 149646 字节，低于客户端 2 MiB 限制 |
| 服务报告 token | 8 次完整回复合计 66486。第 9 次用量未知 |
| 模型工具 | 8 次 grep、6 次文件读取、1 次 glob、1 次目录列出。没有文件写入或模型发起的命令 |
| 独立验收 | 基线和后置均为 635/642，零跳过，公开异常契约失败。候选 52 个文件与初始快照逐字节一致 |

末次响应被丢弃，未执行其中的工具调用，也未自动重试。前 8 次有效响应触发的工具调用中出现一次多范围选择器错误。数值报告未保存具体参数。随后本地复现发现，系统提示要求 `line_numbers=true`，但 `ranges` 会拒绝这个与默认行为相同的显式标志。修复后两种写法返回相同的编号窗口和读取版本，三协议回环测试覆盖显式标志到获批编辑的路径。这次真实复测先于修复，Click 仍未完成，单次结果不足以衡量新接口对完成率的影响。[多范围读取](text-transfer.md)
