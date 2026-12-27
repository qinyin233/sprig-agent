# 按名称查找语法调用位置

`project_map` 现在可以在同一结果中给出声明和调用候选：

```json
{"path":"src","query":"resolve_command","include_calls":true}
```

CLI 和 TUI 共用同一后端，无需启动语言服务器或设置额外配置。`path` 可指向工作区内的目录或单个文件。启用 `include_calls` 时，`query` 必须是一个简单标识符，例如 `resolve_command`、`Worker`、`$target`。有命名空间时使用末尾名称。查询不区分大小写。默认不启用调用位置，原有按名称或路径筛选的声明地图保持原格式。

## 结果与边界

`symbols` 中的声明仍使用原有 `kind`；新增项的 `kind="call"`，并提供：

- `name`：调用名称；Rust 原始标识符的 `r#` 前缀在此处去除。
- `line`、`column`：调用表达式起始位置，均从 1 开始，列按 UTF-8 字节计算。
- `enclosing`：所属命名声明的导航线索，不代表运行时调用者，也不保证能直接用于 `read_file.symbol`；可以按行范围读取附近源码。
- `target`：可取得时给出由标识符组成的目标链，使用点号表示；不是可重放的原始表达式。
- `receiver_unresolved`：接收者或目标形状无法完整识别时标明。

支持现有 Python、JavaScript、TypeScript、TSX、Rust、Go、C、C++、Java 解析器。普通注释和字符串不会产生调用候选；包含表达式的插值字符串保留其中的调用表达式。装饰器、默认参数、嵌套声明等只按语法归属展示，不推断执行顺序。

结果带 `calls_are_syntactic=true`：同名方法属于不同类型时会一起出现，导入别名、反射、动态分派、函数指针、隐式调用和宏展开没有完整绑定分析。运算符等不属于简单标识符的查询仍使用原有地图/搜索方式。Go 的泛型/下标歧义等情况会保留候选并标明不确定。无法识别的调用目标会令该次结果 `truncated=true`；解析、扫描或输出预算不足同样会报告截断。即使没有截断，空结果也不能证明不存在语义引用。

调用候选适合定位需要阅读的源码。批量改名或判断代码是否被使用时，需要进一步验证实际绑定关系。

## 一起读取声明和调用源码

修改参数名之前，可以先看调用方传入了哪些关键字。在一次查询中同时开启两个选项即可。

```json
{"query":"resolve_command","include_calls":true,"include_source":true}
```

| 查询参数 | 可见内容 |
| --- | --- |
| `include_calls=true` | 声明与语法调用位置，无源码和读取标识 |
| `include_source=true` | 每个文件中唯一精确匹配的声明源码。可用限定名，如 `Group.resolve_command` |
| 两者同时开启 | 精确匹配的声明与调用源码，包括只出现调用的文件。多行调用另给出最后一行 `end_line` |

启用 `include_source` 需要允许 `read_file`。例如 `library.py` 定义了 `load(*, name)`，`client.py` 第 2 至 4 行调用了 `load(name='ok')`。查询 `load` 后，若两份源码均可见，可直接用每个文件各自的 `read_id` 准备 `patch_files`。每个文件的写入与最终检查都要分别批准。若调用文件在预检前被外部修改，即使改动在第 4 行之后，旧版本也会失效。

每个成功预览的文件只返回一组 `content`、`ranges`、`sha256` 和 `read_id`。重叠范围合并，未选中的行不会填入。核对行号时以 `ranges` 为准。同一文件内存在同名声明歧义时保留位置，省略该文件的源码。此时可按限定名或行范围单独读取。恢复会话时，只有通过当前版本和隐私校验的源码能重新获得读取标识。

预览最多考虑 8 个文件条目，尝试读取其中至多 4 个文件。每份预览最多 8 个范围、32 个完整物理行和 4096 字节的序列化结果，同时服从整体输出与下一次模型请求的预算。声明优先保留，`symbol_start_line` 和 `symbol_end_line` 表明其完整范围，`symbol_complete` 只描述声明。附加调用按完整表达式所占的行选择。若总字节超限，优先舍弃较大的调用范围。`source_limited=true` 表示有源码省略或截短。`truncated=true` 还可能源于扫描或解析不完整。可按已返回的位置继续读取。

