# 固定版本客户端与原生入口检查

优化目标是接近当前顶尖开源编程 agent 的实际性能。能安装、显示帮助或较快退出只是对照的前提，不能据此判断编码成功率、整体速度或排名。

## 选择依据与版本

2026-10-04 核对的官方材料中，[SWE-bench 默认 Verified 视图](https://www.swebench.com/)让模型使用相同 mini-SWE-agent 环境；[mini-SWE-agent](https://mini-swe-agent.com/latest/)提供本地、批量评测和轨迹入口，因此把 mini 纳入编码评测参考。不能把某个模型的成绩归为所有模型都能达到的 agent 成绩。[OpenHands 官方评测仓库](https://github.com/OpenHands/benchmarks)提供 SWE-Bench、SWE-Bench Pro、ProgramBench 等协议，是复杂任务的另一候选；它要求匹配的 SDK commit 和工作区，目前尚未接入。

Aider、OpenCode、Pi 是日常编码客户端参考，选择它们不是当前排名的证明。正式选择“顶尖”对照时，需保存评测日期、任务集、模型、预算、agent 配置与源码版本；不能凭星数、历史分数或不同模型的榜单数字宣布追平。

| 客户端 | 固定版本 | 版本与帮助核对 |
| --- | --- | --- |
| Sprig | 0.1.0 | 根目录 uv 锁文件，原生模块入口 |
| Aider | 0.86.2 | 独立 uv 锁文件，`python -I -m aider` |
| OpenCode | 1.18.34 | npm 锁文件，本机原生二进制 |
| Pi | 1.0.0 | npm 锁文件，`@earendil-works/pi-coding-agent` 的 CLI |
| mini-SWE-agent | 2.4.6 | 独立 uv 锁文件，分发包版本与帮助分别检查 |

mini 的 [CLI 源码](https://github.com/SWE-agent/mini-swe-agent/blob/v2.4.6/src/minisweagent/run/mini.py)没有 `--version`，分发包元数据检查明确标为 `distribution-version`，其耗时不能与其他客户端的 CLI 启动作同项比较。mini 在导入时初始化 PromptSession，Windows 重定向句柄没有控制台屏幕缓冲区；`mini_help.py` 为未使用的提示框提供 DummyInput / DummyOutput，再执行原 CLI 帮助。适配器仅接受 `--help`，其他参数在导入客户端前被拒绝；它不是 TUI 或真实任务适配器。

## 安装与检查

在仓库根目录运行。Python 客户端用独立 uv 环境，不加入 Sprig 的运行依赖：

```powershell
uv sync --locked
uv sync --project benchmarks/clients/aider --locked --python 3.12
uv sync --project benchmarks/clients/mini --locked --python 3.12
npm --prefix benchmarks/clients/node ci --ignore-scripts --no-audit --no-fund
node benchmarks/clients/node/node_modules/opencode-ai/postinstall.mjs
uv run --locked python scripts/benchmark-clients.py --repeat 5 --report client-probe-01.json
```

npm 安装禁用脚本，随后只显式执行固定版本 OpenCode 的平台安装器。它把本机二进制链接或复制到 `bin/opencode.exe`；POSIX 上名字也保留 `.exe`，内容仍是 ELF / Mach-O。不要探测安装前的占位文件或旧版 JS 启动器。Node 需满足 Pi 的版本要求，CI 使用 Node 24。

`--client` 可选单个客户端，`--repeat` 限 1–20。报告只能创建新文件且父目录需存在。检查精确版本、实际帮助参数、返回码、超时和输出超限；返回 0 但输出为空、版本错误或参数缺失都失败。每个进程限 30 秒、65,536 字节输出，使用 Sprig 的 Windows Job Object / POSIX 进程组清理。

每次检查建立一次性工作区和私有 HOME、配置、缓存、会话目录；子进程仅继承列举的 OS / locale 变量，不继承 API 密钥、模型配置或认证文件路径，禁用已知更新、目录获取和分析上报。不构造模型 Provider。运行脚本仅授权固定元数据/帮助命令，内部批准回调不是 agent 任务的自动批准接口；这仍不是 OS 沙箱或第三方文件/网络隔离保证。

报告保留数值、验证状态、时间戳、平台、Python / Node 版本、驱动与锁文件摘要、入口运行前后摘要，不保存原始输出、异常正文或凭据。Aider / mini 的入口摘要是解释器，Pi 是 CLI 脚本，OpenCode 是二进制；它们不是整个已安装依赖树的完整校验。

## 实测范围与下一步

[Windows 原始报告](benchmarks/client-probes-windows.json)记录本机 Python 3.13 控制器、Aider / mini 的 Python 3.12.12、Pi 的 Node 24.11.1，五个客户端元数据/帮助检查通过。计时包含适配进程和 Sprig 执行器，首次样本未清空 OS 缓存；它们不是模型请求、任务延迟、TUI 就绪或总内存测量。CI 不设置时间阈值，也不把平台跳过算通过。

CI 配置在 Windows、Ubuntu、macOS 分别安装并检查实际客户端；原有三平台、四个 Python 版本的产品测试保留。按节省 Actions 额度的新策略，小更新本地检查后跳过 CI，大更新再运行完整矩阵。[任务诊断工具](coding-benchmark.md)可导出相同代码与外部验收，[mini SDK 任务入口](mini-task-runner.md)已接入逐动作批准及失败后修复，并对齐实际 JSON 请求字节上限、关闭自动重试、记录实际 HTTP 次数和响应体用量。[固定 Click 仓库任务](repository-task-benchmark.md)新增同输入、同验收的真实仓库入口，Windows/WSL 本地固定回复回归通过；该批没有远程 CI 结论。其他客户端的编码适配、真实同模型成绩、多仓库独立任务集、自然长会话、峰值内存仍待实施。真实任务需使用客户端正常流程，保留隐私限制、失败与超限记录；缺失统计标为未知。mini 帮助适配器不能用于任务，也不能用 OpenCode 自动批准换取速度。

## Pi SDK 仓库对照

[同模型实测](live-evaluation-pi-20261227.md)比较了 Commander.js 与 Flask 的三道任务。表格分别报告客户端退出原因、独立验收和耗时。

[单独的同模型对照说明](pi-repository-comparison.md)记录如何在可丢弃的公开源码上运行实际 SDK 会话、逐次审批和独立验收。启动探测时间与解题结果分开记录。

## 对齐命令范围

`benchmark-tasks.py`、`benchmark-repository-task.py` 和 `benchmark-requests-task.py` 的 Sprig 实测支持 `--model-commands checks-only`。这会使用与日常运行相同的工具策略，只允许模型按编号提议固定检查，保留文件工具。每次写入和检查仍需批准。报告的 `model_commands` 字段记录本次策略。

比较不同客户端时先核对该字段和各自能调用的工具。默认的 `ask` 允许模型提出任意命令，用户拒绝这些提案也会耗用轮次。与只有固定命令入口的客户端比较时，单独报告 `checks-only` 条件下的结果。其他客户端、离线校准和准备工作区时不接受这个参数。

[OpenCode 原生 CLI 对照](opencode-repository-comparison.md)沿用相同夹具、批准和独立验收。CLI 通过本机 MCP 使用受限的仓库工具，标题请求不访问真实模型。与 Pi SDK 一样，客户端的完整默认工具集不在此次测量范围内。
