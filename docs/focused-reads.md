# 编辑前尽量保留已读源码

定位问题时，模型需要文件检索、声明查找和命令等工具。检查失败并且完成了多轮调查后，Sprig 在符合条件的轮次里会将工具缩减到文件编辑和必要的读取。原先压缩先于这个选择，较少的工具描述会留出几千字节，但模型仍看不到刚才省略的源码。

现在这些轮次可以用最终提示和实际提供的工具再计算一次请求大小。只增加能完整放下的旧文件读取结果。如果需要挤掉原有证据、检查信息、用户要求或已签名的消息，就继续使用原请求。对已有重叠范围，保留已经共享的后缀及其位置。临时缩小预算的重试、恢复读取标识和超长回复恢复沿用原有逻辑。

该行为遵循[上下文保留配置](read-retention.md)，不需要新开关。旧片段标记为 `context_retained`，带历史提示，不能提供新的 `read_id`。读取版本冲突、行被截断或无法核实完整性时，原规则仍会排除该片段。所有写入、命令和最终验证仍须新批准。

设计时复查了 OpenCode [摘要请求中的预算处理](https://github.com/anomalyco/opencode/blob/48471e4970c477bcf9774dc006764efb05b7bf47/packages/core/src/session/compaction.ts#L886-L911)和[保留尾部的条件](https://github.com/anomalyco/opencode/blob/48471e4970c477bcf9774dc006764efb05b7bf47/packages/core/src/session/compaction.ts#L438-L457)。这里使用 Sprig 自己的字节预算，在本地复用已有读取结果。没有额外的摘要请求。

## 固定读取回放

同一份 Click 初始快照、[七个读取范围](benchmarks/click-feedback-window-20261224.json)、固定回复和模拟失败检查。一次回放请求 175 行，按相对路径和行号去重后有 135 行。每个预算下分别运行 Chat Completions、Messages、Responses 的流式和非流式组合。表中每行合计六次，每次内部去重，共有 810 行目标。累计读到的行数在前后版本中相同。最后一轮工具均为 `edit_file`、`edit_lines` 和 `patch_files`。

| 预算 KiB | 累计读到 | 原版最后可见 | 新版最后可见 | 新版最大末轮字节数 |
| ---: | ---: | ---: | ---: | ---: |
| 16 | 698 | 278 | 590 | 15990 |
| 17 | 808 | 428 | 700 | 16726 |
| 18 | 810 | 430 | 734 | 17985 |
| 19 | 810 | 498 | 810 | 18944 |
| 20 | 810 | 598 | 810 | 18944 |
| 24 | 810 | 810 | 810 | 18944 |
| 32 | 810 | 810 | 810 | 19546 |
| 128 | 810 | 810 | 810 | 19546 |

48 次配对回放中 30 次保留的目标行更多，其余 18 次相同。增益来自原来闲置的空间，因此部分请求实际发送的字节会增加。16 KiB 下仍无法同时保留全部证据。该实验没有调用外部模型或运行被测项目代码，不能据此推断模型效果、实际 token 费用或任务完成概率。协议层另用本地 HTTP 服务和临时项目验证写入及最终验收。

## 复测

按 [Click 任务说明](repository-task-benchmark.md) 准备好固定夹具后，在项目根目录执行以下命令。要跑旧版本，请在相应版本源码里放入同一份[回放脚本](../scripts/benchmark-focused-context.py)。[数字记录](benchmarks/focused-reads-20261226.json)保存了对照版本的代码树和本次源文件摘要。

```sh
uv run --locked python -I -B scripts/benchmark-focused-context.py --click ./click-pinned
uv run --locked python -m unittest tests.test_focused_context -v
```
