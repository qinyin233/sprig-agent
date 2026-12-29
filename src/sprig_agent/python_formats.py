"""Bounded structural checks of Python str.format calls. Never format user values."""
import ast
from itertools import pairwise
from string import Formatter

from .python_messages import MAX_MESSAGES, parallel_messages, shape
from .python_repeats import expression_fingerprint
from .syntax import MAX_NODES

MAX_TEMPLATE = 4096
MAX_CALLS = 256
MAX_FIELDS = 128


def _symbolic_format(call):
    """Parse one template-building layer without calling format or evaluating values."""
    source = call.func.value
    if (not isinstance(source, ast.Constant) or not isinstance(source.value, str)
            or len(source.value) > MAX_TEMPLATE or len(call.args) + len(call.keywords) > MAX_FIELDS
            or any(item.arg is None for item in call.keywords)):
        return None
    named = {item.arg: item.value for item in call.keywords}
    implicit, size, parts, manual = 0, 0, [], False
    try:
        for literal, field, spec, conversion in Formatter().parse(source.value):
            if field is None:
                part = literal
            else:
                if spec or conversion or len(parts) >= MAX_FIELDS:
                    return None
                if field == "":
                    if manual:
                        return None
                    node = call.args[implicit]
                    implicit += 1
                elif len(field) <= 3 and field.isdecimal():
                    if implicit:
                        return None
                    manual = True
                    node = call.args[int(field)]
                else:
                    node = named.get(field)
                if not isinstance(node, ast.Name):
                    return None
                part = literal + "$" + node.id
            size += len(part)
            if size > MAX_TEMPLATE:
                return None
            parts.append(part)
    except (IndexError, ValueError):
        return None
    return "".join(parts)


def _generated(value):
    """Recognize a repeated field name in one f-string or a join of those patterns."""
    if (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "join"
            and isinstance(value.func.value, ast.Constant) and isinstance(value.func.value.value, str)
            and len(value.args) == 1 and isinstance(value.args[0], (ast.GeneratorExp, ast.ListComp))):
        value = value.args[0].elt
    if _format_call(value):
        return _symbolic_format(value)
    if not isinstance(value, ast.JoinedStr) or len(value.values) > MAX_FIELDS:
        return None
    # Placeholders represent structure only. Never evaluate an f-string expression.
    parts, size = [], 0
    for node in value.values:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            part = node.value
        elif (isinstance(node, ast.FormattedValue) and node.format_spec is None
              and node.conversion == -1 and isinstance(node.value, ast.Name)):
            part = "$" + node.value.id
        else:
            return None
        size += len(part)
        if size > MAX_TEMPLATE:
            return None
        parts.append(part)
    return "".join(parts)


def _issue(template, call, *, generated):
    if not template or len(template) > MAX_TEMPLATE:
        return None
    keywords = {kw.arg for kw in call.keywords}
    star = any(isinstance(arg, ast.Starred) for arg in call.args)
    manual, implicit, count = False, 0, 0
    formatter = Formatter()

    def visit(text, parent=None):
        nonlocal manual, implicit, count
        for _, field, spec, conversion in formatter.parse(text):
            if field is None:
                continue
            count += 1
            if count > MAX_FIELDS:
                raise OverflowError
            # A name substituted twice into a template like "{n:>{n}}" supplies
            # the displayed value as its own width. Numeric data can be valid.
            if parent and field == parent and parent.startswith("$") and generated:
                return "format_field_reused"
            if not generated:
                if conversion not in (None, "a", "s", "r"):
                    return "invalid_format_template"
                root = field.partition(".")[0].partition("[")[0]
                if not root or root.isdecimal():
                    if root:
                        if len(root) > 12:
                            return None
                        manual = True
                        index = int(root)
                    else:
                        index, implicit = implicit, implicit + 1
                    if manual and implicit:
                        return "invalid_format_template"
                    if not star and index >= len(call.args):
                        return "missing_format_argument"
                elif None not in keywords and root not in keywords:
                    return "missing_format_argument"
            if parent is None and spec:
                if issue := visit(spec, field):
                    return issue
        return None

    try:
        return visit(template)
    except OverflowError:
        return None
    except ValueError:
        return None if generated else "invalid_format_template"


def _format_call(node):
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format")


def _sites(node, check):
    if _format_call(node):
        yield node.func.value, node
    # Follow only a local assignment and the immediately following simple
    # statement in the same suite. Do not infer aliases across control flow.
    for _, body in ast.iter_fields(node):
        if not isinstance(body, list) or len(body) < 2 or not isinstance(body[0], ast.stmt):
            continue
        for index, (previous, statement) in enumerate(pairwise(body)):
            if index % 128 == 0:
                check()
            if (not isinstance(previous, ast.Assign) or len(previous.targets) != 1
                    or not isinstance(previous.targets[0], ast.Name)
                    or not isinstance(statement, (ast.Expr, ast.Return, ast.Assign))):
                continue
            name = previous.targets[0].id
            call = statement.value
            if isinstance(call, ast.Call) and not _format_call(call) and len(call.args) == 1:
                call = call.args[0]
            if (isinstance(call, ast.Call) and not call.args and not call.keywords
                    and isinstance(call.func, ast.Attribute) and call.func.attr in {"strip", "lstrip", "rstrip"}):
                call = call.func.value
            if _format_call(call) and isinstance(call.func.value, ast.Name) and call.func.value.id == name:
                yield previous.value, call


def format_issues(tree, check):
    """Store only fingerprints, issue categories and physical line numbers."""
    found, shapes, count = {}, {}, 0
    for index, node in enumerate(ast.walk(tree), 1):
        if index > MAX_NODES:
            return None
        if index % 128 == 0:
            check()
        if isinstance(node, (ast.Constant, ast.JoinedStr)):
            if message := shape(node):
                shapes.setdefault(message, node.lineno)
                if len(shapes) > MAX_MESSAGES:
                    return None
        for value, use in _sites(node, check):
            count += 1
            if count > MAX_CALLS:
                return None
            check()
            literal = isinstance(value, ast.Constant) and isinstance(value.value, str)
            issue = _issue(value.value if literal else _generated(value), use, generated=not literal)
            if not issue:
                continue
            key = expression_fingerprint(value), expression_fingerprint(use), issue
            if None not in key:
                found.setdefault(key, []).append((value.lineno, use.lineno))
    pairs = parallel_messages(shapes, check)
    if pairs is None:
        return None
    found.update(pairs)
    return found


def warning_locations(review):
    """Keep at most three source-free formatting observations from an approved version."""
    return tuple((item["change"], item["line"], item["use_line"])
                 for item in (review or {}).get("changes", ()) if item.get("kind") == "format"
                 and item.get("change") in ("parallel_punctuation", "missing_format_argument",
                                            "invalid_format_template", "format_field_reused")
                 and all(type(item.get(key)) is int and item[key] > 0 for key in ("line", "use_line")))[:3]


def changed_formats(before, after, previous):
    """Follow issues introduced in this turn only while the exact preimage matches."""
    if before is None or not after:
        return [], frozenset()
    found, active = [], set()
    for key, spans in after.items():
        old = len(before.get(key, ()))
        retained = old and key in previous
        # Identical occurrences already in the original are ambiguous after
        # movement. Report excess occurrences once but never carry them on.
        if not old or retained:
            active.add(key)
        for index, (line, use) in enumerate(sorted(spans)):
            if index < old and not retained:
                continue
            row = {"kind": "format", "change": key[2], "line": line, "use_line": use}
            if index < old:
                row["persisting"] = True
            found.append(row)
    return sorted(found, key=lambda item: item["line"]), frozenset(active)
