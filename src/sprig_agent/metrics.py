"""Bounded numeric request measurements; never retain prompts or response text."""

from collections import deque
import copy
import time

MAX_RECORDS = 128
MAX_TOKENS = 10**9
TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
DETAIL_FIELDS = ("cache_read_input_tokens", "cache_creation_input_tokens", "reasoning_output_tokens")
TRANSPORT_FAILURE_CODES = {"connection_error", "tls_error", "timeout", "request_deadline"}
FAILURE_CODES = TRANSPORT_FAILURE_CODES | {"http_error", "redirect", "request_budget", "session_limit",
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


def token_details(protocol, raw, totals):
    """Only reported subsets of known input/output counts. Never add them to usage."""
    values = {}

    def accept(key, number, total):
        if (type(number) is not int or total is None or not 0 <= number <= total
                or (key in values and values[key] != number)):
            values[key] = None
        else:
            values[key] = number

    prompt, completion = totals["prompt_tokens"], totals["completion_tokens"]
    if protocol == "messages":
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            if key in raw:
                accept(key, raw[key], prompt)
        return values
    inputs, outputs = (("input_tokens_details", "output_tokens_details") if protocol == "responses"
                       else ("prompt_tokens_details", "completion_tokens_details"))
    if isinstance(raw.get(inputs), dict) and "cached_tokens" in raw[inputs]:
        accept("cache_read_input_tokens", raw[inputs]["cached_tokens"], prompt)
    if isinstance(raw.get(outputs), dict) and "reasoning_tokens" in raw[outputs]:
        accept("reasoning_output_tokens", raw[outputs]["reasoning_tokens"], completion)
    if protocol == "chat_completions":
        if "prompt_cache_hit_tokens" in raw:
            accept("cache_read_input_tokens", raw["prompt_cache_hit_tokens"], prompt)
        hit = values.get("cache_read_input_tokens")
        if hit is not None and "prompt_cache_miss_tokens" in raw:
            miss = raw["prompt_cache_miss_tokens"]
            if type(miss) is not int or hit + miss != prompt:
                values["cache_read_input_tokens"] = None
    return values


class RequestMeasurement:
    def __init__(self, streamed, on_begin=None, on_reasoning_wait=None):
        self.streamed = streamed
        self.on_begin = on_begin
        self.on_reasoning_wait = on_reasoning_wait
        self.started = self.first_text = self.first_tool = self.first_reasoning = None
        self.stream_phase = None
        self.request_bytes = self.response_bytes = 0
        self.usage = None
        self.usage_invalid = False
        self._details = {}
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
        self.stream_phase = "text"
        if self.first_text is None:
            self.first_text = time.perf_counter()

    def tool_received(self):
        self.stream_phase = "tool"
        if self.first_tool is None:
            self.first_tool = time.perf_counter()

    def reasoning_received(self):
        self.stream_phase = "reasoning"
        if self.first_reasoning is None:
            self.first_reasoning = time.perf_counter()

    def check_reasoning_wait(self):
        if (self.on_reasoning_wait is not None and self.first_reasoning is not None
                and self.first_tool is None and self.first_text is None and self.finish_reason is None):
            self.on_reasoning_wait(time.perf_counter() - self.first_reasoning)

    def _delay(self, observed):
        if self.started is None or observed is None:
            return None
        return round(max(0, observed - self.started) * 1000, 3)

    def stream_timings(self):
        """For local process metrics only. A fragment does not imply tool execution."""
        if self.started is None or not self.streamed:
            return {}
        return {"first_tool_ms": self._delay(self.first_tool),
                "first_reasoning_ms": self._delay(self.first_reasoning)}

    def observe_usage(self, value, *, protocol="chat_completions"):
        if value is None:
            return  # Normal streaming chunks contain usage: null.
        raw = value
        if protocol != "chat_completions":
            from .native_protocols import usage
            value = usage(protocol, raw)
        normalized = token_usage(value)
        if normalized is None or (self.usage is not None and self.usage != normalized):
            self.usage_invalid = True
        elif not self.usage_invalid:
            self.usage = normalized
            for key, number in token_details(protocol, raw, normalized).items():
                # Conflicting usage chunks cannot make a field known again.
                self._details[key] = number if self._details.get(key, number) == number else None

    @property
    def token_details(self):
        if self.usage_invalid or self.started is None:
            return {}
        return {key: n for key, n in self._details.items() if n is not None}

    def observe_finish(self, value):
        if value is not None:
            self.finish_reason = value if isinstance(value, str) and value in FINISH_REASONS else "other"

    def finish(self):
        elapsed = None if self.started is None else max(0, time.perf_counter() - self.started) * 1000
        record = {"attempted": self.started is not None, "streamed": self.streamed, "outcome": self.outcome,
                "http_status": self.status, "request_bytes": self.request_bytes, "response_bytes": self.response_bytes,
                "elapsed_ms": round(elapsed, 3) if elapsed is not None else None,
                "first_text_ms": self._delay(self.first_text),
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
    def __init__(self, *, track_details=False):
        self.recent = deque(maxlen=MAX_RECORDS)
        self.attempts = self.not_attempted = 0
        self.outcomes = {key: 0 for key in ("success", "error", "cancelled")}
        self.failures = {}
        self.request_bytes = self.response_bytes = 0
        self.elapsed_ms = 0
        self.tokens = {key: 0 for key in TOKEN_FIELDS}
        self.known = {key: 0 for key in TOKEN_FIELDS}
        self.track_details = track_details
        self.detail_tokens = dict.fromkeys(DETAIL_FIELDS, 0)
        self.detail_known = dict.fromkeys(DETAIL_FIELDS, 0)

    def add(self, record, *, details=None):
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
        if self.track_details and details:
            # Keep the receipt sent to the durable usage ledger unchanged.
            self.recent[-1]["token_details"] = {}
            for key in DETAIL_FIELDS:
                number = details.get(key)
                if type(number) is int and 0 <= number <= MAX_TOKENS:
                    self.recent[-1]["token_details"][key] = number
                    self.detail_tokens[key] += number
                    self.detail_known[key] += 1
        for key in TOKEN_FIELDS:
            number = (record["usage"] or {}).get(key)
            if number is not None:
                self.tokens[key] += number
                self.known[key] += 1

    def report(self):
        def coverage(tokens, known):
            return {key: {"reported_sum": tokens[key], "known_requests": count,
                          "unknown_requests": self.attempts - count,
                          "complete_sum": tokens[key] if count == self.attempts else None}
                    for key, count in known.items()}

        return {"available": True, "scope": "current provider instance; not persisted or sent to the model",
                "attempts": self.attempts, "not_attempted": self.not_attempted, "outcomes": dict(self.outcomes),
                "failures": dict(self.failures),
                "request_bytes": self.request_bytes, "response_bytes": self.response_bytes,
                "elapsed_ms": round(self.elapsed_ms, 3),
                "usage": coverage(self.tokens, self.known),
                **({"token_details": coverage(self.detail_tokens, self.detail_known)} if self.track_details else {}),
                "recent_limit": self.recent.maxlen, "recent_dropped": max(0, self.attempts + self.not_attempted - len(self.recent)),
                "recent": copy.deepcopy(list(self.recent))}
