# 语言服务器语义查询

Sprig 可通过明确配置的本地 LSP stdio 服务器查询定义、引用、实现、悬停说明、文件/工作区符号和诊断。语法地图仍适合快速浏览；LSP 的结果由所选语言服务器提供，能够依据类型、命名空间和项目设置解析符号。没有安装器、自动发现或自动启动。

## 配置与终端入口

在用户 `config.toml` 或可信 profile 中配置已经安装并审查过的可执行文件：

```toml
[lsp.servers.cpp]
command = ["clangd", "--log=error", "--background-index=false", "--enable-config=false"]
languages = { ".cpp" = "cpp", ".hpp" = "cpp" }
cwd = "."
timeout = 15
deadline = 60

[tools]
lsp = true
read_file = true
```

Windows 可将 command 第一项写为已安装 `clangd.exe` 的完整路径，使用 TOML 单引号字符串或转义反斜杠。argv 直接执行，不隐式调用 shell；批处理需要明确的解释器 argv。语言服务器仍可能调用编译器、读取依赖和编译配置，须了解其权限及项目配置行为。示例关闭 clangd 后台索引和 `.clangd` 配置加载，其他服务器的选项各不相同。

服务器表支持 enabled、固定 argv、后缀到 language ID 的映射、工作区相对 cwd、env 字面值、env_from 秘密环境变量引用、空闲 timeout 和整次操作 deadline。最多八个服务器，每个最多 32 个后缀。用户表与 profile 按服务器名称合并；项目配置不能声明服务器或注入执行环境。`--show-config` 显示脱敏的本地配置，加载配置不启动进程。

TUI 和 `--chat` 均提供本地入口，不请求模型：

```text
/lsp
/lsp definition cpp "src/main.cpp" 12 8
/lsp references cpp "src/main.cpp" 12 8
/lsp implementation cpp "src/main.cpp" 12 8
/lsp call_hierarchy cpp "src/main.cpp" 12 8
/lsp incoming_calls cpp "src/main.cpp" 12 8
/lsp outgoing_calls cpp "src/main.cpp" 12 8
/lsp hover cpp "src/main.cpp" 12 8
/lsp symbols cpp "src/main.cpp"
/lsp workspace_symbols cpp "choose"
/lsp diagnostics cpp "src/main.cpp"
/lsp format cpp "src/main.cpp" --tab-size 2
/lsp format cpp "src/main.cpp" 12 1 15 1 --tabs --tab-size 4
/lsp rename cpp "src/main.cpp" 12 8 "new_name"
/lsp code_actions cpp "src/main.cpp" 12 8
/lsp code_actions cpp "src/main.cpp" 12 1 14 8
/lsp apply_code_action lsp-action-<ID>
/lsp result lsp-<ID> 0
/lsp disconnect cpp
```

行、列均从 1 开始，列按 Unicode 字符计算；内部协商 UTF-16 并处理代理对和 CR/LF 换行。模型工具 `lsp` 提供相同操作，三种模型协议共用后端；文件查询可以省略 server，只有后缀恰好匹配一个启用服务器时才自动选择。工作区查询必须明确 server 和 query，不接受 path 或行列。默认无服务器时不向模型提供该工具。

## 审阅格式化建议

在 TUI 或 chat 输入 `/lsp format cpp "src/main.cpp" --tab-size 2`，按 Enter 后核对服务器和将同步的完整文档。第一步批准只允许请求建议。收到结果后 Sprig 会关闭这个服务器，再单独展示文件差异供批准。已经符合格式的文件不弹写入窗口。可以用 `/undo` 撤销最近一次写入。配置的语言服务器以当前用户身份运行，可能独立读取文件或产生副作用，只使用可信的本地安装和项目。

若只希望格式化第 12 至 14 行，在文件名之后加上 `12 1 15 1`，即第 12 行第一个字符至第 15 行开头，结束位置不计入。范围必须非空。在选区外有修改或在排除的末端有插入时，整份提案都会被拒绝。一些服务器会扩展到整个语句或函数，此时可检查后明确扩大选区。缩进默认建议四个空格，`--tab-size` 可选 1 到 16，`--tabs` 建议使用制表符，项目格式配置可能影响最终结果。

