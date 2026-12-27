"""Local controls for active, approved investigations. Never retain task or file text."""
from dataclasses import dataclass, replace
import secrets
from threading import Event, Lock
import time


class Stopped(KeyboardInterrupt):
    """Only this investigation stops. Parent cancellation still propagates."""


@dataclass(frozen=True)
class Progress:
    key: str
    label: str
    phase: str
    number: int
    total: int
    since: float


class Investigations:
    def __init__(self):
        self._lock = Lock()
        self._active = {}

    def snapshot(self):
        with self._lock:
            return tuple(item.progress for item in self._active.values())

    def stop(self, key):
        with self._lock:
            item = self._active.get(key)
            if item is None:
                return False
            item.stop_requested.set()
            item.progress = replace(item.progress, phase="stopping")
            return True

    def prepare(self, label, total):
        return InvestigationControl(self, label, total)


class InvestigationControl:
    def __init__(self, board, label, total):
        self.board = board
        self.stop_requested = Event()
        self.progress = Progress("t" + secrets.token_hex(4), label, "queued", 1, total, 0)

    def approved(self):
        with self.board._lock:
            key = self.progress.key
            while key in self.board._active:
                key = "t" + secrets.token_hex(4)
            self.progress = replace(self.progress, key=key, since=time.monotonic())
            self.board._active[key] = self

    def stage(self, phase, number):
        with self.board._lock:
            if not self.stop_requested.is_set():
                self.progress = replace(self.progress, phase=phase, number=number)

    def check(self):
        if self.stop_requested.is_set():
            raise Stopped

    def close(self):
        # A stop acknowledged before removal also suppresses a just-arrived reply.
        with self.board._lock:
            if self.board._active.get(self.progress.key) is self:
                del self.board._active[self.progress.key]
            return self.stop_requested.is_set()


def lines(rows, *, compact=False):
    names = {"queued": "待发送", "request": "请求中", "received": "待处理",
             "reading": "只读检查", "stopping": "停止中"}
    now = time.monotonic()
    for row in rows:
        details = "" if compact else f"  {row.key}  {int(now - row.since)}s"
        yield f"{row.label} {names[row.phase]} {row.number}/{row.total}{details}"
