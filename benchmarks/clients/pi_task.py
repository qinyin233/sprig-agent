"""Pinned Pi SDK loop. The parent brokers only approved fixture operations and bounded HTTP."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from probe_child import environment
from repository_broker import Broker, Client, Stop, run_client
from sprig_agent.cli import approve
from sprig_agent.tools import ToolError

ROOT = Path(__file__).resolve().parent
WORKER = ROOT / "pi-worker.mjs"
MODULES = ROOT / "node/node_modules"
VERSION = "1.0.0"
TOOLS = frozenset({"read", "edit", "write", "find", "ls", "grep", "run_check"})
PIPE_CAP = 4 * 1024 * 1024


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
    return node, sdk


class PiBroker(Broker):
    def _completion(self, message):
        cfg = self.config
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
        return self.send(payload)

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
            result = self.run_check()
        if not self.intact():
            raise Stop("verifier_modified")
        record["success"] = True
        return result


def run_worker(node, broker, private, task):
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
    if (case.get("history_reads") or options.get("check_before_task") or options.get("thinking") or options.get("fast")
            or options.get("reasoning_effort") is not None or options.get("fast_after_seconds")
            or options.get("wire_api", "chat_completions") != "chat_completions"):
        raise ValueError("unsupported Pi benchmark options")
    node, sdk = installation()
    client = Client("pi", VERSION, "one Pi SDK run with brokered file operations, RE2 grep, fixed check and no shell",
                    sdk, {"driver": Path(__file__), "sdk_entry": sdk / "dist/index.js", "worker": WORKER},
                    PiBroker, partial(run_worker, node))
    return run_client(client, case, options, case_adapter=case_adapter, request_interval=request_interval,
                      confirm=confirm, post_check=post_check, emit=emit)
