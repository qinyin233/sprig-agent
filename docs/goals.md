# 在终端持续跟踪一个目标

在 TUI 或 `sprig --chat` 中输入 `/goal 修复导入失败，并验证空输入不会报错`，按 Enter 立即开始。可以先用 `/checks` 查看固定检查。需要跨进程恢复时，请在已保存的会话里使用。

| 输入 | 发生什么 |
| --- | --- |
| `/goal` | 本地显示目标、版本、已记录的模型轮次、最近一次结果和可选操作。TUI 侧栏也有“查看目标”。 |
| `/goal start 正文` | 明确开始一个新目标。正文以 `done` 等子命令开头或要折叠粘贴长文本时使用这种形式。 |
| 普通文字 + Enter | 运行中提出新要求，依照[中途引导](pending-inputs.md)处理。在空闲时这会开始一次普通对话。 |
| `/goal pause` | 在 TUI 中停止当前目标，取消待定提案。连续 chat 在执行时用 Ctrl+C。 |
| `/goal edit 新目标` | 修改目标并立即运行。版本加一，旧记录保留。 |
| `/goal resume` | 显式发送原目标并提醒模型遵循后续更正。使用新一轮预算。 |
| `/goal done` | 仅在待确认时由你确认完成，不请求模型。 |
| `/goal clear` | 在空闲时解除目标。历史记录、工作区文件、已用额度和备份保留。 |

例如，模型改了导入路径，却没有处理空输入。你可以在它执行期间按 Enter 补充“空输入返回空数组”。如果要长期改变验收条件，空闲时用 `/goal edit 修复导入，空输入返回空数组，保留已有正常输入行为`。普通引导只加入对话。目标正文最多 4096 个 UTF-8 字节，大段材料用[附件](file-snapshots.md)或受限文件引用。TUI 的 `/goal start ` 和 `/goal edit ` 后支持文件提及，快照只随本次发送。

## 进程退出后继续

例如在已保存的会话 `fix-import` 里启动目标，中途关闭了终端。回到同一项目，用原来的模型、提供商和检查配置重新打开会话。

```sh
sprig --chat --resume fix-import
```

启动提示只显示目标状态和原因。输入 `/goal` 可在本地查看正文和轮次，输入 `/goal resume` 才会再次请求模型继续目标。想改验收要求时用 `/goal edit 新要求`。如果有待处理的引导，先用 `/pending` 查看。恢复不会重放未完成的工具调用。

未清除的目标处于暂停、待确认或已确认状态时，单次 CLI 只传 `--resume fix-import` 会显示提示并以状态码 2 退出。显式传入新任务仍可发起普通对话，`/continue` 也会发出普通请求。没有保留目标或待处理输入的普通 CLI 会话沿用原来的继续行为。只想在本地查看对话时，用 `--tui --resume fix-import`。

## 何时停下来

- 每次启动、修改或恢复都遵守原有的模型轮次、上下文大小和[会话用量限制](request-usage.md)。`/retry` 仅在同一进程可以安全重试时沿用剩余轮次。普通 `/continue` 开始一次常规请求。
- 当前运行中模型给出的计划仍有未完成项，且用户没有另发引导时，Sprig 最多用剩余轮次提醒一次。再收到没有解决计划的答复会暂停。新任务不会继承旧计划的提醒。
- 连续三轮检测到相同的只读检查周期时暂停。检测同时比较请求和返回内容。拒绝实际批准、取消、等待答复、检查范围变化和轮次耗尽都不会在后台重启。
- 无固定检查时，模型答复只进入“待你确认”。配置了固定检查时需要实际的最终检查通过。每次写入、命令和检查仍须单独批准。保存的检查数反映当时记录，工作区后来可能变化。需要确认当前文件时重新执行 `/verify`。
- 恢复未结束的会话时显示“上轮中断”，不能可靠确定的轮次单列。加载会话不会发送目标、补执行工具或重建批准。会话用量看 `/usage limits`，目标轮次不等于网络请求数。
- `/goal` 管整个任务，`/plan` 显示模型报告的步骤，`/requirements` 用于分别关联需求、文件和固定检查。目标元数据只保存在本地。目标正文和普通对话一样，会发给当前模型。

## 实现参考

[OpenCode 的目标插件](https://github.com/anomalyco/opencode/blob/e14884beeebbecff74194ec7bd68c637e8d2bcb7/packages/core/src/plugin/goal.ts#L23-L54)限制轮次和停滞次数，另有[结果评估流程](https://github.com/anomalyco/opencode/blob/e14884beeebbecff74194ec7bd68c637e8d2bcb7/packages/core/src/plugin/goal.ts#L155-L185)。[Codex 的线程目标](https://github.com/openai/codex/blob/b78f3a1653d39a37b975a8a8c1a0b9e7a6ff1b4e/codex-rs/state/src/model/thread_goal.rs#L14-L71)保存状态和消耗，其[运行时](https://github.com/openai/codex/blob/b78f3a1653d39a37b975a8a8c1a0b9e7a6ff1b4e/codex-rs/ext/goal/src/runtime.rs#L443-L509)检查是否可继续。Sprig 将执行、历史检查和用户确认分开。恢复由用户发起，不额外调用评审模型。
