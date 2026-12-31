"""Offline timing of a cropped, following transcript in a headless Textual app."""

import argparse
import asyncio
from contextlib import closing
import hashlib
import json
from math import ceil
from pathlib import Path
import statistics
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sprig_agent.config import Config
from sprig_agent.tui import SprigApp
from sprig_agent.tui_output import Transcript


async def measure(case, seed, steps):
    with TemporaryDirectory() as temp:
        root = Path(temp) / "workspace"
        root.mkdir()
        config = Config(root, "offline", base_url="http://localhost/v1", stream=True, project_instructions=False)
        with closing(SprigApp(config, session_dir=Path(temp) / "sessions", provider=Mock())) as app:
            async with app.run_test(size=(92, 26)) as pilot:
                app._reset_output()
                view = app.query_one(Transcript)
                source = (seed * (65000 // len(seed) + 1))[-65000:]
                app.append(source)
                await pilot.pause(0.01)
                marker = app.TRANSCRIPT_MARKER
                retained = app.TRANSCRIPT_LIMIT - len(marker)
                times = []
                for index in range(steps):
                    extra = "响应🙂" + str(index) + ("\n" if case != "single" and index % 2 else "")
                    source += extra
                    start = perf_counter_ns()
                    app.append(extra)
                    times.append((perf_counter_ns() - start) / 1e6)
                    if not (view.text == app.transcript == marker + source[-retained:] and view.following):
                        raise RuntimeError("transcript lost text or stopped following")
                    await asyncio.sleep(0)
                await pilot.pause(0.01)
                if not view.is_vertical_scroll_end or app.agent.provider.complete.called:
                    raise RuntimeError("lost tail position or contacted provider")
                return {"case": case, "median_ms": round(statistics.median(times), 3),
                        "p95_ms": round(sorted(times)[ceil(0.95 * steps) - 1], 3),
                        "final_sha256": hashlib.sha256(view.text.encode()).hexdigest()}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--steps", type=int, default=32)
    args = parser.parse_args()
    if not 1 <= args.steps <= 512:
        parser.error("--steps must be between 1 and 512")
    cases = {"short": "alpha 🙂 data example 01234\n", "wide": "中文🙂" * 33 + "\n", "single": "abc六"}
    rows = [await measure(name, seed, args.steps) for name, seed in cases.items()]
    print(json.dumps({"offline": True, "steps": args.steps, "rows": rows}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
