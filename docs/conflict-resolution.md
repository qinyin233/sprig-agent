# 在终端逐块解决文本冲突

文件里已有冲突标记时，可在 Sprig TUI 输入 `/resolve src/worker.py`，按 Enter 审阅。路径内可有空格，使用工作区相对路径和正斜杠。输入 `/resolve ` 加文件名片段再按 Tab 也能选文件。路径以 `--` 开头时写成 `/resolve -- --name.txt`。

Sprig 仅读取这一个工作文件。打开、翻页、选择和预览不会调用外部模型，也不会执行 Git。请把文件里的分支名和文字当作待检查的数据。

## 选一处或多处

| 键 | 操作 |
| --- | --- |
| Alt+←、Alt+→ | 在冲突之间移动 |
| 1 | 保留上方 `ours` |
| 2 | 保留下方 `theirs` |
| 3 | 保留共同祖先 `base`，有祖先段时可用 |
| 4 | 先放上方，再放下方 `both`，不自动去重 |
| V | 在当前完整块的原文和选择结果间切换 |
| Ctrl+Enter | 展示所有已选块的写入差异，等待另一次明确批准 |
| Esc | 退出审阅，放弃当前选择 |

也可以直接点按钮。重复选同一个选项会清除这一处的选择。长冲突使用“上页”和“下页”，单页放不下的块在完整写入差异中核对。上方和下方固定按文件里的顺序命名。变基过程中，上方可能是正在变基到的分支，[Git 的说明](https://git-scm.com/docs/git-checkout#Documentation/git-checkout.txt---ours)解释了这种情况。

例如文件里有两处冲突。第一处保留上方，第二处同时保留两边，依次按 1、Alt+→、4。按 V 确认第二处的上下顺序，再按 Ctrl+Enter。此时尚未写入。检查差异中有无重复的导入、相互冲突的变量名或重复执行的分支。拒绝会保留原文件。

## 连续对话 CLI

`/resolve PATH` 给出第一处的 `snapshot`、`block`、`total`、行号、是否有祖先段、当前位置和显示文本。将以下示例里的 `SNAPSHOT` 替换为返回的完整标识。

```text
/resolve src/worker.py
/resolve --show 2 SNAPSHOT src/worker.py
/resolve --apply 1=ours,2=both SNAPSHOT src/worker.py
```

如果 `next` 有值，例如 640，用 `/resolve --show 2:640 SNAPSHOT src/worker.py` 继续。偏移按显示前统一换行后的字符计算。页面中终端控制字符已转义。写入从原始字节重新构造，不使用显示的文本。

## 写入和恢复

- 每次只修改一个文件，最多选择 32 处。未选块原样保留。重新打开文件后按新的块号继续处理。
- 文件身份、内容、路径、作业版本和会话信息绑定同一快照。审阅期间状态失效需要重读。批准后还会复核文件、权限、工作区指令和原有记录。只读模式允许审阅。正在运行的作业、未结算的备份或可重做记录可能阻止写入。
- 编辑使用普通文件工具的原子替换和历史记录。用 `/undo` 撤销、`/redo` 重做，每次都要批准。工作区变化会使先前验收失效。必要时先用 `/verify` 复验，随后自行决定何时暂存。
- 这项操作不更新 Git 索引，处理完标记后 `git status` 仍可能列出未合并文件。要对照索引里的各个阶段，请看[Git 状态与差异](git-status.md#对照合并冲突)。这些命令另行批准。
- 冲突原文、选择和预览只在本地显示。已有对话会收到文件变化的简短记录。显式附加、实时引用或后续读取仍遵循各自规则。新备份和既有编辑一样受私有存储设置约束。

## 支持范围与设计依据

支持 UTF-8、可选 BOM、LF、CRLF 和 CR。单文件上限 512 KiB、128 处冲突，支持普通合并和 [diff3、zdiff3](https://git-scm.com/docs/git-merge#_how_conflicts_are_presented) 文本布局。每个块内标记宽度需一致，范围为 7–64 个字符，可对应 [conflict-marker-size](https://git-scm.com/docs/gitattributes#_conflict_marker_size)。标记不完整、嵌套或有歧义时停止。不会自动启动合并，无法单凭文本识别二进制、重命名或删除冲突。普通文档里的冲突示例也可能匹配，请先审阅。

设计参考 [VS Code 冲突解析器](https://github.com/microsoft/vscode/blob/4b2e229d9eecadaab4b4c2825906a0c2a4ae8f68/extensions/merge-conflict/src/mergeConflictParser.ts#L39-L91) 的分段方式和[两边都保留的拼接顺序](https://github.com/microsoft/vscode/blob/4b2e229d9eecadaab4b4c2825906a0c2a4ae8f68/extensions/merge-conflict/src/documentMergeConflict.ts#L80-L86)。Sprig 在本地按物理行解析，审阅时分页，写入时把已选块合并到同一份受版本约束的差异中。

可用 `uv run --locked python -m unittest tests.test_conflicts -v` 复测。真实 Git 用例在临时仓库里制造冲突，核对写入和撤销前后的未合并索引记录。
