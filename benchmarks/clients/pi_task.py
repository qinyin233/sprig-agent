"""Pinned Pi SDK loop. The parent brokers only approved fixture operations and bounded HTTP."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from http.client import HTTPException
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[1]
WORKER = ROOT / "pi-worker.mjs"
MODULES = ROOT / "node/node_modules"
VERSION = "1.0.0"
TOOLS = frozenset({"read", "edit", "write", "find", "ls", "grep", "run_check"})
PIPE_CAP = 4 * 1024 * 1024
spec = importlib.util.spec_from_file_location("pi_bench", REPO / "scripts/benchmark-tasks.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)

from probe_child import environment
from request_pacing import RequestPacer
from sprig_agent.cli import approve
from sprig_agent.config import Config, redact
from sprig_agent.provider import MAX_RESPONSE, Provider
from sprig_agent.tools import MAX_FILE, ToolError, Tools
from sprig_agent.transport import IOBudget


class Stop(Exception):
    """A fixed reason code, never a raw child error or provider response."""


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def installation():
    node = shutil.which("node")
    sdk = MODULES / "@earendil-works/pi-coding-agent"
    lock = ROOT / "node/package-lock.json"
    name = "node_modules/@earendil-works/pi-coding-agent"
    try:
        pinned = json.loads(lock.read_bytes())["packages"][name]
        installed = json.loads((MODULES / ".package-lock.json").read_bytes())["packages"][name]
        package = json.loads((sdk / "package.json").read_bytes())
        if not (node and package["name"] == "@earendil-works/pi-coding-agent"
                and installed["version"] == pinned["version"] == package["version"] == VERSION
                and installed["integrity"] == pinned["integrity"]):
            raise ValueError("unexpected comparison version")
    except (OSError, TypeError, ValueError, KeyError):
        raise ValueError("install the locked comparison SDK first")
    hashes = {"package_lock": digest(lock), "sdk_entry": digest(sdk / "dist/index.js"), "worker": digest(WORKER)}
    return node, sdk, hashes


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

    def _completion(self, message):
        cfg = self.config
        if len(self.requests) >= cfg.max_steps:
            raise Stop("step_limit")
        payload = json.loads(message["body"])
        if (set(payload) != {"messages", "model", "stream", "max_tokens", "tools"}
                or payload["model"] != cfg.model or payload["stream"] is not True
                or payload["max_tokens"] != cfg.max_tokens
                or len(payload["tools"]) != len(TOOLS)
                or {t["function"]["name"] for t in payload["tools"]} != TOOLS):
            raise Stop("unexpected_payload")
        system = payload["messages"][0]
        if system["role"] != "system" or not isinstance(system["content"], str):
            raise Stop("unexpected_prompt")
        # The SDK embeds the absolute path of its own manual in the system prompt.
        for location in (str(self.sdk), self.sdk.as_posix()):
            system["content"] = system["content"].replace(location, "/pi-sdk")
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
        result = self.tools.execute("edit_file", {"path": path, "old": before, "new": text})
        if result.get("approved") is not True or result.get("changed") is not True:
            raise ValueError
        self.last_check = None
        self.versions.pop(path, None)
        return True

    def dispatch(self, message):
        if not self.intact():
            raise Stop("verifier_modified")
        op = message["operation"]
        if op == "ready" and self.started is None:
            self.started = time.perf_counter()
            return True
        if self.started is None:
            raise Stop("worker_error")
        if op == "completion":
            return self._completion(message)
        if op == "done":
            counts = message["counts"]
            if set(counts) != TOOLS or any(type(n) is not int or not 0 <= n <= 10000 for n in counts.values()):
                raise Stop("worker_error")
            self.counts = counts
            raise Stop("provider_error" if message.get("failed") is not False else "session_ended")
        if not self.requests or op not in {"read", "write", "grep", "run_check"}:
            raise Stop("worker_error")
        if len(self.operations) >= self.config.max_steps * 64:
            raise Stop("operation_limit")
        record = {"name": op, "success": False}
        self.operations.append(record)
        if op in {"read", "write"}:
            result = self._file(message)
        elif op == "grep":
            args = dict(message["args"])
            if set(args) - {"pattern", "path", "limit", "literal", "context", "ignoreCase", "glob"}:
                raise ValueError
            args["ignore_case"] = args.pop("ignoreCase", False)
            data = self.tools.execute("grep", args)
            data.pop("match_reads", None)
            result = json.dumps(data, ensure_ascii=False)
        else:
            # The worker never supplies a command, shell, environment or verifier path.
            data = self.tools.execute("run_check", {"index": 1})
            self.last_check = (data.get("approved") is True and type(data.get("returncode")) is int
                               and data["returncode"] == 0
                               and not any(data.get(key) for key in ("timed_out", "output_limited", "output_truncated",
                                                                     "error", "outcome")))
            result = json.dumps({k: data[k] for k in ("approved", "returncode", "output", "timed_out", "error")
                                 if k in data}, ensure_ascii=False)
        if not self.intact():
            raise Stop("verifier_modified")
        record["success"] = True
        return result


def run_worker(broker, node, private, task):
    env = environment(private, os.environ)
    env.update(PI_SKIP_VERSION_CHECK="1", PI_OFFLINE="1", TEMP=str(private), TMP=str(private), TMPDIR=str(private))
    argv = [node, "--permission", "--allow-fs-read=" + str(private), "--allow-fs-write=" + str(private),
            "--allow-fs-read=" + str(MODULES), "--allow-fs-read=" + str(WORKER),
            str(WORKER), str(broker.sdk / "dist/index.js")]
    with (ThreadPoolExecutor(max_workers=1) as pipe,
          subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           cwd=private, env=env) as child):
        try:
            sequence = 0
            while True:
                line = pipe.submit(child.stdout.readline, PIPE_CAP + 1).result(timeout=60)
                if not line or len(line) > PIPE_CAP:
                    raise Stop("worker_error")
                message = json.loads(line)
                sequence += 1
                if message.get("operation") == "done":
                    child.stdin.close()
                    if child.wait(timeout=10) != 0:
                        raise Stop("worker_error")
                    broker.dispatch(message)
                if message.get("id") != sequence:
                    raise Stop("worker_error")
                reply = {"id": sequence}
                if sequence == 1:
                    if message.get("operation") != "start":
                        raise Stop("worker_error")
                    reply["result"] = {"task": task, "model": broker.config.model, "paths": sorted(broker.paths),
                                       "maxTokens": broker.config.max_tokens}
                else:
                    try:
                        reply["result"] = broker.dispatch(message)
                    except (ValueError, ToolError, OSError):
                        if message["operation"] == "completion":
                            raise Stop("unexpected_payload") from None
                        reply["error"] = True
                data = (json.dumps(reply, ensure_ascii=False) + "\n").encode()
                if len(data) > PIPE_CAP:
                    raise Stop("worker_limit")
                pipe.submit(child.stdin.write, data).result(timeout=60)
                pipe.submit(child.stdin.flush).result(timeout=60)
        finally:
            # A pipe timeout or Ctrl+C must also interrupt the blocking IO worker.
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)


def run_case(case, options, *, case_adapter, request_interval=0, confirm=approve, post_check=None, emit=None):
    if (case.get("history_reads") or options.get("check_before_task") or options.get("thinking")
            or options.get("wire_api", "chat_completions") != "chat_completions"):
        raise ValueError("unsupported Pi benchmark options")
    pacer = RequestPacer(request_interval)
    node, sdk, hashes = installation()
    hashes.update(driver=digest(Path(__file__)), environment=digest(ROOT / "probe_child.py"))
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
                return (verifier_intact() and hashes["worker"] == digest(WORKER)
                        and hashes["driver"] == digest(Path(__file__))
                        and hashes["sdk_entry"] == digest(sdk / "dist/index.js")
                        and hashes["environment"] == digest(ROOT / "probe_child.py"))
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
            broker = Broker(config, tools, paths, pacer, intact, sdk)
            start = time.perf_counter()
            try:
                run_worker(broker, node, private, case["task"])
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
            "schema": 1, "client": "pi", "version": VERSION,
            "scope": "one Pi SDK run with brokered file operations, RE2 grep, fixed check and no shell",
            "case": case["id"], "category": case["category"], "language": case["language"],
            "fixture_sha256": bench.suite.digest(files), "verifier_sha256": signature, "verifier_intact": valid,
            "task_sha256": hashlib.sha256(case["task"].encode()).hexdigest(),
            "initial_history_sha256": hashlib.sha256(b"null").hexdigest(), "synthetic_history": False,
            "driver_sha256": hashes["driver"], "pi_entry_sha256": hashes, "repository_task": case_adapter.metadata,
            "python": platform.python_version(), "platform": platform.platform(),
            "generation_options": config.generation_options(), "max_steps": config.max_steps,
            "max_context_bytes": config.max_context_bytes, "wire_api": config.wire_api, "stream": True,
            "model": config.model, "base_url": config.base_url, "request_usage": False,
            "request_timeout_seconds": config.request_timeout or config.timeout,
            "request_deadline_seconds": config.request_deadline, "command_timeout_seconds": config.timeout,
            "outcome": outcome if valid else "verifier_modified",
            "acceptance_passed": valid and outcome == "session_ended" and broker.last_check is True,
            "client_check_passed": broker.last_check, "startup_ms": round(((broker.started or start) - start) * 1000, 3),
            "elapsed_ms": round(elapsed, 3), "active_ms": round(max(0, elapsed - approvals["wait_ms"]), 3),
            "approvals": {**approvals, "wait_ms": round(approvals["wait_ms"], 3)},
            "tools": broker.counts, "operations": broker.operations, "request_pacing": pacer.report(),
            "requests": {"attempts": len(broker.requests),
                         "request_bytes": sum(m["request_bytes"] for m in broker.requests),
                         "elapsed_ms": round(sum(m["elapsed_ms"] for m in broker.requests), 3),
                         "measurements": broker.requests},
        }
        if post_check is not None:
            bench.independent_check(report, config, argv, intact, fresh, post_check,
                                    eligible=outcome in {"session_ended", "step_limit", "provider_error", "request_budget"})
        return redact(report, config.secrets)
