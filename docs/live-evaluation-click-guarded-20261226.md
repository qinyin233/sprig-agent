# Click 复测记录 · 2026 年 12 月 26 日

使用 USTC `deepseek-flash-2` 和首轮地图，启用写入前语法检查。模型在最多 8 轮的任务中发出 7 次请求。最终验收与另起进程的独立检查分别为 **642/642，零跳过，公开异常接口通过**。本次没有向模型提示修复位置或改写候选文件。结果只适用于这份[固定任务](repository-task-benchmark.md)。

## 这次修复了什么

| 阶段 | 外部测试 | 观察 |
| --- | ---: | --- |
| 原始快照 | 635/642 | 未提供公开的命令异常类。固定参考版校准到 642/642 |
| 第一次修改 | 637/642 | 模型修改 3 个文件，公开接口通过。Sprig 报告 `core.py` 第 1967 行第 50 列有新出现的未解析变量 |
| 第二次修改 | 640/642 | 模型把赋值处的拼写改成和引用处一致。剩余两项都检查未知选项的消息 |
| 第三次修改 | 642/642 | 模型删除消息中多余的冒号，另更新候选区里的两处可见测试期望 |
| 最终验收和独立复验 | 均 642/642 | 运行固定工作区外的检查。验收包完整性核对通过 |

变量名拼写不同仍是合法 Python。写入前语法保护没有拦截这段代码，写入后的[未解析变量提示](edit-syntax.md)指出了位置。模型随后自行修复。本次没有触发新语法错误拦截，无法据此衡量该选项对任务成功率的影响。

## 怎样确认评分依据

候选区的 `tests/test_options.py` 随修改更新。外部验收器加载候选区的 `src`，测试来自受保护的 [upstream 副本](../benchmarks/repositories/click/oracle.py)。两处可见测试的修改都不会替换外部评分用例。

[上一次记录](live-evaluation-click-task-map-20261226.md)与本次的任务、初始快照和依赖锁摘要相同，完整的 `verifier_sha256` 不同。复核时从两份归档重新构造了各自的验收包，两份总摘要分别和原报告一致。其中 36 个固定文件的路径与内容摘要相同，`runner/` 下的 Sprig 代码从 119 个文件变为 121 个。数字和摘要见[脱敏报告](benchmarks/click-guarded-20261226.json)。运行代码也参与执行，因此固定文件相同并不能证明不同版本的行为完全相同。

为方便以后核对，Click 和 Requests 的新报告在 `repository_task.verifier_parts` 中分别列出 `checks_sha256`、`runner_sha256` 和文件数。完整包摘要和逐文件完整性检查继续覆盖两部分。旧报告的分项来自事后重建，未改动原始记录。

## 成本与条件

| 指标 | [前一次](benchmarks/click-initial-map-20261226.json) | [这次](benchmarks/click-guarded-20261226.json) |
| --- | ---: | ---: |
| 首次写入所在轮次 | 5 | 4 |
| 模型请求 | 8 | 7 |
| 提供商报告的输入 token | 126,468 | 105,294 |
| 提供商报告的输出 token | 7,795 | 9,802 |
| 累计请求时间 | 171.1 秒 | 259.0 秒 |
| 独立复验 | 642/642 | 642/642 |

这次请求数更少，累计请求时间更长。两次是同一任务的不同运行，服务负载和模型输出都可能变化，不能据此给不同客户端排名。当天[更早一次](live-evaluation-click-bindings-20261226.md)停在 640/642，历史失败记录均保留。

- 原生 Windows，uv 锁定 Python 3.12.12、pytest 8.4.2，一次性工作区，模型凭据只通过进程环境变量传给基准入口。
- 代码树 `8f696dd2d2eb0752ffc45d7d8aa19ef925d98c76`。其后补充分项报告、测试和文档。本页不将原任务结果记为后续提交的实测。
- Chat Completions，非流式，单次生成上限 4,096 token，请求上限 131,072 字节。首轮附加 1,911 字节。每次写入和命令均单独审核，运行内共 12 次批准，另批准一次独立复验。
- 使用[仓库任务运行方法](repository-task-benchmark.md#运行)并传入以下参数。请保留验收器在工作区外的目录结构和原始固定快照。

```text
--client sprig --model deepseek-flash-2 --max-steps 8 --max-tokens 4096
--max-context-bytes 131072 --task-map-bytes 2048 --syntax-guard
--request-timeout 120 --request-deadline 180 --command-timeout 60
--preserve-reasoning --compact-context --recover-output-limit
--check-before-task --check-after-edit --independent-post-check
```
