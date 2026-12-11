# 任务前基线检查

`[agent].check_before_task = true` 可让应用在首次模型请求前运行用户已经配置的固定 `checks`。默认关闭；开启时必须配置非空检查，不扫描或执行仓库里的未知测试脚本。

```toml
[agent]
checks = [["uv", "run", "--locked", "python", "-m", "unittest", "discover", "-s", "tests", "-q"]]
check_before_task = true
```

CLI 使用 `--check-before-task` / `--no-check-before-task` 覆盖。profile 可以继承固定检查；只读 profile 应设置 `checks=[]`、`check_before_task=false` 和 `check_after_edit=false`。受限项目层不能关闭可信配置已开启的基线。可配合[编辑后检查](edit-checks.md)在实现过程中获取固定测试反馈，两者都不替代最后验收。

每条命令仍要求新批准，并在执行前保存意图。完整运行后正常返回的非零退出码作为基线失败进入模型上下文，供其定位；这可能是环境或依赖问题，并不自动证明业务代码错误。拒绝、取消、超时、输出超限、启动或保存异常使任务停止，不联系模型。命令以当前用户权限运行，测试可能写缓存；本设置不提供 OS 沙箱。

检查期间收到的新引导保留，等待用户显式继续。`/continue` 或恢复后重新提议基线，使用新动作 ID 和新批准，不重放保存的意图。基线通过也不能证明任务完成；模型宣布完成后，应用仍独立运行固定验收。

模型在实现途中可用 `run_check` 请求一项已配置检查，例如 `{"index": 2}` 使用第二条命令。应用按用户配置的目录提议运行完整 argv，每次重新批准。后台命令仍在运行或清理尚未确认时，检查请求会被拒绝，可在后台任务结算后重新提出。正常退出后，应用重新核对最近读取的文件版本，只有内容仍匹配的读取标识才能用于后续编辑。模型可继续根据输出修复，最终验收仍另行运行。

## 从不同子项目运行检查

在可信用户配置或 profile 中，每条固定检查可以指定相对于工作区的 `cwd`。普通 argv 数组仍在工作区根目录执行，可以与子目录检查混用。

```toml
[agent]
checks = [
  { argv = ["uv", "run", "--locked", "python", "-m", "pytest", "-q"], cwd = "services/api" },
  { argv = ["go", "test", "./..."], cwd = "services/worker" },
]
check_before_task = true
```

两个目录都使用同一工作区的路径、隐私限制和逐次批准。批准界面显示完整命令与目录，模型可按编号请求检查并根据工作区相对目录解读诊断。基线、编辑后检查与最终验收使用相同目录。相同 argv 在不同目录执行时，`/repro` 分别记录，只有 argv 和目录都与当前配置匹配才能复跑。项目配置中的空列表会保留可信用户的检查。`--check` 或 `--use-check` 替换整组设置，从工作区根目录运行。

模型收到检查数量、阶段、可确定的编号和诊断。实际 argv 保存在应用历史中，批准界面和本地复查会显示完整命令。应用检查和 `run_check` 的诊断、模型历史以及 `read_log` 回查会屏蔽其中出现的已配置绝对命令路径。长日志先屏蔽路径，再匹配查询和分页。 [日志用法](command-logs.md#会话范围与用法)

`/status` 显示本次基线状态：`not_run`、`running`、`passed`、`failed`、`blocked`、`incomplete`、`steered`、`cancelled` 或 `error`。启用会话保存时，普通未加密的本地历史包含检查结果；开关和固定命令绑定会话。

三个基准入口 `scripts/benchmark-tasks.py`、`scripts/benchmark-repository-task.py` 和 `benchmarks/clients/mini_task.py` 都接受 `--check-before-task`，报告保留开关和状态。mini 另保留实际送入 SDK 的 `model_task_sha256`。启用增加了模型可见信息、执行时间和审批，不能与未启用的历史运行声称输入完全相同。固定回复回归证明流程行为，不证明真实编码能力提升。

## 为新仓库选择检查

`--suggest-checks` 根据工作区根目录的项目清单给出候选命令和对应的固定 ID。也可在空闲的 chat 或 TUI 中输入 `/checks`。检查建议在本地生成，不要求模型凭据，也不执行清单中的脚本。

```sh
uv run --locked sprig --workdir /path/to/project --suggest-checks
uv run --locked sprig --workdir /path/to/project --use-check uv-pytest --verify
uv run --locked sprig --workdir /path/to/project --use-check uv-pytest --check-before-task --tui
```

使用实际建议中的 ID。可重复使用 `--use-check`，按给出的顺序选择多项。选择会覆盖本次启动的固定检查组，和 `--check` 二选一。选中的 argv 使用现有的逐次批准、任务前基线和独立最终验收。需要固定到 profile 时，可将建议中的 argv 复制到可信用户配置的 `[agent].checks` 或对应 profile。

| 识别依据 | 建议 |
| --- | --- |
| `pyproject.toml` 和 `uv.lock`，并声明 pytest | `uv-pytest` 使用锁定环境运行 pytest |
| `pyproject.toml` 和 `uv.lock`，可见 `tests/test_*.py` | `uv-unittest` 运行 unittest 发现，零测试或全部跳过时失败 |
| `package.json` 声明测试脚本 | 根据 `packageManager` 或锁文件选择 npm、pnpm、Yarn 或 Bun |
| Cargo 清单或 Go 模块 | Rust 建议 `cargo test`，存在锁文件时使用 `--locked`。Go 建议 `go test ./...` |

检查建议遵守工作区文件排除和只读策略。清单读取上限为 128 KiB。建议展示工作区根目录的固定 argv 与依据文件名。可用 `--workdir` 查看某个子项目的建议，再将该 argv 和相对目录填入根工作区的检查配置。首次运行可能需要安装依赖，需先审阅建议命令和项目脚本。每次运行仍需要新的批准。Aider 的测试命令及编辑后自动测试开关提供了配置入口的参考。[Aider 源码](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/args.py#L548-L558)
