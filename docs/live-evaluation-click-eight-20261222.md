# Click 在 8 轮内从 635 到 642

2026 年 12 月 22 日，Sprig 使用 USTC `deepseek-flash-2`，在 8 次真实模型请求内完成了固定的 Click 任务。**最终验收和独立复验均通过 642/642，零跳过，公开异常契约通过。** [本次报告](benchmarks/click-eight-20261222.json)记录了请求用量、工具结果、内容摘要和额外检查。

初始代码就有 635 项通过。此前三次 8 轮对照都没有改动初始文件，因此得分相同。这次的结果说明同名模型在 8 轮内也有能力完成任务。单次成功无法估计它在这个预算下的稳定性。

| 日期 | Sprig 版本 | 模型请求 | 总 token | 修改初始文件 | 独立复验 | 异常契约 |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| 12 月 12 日 | [c01532c](benchmarks/click-content-limit-20261212.json) | 8 / 8 | 98,182 | 0 | 635/642 | 未通过 |
| 12 月 12 日 | [c01532c](benchmarks/click-sixteen-20261212.json) | 16 / 16 | 333,102 | 3 | 642/642 | 通过 |
| 12 月 22 日 | [5724d3d](https://github.com/qinyin233/sprig-agent/commit/5724d3d84bbbfbe2a1c06cdc643761e222a0775b) | 8 / 8 | 117,578 | 3 | 642/642 | 通过 |

三次的模型名、服务地址、52 个初始文件、任务、验收测试快照、验收入口和依赖锁文件都一致。外部验收包还包含 Sprig 运行时代码，因此整体摘要随版本变化。两次 8 轮的请求设置相同，实际用量不同。两次运行也没有固定模型输出，无法把差异归因于某一项代码改动。[此前的模型、客户端和预算对照](live-evaluation-click-controls-20261212.md)

## 模型做了什么

1. **635/642**。应用先执行基线检查。模型随后调用 3 次 `grep` 和 8 次 `read_file`，没有提议 Git 命令。这份快照不含 Git 元数据。新版本会在空间允许时提供[当前工作区的 Git 信息](git-status.md#模型如何判断-git-是否可用)。
2. **638/642**。模型首先修改 `src/click/exceptions.py`，增加命令异常和共用的建议格式。3 项选项建议测试转为通过。仍有 2 项命令建议测试、2 项未知选项测试失败，公开异常契约也未通过。
3. **642/642**。模型用获批的本地 Python 命令重现 `--foo` 和 `-f` 的错误输出，去掉 `No such option` 后多出的冒号，在 `core.py` 接入相近命令匹配，并在 `__init__.py` 导出 `NoSuchCommand`。3 次编辑分别批准。两次验收前核对了 52 个初始路径的内容摘要，只有这 3 个源码文件变化。

运行环境为 Windows、Python 3.12.12 和 pytest 8.4.2。8 次请求均返回 HTTP 200，合计 411,667 字节。服务报告输入 110,046 token，输出 7,532 token。客户端计时 257.5 秒，扣除 8 次动作审批等待后为 200.9 秒。独立复验另行批准。运行时的 Sprig 源码树与表中提交一致，提交前另修正了一个测试的字节预算计算。

## 扩大验证范围

固定验收运行上游的 `test_commands.py` 和 `test_options.py`，另行检查公开异常的类型。模型运行结束后，按提案重建候选文件，确认 52 个路径的内容摘要与实测一致。离线比较使用同一外部验收快照里的 21 个测试文件和 pytest 配置。每次用新进程加载指定源码，确认 `click.__file__` 指向该份候选。两端均使用 pytest 8.4.2，未再次调用模型。

| 环境 | 初始代码通过 | 候选通过 | 上游参考通过 | 三者各自跳过 | 三者各自预期失败 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Windows，Python 3.12.12 | 1,431 | 1,438 | 1,438 | 77 | 1 |
| WSL Linux，Python 3.12.13 | 1,485 | 1,492 | 1,492 | 23 | 1 |

每次选中 1,516 项。上游默认配置排除了 30,000 个压力测试用例。同平台三份代码的跳过和预期失败用例相同，均未计入通过数。初始代码失败的恰好是已知的 7 项，候选和上游参考均无意外失败。

### 通过测试后仍能观察到的差异

Windows 上另建一个只有 `push` 和 `unrelated` 的命令组。输入 `psuh` 时，两种实现都只推荐 `push`，退出码均为 2。直接调用公开类能看出区别。

```python
click.NoSuchCommand("psuh", possibilities=["push", "unrelated"]).format_message()
```

候选在命令分派时筛选相近名称，直接构造异常会列出两个名称。上游参考在异常构造时筛选，只列出 `push`。上游还支持 `command_name=` 关键字，候选的参数名为 `cmd_name`。固定任务要求公开 `UsageError` 的独立子类，未指定这两项构造器细节。这里记录兼容性差异，保留原验收结果。

## 复测

按[仓库任务说明](repository-task-benchmark.md#运行)准备独立快照、锁定的 uv 环境和当前进程的 USTC 凭据。在 `--run --client sprig` 后指定以下参数，另给出 `--fixture` 和新的 `--report` 路径。使用非流式请求，逐次审批每个动作。复测会生成新的模型回复。

```text
--model deepseek-flash-2 --base-url https://api.llm.ustc.edu.cn/v1
--wire-api chat_completions --max-steps 8 --max-tokens 4096 --max-context-bytes 131072
--request-timeout 120 --command-timeout 60 --request-deadline 180
--preserve-reasoning --compact-context --recover-output-limit
--check-before-task --check-after-edit --independent-post-check
```
