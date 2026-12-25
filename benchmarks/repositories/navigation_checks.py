"""Offline source navigation checks on the pinned library trees, without importing them."""

import ast
from contextlib import closing
from dataclasses import replace
import hashlib
import io
import json
from pathlib import PurePosixPath
from unittest.mock import Mock

from sprig_agent.agent import Agent
from sprig_agent.check_sources import locations
from sprig_agent.config import Config
from sprig_agent.context import request_size
from sprig_agent.tools import Tools


def check_missing_paths(test, bench, files):
    """Probe every source module with a missing layout prefix and a transposition."""
    checked = 0
    with bench.disposable() as root:
        bench.suite.seed(root, files)
        with closing(Tools(Config(root, "offline"), test.fail)) as tools:
            for path, raw in files.items():
                if not path.startswith("src/") or not path.endswith(".py"):
                    continue
                file = PurePosixPath(path)
                i = next(i for i in range(len(file.stem) - 1) if file.stem[i] != file.stem[i + 1])
                miss = file.name[:i] + file.name[i:i + 2][::-1] + file.name[i + 2:]
                for guess in (path.removeprefix("src/"), str(file.with_name(miss))):
                    with test.subTest(path=path, guess=guess):
                        test.assertNotIn(guess, files)
                        tools.read_versions.clear()
                        result = tools.execute("read_file", {"path": guess, "limit": 1})
                        test.assertIn("error", result)
                        test.assertFalse(tools.read_versions.snapshot())
                        first = result["suggested_paths"][0]
                        test.assertEqual(first, path)
                        page = tools.execute("read_file", {"path": first, "limit": 1})
                        test.assertEqual(page["sha256"], hashlib.sha256(raw).hexdigest())
                        checked += 1
    return checked


def _find_source(test, tools, path, query, cache, target):
    """Only the test oracle uses target. The search sees the literal and file."""
    cursor = "start"
    seen = set()
    while True:
        test.assertNotIn(cursor, seen)
        seen.add(cursor)
        key = query, cursor
        if key not in cache:
            result = tools.grep(query, path, literal=True, output_mode="symbols", matches_per_file=8, cursor=cursor)
            test.assertFalse(result["truncated"])
            row, = result["files"]
            cache[key] = row
        row = cache[key]
        for hit in row["hits"]:
            if target in hit["lines"]:
                return row, hit, len(seen)
        test.assertTrue(row["truncated"])
        cursor = row["next_cursor"]


def _check_failure_excerpts(test, agent, observations, *, noisy=False):
    """Exercise the actual request projection without executing a command or model."""
    agent.tools.read_versions.clear()
    calls = []
    history = [{"role": "system", "content": ""}, {"role": "user", "content": "Inspect failure"},
               {"role": "assistant", "content": None, "tool_calls": calls}]
    for index, (observation, *_) in enumerate(observations, 1):
        if noisy:
            observation = {**observation, "output": "X" * 6500 + "\n  " + observation["output"]
                           + "\n" + "Y" * 6500 + "\nFAIL\n"}
        identity = f"probe{index}"
        calls.append({"id": identity, "type": "function",
                      "function": {"name": "run_check", "arguments": json.dumps({"index": index})}})
        history.append({"role": "tool", "tool_call_id": identity,
                        "content": json.dumps({**observation, "check": index, "overall_acceptance": False})})
    agent._complete(history, step=2)
    request, schemas = agent.provider.complete.call_args.args
    test.assertLessEqual(request_size(agent.config, request, schemas), 16384)
    test.assertNotIn("source_excerpts", json.dumps(history))
    test.assertNotIn("output_context_truncated", json.dumps(history))
    for index, (_, path, line, lines, digest) in enumerate(observations, 1):
        row = json.loads(request[2 + index]["content"])
        test.assertEqual(row["check"], index)
        if noisy:
            test.assertTrue(row["output_context_truncated"])
            test.assertTrue(row["locations_from_complete_check"])
            test.assertNotIn(path, row["output"])
            test.assertTrue(row["output"].endswith("FAIL\n"))
        excerpt, = row["source_excerpts"]
        test.assertEqual((excerpt["path"], excerpt["focus_line"]), (path, line))
        start, end = excerpt["start_line"], excerpt["end_line"]
        test.assertTrue(start <= line <= end and end - start < 24)
        test.assertEqual(excerpt["content"], "".join(f"{n}: {lines[n - 1]}" for n in range(start, end + 1)))
        test.assertEqual(agent.tools.read_versions.resolve(excerpt["read_id"], tuple(path.split("/"))), digest)
    agent.provider.complete.reset_mock()


