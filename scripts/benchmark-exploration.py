"""Compare serial and concurrent investigation scheduling with a fixed-delay loopback server."""

from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools

DELAY = 0.15
SAMPLES = 5


def reply(calls=(), text=None):
    message = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = [{"type": "function", "id": key, "function": {
            "name": name, "arguments": json.dumps(arguments)}} for key, name, arguments in calls]
    return json.dumps({"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}],
                       "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12}}).encode()


@contextmanager
def loopback():
    lock = threading.Lock()
    stats = dict(calls=0, active=0, peak=0, bodies=0)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            child = b"Approved directory:" in data
            with lock:
                stats["calls"] += 1
                stats["bodies"] += len(data)
                if child:
                    stats["active"] += 1
                    stats["peak"] = max(stats["peak"], stats["active"])
            if child:
                time.sleep(DELAY)
                name = "alpha" if b"Check alpha" in data else "beta"
                if json.loads(data).get("tools"):
                    body = reply([("read", "read_file", {"path": name + "/file.txt"})])
                elif (name + "_marker").encode() in data:
                    body = reply(text=name + "/file.txt:1 inspected")
                else:
                    self.send_error(400)
                    return
                with lock:
                    stats["active"] -= 1
            elif stats["calls"] == 1:
                body = reply([(name, "explore", {"task": "Check " + name, "path": name, "requests": 2})
                              for name in ("alpha", "beta")])
            else:
                body = reply(text="Finished")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", stats
        finally:
            server.shutdown()
            worker.join()


def measure(root, serial):
    with loopback() as (base_url, stats):
        cfg = Config(root, "loopback", base_url=base_url, proxy="direct", stream=False, read_only=True,
                     explore_enabled=True, explore_parallelism=2, max_steps=2, max_session_requests=6,
                     stop_after_session_tokens=1000 if serial else None)
        offered = []

        def approve(text):
            # Only the fixed, read-only loopback fixtures above can be exercised.
            expected = ('EXPLORE "alpha"', 'EXPLORE "beta"')
            if (len(offered) >= 2 or not text.startswith(expected[len(offered)]) or base_url not in text
                    or "Up to 2 extra" not in text):
                raise RuntimeError("unexpected approval")
            offered.append(True)
            return True

        with closing(Tools(cfg, approve)) as tools:
            agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
            start = time.perf_counter()
            history, done = agent.run("Review both directories.")
            elapsed = (time.perf_counter() - start) * 1000
            usage = agent.usage_ledger.report()
    reports = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
    if (not done or len(offered) != 2 or usage["attempts"] != stats["calls"] or stats["calls"] != 6
            or usage["request_bytes"] != stats["bodies"] or usage["pending_request"]
            or [r.get("findings") for r in reports] != [f"{name}/file.txt:1 inspected" for name in ("alpha", "beta")]):
        raise RuntimeError("incomplete or inconsistent loopback run")
    return {"elapsed_ms": round(elapsed, 2), "peak": stats["peak"], "request_bytes": stats["bodies"]}


def main():
    rows = {"serial": [], "parallel": []}
    with tempfile.TemporaryDirectory(prefix="sprig-explore-") as folder:
        root = Path(folder).resolve()
        for name in ("alpha", "beta"):
            (root / name).mkdir()
            (root / name / "file.txt").write_bytes((name + "_marker\n").encode())
        for i in range(SAMPLES):
            for mode in (reversed(rows) if i % 2 else rows):
                rows[mode].append(measure(root, mode == "serial"))
    medians = {k: statistics.median(item["elapsed_ms"] for item in v) for k, v in rows.items()}
    print(json.dumps({"loopback": True, "child_delay_ms": DELAY * 1000, "medians_ms": medians, "trials": rows}, indent=2))


if __name__ == "__main__":
    main()
