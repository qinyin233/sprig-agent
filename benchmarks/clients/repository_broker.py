"""Shared, disposable repository comparison, measured HTTP and fresh action approval."""

from contextlib import closing
from dataclasses import dataclass
import hashlib
from http.client import HTTPException
import importlib.util
import io
import json
from pathlib import Path
import platform
import subprocess
import time
from typing import Callable
import urllib.request

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
spec = importlib.util.spec_from_file_location("client_bench", REPO / "scripts/benchmark-tasks.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)

from request_pacing import RequestPacer
from sprig_agent.cli import approve
from sprig_agent.config import Config, redact
from sprig_agent.provider import MAX_RESPONSE, Provider
from sprig_agent.tools import MAX_FILE, ToolError, Tools
from sprig_agent.transport import IOBudget


@dataclass(frozen=True)
class Client:
    name: str
    version: str
    scope: str
    sdk: Path
    artifacts: dict
    broker: type
    run: Callable


class Stop(Exception):
    """A fixed reason code, never a raw child error or provider response."""


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


class Broker:
    def __init__(self, config, tools, paths, pacer, intact, sdk):
        self.config = config
        self.tools = tools
        self.paths = frozenset(paths)
        self.intact = intact
        self.pacer = pacer
        self.sdk = sdk
        self.provider = Provider(config)
        self.requests = []
        self.operations = []
        self.versions = {}
        self.last_check = None
        self.started = None
        self.counts = {}
        self.request_usage = False
        self.auxiliary = {}

    def send(self, payload):
        cfg = self.config
        if not self.intact():
            raise Stop("verifier_modified")
        if len(self.requests) >= cfg.max_steps:
            raise Stop("step_limit")
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        body = text.encode("utf-8")
        if len(body) > cfg.max_context_bytes:
            raise Stop("request_budget")
        normalized = text.replace("\\\\", "/").casefold()
        if (redact(text, cfg.secrets) != text or
                any(p.as_posix().casefold() in normalized for p in (self.sdk, cfg.workdir.parent, REPO))):
            raise Stop("private_payload")
        self.pacer.wait()
        measurement = {"request_bytes": len(body), "success": False}
        self.requests.append(measurement)
        start = time.perf_counter()
        try:
            request = urllib.request.Request(cfg.base_url + "/chat/completions", body,
                                             self.provider._headers(stream=True))
            request._sprig_io_budget = IOBudget(cfg.request_timeout or cfg.timeout, cfg.request_deadline)
            with self.provider.opener.open(request, timeout=cfg.request_timeout or cfg.timeout) as response:
                raw = response.read(MAX_RESPONSE + 1)
                if (response.status != 200 or len(raw) > MAX_RESPONSE
                        or response.headers.get_content_type() != "text/event-stream"):
                    raise Stop("provider_error")
            decoded = raw.decode("utf-8")
            if redact(decoded, cfg.secrets) != decoded:
                raise Stop("private_response")
            measurement.update(success=True, response_bytes=len(raw))
            return decoded
        except (OSError, UnicodeError, HTTPException):
            raise Stop("provider_error") from None
        finally:
            measurement["elapsed_ms"] = round((time.perf_counter() - start) * 1000, 3)

    def _file(self, message):
        path = message["path"]
        if path not in self.paths or not self.config.tool_enabled("read_file"):
            raise ValueError
        raw, before = self.tools._read_validated(path, scan_limit=MAX_FILE)
        self.tools._parts(path)
        if any(value in before for value in self.config.secrets):
            raise ValueError
        if message["operation"] == "read":
            self.versions[path] = hashlib.sha256(raw).digest()
            return before
        writable = ((path.startswith(("src/click/", "src/flask/")) and path.endswith(".py"))
                    or (path == "index.js" or path.startswith("lib/") and path.endswith(".js")))
        text = message["text"]
        if (not writable or not isinstance(text, str) or len(text.encode()) > MAX_FILE
                or any(value in text for value in self.config.secrets)
                or (path in self.versions and self.versions[path] != hashlib.sha256(raw).digest())):
            raise ValueError
        # The downstream source tool takes a second snapshot. A full-text
        # substring match alone could still match after an external append.
        marker = "\ufeff" if before.startswith("\ufeff") else ""
        if marker and not text.startswith(marker):
            text = marker + text
        lines = sum(1 for _ in io.StringIO(before.removeprefix(marker), newline=""))
        result = self.tools.execute("edit_file", {"path": path, "sha256": hashlib.sha256(raw).hexdigest(),
                                                 "line_edits": [{"start_line": 1, "end_line": lines,
                                                                 "new": text.removeprefix(marker)}]})
        if result.get("approved") is not True or result.get("changed") is not True:
            raise ValueError
        self.last_check = None
        # Only the exact approved postimage can anchor a follow-up operation.
        # Never learn a version by re-reading a potentially changed file.
        self.versions[path] = hashlib.sha256(text.encode()).digest()
        return True

    def run_check(self):
        data = self.tools.execute("run_check", {"index": 1})
        self.last_check = (data.get("approved") is True and type(data.get("returncode")) is int
                           and data["returncode"] == 0
                           and not any(data.get(key) for key in ("timed_out", "output_limited", "output_truncated",
                                                                  "error", "outcome")))
        return json.dumps({k: data[k] for k in ("approved", "returncode", "output", "timed_out", "error")
                           if k in data}, ensure_ascii=False)


def run_client(client, case, options, *, case_adapter, request_interval=0, confirm=approve,
               post_check=None, emit=None):
    pacer = RequestPacer(request_interval)
    artifacts = {**client.artifacts, "environment": ROOT / "probe_child.py", "broker": Path(__file__),
                 "package_lock": ROOT / "node/package-lock.json"}
    hashes = {name: digest(path) for name, path in artifacts.items()}
    approvals = {"requests": 0, "accepted": 0, "rejected": 0, "wait_ms": 0.0}
    files = case_adapter.files
    with bench.disposable() as parent:
        workspace, private = parent / "workspace", parent / "private"
        workspace.mkdir()
        private.mkdir()
        bench.suite.seed(workspace, files)
        argv, signature, verifier_intact = case_adapter.bundle(parent, case)
        config = Config(workspace, checks=(argv,), **(options | {"stream": True, "retry_attempts": 0,
                         "max_tokens": options.get("max_tokens") or 4096, "command_output_limit": 16000}))

        def intact():
            try:
                return verifier_intact() and all(digest(file) == hashes[key] for key, file in artifacts.items())
            except OSError:
                return False

        def fresh(description):
            if not intact():
                return False
            start = time.perf_counter()
            approvals["requests"] += 1
            try:
                accepted = confirm(redact(description, config.secrets)) is True
            finally:
                approvals["wait_ms"] += (time.perf_counter() - start) * 1000
            approvals["accepted" if accepted else "rejected"] += 1
            return accepted and intact()

        if not intact():
            raise ValueError("unavailable comparison fixture")
        with closing(Tools(config, fresh)) as tools:
            paths = []
            for path in files:
                try:
                    tools._parts(path)
                except ToolError:
                    continue
                if redact(path, config.secrets) == path:
                    paths.append(path)
            broker = client.broker(config, tools, paths, pacer, intact, client.sdk)
            start = time.perf_counter()
            try:
                client.run(broker, private, case["task"])
                outcome = "worker_error"
            except Stop as reason:
                outcome = str(reason)
            except KeyboardInterrupt:
                outcome = "cancelled"
            except (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError,
                    RecursionError, subprocess.SubprocessError):
                outcome = "worker_error"
            end = time.perf_counter()
        elapsed = (end - (broker.started or start)) * 1000
        valid = intact()
        report = {
            "schema": 1, "client": client.name, "version": client.version,
            "scope": client.scope,
            "case": case["id"], "category": case["category"], "language": case["language"],
            "fixture_sha256": bench.suite.digest(files), "verifier_sha256": signature, "verifier_intact": valid,
            "task_sha256": hashlib.sha256(case["task"].encode()).hexdigest(),
            "initial_history_sha256": hashlib.sha256(b"null").hexdigest(), "synthetic_history": False,
            "driver_sha256": hashes["driver"], client.name + "_entry_sha256": hashes, "repository_task": case_adapter.metadata,
            "python": platform.python_version(), "platform": platform.platform(),
            "generation_options": config.generation_options(), "max_steps": config.max_steps,
            "max_context_bytes": config.max_context_bytes, "wire_api": config.wire_api, "stream": True,
            "model": config.model, "base_url": config.base_url, "request_usage": broker.request_usage,
            "request_timeout_seconds": config.request_timeout or config.timeout,
            "request_deadline_seconds": config.request_deadline, "command_timeout_seconds": config.timeout,
            "outcome": outcome if valid else "verifier_modified",
            "acceptance_passed": valid and outcome == "session_ended" and broker.last_check is True,
            "client_check_passed": broker.last_check, "startup_ms": round(((broker.started or start) - start) * 1000, 3),
            "elapsed_ms": round(elapsed, 3), "active_ms": round(max(0, elapsed - approvals["wait_ms"]), 3),
            "approvals": {**approvals, "wait_ms": round(approvals["wait_ms"], 3)},
            "tools": broker.counts, "operations": broker.operations, "request_pacing": pacer.report(),
            "local_only": broker.auxiliary,
            "requests": {"attempts": len(broker.requests),
                         "request_bytes": sum(m["request_bytes"] for m in broker.requests),
                         "elapsed_ms": round(sum(m["elapsed_ms"] for m in broker.requests), 3),
                         "measurements": broker.requests},
        }
        if post_check is not None:
            bench.independent_check(report, config, argv, intact, fresh, post_check,
                                    eligible=outcome in {"session_ended", "step_limit", "provider_error", "request_budget"})
        return redact(report, config.secrets)
