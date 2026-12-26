"""Compare complete Rust libtest reports. Cargo hints are data, never commands."""

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class RustFailure:
    identifier: str
    location: tuple[str, int] | None


_START = re.compile(r"running [0-9]{1,6} tests?")
_END = re.compile(
    r"test result: (ok|FAILED)\. ([0-9]{1,6}) passed; ([0-9]{1,6}) failed; "
    r"([0-9]{1,6}) ignored; 0 measured; [0-9]{1,9} filtered out; finished in [0-9]+(?:\.[0-9]+)?s")
_RERUN = re.compile(r"error: test failed, to rerun pass `((?:-p [\w.@+-]+ )?--(?:lib|(?:test|bin|example) [\w.-]+))`")
_PANIC = re.compile(r"(?:\([0-9]+\) )?panicked at (.+\.rs):([1-9][0-9]{0,5}):[1-9][0-9]*:")
_EXPECTED = re.compile(r"note: test did not panic as expected at (.+\.rs):([1-9][0-9]{0,5}):[1-9][0-9]*")


def _outcomes(rows, counts, failures):
    """Cross-check the per-test lines (or quiet progress) against both summaries."""
    passed = ignored = 0
    failed, seen = set(), set()
    pretty = bool(rows and rows[0].startswith("test ") and " ... " in rows[0])
    for row in rows:
        if pretty:
            name, _, status = row[5:].rpartition(" ... ")
            name = name.removesuffix(" - should panic")
            if not row.startswith("test ") or not name.strip() or name in seen:
                return False
            seen.add(name)
            if status == "ok":
                passed += 1
            elif status == "FAILED":
                failed.add(name)
            elif status == "ignored" or status.startswith("ignored, "):
                ignored += 1
            else:
                return False
        elif row.endswith(" --- FAILED"):
            name = row.removesuffix(" --- FAILED")
            if not name.strip() or name in failed:
                return False
            failed.add(name)
        else:
            progress = re.fullmatch(r"([.i]+)(?: ([0-9]{1,6})/([0-9]{1,6}))?", row)
            if not progress:
                return False
            passed += progress[1].count(".")
            ignored += progress[1].count("i")
            if progress[2] and (int(progress[2]) != passed + ignored + len(failed)
                                or int(progress[3]) != sum(counts)):
                return False
    return (passed, len(failed), ignored) == counts and sorted(failed) == failures


def _locations(rows, failures):
    # Captured output is in completion order. Only use an exact case heading
    # and its own thread, never a generic frame embedded in assertion text.
    found = {}
    current = None
    names = set(failures)
    for row in rows:
        header = re.fullmatch(r"---- (.+) stdout ----", row)
        if header:
            current = header[1]
            if current not in names or current in found:
                return None
            found[current] = []
        elif current and len(row) <= 2048:
            prefix = f"thread '{current}' "
            match = _PANIC.fullmatch(row[len(prefix):]) if row.startswith(prefix) else _EXPECTED.fullmatch(row)
            if match:
                found[current].append((match[1], int(match[2])))
    return {key: items[0] for key, items in found.items() if len(items) == 1}


def _suite(rows, counts):
    failures = []
    locations = {}
    if counts[1]:
        if rows.count("failures:") != 2:
            return None
        start = rows.index("failures:")
        end = rows.index("failures:", start + 1)
        listing = rows[end + 1:]
        if len(listing) != counts[1] or not all(row.startswith("    ") for row in listing):
            return None
        failures = [row[4:] for row in listing]
        locations = _locations(rows[start + 1:end], failures)
        if locations is None:
            return None
        rows = rows[:start]
    if not _outcomes(rows, counts, failures):
        return None
    return [(name, locations.get(name)) for name in failures]


def has_test_run(text):
    """Don't interpret captured Rust test output as generic traceback lines."""
    return any(_START.fullmatch(line) for line in text.splitlines())


def rust_report(lines, code):
    """Recognize one libtest run or Cargo's sequence of test binaries."""
    starts = [i for i, row in enumerate(lines) if _START.fullmatch(row)]
    ends = [i for i, row in enumerate(lines) if row.startswith("test result:")]
    if not starts or len(starts) != len(ends) or any(row.startswith("error:") for row in lines[:starts[0]]):
        return None
    targets, cases = [], []
    passed = 0
    for start, end, stop in zip(starts, ends, starts[1:] + [len(lines)]):
        summary = _END.fullmatch(lines[end])
        if not summary or not start < end < stop:
            return None
        counts = tuple(map(int, summary.groups()[1:]))
        total = sum(counts)
        if (lines[start] != f"running {total} test{'s' if total != 1 else ''}" or counts[1] + len(cases) > 128
                or bool(counts[1]) != (summary[1] == "FAILED")):
            return None
        passed += counts[0]
        failed = _suite([row for row in lines[start + 1:end] if row], counts)
        if failed is None:
            return None
        tail = [row for row in lines[end + 1:stop] if row]
        if failed:
            hint = _RERUN.fullmatch(tail[0]) if tail else None
            if hint:
                target = hint[1]
                tail = tail[1:]
            elif not start and not tail and len(starts) == 1:
                target = ""  # Direct libtest executable.
            else:
                return None
            if len(target) > 512 or target in targets:
                return None
            targets.append(target)
            cases.extend(RustFailure(f"{len(target)}:{target}{name}", location) for name, location in failed)
        if stop < len(lines):
            if tail and (len(tail) != 1 or not tail[0].lstrip().startswith(("Running ", "Doc-tests "))):
                return None
        elif tail or len(targets) > 1 or (targets and not failed):
            # --no-fail-fast reports all failing targets again at the end.
            count = len(targets)
            header = f"error: {count} target{'s' if count != 1 else ''} failed:"
            if not count or tail != [header, *(f"    `{name}`" for name in targets)]:
                return None
    if bool(cases) != (code == 101) or not (passed or cases):
        return None
    return tuple(cases)
