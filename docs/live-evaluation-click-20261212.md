# Click 同预算复测与 pytest 导入诊断

2026 年 12 月 12 日，Sprig `713a6317d127713faf101e8a2c154e9d1fa6d39b` 使用现有 USTC `deepseek-flash-2` 从固定 Click 初始快照运行一次。沿用 12 月 10 日样本的 8 次请求上限、4096 输出 token、131072 请求字节和独立验收用例。后置验收为 **640/642、零跳过**，公开 `NoSuchCommand` 异常契约通过。此前样本是 635/642，两个样本的动作轨迹不同。[本次报告](benchmarks/click-current-20261212.json) · [12 月 10 日报告](benchmarks/click-discovery-budget-20261210.json)

| 观察 | 结果 |
| --- | --- |
| HTTP 请求 | 8 次，全部 HTTP 200，最大请求 87779 字节 |
| 服务报告用量 | 输入 102081、输出 9283、合计 111364 token |
| 修改 | 第 7 轮提交一个 `patch_files`，逐次批准后写入 `exceptions.py`、`core.py` 和 `__init__.py` |
| 应用检查 | 基线 635/642，编辑后 640/642 |
| 独立后置验收 | 640/642，两项 `test_unknown_options` 失败，公开异常契约通过 |

第 8 轮尝试用 `python -m pytest` 单跑两个未知选项用例。`tests/conftest.py` 从 `src/` 导入 Click 时失败，pytest 返回 4，该次命令没有收集到目标用例。统计中的 `unknown` 条目对应终端中观察到的 `patch_files`，三条 `edit_lines` 是同一批次的文件写入。六次应用内批准和独立后置验收均分别确认。补丁仅写入一次性候选工作区。

在另一份未修改的固定快照上，用锁定的 pytest 8.4.2 复现了同一导入错误。在同一条命令中加上 `-o pythonpath=src` 后，两个本地用例均能收集并通过。这个复现只验证导入恢复，独立验收成绩仍为 640/642。[pytest `pythonpath` 配置](https://docs.pytest.org/en/stable/reference/reference.html#confval-pythonpath)
