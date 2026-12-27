"""Measure local Python allocations for two selected lines around an oversized line."""

import argparse
from contextlib import closing
import gc
import hashlib
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time
import tracemalloc

from sprig_agent.attachments import LineSelection, snapshots
from sprig_agent.config import Config
from sprig_agent.tools import Tools


def run(mib, repeat):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        source = root / "log.txt"
        first, last = "marker 🙂\r\n", "last line"
        with source.open("wb") as out:
            out.write(first.encode())
            for _ in range(mib * 16):
                out.write(b"x" * 65536)
            out.write(b"\r\n" + last.encode())
        with source.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()

        config = Config(root, "offline")
        with closing(Tools(config, lambda _: False)) as tools:
            def measure():
                picks = [LineSelection(source.name, line, line) for line in (1, 3)]
                data, _ = snapshots(config, tools, picks, lambda: None)
                if [part["content"] for part in data] != [first, last] or tools.read_versions.snapshot():
                    raise RuntimeError("selected lines or read-version state differed")

            measure()
            peaks, times = [], []
            for _ in range(repeat):
                gc.collect()
                tracemalloc.start()
                try:
                    start = time.perf_counter()
                    measure()
                    times.append(round(1000 * (time.perf_counter() - start), 2))
                    peaks.append(tracemalloc.get_traced_memory()[1])
                finally:
                    tracemalloc.stop()
        return dict(platform=sys.platform, python=sys.version.split()[0], source_bytes=source.stat().st_size,
                    source_sha256=digest, selected_bytes=len((first + last).encode()),
                    peak_python_bytes=peaks, median_peak_python_bytes=statistics.median(peaks),
                    elapsed_ms=times, median_ms=statistics.median(times))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size-mib", type=int, choices=range(1, 8), default=7)
    parser.add_argument("--repeat", type=int, choices=range(1, 21), default=3)
    args = parser.parse_args()
    print(json.dumps(run(args.size_mib, args.repeat), indent=2))
