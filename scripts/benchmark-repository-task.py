"""Pinned Click, Flask and Commander tasks with independent client action loops."""

import argparse
from datetime import datetime, timezone
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import sys

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
spec = importlib.util.spec_from_file_location("click_repository_task", REPO / "benchmarks/repositories/click/task.py")
task_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(task_module)
bench = task_module.fixture.bench

from sprig_agent.config import REASONING_EFFORTS, Config, environment_api_key, redact, terminal_text
from sprig_agent.tools import Tools


def click_post_check(result):
    """Keep only the validated public Click oracle counts."""
    if result.get("approved") is False:
        return {"status": "rejected"}
    if (result.get("approved") is not True or type(result.get("returncode")) is not int
            or result["returncode"] not in (0, 1)
            or any(result.get(key) for key in ("timed_out", "output_limited", "output_truncated", "error", "outcome"))):
        return {"status": "incomplete"}
    try:
        data = json.loads(result["output"])
        counts = {name: data[name] for name in ("collected", "checks_passed", "skipped")}
        if (type(data["schema"]) is not int or data["schema"] != 1
                or any(type(value) is not int or not 0 <= value <= 1284 for value in counts.values())
                or counts["checks_passed"] + counts["skipped"] > counts["collected"]
                or type(data["public_exception_contract"]) is not bool or type(data["passed"]) is not bool):
            raise ValueError
        passed = (result["returncode"] == 0 and counts == {"collected": 642, "checks_passed": 642, "skipped": 0}
                  and data["public_exception_contract"])
        if data["passed"] is not passed or (result["returncode"] == 0) is not passed:
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        return {"status": "incomplete"}
    progress = task_module.progress(data)
    if passed and progress is None:
        return {"status": "incomplete"}
    report = {"status": "passed" if passed else "failed", **counts,
              "public_exception_contract": data["public_exception_contract"]}
    if progress is not None:
        report["progress"] = progress
    return report


def prepare(target, adapter):
    if target.exists() or target.is_symlink() or not target.parent.is_dir():
        raise ValueError("prepared task must be new with an existing parent")
    target.mkdir(mode=0o700)
    bench.suite.seed(target / "workspace", adapter.files)
    argv, signature, intact = adapter.bundle(target, adapter.case)
    if not intact():
        raise ValueError("prepared verifier changed")
    (target / "task.txt").write_text(adapter.case["task"], encoding="utf-8")
    return {"scope": "prepared identical repository inputs; no model or candidate commands executed",
            "case": adapter.case["id"], "workspace": str((target / "workspace").resolve()),
            "acceptance_argv": list(argv), "fixture_sha256": bench.suite.digest(adapter.files),
            "verifier_sha256": signature, "repository_task": adapter.metadata}


def self_test(adapter, fixture):
    rows = []
    for phase in ("base", "reference"):
        with bench.disposable() as parent:
            root = parent / "workspace"
            bench.suite.seed(root, task_module.fixture.load(fixture, phase))
            argv, _, intact = adapter.bundle(parent, adapter.case)
            # --self-test authorizes this exact fixed calibration, not model
            # actions. No approval bypass is exposed by the live task entry.
            tools = Tools(Config(root, "offline-calibration", max_output=65536, command_output_limit=65536), lambda _: intact())
            try:
                outcome = tools.run(list(argv), timeout=30)
            finally:
                tools.close()
            if outcome.get("timed_out") or outcome.get("output_limited") or outcome.get("error"):
                raise ValueError("oracle calibration did not complete")
            result = json.loads(outcome.get("output", ""))
            expected = {"collected": 642, "checks_passed": 635 if phase == "base" else 642,
                        "skipped": 0, "pytest_returncode": 1 if phase == "base" else 0,
                        "failed": sorted(task_module.fixture.FAILED_BEFORE) if phase == "base" else [],
                        "public_exception_contract": phase == "reference", "other_failures": 0,
                        "schema": 1, "passed": phase == "reference"}
            if result != expected or outcome.get("returncode") != expected["pytest_returncode"] or not intact():
                raise ValueError("oracle calibration differs from fixed counts and failures")
            rows.append({"phase": phase, **result})
    return {"scope": "pinned external oracle calibration; no model requests or agent score", "success": True,
            "repository_task": adapter.metadata, "python": platform.python_version(),
            "platform": platform.platform(), "results": rows}