### 按原名查找改名导入的调用

如果开启 `include_calls` 和 `include_source`，查询 `JSONDecodeError` 也会给出下面这处 `RequestsJSONDecodeError(...)` 候选。

```python
from .exceptions import JSONDecodeError as RequestsJSONDecodeError

def parse_error(error):
    raise RequestsJSONDecodeError(*error.args)
```

`name` 仍是源码里的调用名称，`imported_name` 是导入时的原名。结果同时标出 `import_line`，多行导入另有 `import_end_line`。只在能容纳完整调用的前提下尝试附上导入语句。空间不足时先保留调用，检查 `source_limited` 和实际 `ranges`。只启用 `include_calls` 仍按字面名称查找。

- Python 支持模块顶层 `from … import … as …`。函数内的同名赋值、参数或嵌套声明会遮蔽该函数及其内部的别名。星号导入、全局变量、赋值表达式等可能让更多候选被保守略过。
- JavaScript、TypeScript、TSX 支持相对模块具名导入，如 `import { parse as load } from './lib'`。同名绑定冲突会令整个文件放弃这个别名提示。默认导入、类型导入和 JSX 标签不作别名调用报告。
- 两者只考虑导入之后出现的直接调用。不会到文件外解析模块、执行源码或据此推断真实指向。含别名的片段沿用普通源码的完整版本校验。

当有更多调用文件未展示时，剩余空间可容纳的 `other_call_lines` 最多列出 8 个额外文件，每个文件至多 32 个调用起始行号。用同一查询指定对应的 `path` 继续查看。这里没有源码和读取标识，不能据此编辑。路径、解析和预算限制仍会造成遗漏。

### 在固定源码中复核

用[Click](repository-task-benchmark.md)、[Requests](requests-task-benchmark.md) 和 [Flask](flask-task-benchmark.md) 的基础快照，逐个原名查询 `src/` 下的 Python 文件。独立 AST 计数以原名、路径和行号为单位，只识别有同名改名导入的直接调用，不断言运行时绑定。输出预算 16,000 字节。

| 快照 | AST 候选行 | 只查字面调用 | 同查源码后标出别名 | 其中含调用起始行源码 | 通过额外路径再确认 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Click | 57 | 0 | 43 | 21 | 14 |
| Requests | 7 | 0 | 7 | 7 | 0 |
| Flask routes | 4 | 0 | 4 | 4 | 0 |
| Flask blueprint | 4 | 0 | 4 | 4 | 0 |
| Flask config | 3 | 0 | 3 | 3 | 0 |

各次结果均报告 `truncated=true`。表中只数上述候选的覆盖，不能外推到完整调用图或模型修复能力。Flask 三个版本有重叠。下面第二个参数指向按各自基准准备的快照，首个参数也可选 `requests`、`flask-routes`、`flask-blueprint`、`flask-config`。

```shell
uv run --locked python -I -B scripts/benchmark-alias-calls.py click ../click-pinned
```

## 预算、隐私与缓存

沿用原有工作区、敏感路径、`.sprigignore`、配置路径排除和取消检查。每个受支持文件至多扫描 512 KiB，目录遍历至多 5000 个条目、累计 8 MiB；每个文件的调用数、遍历节点、名称长度和目标嵌套深度也有硬限制。启用调用位置时，含已知配置凭据的文件在索引前拒绝，避免凭据进入元数据缓存。

调用和声明使用有界的共同输出选择器，优先保留同等匹配等级的声明；位置排序和省略状态确定。新增结果标记也计入 `max_output`。

缓存按源内容和解析格式区分，合计仍限制为 128 条、1 MiB 序列化元数据，另有运行时对象开销；不缓存原始源码或 AST。每次请求仍重新读取和验证文件，缓存不绕过新隐私规则。普通声明地图只清理本次扫描覆盖的缓存格式，不会无故清掉调用/声明范围缓存；容量不足时按正常 LRU 淘汰。

## 与现有工具的关系

