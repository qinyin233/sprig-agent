"""Local conflict marker review. Only the explicit review action opens a diff."""
from textual import on
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static, TextArea

from .conflicts import MAX_CHOICES, parse


LABELS = {"ours": "上方", "theirs": "下方", "base": "祖先", "both": "上＋下"}


class ConflictScreen(ModalScreen):
    BINDINGS = [
        Binding("escape", "close_view", "取消", priority=True),
        Binding("alt+left", "move(-1)", "上一处", priority=True),
        Binding("alt+right", "move(1)", "下一处", priority=True),
        Binding("v", "preview", "预览选择", priority=True),
        *(Binding(str(i), f"choose('{side}')", label, priority=True)
          for i, (side, label) in enumerate(LABELS.items(), 1)),
    ]
    AUTO_FOCUS = "#conflict-text"
    CSS = """
    ConflictScreen { align: center middle; background: $background 70%; }
    #conflict-box { width: 96%; height: 96%; border: thick $accent; padding: 0 1; }
    #conflict-title { height: 1; color: $accent; text-style: bold; }
    #conflict-status { height: 2; }
    #conflict-text { height: 1fr; min-height: 3; }
    ConflictScreen Horizontal { height: 3; }
    ConflictScreen Button { width: 1fr; min-width: 7; padding: 0; }
    #conflict-review { width: 2fr; }
    """

    def __init__(self, host, path, page):
        super().__init__()
        self.host, self.path, self.page = host, path, page
        self.chosen, self.back = {}, []
        self._fetching = False
        self.preview = False
        self.writable = (not host.config.read_only and host.config.tool_enabled("edit_lines"))

    def compose(self):
        with Vertical(id="conflict-box"):
            yield Static(self.host.safe("冲突审阅  " + self.path), markup=False, id="conflict-title")
            yield Static("", markup=False, id="conflict-status")
            yield TextArea("", id="conflict-text", read_only=True, soft_wrap=True)
            with Horizontal():
                for key, label in (("prev", "上一处"), ("next", "下一处"), ("back", "上页"),
                                   ("more", "下页"), ("preview", "预览 V"), ("refresh", "重读"), ("close", "关闭")):
                    yield Button(label, id="conflict-" + key)
            with Horizontal():
                for index, (side, label) in enumerate(LABELS.items(), 1):
                    yield Button(f"{index} {label}", id="conflict-" + side)
                yield Button("查看差异", variant="primary", id="conflict-review")

    def on_mount(self):
        self.show_page(self.page)

    def show_page(self, page):
        self._fetching = False
        self.preview = False
        if not page or not page.get("total"):
            self.page = None
            self.chosen.clear()
            self.back.clear()
            notice = "文件已无冲突标记。" if page and page.get("total") == 0 else "审阅中断，旧选择已清空。请重读文件。"
            self.query_one("#conflict-status", Static).update(notice)
            self.query_one("#conflict-text", TextArea).load_text("")
        else:
            self.page = page
            self.query_one("#conflict-text", TextArea).load_text(page["text"])
            self.query_one("#conflict-text", TextArea).move_cursor((0, 0))
        self.show_controls()

    def show_controls(self):
        busy, page = self.host.busy or self._fetching, self.page
        current = page["block"] if page else 0
        selected = self.chosen.get(current)
        if page and not self._fetching:
            side = ("预览 · " if self.preview else "") + LABELS.get(selected, "未选")
            state = f"已选 {len(self.chosen)} 处，重复选择可取消。Ctrl+Enter 查看差异" if self.writable else "只读，不能写入"
            self.query_one("#conflict-status", Static).update(
                f"第 {current}/{page['total']} 处 · 行 {page['start']}–{page['end']} · {side}"
                + (" · 本处还有下页" if page["next"] is not None else "") + "\n" + state)
        for key, allowed in (("prev", current > 1), ("next", page and current < page["total"]),
                             ("back", self.back), ("more", page and page["next"] is not None),
                             ("preview", selected and page and not page["offset"] and page["next"] is None),
                             ("refresh", True), ("review", self.writable and page and self.chosen)):
            self.query_one("#conflict-" + key, Button).disabled = busy or not allowed
        self.query_one("#conflict-preview", Button).label = "原文 V" if self.preview else "预览 V"
        for side in LABELS:
            button = self.query_one("#conflict-" + side, Button)
            button.disabled = busy or not self.writable or not page or (side == "base" and not page["base"])
            button.variant = "success" if side == selected else "default"

    def operation_finished(self):
        if self.is_mounted:
            if self._fetching:
                self.show_page(None)
            else:
                self.show_controls()

    def load(self, number, offset=0):
        if self.host.busy or self._fetching:
            return
        if number is None:
            self.chosen.clear()
            self.back.clear()
            target = "-- " + self.path
        elif self.page and 1 <= number <= self.page["total"]:
            target = f"--show {number}:{offset} {self.page['snapshot']} {self.path}"
        else:
            return
        self._fetching = True
        self.query_one("#conflict-text", TextArea).load_text("")
        self.query_one("#conflict-status", Static).update("正在核对文件版本和访问权限…")
        self.show_controls()
        self.host.start(local=("conflict-review", {"target": target, "screen": self}))

    def action_move(self, direction):
        if self.page and not self.host.busy and 1 <= self.page["block"] + direction <= self.page["total"]:
            self.back.clear()
            self.load(self.page["block"] + direction)

    def action_choose(self, side):
        if self.query_one("#conflict-" + side, Button).disabled or not self.page or self.host.busy:
            return
        number = self.page["block"]
        if self.chosen.get(number) == side:
            del self.chosen[number]
        elif number not in self.chosen and len(self.chosen) >= MAX_CHOICES:
            self.notify(f"一次最多选择 {MAX_CHOICES} 处", severity="warning")
        else:
            self.chosen[number] = side
        self.show_page(self.page)

    def action_preview(self):
        if self.host.busy or self._fetching or self.query_one("#conflict-preview", Button).disabled:
            return
        if self.preview:
            self.show_page(self.page)
            return
        # This is display text only. The writer rebuilds the edit from the
        # original bytes under the snapshot, never from this escaped preview.
        try:
            block, = parse(self.page["text"], lambda: None)
        except ValueError:
            self.notify("无法从显示文本预览，请核对写入差异。", severity="warning")
            return
        text = block.replacement(self.chosen[self.page["block"]])
        self.preview = True
        self.query_one("#conflict-text", TextArea).load_text(text or "（这一侧为空，确认后将移除整处冲突）")
        self.show_controls()

    def action_review(self):
        if self.writable and not self.host.busy and self.page and self.chosen and not self._fetching:
            spec = ",".join(f"{i}={side}" for i, side in sorted(self.chosen.items()))
            self.dismiss(f"--apply {spec} {self.page['snapshot']} {self.path}")

    def action_close_view(self):
        if self.host.busy:
            self.host.cancel_event.set()
        else:
            self.dismiss()

    @on(Button.Pressed)
    def pressed(self, event):
        event.stop()
        key = event.button.id.removeprefix("conflict-")
        if key in LABELS:
            self.action_choose(key)
        elif key in {"prev", "next"}:
            self.action_move(1 if key == "next" else -1)
        elif key == "more" and self.page and self.page["next"] is not None:
            self.back.append(self.page["offset"])
            self.load(self.page["block"], self.page["next"])
        elif key == "back" and self.page and self.back:
            self.load(self.page["block"], self.back.pop())
        elif key == "refresh":
            self.load(None)
        elif key == "preview":
            self.action_preview()
        elif key == "review":
            self.action_review()
        elif key == "close":
            self.action_close_view()
