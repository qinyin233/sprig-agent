"""Only the network portion of separately approved investigations can overlap."""

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from threading import Event
from typing import Callable

from .config import Config
from .investigation_controls import InvestigationControl, Stopped
from .metrics import RequestMeasurement
from .provider import Provider, ProviderError
from .tools import ToolError
from .usage_ledger import UsagePersistenceError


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

    try:
        turn.control.stage("request", turn.number)
        return provider.complete(turn.messages, turn.offered, check_cancelled=check, on_measurement=validate)
    except (Stopped, Steered, ProviderError, OSError, ToolError, ValueError) as error:
        return error
    finally:
        turn.control.stage("received", turn.number)


def _settle(parent, turns, providers, observe):
    receipts = []
    for turn, provider in zip(turns, providers, strict=True):
        measured = provider.measurements
        if len(measured.recent) == 1 and measured.recent[0]["attempted"] == turn.attempted:
            record = measured.recent[0]
        elif not measured.recent and not turn.attempted:
            # Cancellation or a revoked directory prevented the worker from starting.
            cancelled = RequestMeasurement(turn.config.stream)
            cancelled.outcome = "cancelled"
            record = cancelled.finish()
        else:
            parent.usage_ledger.blocked = True
            raise UsagePersistenceError("Missing exploration receipt. Restore the saved session before continuing.")
        receipts.append(record)
        details = {key: measured.detail_tokens[key] for key, count in measured.detail_known.items() if count}
        parent.provider.measurements.add(record, details=details)
    observe("group_finished", receipts)


def complete_round(parent, turns):
    """Reserve all bodies before sending. Only the owner touches paths, UI and persistence."""
    if (len(turns) == 1 or not isinstance(parent.provider, Provider)
            or parent.config.stop_after_session_tokens is not None):
        return [_serial(parent, turn) for turn in turns]
    if (parent.usage_ledger is None or len(turns) > parent.config.explore_parallelism
            or any(turn.config.retry_attempts for turn in turns)):
        raise UsagePersistenceError("Parallel exploration requires bounded requests and a session usage ledger.")
    observe = parent._usage_observer(parent._current_history)
    providers = [Provider(turn.config) for turn in turns]
    starts = [{"streamed": turn.config.stream, "request_bytes": turn.size} for turn in turns]
    stop = Event()
    try:
        observe("group_started", starts)
    except ProviderError as error:
        if error.code != "session_limit":
            raise
        return [ProviderError("session limit", code="session_limit") for _ in turns]
    try:
        with ThreadPoolExecutor(max_workers=len(turns), thread_name_prefix="sprig-explore") as pool:
            pending = {}
            results = [None] * len(turns)
            try:
                for index, (turn, provider) in enumerate(zip(turns, providers, strict=True)):
                    try:
                        turn.check_scope()  # After the last approval and the durable start.
                    except (Stopped, Steered, OSError, ToolError, ValueError) as error:
                        results[index] = error
                        continue
                    pending[pool.submit(_send, turn, provider, stop)] = index
                while pending:
                    parent._check_cancelled()
                    ready, _ = wait(pending, timeout=0.05)
                    for future in ready:
                        results[pending.pop(future)] = future.result()
                return results
            finally:
                stop.set()  # Signal the transports before the executor joins them.
    finally:
        _settle(parent, turns, providers, observe)
