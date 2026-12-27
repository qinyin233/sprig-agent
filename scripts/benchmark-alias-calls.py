"""Compare source maps to direct alias call lines in a pinned Python source snapshot."""
import argparse
import ast
from collections import defaultdict
from contextlib import closing
import json
from pathlib import Path
import runpy
import tempfile

PROBE = runpy.run_path(str(Path(__file__).with_name("benchmark-task-map.py")))


def snapshot(repository, folder):
    if repository in ("click", "requests"):
        return PROBE["snapshot"](repository, folder)[1]
    driver = runpy.run_path(str(Path(__file__).with_name("benchmark-repository-task.py")))
    flask = driver["repository_module"]("flask/task")
    return flask.load(folder, flask.CASES[repository], "base", driver["bench"].suite.digest)


def direct_calls(root, files):
    # Intentionally independent of Sprig's index. Names are syntactic candidates:
    # the simple count does not attempt to prove a Python binding.
    by_name = defaultdict(set)
    for path, data in sorted(files.items()):
        if not path.startswith("src/") or not path.endswith(".py"):
            continue
        (root / path).parent.mkdir(exist_ok=True, parents=True)
        (root / path).write_bytes(data)
        tree = ast.parse(data)
        aliases = {a.asname: a.name for node in tree.body if isinstance(node, ast.ImportFrom)
                   for a in node.names if a.asname and a.name != a.asname}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in aliases:
                by_name[aliases[node.func.id]].add((path, node.lineno))
    return by_name


def measure(tools, query, expected):
    args = {"query": query, "include_calls": True}
    literal = tools.execute("project_map", args)
    result = tools.execute("project_map", {**args, "include_source": True})
    direct = {(row["path"], call["line"]) for row in literal["files"]
              for call in row.get("symbols", []) if call["kind"] == "call"}
    tagged, source, hints, confirmed = set(), set(), set(), set()

    def locations(rows):
        for row in rows:
            for call in row.get("symbols", []):
                if call.get("imported_name") == query:
                    yield row, call

    for row, call in locations(result["files"]):
        pair = row["path"], call["line"]
        tagged.add(pair)
        if any(a <= pair[1] <= b for a, b in row.get("ranges", [])):
            source.add(pair)
    for hint in result.get("other_call_lines", []):
        path = hint["path"]
        hints.update((path, line) for line in hint["lines"])
        followup = tools.execute("project_map", {**args, "include_source": True, "path": path})
        confirmed.update((path, call["line"]) for _, call in locations(followup["files"]))
    if "read_id" in json.dumps(result.get("other_call_lines", [])):
        raise RuntimeError("navigation hints must not authorize edits")
    return {"query": query, "candidates": len(expected), "literal_lines": len(expected & direct),
            "tagged_lines": len(expected & tagged), "source_lines": len(expected & source),
            "extra_lines_confirmed_by_path": len((expected & hints & confirmed) - tagged),
            "other_tagged_lines": len((tagged | confirmed) - expected), "truncated": result["truncated"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", choices=("click", "requests", "flask-routes", "flask-blueprint", "flask-config"))
    parser.add_argument("fixture", type=Path)
    options = parser.parse_args()
    files = snapshot(options.repository, options.fixture.resolve())
    with tempfile.TemporaryDirectory(prefix="sprig-alias-") as work:
        root = Path(work).resolve()
        candidates = direct_calls(root, files)
        config = PROBE["Config"](root, "offline", read_only=True, max_output=16000)
        with closing(PROBE["Tools"](config, lambda _: False)) as tools:
            rows = [measure(tools, query, expected) for query, expected in sorted(candidates.items())]
    print(json.dumps({"repository": options.repository, "offline": True, "rows": rows}, indent=2))


if __name__ == "__main__":
    main()
