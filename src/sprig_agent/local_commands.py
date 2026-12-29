"""Built-in slash names shared by validation and terminal discovery."""
COMMANDS = {
    "editor": "TUI：用已配置外部编辑器编辑当前草稿，逐次批准；返回后不自动发送",
    "revise": "编辑旧用户请求并重发：确认后在该请求之前建分支，原文件和主草稿保留",
    "prompts": "列出已配置任务模板；/名称 参数发送展开后的普通任务或中途引导",
    "queue": "正文仅收存；run 顺序启动，每项独立预算；pause 暂停后续任务",
    "pending": "待处理要求：manage 管理，show 分页；edit/drop/move/delivery 逐次确认，apply 递送引导",
    "requirements": "跟踪需求；board 打开需求面板，work 发送关联任务，revert 按版本撤回",
    "goal": "目标与进度，正文开始，edit 调整，pause 暂停，resume 继续，done 由你确认，clear 解除",
    "help": "本地帮助，all 显示完整用法，也可输入关键词", "keys": "快捷键", "status": "任务与运行状态", "plan": "模型报告的计划",
    "checks": "查看项目测试建议和固定检查数量",
    "verify": "逐次批准后仅运行固定检查；可指定需求名称和已配置的检查编号",
    "repro": "查看固定检查失败；可批准单项复跑或导出 Markdown",
    "config": "生效配置", "models": "模型目录，recent 最近选择，favorites 收藏，reload 刷新", "model": "明确确认后切换配置模型", "context": "上下文预算", "usage": "请求统计，limits 查看会话剩余额度",
    "probe-model": "确认后发送四种固定协议探测；不附带会话和文件",
    "files": "选择快照或实时引用文件", "add": "附加文件快照，--tail N 选末尾行，--lines A B 选行段", "ref": "添加实时文件引用",
    "refs": "查看或清空实时引用", "unref": "移除实时引用", "map": "项目地图",
    "continue": "继续对话，使用新一轮预算", "retry": "网络中断后用当前任务的剩余轮次继续",
    "new": "新建对话", "cancel": "取消任务", "exit": "退出",
    "git": "查看 Git 状态", "diff": "查看 Git diff", "compact": "预览压缩，edits 允许超限时省略近期已完成的编辑正文",
    "changes": "修改记录，review 审阅差异，show ID 分页，repair ID 修复指定编辑，repair-import 补回同目录导入", "undo": "撤销文件编辑", "redo": "重做文件编辑",
    "resolve": "审阅文件中的冲突标记，逐块选择后查看完整差异，不暂存",
    "undo-batch": "逐文件批准撤销当前批次；冲突、拒绝或取消立即停止", "redo-batch": "逐文件批准重做当前批次",
    "undo-to": "按完整历史 ID 撤销至该记录之前", "redo-to": "按完整历史 ID 重做到该记录",
    "rewind": "按用户轮次审阅文件备份，undo 撤销或 redo 重做均逐项批准，对话保留",
    "summary": "预览摘要；create 会逐次确认一次额外模型请求", "history": "本地分页查看原文，search 按关键词查找当前对话",
    "timeline": "查看历史轮次；选择完整轮次建立分支", "fork": "明确确认后建立当前或历史轮次分支",
    "logs": "查看或逐次确认清理当前会话的命令日志", "log": "按日志句柄分页回查命令输出",
    "skills": "列出已配置技能；本地查看不请求模型", "skill": "本地预览技能或资料；不会执行脚本",
    "mcp": "查看外部服务，watch 等更新，read 读资源，逐次批准",
    "web": "本地网页缓存状态；URL 逐次批准 GET，result 按句柄分页",
    "jobs": "列出当前对话的后台命令；完成不等于验收",
    "job": "后台任务与 PTY 画面。input、resize、管道 eof 各自新批准",
    "lsp": "语义查询、调用关系、格式化、代码修复。format/rename/apply_code_action 逐文件批准，可撤销",
    "discard-history": "清除修改备份", "sessions": "列出会话", "save": "保存会话",
    "restore": "恢复会话", "delete": "删除会话", "prune": "清理旧会话",
    "worktrees": "列出工作树", "worktree": "创建工作树", "remove-worktree": "移除干净工作树并保留恢复分支",
    "integrate-worktree": "将关联工作树的提交快进到当前分支",
    "merge-worktree": "预览合并并交付关联工作树的提交",
}


