"""Diagnostic coding tasks. Live runs retain fresh approvals; no auto-approve flag."""

import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "benchmarks" / "coding"))
sys.path.insert(0, str(REPO / "benchmarks" / "clients"))

import suite
from sprig_agent.agent import Agent
from sprig_agent.cli import approve
from sprig_agent.config import REASONING_EFFORTS, Config, environment_api_key, redact, terminal_text
from sprig_agent.edit_batch import EditPreview
from request_pacing import PacedProvider, RequestPacer
from tool_diagnostics import ToolDiagnostics
from sprig_agent.model_json import ARGUMENT_ERRORS
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.policy import command_environment
from sprig_agent.tools import Tools


class _PacedNativeProvider(Provider):
    """Keep the same stream, cancellation and usage hooks as a normal run."""

    def __init__(self, config, pacer):
        super().__init__(config)
        self.pacer = pacer

    def complete(self, *args, **kwargs):
        self.pacer.wait()
        return super().complete(*args, **kwargs)


def independent_check(report, config, argv, intact, confirm, summarize, *, eligible):
    """Score the candidate separately after the client has settled its task."""
    if not report["verifier_intact"]:
        report["independent_post_check"] = {"status": "verifier_modified"}
        return
    if not eligible:
        report["independent_post_check"] = {"status": report["outcome"]}
        return
    with closing(Tools(config, confirm)) as verifier:
        try:
            result = verifier.execute("run", {"argv": list(argv)})
        except KeyboardInterrupt:
            report["independent_post_check"] = {"status": "cancelled"}
        else:
            report["independent_post_check"] = summarize(result)
    if not intact():
        report.update(verifier_intact=False, outcome="verifier_modified", acceptance_passed=False,
                      independent_post_check={"status": "verifier_modified"})