def load_mini():
    spec = importlib.util.spec_from_file_location("repository_mini_task", REPO / "benchmarks/clients/mini_task.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def flask_module(name):
    return repository_module("flask/" + name)


def repository_module(name):
    path = REPO / "benchmarks/repositories" / (name + ".py")
    spec = importlib.util.spec_from_file_location("repository_" + name.replace("/", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--prepare", type=Path)
    modes.add_argument("--self-test", action="store_true")
    modes.add_argument("--run", action="store_true")
    modes.add_argument("--fetch", action="store_true", help="download a verified Flask or Commander source pair")
    parser.add_argument("--repository", default="click", choices=(
        "click", "click-format", "flask-config", "flask-blueprint", "flask-routes", "flask-routes-v2",
        "commander", "commander-help", "commander-globals", "commander-unicode"))
    parser.add_argument("--fixture", type=Path, required=True, help="directory for the selected pinned source snapshots")
    parser.add_argument("--client", choices=("sprig", "mini", "pi", "opencode"), default="sprig")
    parser.add_argument("--model", default=os.environ.get("SPRIG_MODEL", "agnes-3.0-flash"))
    parser.add_argument("--base-url", default=os.environ.get("SPRIG_BASE_URL", "https://apihub.agnes-ai.com/v1"))
    parser.add_argument("--wire-api", choices=("chat_completions", "messages", "responses"), default="chat_completions")
    parser.add_argument("--max-steps", type=int, default=20)
    parser.add_argument("--max-tokens", type=int)
    reasoning = parser.add_mutually_exclusive_group()
    reasoning.add_argument("--thinking", action="store_true")
    reasoning.add_argument("--fast", action="store_true", help="request the Sprig explicit reasoning-off preset on compatible models")
    bench.add_fast_after(parser)
    bench.add_repair_options(parser)
    parser.add_argument("--reasoning-effort", choices=REASONING_EFFORTS, help="explicit effort for compatible Sprig models")
    parser.add_argument("--check-before-task", action="store_true", help="run fixed baseline checks with fresh approval before the normal model loop")
    parser.add_argument("--check-after-edit", action="store_true", help="propose a fresh fixed check after a successful edit batch")
    parser.add_argument("--finish-on-checks", action="store_true", help="offer fresh full acceptance after passing edit checks")
    parser.add_argument("--max-context-bytes", type=int, default=131072)
    parser.add_argument("--request-interval", type=float, default=0, help="0-60 seconds between backend starts; no automatic retry")
    parser.add_argument("--request-timeout", type=float, default=30, help="backend timeout in seconds (0 < value <= 120)")
    parser.add_argument("--command-timeout", type=float, help="approved command timeout in seconds (defaults to request-timeout)")
    parser.add_argument("--request-deadline", type=float, help="Sprig total HTTP deadline in seconds (default 300)")
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--request-usage", action="store_true")
    parser.add_argument("--preserve-reasoning", action="store_true")
    parser.add_argument("--compact-context", action="store_true")
    parser.add_argument("--deduplicate-reads", action="store_true")
    parser.add_argument("--stable-prefix", action="store_true")
    parser.add_argument("--model-commands", choices=("ask", "checks-only"),
                        help="Sprig model command policy. Fixed checks always require fresh approval")
    parser.add_argument("--task-map-bytes", type=int, default=0, help="opt in to first-request declaration hints for Sprig")
    parser.add_argument("--task-source-bytes", type=int, default=0, help="opt in to first-request source for named declarations in Sprig")
    parser.add_argument("--syntax-guard", action="store_true", help="reject newly introduced parse errors in Sprig before approval")
    parser.add_argument("--python-binding-guard", action="store_true", help="check removed Python bindings in Sprig before approval")
    parser.add_argument("--recover-output-limit", action="store_true")
    parser.add_argument("--max-output-recoveries", type=int, choices=(1, 2, 3))
    parser.add_argument("--focus-after-inspections", type=int, metavar="N")
    parser.add_argument("--independent-post-check", action="store_true",
                        help="propose a separate fixed check after the Sprig run, including incomplete runs")
    parser.add_argument("--report", type=Path, help="explicitly create a new numeric report; never overwrite a file")
    args = parser.parse_args()
    try:
        bench.RequestPacer(args.request_interval)
        if not math.isfinite(args.request_timeout) or not 0 < args.request_timeout <= 120:
            parser.error("--request-timeout must be finite and greater than 0, at most 120 seconds")
        if args.max_tokens is not None and not 1 <= args.max_tokens <= 65536:
            parser.error("--max-tokens must be between 1 and 65536")
        if args.command_timeout is not None and not 0 < args.command_timeout <= 120:
            parser.error("--command-timeout must be finite and greater than 0, at most 120 seconds")
        if args.request_deadline is not None and not 0 < args.request_deadline <= 3600:
            parser.error("--request-deadline must be finite and greater than 0, at most 3600 seconds")
        streaming_client = args.client in ("pi", "opencode")
        bench.validate_fast_after(parser, args)
        repair_options = bench.repair_options(parser, args)
        if args.fast and args.reasoning_effort is not None:
            parser.error("--fast conflicts with --reasoning-effort")
        if streaming_client and args.run and (args.thinking or args.check_before_task):
            parser.error("Pi and OpenCode use streaming Chat Completions, thinking off and no baseline check")
        if (args.client != "sprig" or not args.run) and (
                args.request_deadline is not None or args.check_after_edit or args.fast or args.reasoning_effort is not None
                or (args.stream and (not streaming_client or not args.run)) or args.request_usage
                or args.preserve_reasoning or args.compact_context or args.deduplicate_reads or args.stable_prefix
                or args.task_map_bytes or args.task_source_bytes or args.recover_output_limit or args.model_commands is not None
                or args.focus_after_inspections is not None or args.syntax_guard or args.python_binding_guard
                or args.wire_api != "chat_completions"):
            parser.error("the selected runtime options require --run --client sprig")
        if args.task_source_bytes and not 1024 <= args.task_source_bytes <= 16384:
            parser.error("--task-source-bytes must be 0 or between 1024 and 16384")
        if args.focus_after_inspections is not None and not 0 <= args.focus_after_inspections <= 100:
            parser.error("--focus-after-inspections must be between 0 and 100")
        if args.independent_post_check and not args.run:
            parser.error("--independent-post-check requires --run")
        if args.request_usage and not args.stream:
            parser.error("--request-usage requires --stream")
        if args.finish_on_checks and not args.check_after_edit:
            parser.error("--finish-on-checks requires --check-after-edit")
        if args.max_output_recoveries is not None and not (args.recover_output_limit and args.check_after_edit):
            parser.error("--max-output-recoveries requires --recover-output-limit and --check-after-edit")
        if args.report and (args.report.exists() or args.report.is_symlink() or not args.report.parent.is_dir()):
            parser.error("--report must be new, with an existing parent")
        flask = args.repository.startswith("flask-")
        commander = args.repository.startswith("commander")
        if args.fetch and not flask and not commander:
            parser.error("for Click fixtures use benchmark-edit-repo.py --fetch")
        python = (3, 11) if flask else (3, 12)
        if not commander and (args.run or (flask and args.self_test)) and sys.version_info[:2] != python:
            parser.error("use the locked comparison environment for this repository")
        if args.run:
            key = environment_api_key(args.base_url, os.environ)
            if not key:
                parser.error("live run requires a process environment API key")
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                parser.error("live run requires an interactive terminal for fresh approvals")
        if commander:
            module = repository_module("commander/task")
            if args.fetch:
                report = module.fetch(args.fixture, bench.suite.digest)
            else:
                adapter = module.CommanderTask(args.fixture, args.repository, task_module, repository_module("inventory"))
        elif args.fetch:
            report = flask_module("task").fetch(args.fixture, args.repository, bench.suite.digest)
        elif flask:
            adapter = flask_module("task").FlaskTask(args.fixture, args.repository, task_module, repository_module("inventory"))
        else:
            adapter = task_module.ClickTask(args.fixture.resolve(), explicit_format=args.repository == "click-format")
        if args.prepare:
            report = prepare(args.prepare, adapter)
        elif args.self_test:
            report = adapter.self_test() if flask or commander else self_test(adapter, args.fixture.resolve())
        elif args.run:
            from importlib.metadata import version
            if not commander and version("pytest") != "8.4.2":
                raise ValueError("acceptance dependencies differ from the pin")
            options = {"model": args.model, "base_url": args.base_url, "api_key": key,
                       "max_steps": args.max_steps, "max_context_bytes": args.max_context_bytes,
                       "max_tokens": args.max_tokens, "thinking": args.thinking,
                       "timeout": args.command_timeout or args.request_timeout,
                       "request_timeout": args.request_timeout, "check_before_task": args.check_before_task}
            runtime = {}
            if args.independent_post_check:
                runtime["post_check"] = adapter.post_check if flask or commander else click_post_check
            if flask and args.client == "mini":
                runtime["environment_lock"] = REPO / "benchmarks/repositories/flask/uv.lock"
            if args.client == "sprig":
                options.update(wire_api=args.wire_api, fast=args.fast, reasoning_effort=args.reasoning_effort,
                               fast_after_seconds=args.fast_after_seconds, fast_if_reasoning=args.fast_if_reasoning,
                               **repair_options,
                               check_after_edit=args.check_after_edit,
                               finish_on_checks=args.finish_on_checks,
                               stream=args.stream, request_usage=args.request_usage,
                               preserve_reasoning=args.preserve_reasoning, compact_context=args.compact_context,
                               deduplicate_reads=args.deduplicate_reads, stable_prefix=args.stable_prefix,
                               model_commands=args.model_commands or "ask",
                               recover_output_limit=args.recover_output_limit, task_map_bytes=args.task_map_bytes,
                               task_source_bytes=args.task_source_bytes,
                               max_output_recoveries=args.max_output_recoveries or 1,
                               focus_after_inspections=args.focus_after_inspections or 0,
                               syntax_guard=args.syntax_guard, python_binding_guard=args.python_binding_guard)
                if args.request_deadline is not None:
                    options["request_deadline"] = args.request_deadline
                if args.stream:
                    runtime["emit_delta"] = lambda text: print(terminal_text(redact(text, key)), end="", file=sys.stderr, flush=True)
            if args.client == "pi":
                from pi_task import run_case as entry
            elif args.client == "opencode":
                from opencode_task import run_case as entry
            else:
                entry = load_mini().run_case if args.client == "mini" else bench.run_case
            report = entry(adapter.case, options, case_adapter=adapter,
                           request_interval=args.request_interval,
                           emit=lambda text: print(terminal_text(redact(text, key)), file=sys.stderr, flush=True),
                           **runtime)
            if commander:
                report["node"] = report.get("independent_post_check", {}).get("node")
        report["recorded_at_utc"] = datetime.now(timezone.utc).isoformat()
        rendered = json.dumps(report, ensure_ascii=True, indent=2) + "\n"
        print(rendered, end="")
        if args.report:
            with args.report.open("x", encoding="utf-8", newline="\n") as output:
                output.write(rendered)
        return 0 if args.prepare or report.get("success", report.get("acceptance_passed", False)) else 1
    except KeyboardInterrupt:
        print("Repository task cancelled during setup.", file=sys.stderr)
        return 130
    except (OSError, ValueError, ImportError):
        print("Repository task setup or validation failed; no raw exception data is shown.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
