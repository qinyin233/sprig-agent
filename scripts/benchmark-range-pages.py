"""Measure the first model-visible page and verify exact coverage on continuation."""
import argparse
from contextlib import closing
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import tracemalloc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from sprig_agent.config import Config
from sprig_agent.tools import Tools


def positions(ranges):
    return [i for a, b in ranges for i in range(a, b + 1)]


def sample(name, data, budget):
    lines = list(io.StringIO(data.decode("utf-8-sig"), newline=""))
    width = len(lines) // 8
    ranges = [[i * width + 1, (i + 1) * width - 1] for i in range(8)]
    pending = set(positions(ranges))
    initial = len(pending)
    report = {"input_bytes": len(data), "output_cap": budget, "requested_lines": initial, "pages": 0}
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        (root / name).write_bytes(data)
        cfg = Config(root, "offline", max_output=budget)
        with closing(Tools(cfg, lambda _: False)) as tools, tools.instructions.model_action():
            while pending:
                first = not report["pages"]
                if first:
                    tracemalloc.start()
                try:
                    row = tools.execute("read_file", {"path": name, "ranges": ranges})
                finally:
                    if first:
                        report["peak_python_bytes"] = tracemalloc.get_traced_memory()[1]
                        tracemalloc.stop()
                encoded = json.dumps(row, ensure_ascii=False).encode()
                if "error" in row:
                    if "max-output" not in row["error"]:
                        raise ValueError("unexpected tool failure")
                    break
                seen = positions(row["ranges"])
                if (len(encoded) > budget or not seen or seen != sorted(set(seen)) or not pending.issuperset(seen)
                        or row["content"] != "".join(f"{i}: {lines[i - 1]}" for i in seen)):
                    raise ValueError("unexpected page or incorrect physical lines")
                if first:
                    report.update(first_bytes=len(encoded), first_regions=len(row["ranges"]), first_lines=len(seen),
                                  first_body_sha256=hashlib.sha256(row["content"].encode()).hexdigest())
                pending.difference_update(seen)
                report["pages"] += 1
                ranges = row.get("next_ranges", [])
                if row["range_complete"] is not (not pending) or positions(ranges) != sorted(pending):
                    raise ValueError("incorrect continuation")
    report["observed_lines"] = initial - len(pending)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--click-fixture", type=Path)
    args = parser.parse_args()
    for count, size, limit in ((2000, 160, 16000), (80, 96000, 999999), (80, 96000, 16000)):
        data = (b'print("test_string") # ' + b'x' * (size - 25) + b'\r\n') * count
        print(json.dumps(sample("sample.txt", data, limit)))
    if args.click_fixture:
        spec = importlib.util.spec_from_file_location("pinned_click", ROOT / "scripts/benchmark-edit-repo.py")
        pinned = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pinned)
        base = pinned.load(args.click_fixture.resolve(), "base")
        for path in ("src/click/core.py", "src/click/parser.py", "src/click/exceptions.py"):
            print(json.dumps({"path": path, **sample(Path(path).name, base[path], 16000)}))


if __name__ == "__main__":
    main()
