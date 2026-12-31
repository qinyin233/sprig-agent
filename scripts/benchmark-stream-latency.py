"""Offline SSE decoder timings. Use fixed in-memory bytes, never send requests or execute tools."""

import argparse
import hashlib
from io import BytesIO
import json
from math import ceil
from pathlib import Path
import statistics
import sys
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sprig_agent.metrics import RequestMeasurement
from sprig_agent.native_protocols import complete_stream as native
from sprig_agent.streaming import complete_stream


class Fragments(BytesIO):
    def __init__(self, body, size):
        super().__init__(body)
        self.size = size

    def read1(self, size):
        return super().read1(min(size, self.size))


def frame(value):
    return b"data: " + json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() + b"\r\n\r\n"


def chat(delta, finish=None):
    return frame({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})


def cases():
    end = b"data: [DONE]\r\n\r\n"
    word = "流式🙂"
    text = word * 24576
    yield "chat_completions", "long-line", 257, chat({"content": text}, "stop") + end, text
    yield "chat_completions", "short-deltas", 8192, chat({"content": word}) * 4096 + chat({}, "stop") + end, word * 4096
    part = word * 8
    count = 4096
    tool = {"index": 0, "id": "call", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"'}}
    wire = (chat({"tool_calls": [tool]})
            + chat({"tool_calls": [{"index": 0, "function": {"arguments": part}}]}) * count
            + chat({"tool_calls": [{"index": 0, "function": {"arguments": '"}'}}]}, "tool_calls") + end)
    yield "chat_completions", "tool-arguments", 1024, wire, part * count
    wire = (frame({"type": "message_start", "message": {"type": "message", "role": "assistant", "content": []}})
            + frame({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
            + frame({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": part}}) * count
            + frame({"type": "content_block_stop", "index": 0})
            + frame({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
            + frame({"type": "message_stop"}))
    yield "messages", "text-block", 1024, wire, part * count
    message = {"type": "message", "id": "m", "role": "assistant", "status": "completed",
               "content": [{"type": "output_text", "text": text, "annotations": []}]}
    wire = frame({"type": "response.completed", "response": {"status": "completed", "output": [message]}})
    yield "responses", "final-item", 1024, wire, text


def measure(protocol, name, size, body, expected, rounds):
    times = []
    for trial in range(rounds + 1):
        reader = Fragments(body, size)
        start = perf_counter_ns()
        if protocol == "chat_completions":
            result = complete_stream(reader, None, ())
        else:
            result = native(protocol, reader, None, (), RequestMeasurement(True))
        elapsed = (perf_counter_ns() - start) / 1e6
        actual = (json.loads(result["tool_calls"][0]["function"]["arguments"])["path"]
                  if name == "tool-arguments" else result["content"])
        if actual != expected or reader.tell() != len(body):
            raise RuntimeError("stream decoder result differs from the fixture")
        if trial:
            times.append(elapsed)
    return {"wire_api": protocol, "case": name, "chunk_bytes": size, "wire_bytes": len(body),
            "body_sha256": hashlib.sha256(body).hexdigest(),
            "median_ms": round(statistics.median(times), 3),
            "p95_ms": round(sorted(times)[ceil(rounds * 0.95) - 1], 3)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=11)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 100:
        parser.error("--rounds must be between 1 and 100")
    rows = [measure(*fixture, args.rounds) for fixture in cases()]
    print(json.dumps({"offline": True, "rounds": args.rounds, "rows": rows}, indent=2))


if __name__ == "__main__":
    main()
