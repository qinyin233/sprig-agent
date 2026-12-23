"""Offline source navigation checks on the pinned library trees, without importing them."""

import ast
from contextlib import closing
import hashlib
import io

from sprig_agent.check_sources import locations
from sprig_agent.config import Config
from sprig_agent.tools import Tools


def check_raise_sites(test, bench, files):
    """Compare physical-line reads with the enclosing declaration from AST parents."""
    checked = 0
    with bench.disposable() as root:
        bench.suite.seed(root, files)
        with closing(Tools(Config(root, "offline"), lambda _: test.fail("unexpected approval"))) as tools:
            for path, raw in files.items():
                if not path.startswith("src/") or not path.endswith(".py"):
                    continue
                tree = ast.parse(raw)
                parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
                lines = list(io.StringIO(raw.decode("utf-8"), newline=""))
                digest = hashlib.sha256(raw).hexdigest()
                searches = {}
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
                        # Replay a coordinate, not the external acceptance output.
                        # A small ordinary window can already cover a short function.
                        observation = {"approved": True, "returncode": 1,
                                       "output": f'File "{path}", line {line}, in caller'}
                        (args, _), = locations(tools, (("check",), "."), observation)
                        suggested = tools.read_file(**args, line_numbers=False)
                        test.assertEqual(suggested["sha256"], digest)
                        test.assertLessEqual(suggested["offset"], first)
                        test.assertGreaterEqual(suggested["end_line"], last)
                        test.assertIn(result["content"], suggested["content"])
                        checked += 1
        for path, raw in files.items():
            test.assertEqual((root / path).read_bytes(), raw)
    return checked
