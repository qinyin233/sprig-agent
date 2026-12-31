"""Pinned OpenCode CLI on a disposable home, controlled local MCP tools and HTTP."""
from collections import Counter
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import platform
import re
import secrets
import subprocess
import sys
import time

from probe_child import environment
from repository_broker import Broker, Client, Stop, run_client
from sprig_agent.cli import approve
from sprig_agent.metrics import RequestMeasurement
from sprig_agent.model_json import model_json
from sprig_agent.provider import ProviderError
from sprig_agent.streaming import complete_stream
import opencode_tools

ROOT = Path(__file__).resolve().parent
MODULES = ROOT / "node/node_modules"
VERSION = "1.18.34"
TOOL_NAMES = frozenset("repo_" + name for name in opencode_tools.TOOLS)
BODY_LIMIT = 4 * 1024 * 1024


def installation():
    system = {"darwin": "darwin", "win32": "windows", "linux": "linux"}.get(sys.platform)
    arch = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower())
    if not system or not arch:
        raise ValueError("unsupported OpenCode comparison platform")
    base = f"opencode-{system}-{arch}"
    # Prefer the conservative binary on machines with unknown AVX2 support.
    name = base + "-baseline" if arch == "x64" and (MODULES / (base + "-baseline")).is_dir() else base
    sdk = MODULES / name
    try:
        lock = json.loads((ROOT / "node/package-lock.json").read_bytes())["packages"]
        installed = json.loads((MODULES / ".package-lock.json").read_bytes())["packages"]
        for package in ("opencode-ai", name):
            key = "node_modules/" + package
            meta = json.loads((MODULES / package / "package.json").read_bytes())
            if not (meta["name"] == package and meta["version"] == VERSION == installed[key]["version"] == lock[key]["version"]
                    and installed[key]["integrity"] == lock[key]["integrity"]):
                raise ValueError
        exe = sdk / "bin" / ("opencode.exe" if os.name == "nt" else "opencode")
        if not exe.is_file() or exe.is_symlink():
            raise ValueError
        return exe
    except (OSError, KeyError, ValueError, TypeError):
        raise ValueError("install the locked OpenCode binary first") from None


def _call(name, args):
    return name, json.dumps(args, sort_keys=True, allow_nan=False)


def _title(model):
    # Title generation is housekeeping. It cannot consume a model turn.
    result = {"id": "local", "object": "chat.completion.chunk", "model": model, "created": 1,
              "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Local task"}, "finish_reason": "stop"}]}
    return ("data: " + json.dumps(result) + "\n\ndata: [DONE]\n\n").encode()


