"""Check visibility of real import targets in bounded maps without making any network requests."""

import argparse
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import tempfile

spec = importlib.util.spec_from_file_location("map_probe", Path(__file__).with_name("benchmark-task-map.py"))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def fixtures():
    for selected in ("alpha", "omega"):
        for pattern, direct in (
            ("absolute", f"from pkg.{selected} import parse_entry\nparse_entry(1)"),
            ("relative", f"from .{selected} import parse_entry as load\nload(2)"),
            ("qualified", f"import pkg.{selected} as target\ntarget.parse_entry(3)"),
            ("indirect", f"from .{selected} import parse_entry\ndef process(): return parse_entry(4)"),
        ):
            files = {f"src/pkg/{name}.py": "def parse_entry(value): return value\n"
                     for name in ("alpha", "beta", "delta", "gamma", "omega", "sigma")}
            task = "Find parse_entry called by jobs.py"
            files["src/pkg/jobs.py"] = direct
            if pattern == "indirect":
                files["src/pkg/jobs.py"] = "from .worker import process\nprocess()"
                files["src/pkg/worker.py"] = direct
                other = "alpha" if selected == "omega" else "omega"
                files["other.py"] = f"from pkg.{other} import parse_entry\nparse_entry(0)"
            yield pattern, task, f"src/pkg/{selected}.py", files


def script_fixtures(language):
    suffix = {"javascript": "js", "typescript": "ts", "tsx": "tsx"}[language]
    for selected in ("alpha", "omega"):
        for pattern, direct in (
            ("direct", f"import {{ parse_entry }} from './{selected}.js'; parse_entry(1)"),
            ("alias", f"import {{ parse_entry as load }} from './{selected}'; load(1)"),
            ("namespace", f"import * as api from './{selected}'; api.parse_entry(1)"),
            ("reexport", "import {read} from './api'; read(1)"),
            ("component", f"import {{parse_entry as Item}} from './{selected}'; const view = <Item />"),
            ("indirect", f"import {{ parse_entry }} from './{selected}'; export function process() {{return parse_entry(1)}}"),
        ):
            if pattern == "component" and language == "typescript":
                continue
            files = {f"src/pkg/{name}.{suffix}": "export function parse_entry(value) {return value}\n"
                     for name in ("alpha", "beta", "delta", "gamma", "omega", "sigma")}
            entry = f"src/pkg/jobs.{suffix}"
            files[entry] = direct
            if pattern == "reexport":
                files[f"src/pkg/api/index.{suffix}"] = f"export {{parse_entry as read}} from '../{selected}'"
            if pattern == "indirect":
                files[entry] = "import { process } from './worker.js'; process()"
                files[f"src/pkg/worker.{suffix}"] = direct
                other = "alpha" if selected == "omega" else "omega"
                files["other.mjs"] = f"import {{parse_entry}} from './src/pkg/{other}'; parse_entry(0)"
            yield pattern, f"Find parse_entry called by jobs.{suffix}", f"src/pkg/{selected}.{suffix}", files


def trial(root, task, wanted, protocol, initial):
    mode = {"task_map_bytes": 512} if initial else {"max_output": 256}
    run = probe.first_request if initial else probe.measure
    cfg = probe.Config(root, "offline", wire_api=protocol, read_only=True, max_steps=2,
                       max_context_bytes=16384, **mode)
    with closing(probe.Tools(cfg, lambda _: False)) as tools:
        result, size, _ = run(cfg, tools, task)
        repeated, warm_size, _ = run(cfg, tools, task)
    if result != repeated or warm_size != size or "error" in result or "read_id" in json.dumps(result):
        raise RuntimeError("inconsistent result or unexpected edit authority")
    locations = [row["path"] for row in result["files"] for symbol in row.get("symbols", [])
                 if symbol["name"] == "parse_entry"]
    return {"mode": "initial" if initial else "tool", "request_bytes": size,
            "first": locations[:1] == [wanted], "visible": wanted in locations}


def measure(protocol, language="python"):
    results = []
    cases = fixtures() if language == "python" else script_fixtures(language)
    for pattern, task, wanted, files in cases:
        with tempfile.TemporaryDirectory(prefix="map-links-") as folder:
            root = Path(folder).resolve()
            for name, text in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(text.encode())
            for initial in (True, False):
                result = trial(root, task, wanted, protocol, initial)
                results.append({"pattern": pattern, "target": wanted, **result})
            if {p.relative_to(root).as_posix(): p.read_bytes().decode() for p in root.rglob("*") if p.is_file()} != files:
                raise RuntimeError("fixture modified")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--language", choices=("python", "javascript", "typescript", "tsx"), default="python")
    parser.add_argument("--protocol", choices=("chat_completions", "messages", "responses"),
                        default="chat_completions")
    args = parser.parse_args()
    print(json.dumps({"protocol": args.protocol, "language": args.language,
                      "results": measure(args.protocol, args.language)}, indent=2))