[Aider 的仓库地图](https://aider.chat/docs/repomap.html)包含关键定义信息，并利用文件依赖图选择上下文；[其实现](https://github.com/Aider-AI/aider/blob/main/aider/repomap.py)提取定义和引用。[OpenCode 的实验性 LSP 工具](https://docs.opencode.ai/docs/tools/)提供定义、引用和调用层级等查询。上述实现帮助确认了“声明之外的关系信息”这一缺口。

Sprig 通过本地语法解析给出声明和实参。它不做 LSP 语义绑定、Aider 的图排序或完整引用分析。模型仍需判断哪些同名调用与当前改动有关。

## 跨文件改参数名的离线对照

2026 年 12 月 22 日，在 Windows 上用固定回复驱动真实 HTTP 回环。任务是把上例的 `name` 改为 `label`，随后用独立 Python 进程导入调用模块并核对返回值。若缺少调用文件的读取标识，脚本会先请求 `read_file`。三个协议各运行流式和非流式两种模式。

| 工具行为 | 2 次请求后的文件改动数 | 通过验收所需请求 | 最大单次请求体 |
| --- | ---: | ---: | ---: |
| [原实现](https://github.com/qinyin233/sprig-agent/commit/8099c85d7202ea08bc95b8ea3e618af2eddbdfa6)，调用方只返回位置 | 0 | 3 | 11,369 字节 |
| 同时返回调用处源码 | 2 | 2 | 10,942 字节 |

两组均使用 16 KiB 请求上限。新版本也调整了系统提示，字节差包含提示变化。六种组合都省去一次单独读取。复测新路径可运行 `uv run --locked python -m unittest tests.test_call_windows -v`。测试还覆盖终端按 Enter 提交、拒绝第二次写入、长参数、过期版本和隐私规则变化。

另在 [Click 初始快照](live-evaluation-click-eight-20261222.md)上以 6000 字节工具输出预算只读查询，两次均核对了 52 个文件的摘要。按返回的调用起止行是否完整落在源码范围内计数，`resolve_command` 从 1/6 处可读增至 6/6，`NoSuchOption` 从 0/2 增至 2/2。两次查询都报告了 `truncated=true`，分母只含地图实际列出的候选。这些对照没有调用模型，也不计入 Click 编码成绩。

## 离线验证

`tests/test_call_sites.py` 覆盖九语言、同一行不同方法、嵌套声明、注释/字符串/插值、泛型/构造、动态目标、BOM/CRLF/CR/Unicode、按字节列号、资源上限、取消、缓存隔离与复用、隐私、禁用/关闭资源、输出优先级和 `$` 标识符。

回环 HTTP 验证“查调用 → 新鲜命名读取 → 使用读取标识编辑 → 独立固定验收”，写入和检查各自批准，请求仍不超过 16 KiB。真实保留的 Click 工作区仅做只读查询，候选文件与保存会话前后核对不变；这些静态观察不是新的模型编码成绩。

Chat Completions、Messages 和 Responses 的离线回环测试也验证了开启预览后的流程。模型可以组合声明源码和调用候选，在 3 次请求内完成原先需要 4 次请求的脚本任务。每次请求仍在 16 KiB 内，写入与固定检查各自批准。

2026-10-19，功能提交 `7564fc3af28be728b7c0106c8a74871d472ff950` 的本地 Windows 回归为 771 通过 / 15 跳过，WSL Ubuntu 为 767 通过 / 19 跳过，各 786 项；两端 mini SDK 各 25 项全部通过。锁文件、wheel/sdist 构建、新 wheel 无缓存定向安装及 34 个 Python 源文件核对通过，依赖使用 uv 锁定环境。跳过项不算通过。

对保留的 52 文件 Click 工作区，`resolve_command` 查询给出 4 处语法调用与所属声明；`NoSuchCommand`、`UsageError` 各给出 1 处。结果保持 6000 字节输出预算，未知目标仍如实标为截断。首次声明查询和首次调用查询分别解析 17 个 Python 文件；随后交替查询两种地图的四次调用都复用缓存，Python 解析次数为 0。文件仍每次重新读取和验证。候选与原会话字节摘要不变，没有执行候选命令、请求付费模型或更新其编码成绩。单次工具耗时不构成速度对照。

精确功能提交的[原生 CI 39208928002](https://github.com/qinyin233/sprig-agent/actions/runs/39208928002)已等待 Windows、Ubuntu 两个作业全部成功；未运行完整 Python/客户端矩阵。后续证据文档提交使用 `[skip ci]`，本次 CI 归属上述功能提交。见[数值记录](benchmarks/call-sites-20261019.json)。