Sprig 按 [LSP 3.17 整个文档格式化](https://github.com/microsoft/language-server-protocol/blob/f0e04f524315ea1e9d431437c6a566abdc1b59cb/_specifications/lsp/3.17/language/formatting.md)和[范围格式化](https://github.com/microsoft/language-server-protocol/blob/f0e04f524315ea1e9d431437c6a566abdc1b59cb/_specifications/lsp/3.17/language/rangeFormatting.md)两项能力分别协商。仅接受当前同步文档上的普通文本编辑，最多 512 个，拒绝重叠、无效 UTF-16 位置和 BOM 变化。格式化结果不提供独立文档版本，Sprig 绑定请求前的内容摘要，拒绝过期提案。写入走一般批次预检和批准流程。模型发起的改动会进入已启用的编辑后检查，格式化本身不代表验收通过。

## 追踪一次调用

假设 `api.hpp` 中有两个同名函数 `left::choose` 和 `right::choose`。改动第一个函数前，想知道有哪些调用点受影响。用上面的 clangd 配置，按以下顺序在 TUI 或 `--chat` 里逐行输入并按 Enter。每次对外查询均会请求批准。

```text
/lsp symbols cpp main.cpp
/lsp incoming_calls cpp api.hpp 1 29
/lsp outgoing_calls cpp main.cpp 2 5
```

第一行让服务器看到调用方文件。第二行从函数定义查调用方。第三行从调用方查被调用方。在[两文件示例](../scripts/verify-lsp-calls.py)里，两次查询都指向 `drive` 中的 `main.cpp:2:34` 和 `main.cpp:2:52`。调用 `right::choose` 的 `other` 没有出现。文件名含空格时用双引号包住，例如 `"src/main file.cpp"`。

| 操作 | 如何使用结果 |
| --- | --- |
| `call_hierarchy` | 在指定行列预览候选，查看名称、声明位置和 `target_id`。 |
| `incoming_calls` | 结果中的 `caller` 是调用方。`sites` 指向调用方文件 `site_path` 中的具体调用位置。 |
| `outgoing_calls` | `callee` 给出被调用符号的位置。`sites` 仍指向发起调用的文件，可能与被调用方文件不同。 |

**多个候选时需要明确选择。** 将所选 `call-…` 编号追加到原方向查询末尾，保留相同的服务器、路径和行列，再次批准。模型工具使用同名 `action` 和可选 `target_id`。Sprig 重新向服务器解析当前位置，按查询位置、服务器、符号位置和文件摘要匹配，候选排序变化不会改选其他符号。文件已变或多个候选无法区分时，重新选择更具体的源码位置。单个可见候选之外还有被过滤的候选时，也不会自动选择。

审批框会标明目标文件、从 1 开始的行列以及将要同步的文件。一次方向查询的批准覆盖符号准备和至多一次同服务器的方向查询。完整的本地结果显示可导航的位置和 `/lsp result` 命令。多页结果按 `next_offset` 继续读取，历史页不会重新调用服务器。编辑前需要重新读取源码。设置 `model_commands = "checks-only"` 会关闭模型的 LSP 入口，用户仍可本地发起查询。只读模式禁止启动或查询服务器。

### 范围与验证

- 需要服务器声明 `callHierarchyProvider` 并支持所选方向。Sprig 每次只查询一层，不自动展开整个项目。服务器未索引的文件、动态调用和工作区外依赖可能缺失。无结果时可用[语法调用搜索](call-sites.md)交叉检查。
- 每次最多解析 32 个候选、64 份文档、512 条调用关系和总计 512 个位置。每份文档最多 512 KiB。越界位置、非本地或无权读取的路径会被过滤，`omitted` 记录略过项数。超出候选、关系或调用位置总数限制时拒绝整次查询。服务器回复中的私有 `data` 只随选中项发回原连接，模型和本地报告都不包含它。Sprig 在查询期间复核读到的文件摘要，无法保证服务器索引与磁盘完全同步。
- 对照 [OpenCode v1.18.34 的工具入口](https://github.com/anomalyco/opencode/blob/aec0b9a6d8898f68f923aaf08b7306d931fd9d76/packages/opencode/src/tool/lsp.ts#L80-L101)和[方向查询](https://github.com/anomalyco/opencode/blob/aec0b9a6d8898f68f923aaf08b7306d931fd9d76/packages/opencode/src/lsp/lsp.ts#L443-L478)，该版本会将准备结果的第一项用于方向查询。Sprig 在这里增加了显式选择。位置换算遵循 [LSP 3.17 调用层次规范](https://github.com/microsoft/language-server-protocol/blob/gh-pages/_specifications/lsp/3.17/language/callHierarchy.md)。两个方向的调用点都在调用方文档内。
- 在 Windows 的 clangd 20.1.8 上验证了同名符号、跨文件双向位置、CRLF、表情符号和只读查询后的文件内容。已安装 clangd 时可在项目根目录运行下方命令复测，逐次审阅四个请求。脚本使用临时目录，无需模型凭据。[运行记录](benchmarks/lsp-calls-20261224.json)将真实语言服务器与固定协议测试分开记录。

```powershell
uv run --locked python scripts/verify-lsp-calls.py --clangd (Get-Command clangd).Source
```

## 跨工作区查找符号

`/lsp workspace_symbols cpp "choose"` 与模型工具的 `action="workspace_symbols", server="cpp", query="choose"` 使用标准 `workspace/symbol`。查询最多 256 个 Unicode 字符/1024 个 UTF-8 字节，拒绝控制字符和已配置凭据；`""` 可以请求全部符号，仍受结果数量和总时限限制。模糊匹配、排序与索引覆盖由服务器决定，不自动放宽或重试查询。

这项操作不需要预先选择文件。首次批准涵盖启动已配置的服务器、初始化和本次工作区查询；已有连接只刷新至多四份先前明确打开的文档，并在批准前列出这些快照。不会为了查询自动遍历或向服务器同步整个仓库。仅支持工作区符号、没有文档同步能力的服务器也可查询，文件级操作仍要求同步能力。

结果返回名称、种类、容器说明、允许读取的工作区相对路径、转换后的行列和实际文件字节摘要。容器说明不重建层级。私有、越界、非文件 URI、非法位置、缺少位置范围等记录被省略，不输出对应名称；服务器附带的任意 data、命令和链接不转发执行。后续编辑必须重新读取当前源码，摘要不是 read_id 或批准。

客户端声明静态符号查询及支持的种类，不声明延迟 `resolveSupport`。依 [LSP 3.17 规范](https://github.com/microsoft/language-server-protocol/blob/gh-pages/_specifications/lsp/3.17/workspace/symbol.md)，服务器此时应返回带完整位置范围的结果；客户端不隐式追加 `workspaceSymbol/resolve`。同时接受带范围的 `SymbolInformation` 和 `WorkspaceSymbol`，未知种类回退为 null。无匹配项不证明整个项目不存在该符号，所有结果保持 `complete_project_index=false`。

## 批准、同步和结果

每次语义查询重新批准，首次批准同时涵盖进程启动、initialize、所列源码同步和本次查询。批准展示准确 argv/cwd、环境名称、源码摘要、位置与预算。服务器具有当前用户的文件系统和网络权限，**不是 OS 沙箱**，可能在初始化、查询间隙或读取项目配置时产生副作用。应只启用可信服务器；Sprig 只允许固定的客户端操作，不能阻止服务器自身的全部系统行为。

启动前会复查本次批准所绑定的目录链。重用服务器时，发送请求前也会核对启动目录。重命名和代码操作进入逐文件审批后仍检查其来源目录，目录变更后需要重新查询提案。Windows 的防重命名句柄随连接释放。 [目录审批说明](command-output.md)

执行层拒绝只读模式、关闭 read_file/lsp、私有路径、链接、非 UTF-8/二进制、凭据形态及已知密钥正文。使用独立最小环境，不继承模型密钥或普通命令的环境覆盖，只传递必要系统变量和明确声明的 env/env_from。批准后再次检查路径、执行目录的开发指令和源码摘要；查询期间源码改变，关闭连接并丢弃陈旧结果。CLI/TUI 均按实际批准事件使旧验收失效，获批后返回错误或取消也不能沿用此前的成功状态。

每个服务器最多同步四份明确打开的源码；变更增加文档版本，按服务器协商发送 full 或 incremental didChange，淘汰时发送 didClose。单份源文件最多 512 KiB。结果只保留当前工作区允许读取的本地文件位置，过滤私有/越界/网络 URI，携带源码摘要和转换后的行列；不生成编辑 read_id，不表示整个项目索引已完整。

支持静态 pull diagnostics，以及版本匹配的 push diagnostics。过期版本丢弃；无版本报告标明 version_confirmed=false。没有收到报告会标为未知或超时，不能把缺少诊断当作检查通过。诊断及服务器说明都是外部数据，不能代替 Sprig 的固定验收命令。

客户端主动请求的[跨文件符号重命名](lsp-rename.md)在计算提案后关闭服务器，再逐文件批准完整差异并复用普通编辑的备份与版本门禁。[代码操作](lsp-code-actions.md)先结合当前诊断列出普通文本修复/重构提案，选中后重新批准，支持同一连接的延迟解析，再关闭服务器并逐文件审阅。服务器请求的编辑、命令和动态注册均拒绝；workspace/configuration 只返回空值，progress/create 返回空响应。结果中的 Markdown、命令、链接和数据字段均不执行。暂不支持 executeCommand、动态能力注册、工作区文件监视和延迟符号解析。服务要求这些能力时可能不可用。尚无语义检索数据库或完整调用图。

## 限额、取消和恢复

Content-Length 按 UTF-8 字节解析；单帧 1 MiB、头 8 KiB，每次最多 256 条通知/服务端请求，连接 stdout 共 32 MiB、stderr 共 8 MiB，原始 stderr 丢弃。一次最多 512 条位置/符号记录、64 份目标文档。整次批准后的初始化/同步/查询、结果规范化及首次分页共用 deadline，持续输出不能重置总期限。失败、断流或超限关闭受管进程，不重试或重放。

结果只存内存，最多八个 1 MiB 快照，JSON 页不超过 min(max_output,16384)，查询要求 max_output>=1024。offset 是 UTF-8 字节位置；分页不请求服务器，每次复查文件隐私与凭据保护，历史快照明确标注 historical。旧结果不是新的读取授权或验收。

取消正在执行的查询会尝试发送 cancelRequest 并关闭归属进程；disconnect 单独确认。新对话、恢复、模型切换、历史分支和正常退出停止 LSP 进程、清除内存句柄。私有会话可能保留已看到的文字，恢复不会重新连接或执行历史操作。复用现有 Windows Job Object/POSIX 进程组后端；本地 WSL 通过不代表原生 Ubuntu CI、macOS 或全部 Python 版本已验证。

离线回归使用临时 stdlib LSP peer，覆盖审批、协议和界面，不能据此宣称有真实语义引擎。已有 clangd 时，可在临时 C++ 项目验证同名函数、引用和修改后类型诊断：

```text
uv run --locked python scripts/verify-lsp-clangd.py --clangd <已安装的可执行文件> --approve-disposable
```

该显式选项仅批准脚本硬编码的六个临时 fixture 查询，不安装程序或调用模型。[本批记录](benchmarks/lsp-20261022.json)区分真实 clangd、协议 fixture、本地平台与远端 CI；按用户要求，2026-11-01 前所有 CI 暂停。

追加 `--workspace-symbols` 会再批准一次第二文件的符号查询和一次跨文件查询，共八次固定操作。本机实测找到两个文件、三个命名空间中的同名函数，并继续验证修改后的第二版类型错误；不推断完整仓库覆盖或模型编码收益。工作区扩展的 14 项新增回归还覆盖三种模型协议的查找→读取→版本编辑→独立检查、80×24 TUI 的 Enter/拒绝/重新批准和本地 CLI 无模型调用，完整范围见[本批记录](benchmarks/lsp-workspace-20261023.json)。
