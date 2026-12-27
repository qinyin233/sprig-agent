"""Compare nearby Python call pairs without retaining source, literals or AST nodes."""

import ast
from hashlib import sha256

from .syntax import MAX_NODES


MAX_CALLS = 1024
MAX_PAIR_DISTANCE = 32


def expression_fingerprint(node):
    """Line numbers and formatting are irrelevant. Keep argument values significant."""
    for count, _ in enumerate(ast.walk(node), 1):
        if count > 96:
            return None
    try:
        content = ast.dump(node).encode("utf-8", errors="surrogatepass")
    except (RecursionError, ValueError, MemoryError):
        return None
    return sha256(content).digest()


def call_pairs(tree, check_cancelled):
    """Index adjacent call statements in a single body. Never connect branches."""
    pairs = {}
    total = suite = 0
    for count, parent in enumerate(ast.walk(tree), 1):
        if count > MAX_NODES:
            return None
        if count % 128 == 0:
            check_cancelled()
        for _, body in ast.iter_fields(parent):
            if not isinstance(body, list) or len(body) < 2 or not isinstance(body[0], ast.stmt):
                continue
            if len(body) > MAX_NODES:
                return None
            suite += 1
            previous = None
            for index, stmt in enumerate(body):
                if index % 128 == 0:
                    check_cancelled()
                if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
                    previous = None
                    continue
                total += 1
                if total > MAX_CALLS:
                    return None
                current = expression_fingerprint(stmt.value)
                if previous and current and previous != current:
                    spans = pairs.setdefault((previous, current), [])
                    spans.append((suite, body[index - 1].lineno, stmt.end_lineno))
                previous = current
    return pairs


def repeated_pairs(before, after):
    """Flag one copy becoming two nearby copies. Intent still needs review."""
    if not before or not after:
        return []
    found = []
    for key, spans in after.items():
        if len(spans) != 2 or len(before.get(key, ())) != 1:
            continue
        (suite, start, end), (other_suite, second, last) = spans
        if suite == other_suite and end < second and second - start <= MAX_PAIR_DISTANCE:
            found.append({"kind": "call_pair", "change": "repeated_calls",
                          "line": start, "end_line": end, "other_line": second, "other_end_line": last})
    return sorted(found, key=lambda item: item["line"])
