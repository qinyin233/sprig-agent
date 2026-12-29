# 在 Windows 上隔离运行检查

适用于只需一部分文本源码、无需联网或写回工作区的前台检查。在可信的用户 `config.toml` 或 profile 中配置。下面的项目从仓库根目录导入 `src`，只依赖 CPython 标准库。

```toml
[agent]
checks = [["python", "-m", "unittest", "discover", "-s", "tests", "-q"]]

[execution]
command_sandbox = "appcontainer"
sandbox_sources = ["src", "tests"]
model_commands = "checks-only"
```

在 TUI 或聊天里用 `/checks` 查看固定检查数量，用 `/verify` 逐项批准运行固定检查。模型只能提出预先配置的验收命令，运行仍需逐次批准。默认模式为 `off`，命令以宿主用户的权限运行。项目配置不能指定隔离策略或提供这个文件清单。所选路径和模式绑定到会话。Linux 用户参见 [bubblewrap 模式](command-sandbox.md)。

## 批准前后发生什么

1. Sprig 检查所选目录和文件，展示实际命令、工作目录、程序来源、选择范围、文件数、总字节和清单 SHA-256。用户可以拒绝。此时还没有创建 AppContainer 或复制代码。
2. 批准后重新检查输入。每次命令都创建独立的临时配置文件和目录。Sprig 只向此次容器的 SID 授予新建副本的读取、执行权限，无需修改仓库和现有解释器的 ACL。运行时工作目录必须在副本内。
3. Windows 在 Job 中挂起启动进程。Sprig 在继续执行前核对 [AppContainer 标志、能力数和 SID](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ne-winnt-token_information_class)。不申请网络等能力。取消、超时、输出上限和子进程清理仍然生效。
4. 运行前后对照清单，选择范围、文件内容或执行上下文已改变时，拒绝将旧结果计为当前验收。不会把副本写回。命令结束会清理副本和[临时配置文件](https://learn.microsoft.com/en-us/windows/win32/api/userenv/nf-userenv-deleteappcontainerprofile)。隔离无法建立时直接报错，清理失败也会报告。

## 选择文件和程序

- `sandbox_sources` 需指定 1–32 个工作区下互不重叠的相对路径，用 `/` 分隔。可逐个选择文件，也可选整个子目录，不能选择 `.`。每个文件上限 8 MiB，合计 16 MiB。最多 4096 项、32 层。跳过目录内的 `__pycache__`、`.pytest_cache`、`.ruff_cache`、`.mypy_cache`。
- 需要允许 `read_file`，选择目录还需 `list_files`。仅接收 UTF-8 普通文本。发现被忽略或受保护的路径、凭据匹配、二进制、硬链接、重解析点等问题时整次拒绝。请将不应该交给检查程序的材料留在所选范围之外。
- `python`、`python3` 使用 Sprig 所在 CPython 的基础解释器和受限的标准库副本。通过 [`python._pth`](https://docs.python.org/3/library/sys_path_init.html#pth-files) 限制导入路径，不复制虚拟环境和第三方包。通常能从副本工作目录导入，使用 `-I` 或 `-P` 时不加入该目录。标准库依赖安装目录数据文件的功能可能不可用。
- 某些 Windows 环境会拒绝 [CPython 启动时解析解释器路径](https://github.com/python/cpython/blob/3.13/Modules/getpath.py)的请求。Sprig 保留这条警告和实际退出码，在终端输出、工具结果和命令日志中将临时副本根路径替换为 `[REDACTED]`。替换覆盖原始路径、正斜杠和双反斜杠写法，不能识别任意编码或由程序改写的路径。
- 系统程序按 System32 查找，`node` 还会查找 Program Files 下的 nodejs。也可明确给出工作区外的本机 `.exe` 绝对路径。检查程序本身须可由容器访问。需要本地固定盘或内存盘。不搜索工作区、宿主 PATH，不自动调用 shell。
- 保留启动所需的最小 Windows 环境。不支持额外环境变量、继承用户环境、后台任务、命令备份、额外运行时挂载。依赖这些功能的检查应改用合适的运行环境。

## 隔离范围

这里使用[标准 AppContainer](https://learn.microsoft.com/en-us/windows/win32/secauthz/implementing-an-appcontainer)。Windows 已对应用包开放的资源仍可能可读，临时容器的私有存储可能可写，系统管理员的例外设置也会影响实际限制。请在可信的工作区与运行时上使用，避免其他进程同时替换路径。文件清单校验不能保证发现两次扫描间的短暂改动。工作区尚未纳入清单的内容不会参与验收。

此设置覆盖前台命令和固定验收。模型请求、MCP、LSP、外部编辑器和工作树管理各有自己的权限入口。需要运行不受信任的第三方程序时，仍应考虑单独的虚拟机。可用 [Commander.js 校准](commander-task-benchmark.md#复验) 在两个已知版本上验证本机 Node 检查。
