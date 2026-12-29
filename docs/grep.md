# 默认正则的内容检索

模型使用 `grep(pattern, path=".", literal=false, ...)`，默认按 RE2 正则解释表达式。例如 `pattern="NoSuchCommand|NoSuchOption"` 查找任意一类异常，`literal=true` 则搜索包含竖线的原文。Sprig 不静默修正表达式、扩大范围或自动补一次搜索。

```json
{"pattern":"^def (?:load|save)_item\\(","path":"src","glob":"*.py","context":1}
```

`output_mode` 可选 `content`、`files`、`count`、`read`、`windows` 和 [`symbols`](#一次搜索读到完整实现)。在返回源码的模式中，`context` 接受 0 至 50，表示每个命中前后各取多少行。文件与计数模式要求 `context=0`。普通检索返回覆盖、跳过、截断和超时信息。

模型发起普通 `content` 检索时，如果把 `context` 写成大于 50 的整数，Sprig 会按 50 行上限扫描一次。结果包含 `context_limited_to=50` 和 `truncated=true`，历史保留原始调用参数。要看更多上下文，可按返回的路径和行号发起 `read_file`。此处理也适用于兼容的 `search`。直接调用工具、其他输出模式、负数和非整数仍按原规则报错。其他参数、路径权限和字节预算照常检查。

在个人配置开启 [`deduplicate_reads`](request-efficiency.md#同页搜索结果) 后，`content` 中同一文件的相邻命中共用上下文，每个匹配行仍单独标明行号和文本。

有下一轮模型请求时，`grep` 和兼容的 `search` 还按请求剩余字节选择结果。预算紧张时，普通模式少返回几条完整记录，`read` 模式少返回几个完整命中。`windows` 尽量给后续文件也留出空间，先缩短各文件的完整匹配前缀，再使用路径与行号作为定位提示。返回的源码窗口与 `read_id` 仍来自同一次校验。

## 只看命中前后需要的行

在命中函数名后看实现，可用 `after_context`，省去命中之前的内容。检查调用前如何初始化参数时可只用 `before_context`。两个值各在 0–50 之间，未指定的一侧为 0。它们可以搭配，但不能和对称的 `context` 混用。分页须保持前后行数不变。结果的文件范围、路径检查和字节预算与普通搜索相同。

```json
{"pattern":"^export function render","path":"src","glob":"*.{ts,tsx}","after_context":8}
```

工具菜单保留精简字段。下表列出额外接受的写法。同一个选项只能传一次。未知字段、冲突的值和不能等价处理的筛选条件都会收到错误，绝不丢掉筛选条件再搜索。

| 传入字段 | Sprig 含义 |
| --- | --- |
| `include` 或 `include_pattern` | `glob`，可用[花括号选择](file-glob.md#模式与范围) |
| `dir_path` | `path`，也受子调查批准目录限制 |
| `caseSensitive` 或 `case_sensitive` | 布尔值，与 `ignore_case` 正好相反 |
| `regex` | 布尔值，与 `literal` 相反 |
| `max_matches_per_file` | `matches_per_file`，各模式上限保持不变 |
| `total_max_matches` 或 `head_limit` | `limit`，范围 1–1000 |
| `names_only` | 真值对应 `files`，假值对应 `content`。也接受 `output_mode="files_with_matches"` |
| `context_lines`、`-C`、`-A`、`-B` | 前两者为 `context`，后两者依次为后文、前文行数 |
| `-i`、`-n`、`line_numbers` | `-i` 对应 `ignore_case`。后两者只接受 `content` 模式下的布尔真值，该模式自带行号 |

字段对照取自 [OpenCode 的 grep 输入定义](https://github.com/anomalyco/opencode/blob/95bd945aeb5bfb7e7276cf9baead7086185e711c/packages/core/src/tool/plugin/grep.ts#L19-L42)和 [Gemini CLI 的 GrepToolParams](https://github.com/google-gemini/gemini-cli/blob/65067659da4db7a7f354379b7aa118b3cf2b749a/packages/core/src/tools/grep.ts#L50-L85)。匹配仍用 Sprig 的 RE2、大小写和路径规则。比如含目录的 `grep.glob` 相对工作区匹配，`path` 仅缩小搜索范围。未支持的 `exclude_pattern` 会报错。基准报告只区分固定的参数类别与拒绝原因，不写出搜索词、路径、原始参数名或值。

## 为其他文件留出命中位置

普通内容检索可以同时使用两个上限。下面的示例总共最多返回 6 条匹配记录，每个文件最多 1 条。

```json
{"pattern":"NoSuchOption|NoSuchCommand|resolve_command","glob":"*.py","limit":6,"matches_per_file":1}
```

`content` 模式下，`matches_per_file` 可设为 1 至 1000，省略时不单独限制每个文件。单文件上限按匹配的物理行计，同一行的多次命中只算一次。前后文仍由 `context` 决定。确认一个文件还有更多匹配后，Sprig 会转到下一个文件，保留所有全局扫描、条数、超时和输出限制。

使用这个选项时，`limited_files` 表示已确认因单文件上限省略匹配行的文件数。只要发生这种省略就会标记 `truncated=true`。恰好达到上限且没有更多匹配的文件不计入。即使 `limited_files=0`，仍要检查全局截断和跳过信息。`windows` 和 `symbols` 模式的单文件上限为 1 至 8。文件名、计数和单文件 `read` 模式不接受该参数。

在 Windows 上对固定 Click 初始快照运行上述查询，两种方式都返回 6 条匹配。省略单文件限制时覆盖 3 个文件，扫描了 194607 字节。每文件限 1 条时覆盖 6 个文件，扫描了 737939 字节。两次结果均有截断。遍历顺序会影响具体结果。该选项适合先定位多个文件，可能增加扫描量。

## 一次搜索读到完整实现

已知错误提示、常量或调用文本，想看所在函数时，可以在 `grep` 中指定 `output_mode="symbols"`。例如从 Click 的报错文本出发，模型可以在同一次工具调用里看到命令解析逻辑。

```json
{"pattern":"No such command","literal":true,"path":"src","glob":"*.py","output_mode":"symbols"}
```

在 [Click 初始快照](repository-task-benchmark.md)中，结果的 `files[0].content` 包含 `src/click/core.py` 第 1936 至 1961 行的编号源码。对应的 `hits` 如下。

```json
[{"lines":[1960],"symbol":"Group.resolve_command","start_line":1936,"end_line":1961,"symbol_complete":true}]
```

- `lines` 给出本页选中的命中行。相同声明里的命中归为一组，重叠范围只发送一次。同名声明可用返回的 `symbol_line` 区分。解析依据是命中行所在的最内层可唯一定位的声明，运行时绑定仍需核对。
- 只有 `symbol_complete=true` 才表示该声明已完整展示。`false` 表示已定位但只返回部分源码。没有 `symbol` 时只能确认命中行。可用 [`read_file(path, symbol_line=命中行)`](named-reads.md#从行号定位实现) 继续读取。`range_complete` 只说明 `ranges` 中列出的物理行完整。
- 默认每个文件选择首个命中行。`matches_per_file` 可设为 1 至 8，`limit` 限制文件数，最多 8 个。文件内有 `next_cursor` 时，将它作为 `cursor` 传给同一查询，指定该文件的 `path` 并去掉 `glob`。沿用 `symbols` 可继续按声明读取，也可切换到 `read` 只读行窗口。文件版本、查询、匹配设置或 `context` 变化后需重新搜索。外层 `truncated` 和 `skipped_files` 描述整个检索范围。
- 需要启用 `read_file` 和 `project_map`。搜索和展开复用同一份已校验的内容。一次最多解析 4 个文件，合计不超过 512 KiB。语言不支持、声明位置歧义或超出解析上限时保留普通行窗口。正则超时不返回本次 `symbols` 源码。包含已配置凭据的文件会被排除。
- 适用目录规则计入请求大小。每文件最多返回 8 段、合计 10,000 行，有可用声明时单文件结果最多 16,384 字节。还受总输出和实际请求大小限制。空间不足时优先留住完整声明，后续文件未用完的空间可补给先前的文件。连首个行窗口也放不下时只给出位置和 `window_omitted=true`。只能对实际看到的代码提议修改，`read_id` 仍需通过版本校验和逐次审批。

### 固定源码与协议对照

2026 年 12 月 23 日在 Windows 上，分别对下文列出的 8 个检索词使用普通 `grep` 后接 `read_file(symbol=...)`，以及一次 `grep(output_mode="symbols", matches_per_file=8)`。两种方法均在 `src` 下按字面值搜索 `*.py`。逐次核对发给本地服务的文件、摘要、函数名和编号源码。

| 固定快照 | 每种方式读全的目标 | 工具调用次数 | 单组工具结果 JSON 字节 | 六种协议组合的 HTTP 请求体总字节 |
| --- | ---: | ---: | ---: | ---: |
| Click | 4/4 | 8 → 4 | 7,429 → 5,814 | 679,330 → 441,728 |
| Requests | 4/4 | 8 → 4 | 14,111 → 12,401 | 722,368 → 483,248 |

每个检索词各开独立会话。Chat Completions、Messages、Responses 分别用 JSON 和流式固定回复，合计 48 组对照。包含最后一次确认已读的请求，HTTP 请求数从 144 降到 96，请求体合计从 1,401,698 字节降到 924,976 字节。这里测量的是固定调用序列的传输量，无法推断模型会选择哪种方式、真实任务通过率或费用。

使用已校验的 [Click](repository-task-benchmark.md) 和 [Requests](requests-task-benchmark.md) 快照目录运行[离线对照](../benchmarks/repositories/search_comparison.py)，无需模型凭据。

```sh
uv run --locked python -m benchmarks.repositories.search_comparison --click /path/to/click-pinned --requests /path/to/requests-pinned
```

[逐行回归](../benchmarks/repositories/navigation_checks.py)另用这两个快照中的每条 `raise` 所在文件和该行去掉首尾空白后的文本搜索，每文件最多选 8 个命中。按 Python 语法树独立核对所在函数的范围和全文。Click 首批覆盖 87/95，Requests 首批覆盖 62/63。使用搜索游标继续读取后分别覆盖 95/95 和 63/63。该回归给定了文件与语句，未测试从任务描述找出文件的能力。

## 从命中行读到所在方法

知道报错文本时，可以先用普通 `grep` 定位。以 [Click 初始快照](repository-task-benchmark.md)为例，检索 `No such command` 会命中 `src/click/core.py` 第 1960 行。结果的 `match_symbols` 数组里有以下记录。

```json
{"path":"src/click/core.py","symbol":"Group.resolve_command","start_line":1936,"end_line":1961}
```

向 `read_file` 传入其中的路径和限定名即可读取这段实现。检查 `symbol_complete` 确认是否读全。读取时会重新校验文件，若中途文件有变化，以新读取的内容和版本为准。

```json
{"path":"src/click/core.py","symbol":"Group.resolve_command"}
```

如果提示还含 `symbol_line`，将它和 `symbol` 一同传入以区分同名声明。即使没有提示，也可以只传路径和命中行，如 `{"path":"src/click/core.py","symbol_line":1960}`。两种调用的行号含义见[按行定位](named-reads.md#从行号定位实现)。

普通 `grep` 和兼容的 `search` 只在 `content` 模式尝试定位，要求启用 `project_map` 和 `read_file`。只读模式也可使用。提示给出覆盖命中行的最内层已索引声明，同一声明只列一次。按物理行判断，不能据此确定运行时绑定。遇到无法区分的同一行声明、解析失败、涉及配置密钥或正则超时时省略提示。

定位复用扫描得到的文本，最多处理 4 个文件，合计不超过 512 KiB。每个文件只看前 8 个匹配行，先保留实际可见的命中和可用的 `match_reads`，再用剩余空间给出最多 8 条提示，数组上限 1024 字节。不会额外发送方法正文、签发读取标识或批准编辑。

### 固定源码对照

2026 年 12 月 23 日，Windows、Python 3.13.0。校验 Click 和 Requests 初始快照的 52 和 40 个文件，在两份副本中各做 4 组查询。每次均用 `grep(path="src", glob="*.py", literal=true)`，再读一次文件。对照使用 [71e707e](https://github.com/qinyin233/sprig-agent/commit/71e707e16a3b3715b666b8cc2b65c9de80d270a6) 的 `read_file(offset=max(1, 首次命中行-50), limit=101)`。另一组使用 [7e44c64](https://github.com/qinyin233/sprig-agent/commit/7e44c6445331e27f452795f10be46085c502ecab) 提示的 `path` 和 `symbol`。两组的检索和后续读取版本均一致。

| 快照 | 固定读取 101 行覆盖完整方法 | 按名称读取覆盖完整方法 | 两步结果 JSON 字节，固定行数 → 按名称 |
| --- | ---: | ---: | ---: |
| Click | 4/4 | 4/4 | 19,462 → 7,429 |
| Requests | 2/4 | 4/4 | 18,520 → 14,111 |

Click 检索词为 `No such command`、`No such option:`、`Did you mean {possibility}`、`possibilities = get_close_matches`。Requests 检索词为 `CompatJSONDecodeError.__init__`、`raise RequestsJSONDecodeError`、`raise InvalidJSONError`、`raise ConnectionError(err, request=request)`。固定窗口漏掉了 `PreparedRequest.prepare_body` 的结尾和 `HTTPAdapter.send` 的开头。后者按名称读全时，两步结果从 4,314 增到 5,630 字节。

仅检索结果合计从 3,330 增至 4,349 字节。加上第二次读取后，合计从 37,982 降至 21,540 字节。字节数按 `json.dumps(result, ensure_ascii=False)` 的 UTF-8 编码统计。两种读取策略都由脚本指定，未调用模型，不能据此估算任务成功率或模型用量。

## 从普通命中直接提议修改

默认 `content` 模式保留原有的 `matches`。如果返回值中还有 `match_reads`，按 `path` 找到对应的 `read_id`，即可用 `edit_lines` 提议修改看过的行。多个文件可在提供 `patch_files` 时一起提交，每个差异仍要单独批准。比如搜索 `^TIMEOUT = 30$`，命中行号为 12，且返回对应版本，可以提议以下修改。示例中的标识要换成本次实际值。

```json
{"path":"src/settings.py","read_id":"r0123456789ab-1","edits":[{"start_line":12,"end_line":12,"lines":["TIMEOUT = 60"]}]}
```

每个文件只返回一条版本记录，包含路径、读取标识和完整文件的 SHA-256。文件摘要和命中来自同一次读取。单次检索最多附加八条记录，只用匹配行和覆盖信息以外的剩余输出与请求空间。没有版本记录不代表没有命中。没有对应记录、需要更多上下文或版本变化时，请重新读取相关代码。写入前仍会校验整个文件。

只读模式、禁用 `read_file` 或 `edit_lines`、正则超时、仅查文件名或计数时均不附加记录。超过 512 KiB 的文件和涉及已配置密钥的文件不提供版本记录。上下文压缩移除匹配行时会一起移除记录。恢复会话时只重新验证仍可见的记录，文件摘要符合时才重新签发标识。

## 一次查看多个文件的命中窗口

`windows` 默认从每个命中文件返回首个匹配及其上下文。`matches_per_file` 可设为 1 至 8，在同一次检索中查看一个文件里的多个定义或调用点。相邻及重叠的源码窗口会合并。`path` 和 `glob` 可缩小范围，`limit` 控制文件数量，最多八个。

检索不同目录时，Sprig 先确认命中文件适用的 [AGENTS.md 规则](project-instructions.md#同时读取多个目录)，再按实际命中的文件数分配剩余请求空间。命中窗口使用同一次扫描得到的源码，预算不足时优先减少每个文件返回的匹配数。用该文件的 `next_cursor` 可以切换到单文件 `read` 模式继续。

```json
{"pattern":"^class NoSuchOption\\(|^\\s+def resolve_command\\(","path":"src/click","glob":"*.py","output_mode":"windows","context":3,"matches_per_file":3}
```

每条 `files` 记录返回完整编号窗口以及适用时的 `read_id`。这两个结果来自同一份文件内容，可直接用版本标识提议 `edit_lines`。各文件独立取样和审批。单文件记录最多 4096 字节，也受总输出预算限制。多个匹配放不下时，返回能放下的最长完整前缀；首个窗口也放不下时，返回路径、命中行和 `window_omitted=true`。外层 `truncated` 表示检索范围或总输出受限，单文件内的 `truncated` 表示还有匹配。若有 `next_cursor`，切换到该文件的 `read` 模式，沿用查询及匹配选项，省略 `glob` 和 `matches_per_file`。这两种源码模式均要求启用 `read_file`。

在[固定 Click 初始快照](repository-task-benchmark.md)中，以 `NoSuchOption` 的公开导出、定义、抛出和 `resolve_command` 的定义为锚点，比较 `files` 后逐文件 `read(limit=1)` 与一次 `windows`，上下文均为前后三行。两边得到四个完全相同的源码窗口和版本标识。工具调用从 5 次降为 1 次，完整文件读取从 21 次降为 17 次，工具结果 JSON 从 2828 字节降为 2530 字节。快照在回放前后通过同一摘要校验。这些是离线工具指标，真实模型完成率仍需实测。

## 在单个文件内搜索并读取

当文件路径已知时，`read` 模式一次完成匹配和编号源码读取。

```json
{"pattern":"NoSuchCommand|NoSuchOption","path":"src/example.py","output_mode":"read","context":4,"limit":10}
```

此模式要求启用 `read_file`，只接受一个明确的工作区文件路径。它使用同一份完整校验的 UTF-8 快照匹配并读取，合并相邻和重叠窗口，保留原行号和换行字节。每次最多返回八段、合计 10000 行。`limit` 限制用于生成窗口的命中行数。命中计数 `matched_lines` 只统计这些行，窗口内还可能包含其他命中。

命中超过条数、窗口数量或输出字节预算时，返回能放入预算的完整窗口前缀，并以 `truncated=true` 标记还有匹配未处理。成功结果的 `range_complete=true` 表示本页的窗口完整。单个匹配窗口仍放不下时，减少 `context` 后重新搜索，很长的单行可走字节分页。

有 `next_cursor` 时，把它作为 `cursor` 传入同一个搜索。它绑定工作区、文件路径与内容、模式及匹配选项，`limit` 可以调整。文件内容变更后，从 `cursor="start"` 或省略游标重新搜索。后续页面从首个未处理的匹配继续，前后文仍可能重叠。每页都完整复查文件大小和隐私策略。未命中、凭据需遮盖或匹配超时都没有可用的 `read_id` 或续页标识。

成功返回的 `read_id` 可直接用于同一文件的 `edit_lines`。文件超过 512 KiB 时，源码窗口会提示 `edit_limit_bytes`，不发放编辑标识。写入仍展示完整差异、需要新批准，并复查文件版本和策略。历史压缩可保留单文件或跨文件搜索的完整源码窗口。明确继续任务时，Sprig 可为内容仍一致且未超过编辑上限的窗口发放新标识。 [源码保留与恢复](read-retention.md)

## 目录搜索的结果放不下时

例如，在本仓库执行 `grep(pattern="explicit proxy", path="docs", glob="configuration.md", context=50)`。命中行本身很短，但前后各 50 行可能超出下次请求的空间。此时 `matches` 只列出能完整展示的记录，`truncated=true` 表示结果不完整。即使 `matches` 为空，也要查看 `match_locations`。

| `match_locations` 中的字段 | 如何继续 |
| --- | --- |
| `path`、`line`、`text`、`context_omitted=true` | `text` 是完整命中行。需要周围源码时，用返回的路径和行号缩小读取范围。 |
| `path`、`line`、`match_byte_offset`、`read_file_cursor` | 单行也放不下。调用 `read_file(path=该路径, cursor=read_file_cursor)` 查看命中附近的原文。 |

目录搜索会继续寻找后面能放下的短行。省略的命中仍占用 `limit` 和 `matches_per_file`。完整命中及其版本标识优先，剩余空间至多用于 8 个文件的定位提示，每个文件最多一条。只有定位提示的文件不会获得编辑标识。禁用 `read_file`、文件受保护、正则搜索超时或预算不足时，可能没有提示。该行为适用于默认的 `content` 模式和兼容入口 `search`，不会扩大目录扫描的文件大小上限。

## 定位超长单行

例如在一行压缩 JSON 中查找 `request_id`，可调用 `grep(pattern="request_id", path="data.json", output_mode="read")`。若首个完整窗口放不下，Sprig 会在预算允许时返回命中行号、从文件头算起的零起点字节位置 `match_byte_offset` 和 `read_file_cursor`。指定文件的默认 `content` 模式也能在首条记录放不下时返回定位信息。

- 查看命中附近的原文时，把 `read_file_cursor` 原样交给 `read_file(path="data.json", cursor=...)`。起点在首个命中之前约 64 字节，向前对齐 UTF-8 边界。若页面过短，沿用该字节页返回的 `next_cursor` 继续读取。
- 跳过当前命中行时，把搜索结果里的 `next_cursor` 交给原来的 `grep` 查询，保持 `output_mode="read"`。这两种游标不能混用。

禁用 `read_file`、文件含受保护的配置值、正则超时或剩余预算太小时，不返回字节定位游标。每次读取都重新检查路径、文件内容和隐私规则。文件变化后需重新搜索。

在固定 Click 初始快照的 `src/click/core.py` 上，用同一正则定位六个 `invoke` 或 `resolve_command` 声明。普通 grep 和随后一次编号读取共返回 4699 字节 JSON。单次搜索读取返回 2163 字节，包含相同的四段源码和相同文件版本。该离线测量只统计工具结果，不包括模型请求、token 或任务完成率。[固定快照](repository-task-benchmark.md)

指定路径不存在时，检索返回 `error`，并可在 `suggested_directory` 中提供最近的有效上级目录，工作区根目录表示为 `.`。启用 `list_files` 时，`suggested_paths` 还可提供最多三个[候选路径](text-transfer.md#路径不存在时)。模型需要显式选择路径重新检索。排除规则、敏感路径检查和输出大小限制同样约束此提示。

旧会话和嵌入调用的 `search(query, regex=false, ...)` 仍按字面值搜索，显式 `regex=true` 才启用正则。新模型请求只公布 `grep`，配置同时接受两个名称。

`[tools] search=false`、`grep=false` 或相应 `--disable-tool` 任一个均同时禁用两者；另一入口的 true 不能抵消合并策略中仍存在的 false。受限项目配置不能通过另一名称重新开启用户/profile 禁用的检索。生效设置来源会显示别名禁用的原因。文件排除作用于整个文件读取层，关闭单个工具不等于禁止其他读取工具或隔离获批命令。

目录检索受单文件 512 KiB、总读取 8 MiB、5000 条目和 32 层目录限制。预算允许时，`over_file_limit` 表示因单文件过大而跳过的数量，`file_limit_bytes` 表示该上限。启用 `read_file` 后，明确指定一个文件可搜索最多 8 MiB 的文本，结果可用 `explicit_file_limit_bytes` 提示这个上限。目录里只匹配到一个文件的 `glob` 仍遵守目录限制。

各模式都进行完整文件的隐私校验，保留工作区路径限制、取消和序列化输出限制。RE2 不支持 lookaround、回溯引用或跨物理 CR/LF 行匹配。1 MiB 引擎预算与协作式 1 秒工作预算的精确定义见[正则搜索](regex-search.md)。只读搜索无需批准，文件写入和命令仍需逐次批准。

来源为固定 OpenCode `dev@9d90d892dcbfc52b47e95b2ea31b8aba877128fd` 的 [grep 输入实现](https://github.com/anomalyco/opencode/blob/9d90d892dcbfc52b47e95b2ea31b8aba877128fd/packages/core/src/tool/plugin/grep.ts)，借鉴明确的 `pattern` 与 `literal` 语义；Sprig 继续使用自己的受限扫描器和审批策略。源码阅读范围见[调研文档](research/opencode-source-reading-20261020.md)。

这次调整由[真实 Click 失败](live-evaluation-20261022.md)驱动。原会话六个正则形式的字面搜索均为零命中，既有提示并未使模型纠正参数。只读离线重放将这些公开查询显式改为 `grep`，分别得到 8、8、2、3、2、3 个命中，读取文件数与旧入口相同且没有截断/超时/跳过，原候选保持不变，见[数值记录](benchmarks/grep-replay-20261022.json)。随后[真实模型复测](live-evaluation-grep-20261022.md)采用了 9 次正则 grep，8 次完成搜索，其中 6 次有命中；仍未编辑、仍为 635/642。接口语义与实际调用已验证，编码成功率或费用收益没有得到证明。

回归覆盖默认正则与显式字面模式、旧入口、输出模式/过滤/限额、隐私、取消、已关闭资源、双名称禁用和项目来源，以及三协议 HTTP/SSE 恢复旧历史→搜索→版本读取→批准编辑→单独固定验收；历史折叠与数值诊断同时识别两种名称。远程 CI 按用户要求暂停到 2026-11-01，之后仍先确认账户和旧 gate。

最终本地测试、平台跳过、安装包与源码摘要见[验证记录](benchmarks/grep-20261022.json)。工具 schema 为 4880 字节，保留既有小上下文预算；新接口没有增加模型工具数量或请求额度。
