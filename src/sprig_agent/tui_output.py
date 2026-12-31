"""Read terminal output while it streams. Only the bounded, sanitized transcript is searchable."""
from bisect import bisect_left
import re

from textual import on
from textual.binding import Binding
from textual.containers import Horizontal
from textual.geometry import Offset
from textual.message import Message
from textual.widgets import Button, Input, Static, TextArea
from textual.widgets.text_area import Selection


class Transcript(TextArea):
    class FollowingChanged(Message):
        pass

    def __init__(self):
        self.following = True
        self.finding = False
        self._updating = False
        super().__init__(read_only=True, show_cursor=False, id="transcript")

    def _follow(self, value):
        if self.following != value:
            self.following = value
            self.post_message(self.FollowingChanged())

    def watch_scroll_y(self, old_value, new_value):
        super().watch_scroll_y(old_value, new_value)
        if not self._updating and not self.finding and self.is_mounted and self.display:
            if self.is_vertical_scroll_end:
                self._follow(True)
            elif new_value < old_value:
                self._follow(False)

    def show_latest(self):
        self._follow(True)
        self.scroll_end(animate=False, immediate=True)

    def _keep_tail(self):
        if self.is_mounted and self.display and self.following and not self.finding:
            self.scroll_end(animate=False, immediate=True)

    def on_resize(self):
        self.call_after_refresh(self._keep_tail)

    def index_at_top(self):
        location = self.wrapped_document.offset_to_location(Offset(0, self.scroll_offset.y))
        return self.document.get_index_from_location(location)

    def move_to_index(self, index, *, center=False):
        location = self.document.get_location_from_index(index)
        offset = self.wrapped_document.location_to_offset(location)
        target = offset.y - (self.content_size.height // 2 if center else 0)
        self.scroll_to(y=max(0, target), animate=False, immediate=True)

    def push_text(self, text, *, reset=None, shift=0, marker_length=0):
        """Keep a scrolled reader on the same character across prefix eviction."""
        holding = self.finding or not self.following
        self._updating = True
        try:
            if reset is None:
                self.insert(text, location=self.document.end)
            else:
                if holding:
                    top = self.index_at_top()
                    start, end = (self.document.get_index_from_location(loc) for loc in self.selection)
                # The previous display loses the evicted characters plus
                # the marker, which is reinserted before the retained text.
                # Rewrap only the two edited edges of a multiline document.
                cut = shift + marker_length
                boundary = (self.document.get_location_from_index(cut)
                            if 0 <= shift and len(text) + marker_length < len(reset) else None)
                if boundary is not None and boundary[0] < self.document.end[0]:
                    self.replace(reset[:marker_length], (0, 0), boundary)
                    self.insert(text, location=self.document.end)
                    self.selection = Selection.cursor((0, 0))
                else:
                    # A whole new buffer or one physical line wraps once.
                    self.load_text(reset)
                if holding:
                    if min(start, end) >= cut:
                        self.selection = Selection(self.document.get_location_from_index(start - shift),
                                                   self.document.get_location_from_index(end - shift))
                    self.move_to_index(max(0, top - shift))
            if not holding:
                self._keep_tail()
                self.call_after_refresh(self._keep_tail)
        finally:
            self._updating = False
            # The transcript is read-only. Do not keep edit objects holding old text.
            self.history.clear()

    def reset_view(self):
        self.finding = False
        self._follow(True)
        self.load_text("")


class FindInput(Input):
    BINDINGS = [
        Binding("escape", "close_search", "关闭", priority=True),
        Binding("enter", "next_match(1)", "下一处", priority=True),
        Binding("shift+enter", "next_match(-1)", "上一处", priority=True),
    ]

    def action_close_search(self):
        self.parent.dismiss_search()

    def action_next_match(self, direction):
        self.parent.jump(direction)


class OutputSearch(Horizontal):
    DEFAULT_CSS = """
    OutputSearch { display: none; height: 1; }
    OutputSearch Input { width: 1fr; padding: 0 1; }
    OutputSearch Static { width: 12; height: 1; text-align: center; }
    OutputSearch Button { width: 6; min-width: 6; height: 1; padding: 0; margin-left: 1; }
    """

    def __init__(self):
        super().__init__(id="output-search")
        self.position = None

    def compose(self):
        yield FindInput(placeholder="查找当前输出", max_length=256, compact=True, id="find-query")
        yield Static("", id="find-count", markup=False)
        yield Button("上一个", compact=True, id="find-prev")
        yield Button("下一个", compact=True, id="find-next")
        yield Button("关闭", compact=True, id="find-close")

    @property
    def view(self):
        return self.parent.query_one(Transcript)

    def open_search(self):
        if not self.view.display:
            return
        self.display = self.view.finding = True
        self.view._follow(False)
        self.query_one(FindInput).focus()
        self.refresh_matches()

    def dismiss_search(self, *, focus=True):
        if not self.display:
            return
        self.display = self.view.finding = False
        self.position = None
        self.query_one(FindInput).value = ""
        self.view.selection = Selection.cursor(self.view.selection.end)
        if self.view.is_vertical_scroll_end:
            self.view.show_latest()
        if focus:
            self.app.action_focus_task()

    @on(Input.Changed)
    def query_changed(self, event):
        event.stop()
        self.position = None
        self.refresh_matches(select=True)

    def refresh_matches(self, *, select=False, shift=0, direction=0):
        if not self.display:
            return
        view = self.view
        query = self.query_one(FindInput).value
        count = self.query_one("#find-count", Static)
        if not query:
            self.position = None
            view.selection = Selection.cursor(view.selection.end)
            count.update("Enter 下一处")
            return
        pattern = re.compile(re.escape(query), re.IGNORECASE)
        skip = len(self.app.TRANSCRIPT_MARKER) if self.app._transcript_trimmed else 0
        hits = [m.start() for m in pattern.finditer(self.app.transcript, skip)]
        if not hits:
            self.position = None
            view.selection = Selection.cursor(view.selection.end)
            count.update("无匹配")
            return
        start = -1 if self.position is None else self.position - shift
        index = bisect_left(hits, start)
        if index < len(hits) and hits[index] == start:
            index = (index + direction) % len(hits)
        elif not select:
            # An evicted hit or the first match arriving during streaming must
            # not move the reader or silently preselect a result.
            self.position = None
            view.selection = Selection.cursor(view.selection.end)
            count.update(f"0/{len(hits)}")
            return
        elif direction <= 0:
            index = (index - 1) % len(hits)
        else:
            index %= len(hits)
        self.position = hits[index]
        count.update(f"{index + 1}/{len(hits)}")
        if select or direction:
            view.selection = Selection(view.document.get_location_from_index(self.position),
                                       view.document.get_location_from_index(self.position + len(query)))
            view.move_to_index(self.position, center=True)

    def jump(self, direction):
        self.refresh_matches(select=True, direction=direction)
        self.query_one(FindInput).focus()

    @on(Button.Pressed)
    def button(self, event):
        event.stop()
        if event.button.id == "find-close":
            self.dismiss_search()
        else:
            self.jump(1 if event.button.id == "find-next" else -1)
