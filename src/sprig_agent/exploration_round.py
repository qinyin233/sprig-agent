"""Only the network portion of separately approved investigations can overlap."""

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from threading import Event
from typing import TYPE_CHECKING, Callable

from .config import Config
from .investigation_controls import InvestigationControl, Stopped
from .metrics import RequestMeasurement
from .provider import Provider, ProviderError
from .tools import ToolError
from .usage_ledger import UsagePersistenceError

if TYPE_CHECKING:
    from .exploration import Investigation


class Steered(KeyboardInterrupt):
    """Interrupt child requests, then deliver the queued guidance in the parent."""


@dataclass
class Turn:
    config: Config
    messages: list
    offered: list
    check: Callable
    check_scope: Callable
    size: int
    number: int
    total: int
    control: InvestigationControl
    attempted: bool = False
    receipt: dict | None = None


def _serial(parent, turn):
    provider, options = parent.provider, {}
    try:
        turn.control.stage("request", turn.number)
        turn.check_scope()
        if isinstance(provider, Provider):
            provider = Provider(turn.config)
            provider.measurements = parent.provider.measurements
            observe = parent._usage_observer(parent._current_history)

            def measure(event, value):
                observe(event, value)
                if event == "started":
                    turn.attempted = True

            options = {"check_cancelled": turn.check, "on_measurement": measure}
        else:
            turn.attempted = True
        return provider.complete(turn.messages, turn.offered, **options)
    except (Stopped, Steered, ProviderError, OSError, ToolError, ValueError) as error:
        return error
    finally:
        turn.control.stage("received", turn.number)


def _send(turn, provider, stop):
    def check():
        if stop.is_set():
            raise KeyboardInterrupt
        turn.check()

    def validate(event, value):
        if event == "started":
            check()
            if turn.attempted or value != {"streamed": turn.config.stream, "request_bytes": turn.size}:
                raise ProviderError("exploration differs from reservation", code="invalid_request")
            turn.attempted = True
        elif event == "finished":
            # Keep the original ledger receipt. The provider's local metrics
            # may contain optional token breakdowns or stream timings.
            turn.receipt = value

    try:
        turn.control.stage("request", turn.number)
        return provider.complete(turn.messages, turn.offered, check_cancelled=check, on_measurement=validate)
    except (Stopped, Steered, ProviderError, OSError, ToolError, ValueError) as error:
        return error
    finally:
        turn.control.stage("received", turn.number)


@dataclass
class _Request:
    item: "Investigation"
    turn: Turn
    provider: Provider
    future: Future | None = None
    error: BaseException | None = None

    def start(self, pool, stop):
        try:
            self.turn.check_scope()  # After approval and the durable reservation, on the owner.
        except (Stopped, Steered, OSError, ToolError, ValueError) as error:
            self.error = error
        else:
            self.future = pool.submit(_send, self.turn, self.provider, stop)

    def receipt(self, parent):
        measured = self.provider.measurements
        receipt = self.turn.receipt
        if (len(measured.recent) == 1 and receipt is not None
                and receipt["attempted"] == self.turn.attempted == measured.recent[0]["attempted"]):
            record = measured.recent[0]
        elif not measured.recent and not self.turn.attempted and receipt is None:
            cancelled = RequestMeasurement(self.turn.config.stream)
            cancelled.outcome = "cancelled"
            receipt = record = cancelled.finish()
        else:
            parent.usage_ledger.blocked = True
            raise UsagePersistenceError("Missing exploration receipt. Restore the saved session before continuing.")
        details = {key: measured.detail_tokens[key] for key, count in measured.detail_known.items() if count}
        parent.provider.measurements.add(record, details=details)
        return receipt


def _reserve(parent, items, pending, observe):
    if (parent.usage_ledger is None or len(items) + len(pending) > parent.config.explore_parallelism
            or any(item.turn.config.retry_attempts for item in items)):
        raise UsagePersistenceError("Parallel exploration requires bounded requests and a session usage ledger.")
    requests = [_Request(item, item.turn, Provider(item.turn.config)) for item in items]
    starts = [{"streamed": row.turn.config.stream, "request_bytes": row.turn.size} for row in requests]
    try:
        observe("group_extended" if pending else "group_started", starts)
    except ProviderError as error:
        if error.code != "session_limit":
            raise
        for item in items:
            item.advance(ProviderError("session limit", code="session_limit"))
        return []
    pending.extend(requests)
    return requests


def _ready(parent, pending, independent):
    # Byte-limited batches need every sibling's next size before spending the shared budget.
    while True:
        parent._check_cancelled()
        ready = [i for i, row in enumerate(pending) if row.future is None or row.future.done()]
        if len(ready) == len(pending) or (independent and ready):
            return ready
        wait([row.future for i, row in enumerate(pending) if i not in ready],
             timeout=0.05, return_when=FIRST_COMPLETED)


def _settle(parent, pending, positions, observe):
    finished = [pending[i] for i in positions]
    receipts = [row.receipt(parent) for row in finished]
    if len(finished) == len(pending) > 1:
        observe("group_finished", receipts)
    else:
        observe("group_ready", list(zip(positions, receipts, strict=True)))
    for i in reversed(positions):
        del pending[i]
    return finished


def _announce(parent, items):
    for item in items:
        label = f" {item.label}" if item.label else ""
        parent.emit(f"[explore{label}] Model request {item.turn.number}/{item.turn.total}")


def drive(parent, investigations):
    """Advance generators on the owner. Only HTTP runs in workers."""
    while active := [item for item in investigations if item.turn is not None]:
        _announce(parent, active)
        if (len(active) == 1 or not isinstance(parent.provider, Provider)
                or parent.config.stop_after_session_tokens is not None):
            replies = [_serial(parent, item.turn) for item in active]
            for item, reply in zip(active, replies, strict=True):
                item.receive(reply)
        else:
            _parallel(parent, active)
    for item in investigations:
        if item.held is not None:
            reply, item.held = item.held, None
            item.advance(reply)


def _parallel(parent, items):
    observe = parent._usage_observer(parent._current_history)
    independent = (parent.config.max_session_request_bytes is None
                   and any(item.turn.number < item.turn.total for item in items))
    pending, stop = [], Event()
    try:
        with ThreadPoolExecutor(max_workers=len(items), thread_name_prefix="sprig-explore") as pool:
            try:
                for row in _reserve(parent, items, pending, observe):
                    row.start(pool, stop)
                while pending:
                    positions = _ready(parent, pending, independent)
                    finished = _settle(parent, pending, positions, observe)
                    for row in finished:
                        row.item.receive(row.error if row.future is None else row.future.result())
                    if not pending:
                        return  # Let the owner select the serial path for one remaining task.
                    next_items = [row.item for row in finished if row.item.turn is not None]
                    if next_items:
                        _announce(parent, next_items)
                        for row in _reserve(parent, next_items, pending, observe):
                            row.start(pool, stop)
            finally:
                stop.set()  # Signal the transports before the executor joins them.
    finally:
        if pending and not parent.usage_ledger.blocked:
            _settle(parent, pending, list(range(len(pending))), observe)
