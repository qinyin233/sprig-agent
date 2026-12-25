# 读取绑定的紧凑补丁

`edit_lines` 支持 `edits` 数组或 `patch` 文本二选一。多个相隔较远的修改可以放进同一份补丁，复用一次读取版本和一次完整差异批准。先 `read_file` 查看相关完整物理行，使用本次返回的 `read_id`：

```json
{"path":"source.py","read_id":"r0123456789ab-1","patch":"@@ -2,2 +2,3 @@\n-old\n+new\n+insert\n keep\n"}
```

补丁最多包含 32 段。正文用空格标记原样保留的上下文，用 `-` 标记删除，用 `+` 标记增加。新增空行单写一个 `+`，删除空行单写一个 `-`。原样保留的空行可以只写一个空格，也可以使用 [Git 省略空格的格式](#保留空行)。

用单独一行 `@@` 开始的补丁段按原始文件中的上下文和删除行定位。这些行必须连续且完整，并且在整个已读取版本中只匹配一次。插入时带上相邻的原文。多个段按源文件顺序排列，各段不能重叠。

如果这种补丁段缺少定位依据或实际改动，`edit_failure.reason` 仍为 `patch_format`。返回空间充足时，`issue` 说明具体问题，`patch_line` 指向这段 `@@` 在补丁文本中的行号，从 1 开始。多文件预检失败时可以结合 `stopped_file` 和 `hunk` 定位，终端也会显示相应提示。

| `issue` | 原因 | 如何修正 |
| --- | --- | --- |
| `empty_hunk` | 段内没有正文 | 删除多余的 `@@` 或补齐改动 |
| `missing_anchor` | 只有新增行 | 在新增行前或后带上足够定位的原文，每行前加一个空格。空文件用编号插入段 |
| `missing_change` | 只有上下文 | 去掉无修改的段，或在本段加入实际增删 |

若已看过相邻原文且版本仍有效，直接用相同 `read_id` 重提修正后的补丁即可。Sprig 不会为插入猜测位置。每次重提都会重新检查版本、原文和全部目标，逐个差异请求批准。

```json
{"path":"source.py","read_id":"r0123456789ab-1","patch":"@@\n-old\n+new\n+insert\n keep\n"}
```

标准编号段使用 `@@ -旧起点,旧数量 +新起点,新数量 @@`，数量为 1 可省略。编号插入使用旧数量 0，起点表示前一行，文件开头为 `-0,0`。同一份补丁统一使用一种段格式。

`edit_lines` 调用中的 `path` 是唯一目标。文件必须已存在，可以是空文件。补丁正文只包含 hunk 和行变化。创建、移动和删除文件继续使用各自的既有入口。多文件独立调用仍走[整批预检](edit-batches.md)。

编号段要求位置、原文和新旧数量精确一致，后续段的新位置计入先前增删。两种格式均验证完整内容版本，逐字匹配缩进、尾部空白和 Unicode。定位失败或有歧义时，重新读取后添加更多上下文，或使用编号段。所有段都要通过验证才显示完整差异并请求批准。

补丁的 LF/CRLF 是输入格式。未改动行保持原始字节，新增行沿用文件唯一的 LF、CRLF 或 CR；空文件和只有未终止一行的文件使用 LF。混合换行文件增加有终止符的新行时拒绝，改用明确换行的 `edits`。UTF-8 BOM 保持。文件末尾缺少换行须在对应的上下文、删除或增加行之后明确写 `\ No newline at end of file`；该标记不能把未终止行插到其他内容前面。

补丁 UTF-8 最多 512 KiB，结果仍受既有 512 KiB 文件上限及完整请求预算限制。只读、禁用工具、隐私/凭据、取消、项目规则、审批期间文件变化、备份与精确撤销/重做沿用原后端。读取标识不能跨文件、命令、新任务或恢复使用；补丁没有新增执行批准渠道。

明确开启上下文压缩后，已完成且结果明确批准、实际改变同一路径的旧补丁可以和其他成功编辑一样省略参数正文；原始私有历史完整保留。最近窗口、拒绝、失败、无改动、不确定、重复调用身份与未结算结果保持原文。省略标记不包含可重放补丁或新的 `read_id`。

上下文定位的参考实现见固定版本 OpenCode 的 `computeReplacements` 和 `seek`。Sprig 的规则要求精确且唯一匹配，并沿用文件版本检查和逐文件审批。[OpenCode 源码](https://github.com/anomalyco/opencode/blob/9d90d892dcbfc52b47e95b2ea31b8aba877128fd/packages/util/src/patch.ts#L299-L359)

## 保留空行

Git 开启 [`diff.suppressBlankEmpty`](https://git-scm.com/docs/git-config#Documentation/git-config.txt-diffsuppressBlankEmpty) 后，会省去空上下文行前的空格。[OpenCode 解析补丁](https://github.com/anomalyco/opencode/blob/9d90d892dcbfc52b47e95b2ea31b8aba877128fd/packages/util/src/patch.ts#L241-L248)时也把这样的空行同时计入原文和结果。假设原文是 `old\n\nkeep\n`，以下提案保留中间的空行，结果是 `new\n\nkeep\n`。

```json
{"path":"source.txt","read_id":"r0123456789ab-1","patch":"@@ -1,3 +1,3 @@\n-old\n+new\n\n keep\n"}
```

Sprig 逐行校验。空格和制表符属于正文，不能用空行匹配。补丁最后用于结束一行的换行符不额外计行。编号段仍须满足坐标和行数。无编号的 `@@` 段使用这种写法时，原文一侧至少要有一行含非空白字符，且包含空行的整段原文只能匹配一次。缺少定位依据、原文不符或有多处匹配时，预检会拒绝提案。每个文件仍要单独批准。

### 两个仓库的固定补丁对照

只改变 Git 是否省去空行前的空格，分别为 [Click](repository-task-benchmark.md) 的四个文件和 [Requests](requests-task-benchmark.md) 的一个文件生成参考补丁。前者有 14 个空上下文行，后者有 2 个。每次从初始快照开始，按补丁范围读取原文，使用当次的 `read_id`。Click 用 `patch_files` 一次提议四份差异，Requests 用 `edit_lines`。每次结束后在新工作区独立验收。

| 客户端和输入 | Click 写入数 | Click 测试 | 公开异常接口 | Requests 写入数 | Requests 检查 |
| --- | ---: | ---: | --- | ---: | ---: |
| [旧版](https://github.com/qinyin233/sprig-agent/commit/ea7e65e19d919944c456d0c7ad576e77441c850e)及新版，带空格，逐份批准 | 4 | 642/642 | 通过 | 1 | 66/66 |
| 旧版，省去空格，预检失败 | 0 | 635/642 | 失败 | 0 | 12/66 |
| 新版，省去空格，逐份批准 | 4 | 642/642 | 通过 | 1 | 66/66 |
| 新版，省去空格，拒绝首份差异 | 0 | 635/642 | 失败 | 0 | 12/66 |

[十次独立验收](benchmarks/empty-patch-context-20261225.json)均为零跳过。旧版在 Click 的第二个文件返回 `patch_prefix`，首份差异也没有进入审批。两种格式获批后的工作区摘要相同。测试在 Windows 上用 Git 2.45.1、Python 3.12.12 运行，使用 `git diff --no-index --unified=3 --diff-algorithm=myers` 从首个编号段头开始提取正文，用 [`digest`](../benchmarks/coding/suite.py) 分别核对补丁和工作区。

这组对照使用已知参考修改，没有调用模型。[一次真实模型运行](live-evaluation-click-single-patch-20261225.md#三次独立的真实运行)也报过 `patch_prefix`，当时未保留补丁正文，无法判断是不是同一种输入。

## 在一个调用里提议多文件补丁

当前请求含有两个或更多不同文件的有效版本标识时，如果出站请求预算允许，Sprig 会提供 `patch_files`。可用标识来自读取、当前任务成功写入的回执，或 `/continue` 和 `--resume` 重新校验并列出的结果。阶段检查结束后，文件内容仍与写入版本一致且回执仍可见时，可继续用 `patch_files` 修复已知行。

[实时引用](live-file-references.md)和[失败检查附带的源码](manual-verification.md#在检查失败时附带源码)也可以在同一次请求中提供 `read_id`。例如，模型已经看到了一个文件的完整引用和另一个文件的报错行，可以直接提议联合修改。同一文件的两段内容只计一个目标。仅有路径的引用、未发送的片段和历史快照都不增加可用目标。请求空间优先留给源码和目录规则。放不下 `patch_files` 时仍可分别调用 `edit_lines`。

工具出现后，一次可以提交 1–16 个不同文件。比如模型先检查了两个文件，随后决定只改其中一个，可以直接提交单元素数组。每个目标都要提供自己的 `path` 和 `read_id`，再从 `patch` 和 `edits` 中选一个。不同文件可以选择不同格式。需要修改没看过的行时先读取对应源码。

下面的提案用补丁替换注册项，用行数组替换另一个文件的第一行并在后面加一个空行。

```json
{
  "files": [
    {"path":"registry.py","read_id":"r0123456789ab-1","patch":"@@\n-KEY = 'old'\n+KEY = 'new'\n"},
    {"path":"dispatch.py","read_id":"r0123456789ab-2","edits":[
      {"start_line":1,"end_line":1,"lines":["DEFAULT = 'new'",""]}
    ]}
  ]
}
```

每个文件的 `edits` 沿用 [`edit_lines` 的规则](read-bound-edits.md)，包含 1–32 个互不重叠的编辑段。行号按原文件从 1 开始计算，包含两端。插入时让 `end_line` 等于 `start_line - 1`。每段用 `lines` 或 `new` 提供内容。`lines` 中每项只写一行正文，Sprig 补上文件的换行符。`[]` 删除选中行，`[""]` 写入一个空行。需要明确控制末尾换行时用 `new`。

Sprig 将原有 UTF-8 BOM 保留在第一行正文之前。替换第一行时只写正文。若行编辑或补丁会让原来没有双文件头的文件以两个连续的 `U+FEFF` 开头，预检返回 `duplicate_bom`。去掉多余的标记后重新提议整批修改。Sprig 不会自行删除正文中的字符。

Sprig 在第一次审批前验证全部目标、读取版本和编辑内容。通过后按数组顺序展示每个文件的完整 diff，请求各自的批准。每次写入前核对剩余目标和项目规则。拒绝、文件变化或新引导会停止剩余补丁，已经完成的文件会保留，并在修改记录中使用同一个批次 ID。取消后的会话恢复沿用现有意图结算与修改备份。

结果中的 `changed_files` 是确认完成的写入数量，`stopped_file` 是从 1 开始计数的停止位置。若回执处于输出上限内，`files` 会返回各文件的结果，完成写入的条目可带路径和新的版本标识。空间足够时还带文件摘要，供[恢复会话时复核](read-bound-edits.md)。部分完成的补丁组只复核停止位置之前可见、确认为已写入的条目。每份新补丁仍须单独批准。配置了编辑后检查时，确定已完成的写入可进入独立的检查环节。对完整成功且较旧的补丁组，启用上下文压缩后可省略请求中的补丁正文，原始会话保留完整参数。

可用 `[tools].patch_files=false` 或 `--disable-tool patch_files` 禁用。运行还要求启用 `read_file`、`edit_file`、`edit_lines` 和允许写入。逐文件审批、隐私、文件大小和换行规则沿用现有编辑后端。

### 多文件补丁的参数错误

Sprig 在读写目标文件前先检查文件列表。参数有误时，`changed` 为 `false`，`edit_failure.reason` 为 `patch_manifest`，具体问题见 `issue`。若错误属于某个条目，`index` 表示它在数组中的位置，从 1 开始。此时没有批次编号，也没有进入逐文件预检。

| `issue` | 重新提案的方式 |
| --- | --- |
| `files_field`、`files_array` | 顶层只放 `files`，值直接使用 JSON 数组。不要把整个数组再编码成字符串。 |
| `empty_files`、`too_many_files` | 数组里放 1–16 个不同文件。 |
| `file_entry`、`file_path`、`read_id`、`patch_text` | 每个条目只含 `path`、`read_id` 和一个内容字段。用非空 `edits` 数组或非空 `patch` 字符串。预检时还要校验编辑段和实际文件版本。 |
| `duplicate_path` | 将同一目标的所有修改合并到一份补丁，保持原文件中的先后顺序。 |

旧报告中的 `single_file` 表示当时单元素数组被拒绝。Sprig 不会重放失败的调用。下一次提案仍受当前版本、用户权限和逐文件审批约束。基准报告只在这类错误中记录固定分类，省略出错的参数值。原始会话仍遵循会话保存设置。

## 预检失败后修正补丁

当 `edit_lines` 的补丁定位失败时，查看 `edit_failure.hunk` 和 `reason`。段号从 1 开始。多文件补丁还会给出从 1 开始的 `stopped_file`，对应原提案的文件顺序。预检失败时尚未写入任何文件，修正后应重新提交完整提案。若是在审批或写入期间停止，先核对已完成的文件。

`patch_prefix` 表示正文行缺少前缀，或无编号段中的空行无法按[原文上下文](#保留空行)确认。`patch_line` 指向补丁文本中的行，行号包含段头。请核对原文并补齐前缀，也可以仅将出错文件改用 `edits`，此时须使用原文件的行号。如果还有下一轮请求且通过[版本复核](read-bound-edits.md#版本标识失效后如何继续)，模型可以用 `revalidated_read` 中的路径和版本重新提案。最后一轮失败后不会自动重试。

例如，第二个文件的第二段要替换 `return False`，而第 3 行和第 10 行都符合条件。Sprig 会拒绝这份提案，并在输出预算允许时给出以下字段。

```json
{
  "stopped_file": 2,
  "edit_failure": {
    "source": "read_id",
    "hunk": 2,
    "reason": "patch_ambiguous",
    "first_matches": [3, 10],
    "read_ranges": [[1, 5], [8, 10]]
  }
}
```

将 `read_ranges` 传给该文件的 `read_file(ranges=...)`，查明目标属于哪个函数，再用最新的 `read_id` 和能唯一定位的上下文提交补丁。每个文件仍需单独审批。

| 原因 | 如何处理 |
| --- | --- |
| `patch_ambiguous` | 查看最先匹配的两个起始行。文件中可能还有其他匹配。 |
| `patch_not_found` | `anchor_lines` 最多列出三处单行线索，查找时忽略行首尾空白。核对缩进和完整原文后再提案。 |
| `patch_mismatch` | 核对 `line` 指向的物理行，`eof_marker_mismatch` 表示末行换行标记是否与原文不符。 |
| `patch_counts` | 核对编号段头与正文实际的 `payload_old`、`payload_new` 行数。上下文行两边都计入。 |
| `patch_prefix` | 检查补丁本身的 `patch_line` 行前缀。 |
| `duplicate_bom` | 从替换文本中去掉重复的文件头。原文件的 UTF-8 BOM 会保留。 |
| `patch_coordinates`、`patch_format` | 检查坐标、段顺序、统一格式和行尾规则。 |

提示只包含位置、计数和状态，不回显源码或补丁正文。空间不足时优先保留失败类型和段号。Sprig 不会自动选中候选位置、调整坐标或重试写入。
