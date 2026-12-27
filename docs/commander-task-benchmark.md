# Commander.js 仓库任务

这组 JavaScript 任务在同一份真实库源码里考察三个边界条件。可以一次修复三处，也可以分别评估。组合任务和子任务使用相同的检查，统计完成率时不能把二者当作四份独立样本。

| 参数 `--repository` | 用户需要修复的行为 | 初始版 | 上游修复版 |
| --- | --- | ---: | ---: |
| `commander-help` | [帮助选项和应用选项的标志冲突](https://github.com/tj/commander.js/pull/2637)时保留自定义帮助分组、说明和剩余标志 | 28/32 | 32/32 |
| `commander-globals` | [父命令选项值的来源未知](https://github.com/tj/commander.js/pull/2653)时，值与来源的优先级保持一致 | 10/12 | 12/12 |
| `commander-unicode` | [非 ASCII 选项占位符](https://github.com/tj/commander.js/pull/2615)的省略号仍能表示多值，分隔符等反例不触发 | 19/22 | 22/22 |
| `commander` | 三项一起修复 | **57/66** | **66/66** |

2026-12-27，Windows 的 Node 24.11.1 与 WSL Linux 的 Node 22.22.1 各自以四种参数运行校准，均得到表内数值，全部零跳过。这些是固定版本的校准值，未使用模型。

## 固定输入

初始快照来自 [97411c66](https://github.com/tj/commander.js/tree/97411c66e29260bff2a0de6c73185336ad6fd7fa)，对照快照来自 [1536d5bb](https://github.com/tj/commander.js/tree/1536d5bb9da38d1d94926aedfa31c8ece1f7dce5)。[适配器](../benchmarks/repositories/commander/task.py)校验归档和所选 15 个文件的 SHA-256。工作区包括原始入口、六个库文件、原版测试和助手、类型、许可证、包信息和说明。没有安装 npm 包或使用全库所有测试。

外部验收使用修复版的三组上游测试共 57 项，初始版通过 53 项。运行模型前另外固定了 [9 项行为检查](../benchmarks/repositories/commander/contracts)，初始版通过 4 项。补充用例包括中文参数真实解析、扩展字符、父命令设置 `false` 和 `0`、同一个帮助选项在多个命令间复用。上游修复版通过全部 66 项。[任务内容和用例清单摘要](../benchmarks/repositories/commander/cases.json)在运行前固定。

## 复验

在仓库根目录使用 uv。需要 Node.js 22.12 或以上并提供测试隔离和权限选项。把下面的路径替换为工作区之外的新目录，父目录必须存在。

```sh
uv run --locked python -I -B scripts/benchmark-repository-task.py --repository commander --fixture ../commander-pinned --fetch
uv run --locked python -I -B scripts/benchmark-repository-task.py --repository commander --fixture ../commander-pinned --self-test
```

`--fetch` 获取固定公开归档并校验。四个任务可共用同一份私有下载。`--self-test` 仅在一次性目录内执行这两份固定源码的校准，无需 API 密钥。`--prepare 新目录` 只准备输入、任务文本和独立检查器，不会启动候选代码或访问模型。

原生 Windows 还可以对同一份已下载的输入运行 [AppContainer 检查](windows-command-checks.md)。脚本对两个版本逐次请求批准，仅验证组合任务的计数和退出状态。它显式使用 Node 的 [模块路径选项](https://nodejs.org/api/cli.html#--preserve-symlinks-main)，避免为解析入口读取盘符根目录。2026-12-27 本地 Node 24.11.1 使用每份 15 个文件的只读副本，得到 57/66 和 66/66，均无跳过。

```powershell
uv run --locked python -I -B scripts/check-appcontainer-commander.py --fixture ../commander-pinned
```

如需真实运行，必须使用进程中已有的凭据，另行通过 `--model` 与 `--base-url` 指定同一受信任的模型和服务。示例使用 8 次模型请求上限、每次 4096 输出 token 和 131072 请求字节。

```sh
uv run --locked python -I -B scripts/benchmark-repository-task.py --repository commander --fixture ../commander-pinned --run --client sprig --model MODEL --base-url ENDPOINT --max-steps 8 --max-tokens 4096 --max-context-bytes 131072 --check-before-task --check-after-edit --independent-post-check --report ../commander-sprig.json
```

对照端使用 `uv run --project benchmarks/clients/mini --locked`，选择 `--client mini`，去掉 Sprig 专用的 `--check-after-edit`，更换报告文件名。保留相同的请求限制、初始检查和独立后置检查。报告分别记录客户端完成状态和已批准的独立检查。每次模型提出的写入、命令和验收都要在交互终端单独审阅。

## 结果边界

检查器只把当前七个源码文件复制到临时目录，并对工作区原版测试等其余八个文件逐个核对摘要。模型自行创建的测试不能改变外部验收。修改工作区原测试、文件不可读、额外输出、检查超时或缺失判为验收不完整。测试名称可能重复，[Node 报告器](../benchmarks/repositories/commander/reporter.mjs)使用文件、行号和名称标记测试。[清单核验](../benchmarks/repositories/inventory.py)检查总数、标识集合、退出状态和跳过数。只向模型提供预先列出的失败名及其他失败计数。

测试进程在受监督的命令下运行，使用精简环境和 Node 读取权限选项。这些措施无法隔离任意恶意程序。请逐次核对候选差异和命令，拒绝读取原始下载、访问外部实现或改动验收程序的提议。公开历史任务可能存在于训练数据。观察值只针对给定任务、配置及预算。