@contextmanager
def disposable():
    root = Path(tempfile.mkdtemp(prefix="sprig-task-bench-")).resolve()
    original = root.stat()
    try:
        yield root
    finally:
        if root.exists():
            current = root.stat()
            junction = getattr(os.path, "isjunction", lambda _: False)(root)
            if root.resolve() != root or root.is_symlink() or junction or (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                raise ValueError("temporary root changed; preserved instead of deleting it")
            shutil.rmtree(root)  # Verified absolute directory created by this harness.


def bundle(parent, case):
    """Freeze the verifier and Sprig runner outside the candidate workspace."""
    directory = parent / "verification"
    coding = directory / "benchmarks" / "coding"
    coding.mkdir(parents=True)
    (coding / "suite.py").write_bytes(Path(suite.__file__).read_bytes())
    fields = {key: case[key] for key in ("id", "language", "module", "function", "checks")}
    (coding / "cases.json").write_text(json.dumps({"schema": 1, "cases": [fields]}), encoding="utf-8")
    for source in (REPO / "src").rglob("*.py"):
        target = directory / "src" / source.relative_to(REPO / "src")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    protected = {file.relative_to(directory).as_posix(): file.read_bytes()
                 for file in directory.rglob("*") if file.is_file()}
    signature = suite.digest(protected)
    directories = {path.as_posix() for name in protected for path in Path(name).parents if str(path) != "."}

    def intact():
        try:
            found = set()
            for file in directory.rglob("*"):
                if file.is_symlink() or not file.resolve().is_relative_to(directory):
                    return False
                if file.is_file():
                    name = file.relative_to(directory).as_posix()
                    if name not in protected or file.stat().st_size != len(protected[name]):
                        return False
                    with file.open("rb") as reader:
                        if reader.read(len(protected[name]) + 1) != protected[name]:
                            return False
                    found.add(name)
                elif file.relative_to(directory).as_posix() not in directories:
                    return False
            return found == set(protected)
        except (OSError, RuntimeError):
            return False

    return (sys.executable, "-B", str(coding / "suite.py"), case["id"]), signature, intact


def self_test():
    results = []
    for case in suite.cases().values():
        with disposable() as parent:
            root = parent / "workspace"
            root.mkdir()
            suite.seed(root, suite.fixture_files(case))
            baseline = suite.verify(case, root)
            suite.seed(root, suite.fixture_files(case, reference=True))
            reference = suite.verify(case, root)
            results.append({"case": case["id"], "checks": reference["checks"],
                            "baseline_rejected": not baseline["passed"], "reference_passed": reference["passed"]})
    success = all(row["baseline_rejected"] and row["reference_passed"] for row in results)
    return {"scope": "oracle self-test; no model requests or coding-agent score", "success": success, "cases": results}


def prepare(target, case):
    # Never overwrite an existing project. Export only initial source and task.
    target.mkdir(parents=False, exist_ok=False)
    root = target / "workspace"
    root.mkdir()
    files = suite.fixture_files(case)
    suite.seed(root, files)
    history = suite.synthetic_history(case)
    if history:
        (target / "initial-history.json").write_text(json.dumps(history, ensure_ascii=True), encoding="utf-8")
    argv, signature, _ = bundle(target, case)
    return {"case": case["id"], "workspace": str(root.resolve()), "acceptance_argv": list(argv),
            "fixture_sha256": suite.digest(files), "verifier_sha256": signature,
            "synthetic_history": bool(case.get("history_reads")),
            "note": "Prepared inputs only; no model or candidate commands were executed. Synthetic history needs a client-specific adapter and is not directly comparable."}


def run_case(case, config_options, *, provider_factory=Provider, confirm=approve, emit=None, emit_delta=None,
             case_adapter=None, request_interval=0, post_check=None):
    pacer = RequestPacer(request_interval)
    key = config_options.get("api_key", "")
    with disposable() as parent:
        root = parent / "workspace"
        root.mkdir()
        files = case_adapter.files if case_adapter is not None else suite.fixture_files(case)
        suite.seed(root, files)
        argv, signature, intact = (case_adapter.bundle(parent, case) if case_adapter is not None else bundle(parent, case))
        # Preserve the benchmark's declared raw cap across product defaults.
        config = Config(root, checks=(argv,), **({"command_output_limit": config_options.get("max_output", 16000)} | config_options))
        lock_signature = hashlib.sha256((REPO / "uv.lock").read_bytes()).hexdigest()
        driver_signature = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        node_version = None
        # Repository verifiers select their runtime inside the approved command.
        node = shutil.which("node") if case_adapter is None and case["language"] == "javascript" else None
        if node:
            version = subprocess.run([node, "--version"], env=command_environment(config), capture_output=True, timeout=5)
            text = version.stdout.decode("ascii", errors="ignore").strip()
            if version.returncode == 0 and len(text) < 32 and text.startswith("v") and all(part.isdecimal() for part in text[1:].split(".")):
                node_version = text
        provider = (_PacedNativeProvider(config, pacer) if provider_factory is Provider
                    else PacedProvider(provider_factory(config), pacer))
        history = suite.synthetic_history(case)
        approvals = {"requests": 0, "accepted": 0, "rejected": 0, "wait_ms": 0.0}
        tool_records, edit_preflight = [], []
        diagnostics = ToolDiagnostics()

        def fresh_approval(description):
            if not intact():
                return False
            started = time.perf_counter()
            try:
                answer = confirm(redact(description, key)) is True
            finally:
                approvals["wait_ms"] += (time.perf_counter() - started) * 1000
                approvals["requests"] += 1
            approvals["accepted" if answer else "rejected"] += 1
            return answer and intact()

        class MeasuredTools(Tools):
            _inside_patch = False

            def execute(self, name, arguments):
                if not intact():
                    return {"error": "benchmark verifier changed; run is invalid"}
                if self._edit_preview:
                    # Internal snapshots are not JSON/model results. Retain only
                    # timing and readiness; never serialize paths, revisions or rules.
                    started = time.perf_counter()
                    record = {"tool": name, "active_ms": None, "ready": False}
                    try:
                        result = super().execute(name, arguments)
                        if not intact():
                            return {"error": "benchmark verifier changed; run is invalid"}
                        record["ready"] = isinstance(result, EditPreview)
                        return result
                    finally:
                        record["active_ms"] = round((time.perf_counter() - started) * 1000, 3)
                        edit_preflight.append(record)
                if self._inside_patch:
                    # The outer call owns this time and its file counts. Keep
                    # verifying each nested write without double-counting it.
                    result = super().execute(name, arguments)
                    if not intact():
                        return {"error": "benchmark verifier changed; run is invalid"}
                    return result
                started = time.perf_counter()
                before = approvals["wait_ms"]
                self._inside_patch = name == "patch_files"
                try:
                    result = super().execute(name, arguments)
                finally:
                    self._inside_patch = False
                    elapsed = (time.perf_counter() - started) * 1000
                    tool_records.append({"tool": name if name in {"read_file", "list_files", "glob", "search", "grep", "project_map", "edit_file", "edit_lines", "patch_files", "run", "run_check", "update_plan"} else "unknown",
                                         "active_ms": round(max(0, elapsed - (approvals["wait_ms"] - before)), 3),
                                         "result_bytes": None})
                tool_records[-1]["result_bytes"] = len(json.dumps(result, ensure_ascii=True).encode("utf-8"))
                tool_records[-1]["diagnostics"] = diagnostics.record(name, arguments, result)
                if not intact():
                    return {"error": "benchmark verifier changed; run is invalid"}
                return result

        tools = MeasuredTools(config, fresh_approval, review_line_endings=True)
        argument_errors = []

        def record_rejection(event):
            # These model calls never reach MeasuredTools.execute. Keep them
            # separate from dispatched tools and approval counts.
            if event.phase == "tool" and event.outcome == "failed" and event.reason in ARGUMENT_ERRORS:
                argument_errors.append({"step": event.step, "tool": event.tool, "reason": event.reason})

        agent = Agent(config, provider, tools, emit or (lambda _: None), emit_delta=emit_delta,
                      on_request_ready=lambda: diagnostics.begin_request(tools.read_versions.snapshot()),
                      on_event=record_rejection)
        started = time.perf_counter()
        outcome, completed = "stopped", False
        try:
            _, completed = agent.run(case["task"], history)
            outcome = "acceptance_passed" if completed else "not_completed"
        except KeyboardInterrupt:
            outcome = "cancelled"
        except ProviderError:
            outcome = "provider_error"
        except (OSError, ValueError):
            outcome = "local_error"
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            tools.close()
        valid = intact()
        report = {"schema": 1, "scope": "one diagnostic Sprig task; no competitor or overall performance claim",
                  "case": case["id"], "category": case["category"], "language": case["language"],
                  "fixture_sha256": suite.digest(files), "verifier_sha256": signature, "verifier_intact": valid,
                  "task_sha256": hashlib.sha256(case["task"].encode("utf-8")).hexdigest(),
                  "initial_history_sha256": hashlib.sha256(json.dumps(suite.synthetic_history(case), sort_keys=True).encode()).hexdigest(),
                  "uv_lock_sha256": lock_signature,
                  "driver_sha256": driver_signature,
                  "python": platform.python_version(), "platform": platform.platform(),
                  "node": node_version,
                  "request_timeout_seconds": config.request_timeout or config.timeout,
                  "request_deadline_seconds": config.request_deadline, "command_timeout_seconds": config.timeout,
                  "generation_options": config.generation_options(),
                  "fast_after_seconds": config.fast_after_seconds,
                  "fast_if_reasoning": config.fast_if_reasoning,
                  "generation_after_wait": (config.generation_options(fast_request=True)
                                            if config.fast_if_reasoning else None),
                  "fast_after_cutoff": config.fast_after_cutoff,
                  "generation_after_cutoff": (config.generation_options(fast_request=True)
                                               if config.fast_after_cutoff else None),
                  "repair_source_path_count": len(config.repair_source_paths),
                  "check_source_path_count": len(config.check_source_paths),
                  "generation_after_threshold": (config.generation_options(fast_request=True)
                                                 if config.fast_after_seconds else None),
                  "model": config.model, "base_url": config.base_url, "wire_api": config.wire_api, "stream": config.stream,
                  "request_usage": config.request_usage, "max_steps": config.max_steps,
                  "check_before_task": config.check_before_task, "baseline_status": agent.baseline_status,
                  "check_after_edit": config.check_after_edit, "preserve_reasoning": config.preserve_reasoning,
                  "finish_on_checks": config.finish_on_checks,
                  "recover_output_limit": config.recover_output_limit,
                  "max_output_recoveries": config.max_output_recoveries,
                  "focus_after_inspections": config.focus_after_inspections,
                  "model_commands": config.model_commands,
                  "task_map_bytes": config.task_map_bytes,
                  "task_source_bytes": config.task_source_bytes,
                  "deduplicate_reads": config.deduplicate_reads, "stable_prefix": config.stable_prefix,
                  "syntax_guard": config.syntax_guard,
                  "python_binding_guard": config.python_binding_guard,
                  "max_context_bytes": config.max_context_bytes, "compact_context": config.compact_context,
                  "synthetic_history": bool(case.get("history_reads")),
                  "outcome": outcome if valid else "verifier_modified", "acceptance_passed": completed and valid,
                  "elapsed_ms": round(elapsed, 3), "active_ms": round(max(0, elapsed - approvals["wait_ms"]), 3),
                  "approvals": {**approvals, "wait_ms": round(approvals["wait_ms"], 3)},
                  "tools": tool_records, "edit_preflight": edit_preflight, "argument_errors": argument_errors,
                  "work": agent.runtime_snapshot()["work"],
                  "requests": agent.usage_report(), "request_pacing": pacer.report(),
                  "tool_diagnostics": diagnostics.metadata()}
        if case_adapter is not None:
            report.update(scope="one repository Sprig task; no overall performance or competitor ranking claim",
                          repository_task=case_adapter.metadata)
        if post_check is not None:
            independent_check(report, config, argv, intact, fresh_approval, post_check,
                              eligible=outcome in {"acceptance_passed", "not_completed", "provider_error"})
        return redact(report, key)


def add_repair_options(parser):
    parser.add_argument("--fast-after-cutoff", action="store_true",
                        help="request fast mode after an output limit during a Sprig run")
    parser.add_argument("--repair-source", action="append", metavar="PATH",
                        help="allow source near approved edits after a failed check in a Sprig run")
    parser.add_argument("--check-source", action="append", metavar="PATH",
                        help="allow source at failed check locations in a Sprig run")


def repair_options(parser, args):
    if not (args.fast_after_cutoff or args.repair_source or args.check_source):
        return {}
    if not args.run or args.client != "sprig":
        parser.error("automatic source excerpts and cutoff policy require a Sprig --run")
    if args.fast_after_cutoff and (not args.recover_output_limit or args.fast):
        parser.error("--fast-after-cutoff requires --recover-output-limit and conflicts with --fast")
    if args.repair_source and not args.check_after_edit:
        parser.error("--repair-source requires --check-after-edit")
    try:
        selection = Config(REPO, "validation", repair_source_paths=args.repair_source or (),
                           check_source_paths=args.check_source or ())
    except ValueError:
        parser.error("source selection needs literal workspace paths such as src/ or tests/test_app.py")
    return {"repair_source_paths": selection.repair_source_paths, "check_source_paths": selection.check_source_paths,
            "fast_after_cutoff": args.fast_after_cutoff}


def add_fast_after(parser):
    parser.add_argument("--fast-if-reasoning", type=int, default=0,
                        help="stop one reasoning-only stream after this many seconds and request fast mode")
    parser.add_argument("--fast-after-seconds", type=int, default=0,
                        help="request fast mode on later Sprig turns after this much model HTTP time")


def validate_fast_after(parser, args):
    if not 0 <= args.fast_if_reasoning <= 3600:
        parser.error("--fast-if-reasoning must be between 0 and 3600")
    if args.fast_if_reasoning and (not args.stream or not args.run or args.fast or getattr(args, "client", "sprig") != "sprig"):
        parser.error("--fast-if-reasoning requires a streaming Sprig --run without --fast")
    if not 0 <= args.fast_after_seconds <= 86400:
        parser.error("--fast-after-seconds must be between 0 and 86400")
    if args.fast_after_seconds:
        if not args.run or getattr(args, "client", "sprig") != "sprig":
            parser.error("--fast-after-seconds requires a Sprig --run")
        if args.fast:
            parser.error("--fast-after-seconds conflicts with --fast")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--list", action="store_true")
    modes.add_argument("--self-test", action="store_true")
    modes.add_argument("--prepare", type=Path, help="new directory for identical inputs and verifier usable by other agents")
    modes.add_argument("--run", action="store_true", help="one live Sprig task; interactive approvals required")
    parser.add_argument("--case", choices=suite.cases())
    parser.add_argument("--model", default=os.environ.get("SPRIG_MODEL", "agnes-3.0-flash"))
    parser.add_argument("--base-url", default=os.environ.get("SPRIG_BASE_URL", "https://apihub.agnes-ai.com/v1"))
    parser.add_argument("--max-steps", type=int, default=20)
    parser.add_argument("--max-tokens", type=int)
    reasoning = parser.add_mutually_exclusive_group()
    reasoning.add_argument("--thinking", action="store_true")
    reasoning.add_argument("--fast", action="store_true", help="request reasoning off on compatible models")
    add_fast_after(parser)
    parser.add_argument("--reasoning-effort", choices=REASONING_EFFORTS)
    parser.add_argument("--check-before-task", action="store_true", help="freshly approve fixed baseline checks before model actions; final acceptance remains mandatory")
    parser.add_argument("--request-interval", type=float, default=0)
    parser.add_argument("--request-timeout", type=float, default=30)
    parser.add_argument("--max-context-bytes", type=int, default=131072)
    parser.add_argument("--compact-context", action="store_true")
    parser.add_argument("--deduplicate-reads", action="store_true")
    parser.add_argument("--stable-prefix", action="store_true")
    parser.add_argument("--model-commands", choices=("ask", "checks-only"),
                        help="Sprig model command policy. Fixed checks always require fresh approval")
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--request-usage", action="store_true")
    parser.add_argument("--report", type=Path, help="explicitly write numeric JSON to a new file; existing files are never overwritten")
    args = parser.parse_args()
    try:
        RequestPacer(args.request_interval)
        if args.model_commands is not None and not args.run:
            parser.error("--model-commands requires --run")
        validate_fast_after(parser, args)
        if args.fast and not args.run:
            parser.error("--fast requires --run")
        if args.reasoning_effort is not None and (args.fast or not args.run):
            parser.error("--reasoning-effort requires --run and conflicts with --fast")
        if not math.isfinite(args.request_timeout) or not 0 < args.request_timeout <= 120:
            parser.error("--request-timeout must be finite and greater than 0, at most 120 seconds")
        if args.report and (args.report.exists() or args.report.is_symlink()):
            parser.error("--report must name a new file; no existing report is overwritten")
        if args.report and not args.report.parent.is_dir():
            parser.error("--report parent directory must already exist")
        if args.list:
            report = [{key: case[key] for key in ("id", "language", "category")} for case in suite.cases().values()]
        elif args.self_test:
            report = self_test()
        else:
            if not args.case:
                parser.error("--case is required for preparation or a live run")
            case = suite.cases()[args.case]
            if args.prepare:
                report = prepare(args.prepare.resolve(), case)
            else:
                key = environment_api_key(args.base_url, os.environ)
                if not key:
                    parser.error("live run requires SPRIG_API_KEY or OPENAI_API_KEY from the process environment")
                if not sys.stdin.isatty() or not sys.stdout.isatty():
                    parser.error("live run requires an interactive terminal for fresh write and command approvals")
                report = run_case(case, {"model": args.model, "base_url": args.base_url, "api_key": key,
                                         "max_steps": args.max_steps, "stream": args.stream, "request_usage": args.request_usage,
                                         "max_tokens": args.max_tokens, "thinking": args.thinking, "fast": args.fast,
                                         "fast_after_seconds": args.fast_after_seconds,
                                         "fast_if_reasoning": args.fast_if_reasoning,
                                         "reasoning_effort": args.reasoning_effort,
                                         "timeout": args.request_timeout, "check_before_task": args.check_before_task,
                                         "model_commands": args.model_commands or "ask",
                                         "deduplicate_reads": args.deduplicate_reads, "stable_prefix": args.stable_prefix,
                                         "max_context_bytes": args.max_context_bytes, "compact_context": args.compact_context},
                                  request_interval=args.request_interval,
                                  emit=lambda text: print(terminal_text(redact(text, key)), file=sys.stderr, flush=True),
                                  emit_delta=(lambda text: print(terminal_text(redact(text, key)), end="", file=sys.stderr, flush=True))
                                  if args.stream else None)
        rendered = json.dumps(report, ensure_ascii=True, indent=2) + "\n"
        print(rendered, end="")
        if args.report:
            with args.report.open("x", encoding="utf-8", newline="\n") as output:
                output.write(rendered)
        return 0 if args.list or args.prepare or report.get("success", report.get("acceptance_passed", False)) else 1
    except (OSError, ValueError):
        print("Benchmark setup or local validation failed; no raw exception or credential data is shown.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
