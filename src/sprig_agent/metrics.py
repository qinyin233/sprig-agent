"""Bounded numeric request measurements; never retain prompts or response text."""

from collections import deque
import copy
import time

MAX_RECORDS = 128
MAX_TOKENS = 10**9
TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
TRANSPORT_FAILURE_CODES = {"connection_error", "tls_error", "timeout", "request_deadline"}
FAILURE_CODES = TRANSPORT_FAILURE_CODES | {"http_error", "redirect", "request_budget",
                 "response_limit", "output_limit", "provider_context_limit", "content_filter", "incomplete_stream",
                 "invalid_request", "invalid_response", "unsupported_finish_reason"}
FINISH_REASONS = {"stop", "tool_calls", "length", "content_filter", "function_call"}


def token_usage(value):
    if not isinstance(value, dict):
        return None
    result = {key: value.get(key) for key in TOKEN_FIELDS}
    if all(number is None for number in result.values()):
        return None
    if any(number is not None and (type(number) is not int or not 0 <= number <= MAX_TOKENS)
           for number in result.values()):
        return None
    if all(number is not None for number in result.values()):
        if result["prompt_tokens"] + result["completion_tokens"] != result["total_tokens"]:
            return None
    # Keep missing fields unknown. Do not infer a total or copy other metadata.
    return result


class RequestMeasurement:
    def __init__(self, streamed, on_begin=None):
        self.streamed = streamed
        self.on_begin = on_begin
        self.started = self.first_text = None
        self.request_bytes = self.response_bytes = 0
        self.usage = None
        self.usage_invalid = False
        self.status = None
        self.outcome = "error"
        self.error_code = self.finish_reason = None
        self.phase = None

    def begin(self, request_bytes):
        if self.on_begin is not None:
            self.on_begin({'streamed': self.streamed, 'request_bytes': request_bytes})
        self.request_bytes = request_bytes
        self.started = time.perf_counter()

    def text_received(self):
        if self.first_text is None:
            self.first_text = time.perf_counter()

    def observe_usage(self, value):
        if value is None:
            return  # Normal streaming chunks contain usage: null.
        normalized = token_usage(value)
        if normalized is None or (self.usage is not None and self.usage != normalized):
            self.usage_invalid = True
        elif not self.usage_invalid:
            self.usage = normalized

    def observe_finish(self, value):
        if value is not None:
            self.finish_reason = value if isinstance(value, str) and value in FINISH_REASONS else "other"

    def finish(self):
        elapsed = None if self.started is None else max(0, time.perf_counter() - self.started) * 1000
        first = None if self.first_text is None or self.started is None else max(0, self.first_text - self.started) * 1000
        record = {"attempted": self.started is not None, "streamed": self.streamed, "outcome": self.outcome,
                "http_status": self.status, "request_bytes": self.request_bytes, "response_bytes": self.response_bytes,
                "elapsed_ms": round(elapsed, 3) if elapsed is not None else None,
                "first_text_ms": round(first, 3) if first is not None else None,
                "usage": None if self.usage_invalid else self.usage,
                "finish_reason": self.finish_reason, "error_code": self.error_code}
        if self.phase is not None:
            record["phase"] = self.phase
        return record


class MeasuredResponse:
    def __init__(self, response, measurement):
        self.response, self.measurement = response, measurement

    def read(self, size):
        data = self.response.read(size)
        self.measurement.response_bytes += len(data)
        return data

    def read1(self, size):
        data = self.response.read1(size)
        self.measurement.response_bytes += len(data)
        return data


class Measurements:
    def __init__(self):
        self.recent = deque(maxlen=MAX_RECORDS)
        self.attempts = self.not_attempted = 0
        self.outcomes = {key: 0 for key in ("success", "error", "cancelled")}
        self.failures = {}
        self.request_bytes = self.response_bytes = 0
        self.elapsed_ms = 0
        self.tokens = {key: 0 for key in TOKEN_FIELDS}
        self.known = {key: 0 for key in TOKEN_FIELDS}

    def add(self, record):
        self.recent.append(copy.deepcopy(record))
        code = record.get("error_code")
        if record["outcome"] == "error" and isinstance(code, str) and code in FAILURE_CODES:
            self.failures[code] = self.failures.get(code, 0) + 1
        if not record["attempted"]:
            self.not_attempted += 1
            return
        self.attempts += 1
        self.outcomes[record["outcome"]] += 1
        self.request_bytes += record["request_bytes"]
        self.response_bytes += record["response_bytes"]
        self.elapsed_ms += record["elapsed_ms"]
        for key in TOKEN_FIELDS:
            number = (record["usage"] or {}).get(key)
            if number is not None:
                self.tokens[key] += number
                self.known[key] += 1

    def report(self):
        return {"available": True, "scope": "current provider instance; not persisted or sent to the model",
                "attempts": self.attempts, "not_attempted": self.not_attempted, "outcomes": dict(self.outcomes),
                "failures": dict(self.failures),
                "request_bytes": self.request_bytes, "response_bytes": self.response_bytes,
                "elapsed_ms": round(self.elapsed_ms, 3),
                "usage": {key: {"reported_sum": self.tokens[key], "known_requests": self.known[key],
                                "unknown_requests": self.attempts - self.known[key],
                                "complete_sum": self.tokens[key] if self.known[key] == self.attempts else None}
                          for key in TOKEN_FIELDS},
                "recent_limit": self.recent.maxlen, "recent_dropped": max(0, self.attempts + self.not_attempted - len(self.recent)),
                "recent": copy.deepcopy(list(self.recent))}