# Existing user templates may have these names. Preserve template precedence
# without reserving additional names in older configuration files.
_EXTRA = {
    "repair": "审阅 Python 导入、导出、父类初始化或返回行修复，写入仍需批准",
    "investigate": "逐项批准只读调查，--path 目录，--also 并行，--resume 续查",
    "pdf": "批准后发送完整 PDF 或 1 至 4 页图片，[--pages 首 末] 路径.pdf -- 问题",
    "investigations": "查看或停止调查，verify 复核文件，share 附加到主对话",
}
_TUI_ONLY = frozenset(("keys", "files", "config", "editor", "map", "new", "cancel", "sessions",
                       "save", "restore", "delete", "prune"))
_TERMS = {
    "help": "commands shortcuts 命令 帮助", "keys": "按键 键位 shortcuts",
    "model": "换模型 切换模型 switch model", "models": "模型列表 refresh provider",
    "add": "文件末尾 日志末尾 最后几行 上传 附件 attach file tail lines image 图片",
    "files": "附件 上传 attach file", "ref": "附件 attach file refresh",
    "pdf": "文件 附件 文档 页面 attach file document pages",
    "goal": "任务 目标 progress", "queue": "排队 队列 待办 tasks",
    "investigate": "子代理 并发 探索 subagent parallel research",
    "investigations": "子代理 报告 subagent reports",
    "changes": "查看改动 审查 审核 review edits", "rewind": "回滚 恢复文件 rollback",
    "undo": "回滚 撤回 恢复文件 rollback", "redo": "恢复文件",
    "diff": "差异 改动 git", "verify": "测试 验收 test checks", "checks": "测试 验收 test",
    "repro": "复现 测试失败 test failure", "usage": "用量 费用 token cost budget",
    "context": "上下文 预算 budget", "compact": "压缩上下文 context",
    "history": "搜索聊天 查找 search", "fork": "分叉 branch", "revise": "重发 修改消息 edit message",
    "retry": "重试 再试", "jobs": "后台 进程 background", "job": "终端 终止 terminal",
    "logs": "命令日志 output", "lsp": "格式化 重命名 跳转 引用 format rename definition",
    "resolve": "合并冲突 merge conflict", "worktrees": "工作区 隔离 git",
}

_QUICK_HELP = """本地帮助 · /help 关键词 搜索 · /help all 完整用法 · /keys 快捷键
  /models 模型目录    /model 切换模型    /status 任务状态    /usage limits 剩余额度
  /add 路径 附加文件    /add --tail 30 app.log 附加末尾 30 行
  /goal 目标内容 开始任务    /queue 内容 排队    /queue run 顺序开始
  /changes review 审阅修改    /undo 撤销    /verify 运行固定检查
  /history 查看对话    /retry 重试中断的请求    /exit 退出
输入 / 加关键词后按 Tab 选择命令。Enter 发送任务，执行中可追加引导。
点「查找」搜索当前输出，点「侧栏」切换面板。写入和命令均需逐次确认。"""


def command_matches(query, *, templates=(), tui=True, safe=str):
    """Filter the finite command catalog. No prompt bodies, files or provider access."""
    catalog = {**COMMANDS, **_EXTRA}
    for row in templates:
        catalog[row.name] = "任务模板 · " + safe(row.description)
    if not tui:
        for name in _TUI_ONLY:
            catalog.pop(name, None)
    if len(query) > 256:
        return []
    query = query.strip().casefold()
    # A complete slash command identifies one action. Bare keywords still
    # search descriptions, even when a template shares that keyword.
    if query.startswith("/") and query[1:] in catalog:
        return [(query, query + "  " + catalog[query[1:]])]
    query = query.removeprefix("/")
    tokens = query.split()
    results = []
    for name, description in catalog.items():
        haystack = (name + " " + description + " " + _TERMS.get(name, "")).casefold()
        if all(word in haystack for word in tokens):
            rank = 0 if query == name else 1 if name.startswith(query) else 2 if query in name else 3
            results.append((rank, "/" + name, "/" + name + "  " + description))
    results.sort(key=lambda row: row[0])
    return [(name, label) for _, name, label in results]


def command_help(query, *, tui=True, templates=()):
    if not query and tui:
        return _QUICK_HELP
    if len(query) > 256:
        return "请将帮助关键词缩短到 256 个字符以内。"
    choices = command_matches(query, tui=tui)
    if not choices:
        return "未找到本地命令。输入 /help all 查看完整用法。"
    shadowed = {"/" + row.name for row in templates if row.name in _EXTRA}
    result = [name + "  已配置同名任务模板，提交将向模型发送任务。" if name in shadowed else label
              for name, label in choices[:10]]
    if len(choices) > len(result):
        result.append(f"共 {len(choices)} 条，仅显示前 10 条。可用多个关键词缩小范围。")
    return "\n".join(result)