def check_raise_sites(test, bench, files):
    """Compare physical-line reads with the enclosing declaration from AST parents."""
    checked = first_page = 0
    sites = []
    with bench.disposable() as root:
        bench.suite.seed(root, files)
        cfg = Config(root, "offline", checks=(("check",),), check_source_paths=("src/",), max_context_bytes=16384)
        with (closing(Tools(Config(root, "offline"), test.fail)) as tools,
              closing(Tools(cfg, test.fail)) as checked_tools):
            agent = Agent(cfg, Mock(), checked_tools, lambda _: None)
            for path, raw in files.items():
                if not path.startswith("src/") or not path.endswith(".py"):
                    continue
                tree = ast.parse(raw)
                parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
                lines = list(io.StringIO(raw.decode("utf-8"), newline=""))
                digest = hashlib.sha256(raw).hexdigest()
                searches, pages = {}, {}
                for statement in ast.walk(tree):
                    if not isinstance(statement, ast.Raise):
                        continue
                    line = statement.lineno
                    with test.subTest(path=path, line=line):
                        # Use only the location for the read. No expected names
                        # or declaration boundaries are passed to the tool.
                        query = lines[line - 1].strip()
                        if query not in searches:
                            searches[query] = tools.grep(query, path, literal=True)
                        search = searches[query]
                        test.assertIn(line, [hit["line"] for hit in search["matches"]])
                        result = tools.read_file(path, symbol_line=line, line_numbers=False)
                        test.assertTrue(result["symbol_complete"])
                        test.assertEqual(result["sha256"], digest)
                        test.assertEqual(result["read_id"], search["match_reads"][0]["read_id"])
                        node, scopes = statement, []
                        while node in parents:
                            node = parents[node]
                            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                                scopes.append(node)
                        test.assertTrue(scopes)
                        first = min([scopes[0].lineno, *(d.lineno for d in scopes[0].decorator_list)])
                        last = scopes[0].end_lineno
                        test.assertEqual(result["symbol"], ".".join(n.name for n in reversed(scopes)))
                        test.assertEqual((result["offset"], result["end_line"]), (first, last))
                        test.assertEqual(result["content"], "".join(lines[first - 1:last]))
                        row, hit, page = _find_source(test, tools, path, query, pages, line)
                        test.assertEqual(row["sha256"], digest)
                        test.assertEqual(row["read_id"], result["read_id"])
                        test.assertTrue(hit["symbol_complete"])
                        test.assertEqual(hit["symbol"], result["symbol"])
                        test.assertEqual((hit["start_line"], hit["end_line"]), (first, last))
                        numbered = "".join(f"{n}: {lines[n - 1]}" for n in range(first, last + 1))
                        test.assertIn(numbered, row["content"])
                        first_page += page == 1
                        # Replay a coordinate, not the external acceptance output.
                        # A small ordinary window can already cover a short function.
                        observation = {"approved": True, "returncode": 1,
                                       "output": f'File "{path}", line {line}, in caller'}
                        sites.append((observation, path, line, lines, digest))
                        _check_failure_excerpts(test, agent, sites[-1:])
                        (args, _), = locations(tools, (("check",), "."), observation)
                        suggested = tools.read_file(**args, line_numbers=False)
                        test.assertEqual(suggested["sha256"], digest)
                        test.assertLessEqual(suggested["offset"], first)
                        test.assertGreaterEqual(suggested["end_line"], last)
                        test.assertIn(result["content"], suggested["content"])
                        checked += 1
        for api in ("chat_completions", "messages", "responses"):
            multi = replace(cfg, wire_api=api, checks=tuple(("check", str(i)) for i in range(4)))
            with closing(Tools(multi, test.fail)) as batch_tools:
                agent = Agent(multi, Mock(), batch_tools, lambda _: None)
                for start in range(0, len(sites), 4):
                    with test.subTest(api=api, start=start):
                        _check_failure_excerpts(test, agent, sites[start:start + 4])
            for count in (1, 4):
                long_cfg = replace(multi, checks=multi.checks[:count], compact_context=True)
                with closing(Tools(long_cfg, test.fail)) as noisy_tools:
                    agent = Agent(long_cfg, Mock(), noisy_tools, lambda _: None)
                    for start in range(0, len(sites), count):
                        with test.subTest(api=api, start=start, noisy_batch=count):
                            _check_failure_excerpts(test, agent, sites[start:start + count], noisy=True)
        for path, raw in files.items():
            test.assertEqual((root / path).read_bytes(), raw)
    return checked, first_page