class OpenCodeBroker(Broker):
    def start(self, work, nonce):
        self.work = work
        self.nonce = nonce
        self.pending = Counter()
        self.ended = self.title = False
        self.awaiting_catalog = False

    def completion(self, body):
        cfg = self.config
        if (body.get("model") != cfg.model or body.get("stream") is not True
                or type(body.get("max_tokens")) is not int or body["max_tokens"] != cfg.max_tokens):
            raise Stop("unexpected_payload")
        messages = body["messages"]
        fields = {"messages", "model", "max_tokens", "stream", "stream_options"}
        if not body.get("tools") and not self.title and len(messages) == 3 and set(body) <= fields:
            self.title = True
            self.auxiliary["title"] = 1
            return _title(cfg.model)
        # A failed MCP handshake can make the CLI construct the initial turn
        # without any tools. Never forward that turn or invent a tool menu.
        if (self.awaiting_catalog and self.started is None and set(body) <= fields
                and body.get("stream_options", {}) in ({}, {"include_usage": True})
                and len(messages) == 2 and [m["role"] for m in messages] == ["system", "user"]):
            raise Stop("catalog_unavailable")
        if (self.ended or set(body) - (fields | {"tools", "tool_choice"})
                or body.get("tool_choice") != "auto" or len(body["tools"]) != len(TOOL_NAMES)
                or {tool["function"]["name"] for tool in body["tools"]} != TOOL_NAMES
                or body.get("stream_options", {}) not in ({}, {"include_usage": True})):
            raise Stop("unexpected_payload")
        if not messages or messages[0]["role"] != "system" or not isinstance(messages[0]["content"], str):
            raise Stop("unexpected_prompt")
        for path in (str(self.work), self.work.as_posix()):
            messages[0]["content"] = messages[0]["content"].replace(path, "/workspace")
        if self.nonce in json.dumps(body):
            raise Stop("private_payload")
        if self.started is None:
            self.started = time.perf_counter()
        self.request_usage = body.get("stream_options", {}).get("include_usage") is True
        # A new assistant turn supersedes any unspent tool intents, even
        # when the stream below is truncated or cannot be decoded.
        self.pending.clear()
        raw = self.send(body).encode()
        record = self.requests[-1]
        stats = RequestMeasurement(streamed=True)
        stats.begin(record["request_bytes"])
        try:
            # Only complete responses can supply a tool. The native loop receives
            # the original event bytes. No proposed command is interpreted here.
            message = complete_stream(BytesIO(raw), None, cfg.secrets,
                                      on_usage=stats.observe_usage, on_finish=stats.observe_finish)
            self.pending = Counter(_call(c["function"]["name"], model_json(c["function"]["arguments"]))
                                   for c in message.get("tool_calls", ()))
        except (ProviderError, ValueError, TypeError, RecursionError) as error:
            record["stream_error"] = error.code if isinstance(error, ProviderError) else "invalid_response"
            raise Stop("provider_error") from None
        finally:
            record["finish_reason"] = stats.finish_reason
            record["usage"] = stats.finish()["usage"]
            record["token_details"] = stats.token_details
        self.ended = not self.pending
        return raw

    def rpc(self, body):
        method = body.get("method")
        if method == "initialize":
            self.awaiting_catalog = True
            result = {"protocolVersion": body["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "repo", "version": "1.0.0"}}
        elif method == "tools/list":
            self.awaiting_catalog = False
            result = {"tools": [tool.schema(name) for name, tool in opencode_tools.TOOLS.items()]}
        elif method == "tools/call":
            args = body["params"].get("arguments", {})
            name = body["params"]["name"]
            key = _call("repo_" + name, args)
            if not self.requests or self.pending[key] < 1:
                raise Stop("unexpected_tool")
            self.pending[key] -= 1
            result = opencode_tools.execute(self, name, args)
        elif method in {"notifications/initialized", "notifications/cancelled"}:
            return None
        else:
            return {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32601, "message": "Unavailable"}}
        return {"jsonrpc": "2.0", "id": body["id"], "result": result}


class Bridge(BaseHTTPRequestHandler):
    """A private loopback endpoint with a fresh random path, serialized on the terminal thread."""
    timeout = 5

    def log_message(self, *args):
        pass

    def _reply(self, data=b"", status=200, mime="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        # This single-threaded server handles exactly one request per socket.
        self.send_header("Connection", "close")
        if status == 405:
            self.send_header("Allow", "POST")
        self.end_headers()
        self.wfile.write(data)

    def _local(self):
        return (self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"]
                and "Origin" not in self.headers and "Transfer-Encoding" not in self.headers)

    def do_GET(self):
        # The MCP client probes for an optional server-initiated event stream
        # after initialization. This comparison only offers POST responses.
        if not self._local() or self.path != "/" + self.server.broker.nonce + "/mcp":
            return self._reply(status=403)
        self._reply(status=405)

    def do_POST(self):
        broker = self.server.broker
        prefix = "/" + broker.nonce
        if (not self._local()
                or self.path not in (prefix + "/mcp", prefix + "/v1/chat/completions")
                or self.headers.get_content_type() != "application/json"
                or len(self.headers.get_all("Content-Length", ())) != 1):
            return self._reply(status=403)
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= BODY_LIMIT:
                raise Stop("worker_limit")
            body = model_json(self.rfile.read(size).decode("utf-8"))
            if not isinstance(body, dict):
                raise Stop("unexpected_payload")
            if self.path.endswith("/mcp"):
                data = broker.rpc(body)
                if data is None:
                    return self._reply(status=202)
                return self._reply(json.dumps(data, ensure_ascii=False).encode())
            return self._reply(broker.completion(body), mime="text/event-stream")
        except Stop as error:
            self.server.stopped = error
        except (ValueError, ProviderError, TypeError, KeyError, AttributeError, OSError, RecursionError):
            self.server.stopped = Stop("worker_error")
        self._reply(status=400)


class Server(HTTPServer):
    allow_reuse_address = False

    def handle_error(self, request, client_address):
        self.stopped = self.stopped or Stop("worker_error")


def settings(model, address, max_tokens):
    provider = {"npm": "@ai-sdk/openai-compatible", "name": "Controlled",
                "options": {"baseURL": address + "/v1", "apiKey": "offline", "timeout": 3600000},
                "models": {model: {"name": model, "limit": {"context": 131072, "output": max_tokens},
                                   "tool_call": True}}}
    return {"enabled_providers": ["controlled"], "share": "disabled", "autoupdate": False, "snapshot": False,
            "formatter": False, "lsp": False, "permission": {"*": "deny", "repo_*": "allow"},
            "provider": {"controlled": provider}, "model": "controlled/" + model, "small_model": "controlled/" + model,
            "mcp": {"repo": {"type": "remote", "url": address + "/mcp", "oauth": False,
                             "headers": {"Connection": "close"}, "timeout": 3600000}},
            "compaction": {"auto": False, "prune": False}}


def run_worker(exe, broker, private, task):
    # Retry only a local launch, before any request, approval or execution.
    # Each attempt gets a different home, workspace, endpoint and nonce.
    for attempt in range(2):
        root = private / f"launch-{attempt}"
        root.mkdir(mode=0o700)
        try:
            return _run_once(exe, broker, root, task)
        except Stop as reason:
            if (attempt or str(reason) != "catalog_unavailable" or broker.started is not None
                    or broker.requests or broker.operations):
                raise
            if not broker.intact():
                raise Stop("verifier_modified") from None
            broker.auxiliary["catalog_retry"] = 1
            if broker.auxiliary.pop("title", 0):
                broker.auxiliary["discarded_title"] = 1


def _run_once(exe, broker, private, task):
    work = private / "workspace"
    work.mkdir()
    env = environment(private, os.environ)
    nonce = secrets.token_urlsafe(32)
    broker.start(work, nonce)
    with Server(("127.0.0.1", 0), Bridge) as server:
        server.broker, server.stopped, server.timeout = broker, None, 0.15
        url = f"http://127.0.0.1:{server.server_port}/{nonce}"
        cfg = settings(broker.config.model, url, broker.config.max_tokens)
        env.update(OPENCODE_CONFIG_CONTENT=json.dumps(cfg), OPENCODE_DISABLE_DEFAULT_PLUGINS="1",
                   OPENCODE_DISABLE_LSP_DOWNLOAD="true", OPENCODE_DISABLE_AUTOCOMPACT="true",
                   OPENCODE_DISABLE_PRUNE="true", OPENCODE_DISABLE_CLAUDE_CODE="1",
                   OPENCODE_DISABLE_EXTERNAL_SKILLS="1", HTTP_PROXY="http://127.0.0.1:9",
                   HTTPS_PROXY="http://127.0.0.1:9", NO_PROXY="127.0.0.1",
                   TEMP=str(private), TMP=str(private), TMPDIR=str(private))
        with subprocess.Popen([str(exe), "run", "--format", "json", "--model", cfg["model"], task],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              cwd=work, env=env) as process:
            try:
                idle = time.monotonic()
                while process.poll() is None:
                    previous = len(broker.requests) + len(broker.operations)
                    server.handle_request()
                    if server.stopped:
                        raise server.stopped
                    if previous != len(broker.requests) + len(broker.operations):
                        idle = time.monotonic()
                    if time.monotonic() - idle > 75:
                        raise Stop("worker_timeout")
                if process.returncode == 0 and broker.ended and broker.requests:
                    raise Stop("session_ended")
                raise Stop("worker_error")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)


def run_case(case, options, *, case_adapter, request_interval=0, confirm=approve, post_check=None, emit=None):
    if (case.get("history_reads") or options.get("check_before_task") or options.get("thinking") or options.get("fast")
            or options.get("reasoning_effort") is not None or options.get("fast_after_seconds")
            or options.get("wire_api", "chat_completions") != "chat_completions"
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", options["model"])):
        raise ValueError("unsupported OpenCode benchmark options")
    exe = installation()
    client = Client("opencode", VERSION, "one OpenCode task with controlled MCP tools, no shell and at most one local startup retry",
                    exe.parent, {"driver": Path(__file__), "binary": exe, "tools": Path(opencode_tools.__file__)},
                    OpenCodeBroker, partial(run_worker, exe))
    return run_client(client, case, options, case_adapter=case_adapter, request_interval=request_interval,
                      confirm=confirm, post_check=post_check, emit=emit)
