"""Bounded, source-free comparisons of approved Python edits."""
import ast
from dataclasses import dataclass
from inspect import Parameter, Signature
from itertools import chain

from .python_assertions import AssertionSnapshot, assertion_changes
from .python_expressions import LABELS as EXPRESSION_LABELS, added_expressions, expression_issues
from .python_formats import changed_formats, format_issues
from .python_imports import References, changed_references, duplicate_imports
from .python_initializers import Initializers, collect_initializers, removed_initializers
from .python_repeats import call_pairs, repeated_pairs


MAX_DECLARATIONS = 512
MAX_PARAMETERS = 64
MAX_CHANGES = 3
MAX_DOCSTRING_CHARS = 65536


@dataclass(frozen=True)
class Declaration:
    line: int
    kind: str
    binding: str
    asynchronous: bool
    signature: Signature
    receiver_keyword: str | None
    final_return: int | None
    fallthrough: int | None
    initializers: Initializers | None


def _open_end(last):
    """Recognize common fallthroughs, leaving complex control flow inconclusive."""
    if isinstance(last, ast.If):
        return not last.orelse and not isinstance(last.test, ast.Constant)
    if isinstance(last, ast.Expr):
        expr = last.value.value if isinstance(last.value, ast.Await) else last.value
        if not isinstance(expr, ast.Call):
            return False
        target = expr.func
        name = target.id if isinstance(target, ast.Name) else getattr(target, "attr", None)
        return name not in {"exit", "_exit", "quit", "abort", "fail", "assert_never"}
    return isinstance(last, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Pass))


def _declaration(node, owner, check_cancelled):
    method = owner is not None
    binding = "instance" if method else "function"
    if node.decorator_list:
        decorator = node.decorator_list[0]
        if (not method or len(node.decorator_list) != 1 or not isinstance(decorator, ast.Name)
                or decorator.id not in ("classmethod", "staticmethod")):
            return None
        binding = decorator.id
    args = node.args
    if (len(args.posonlyargs) + len(args.args) + len(args.kwonlyargs)
            + bool(args.vararg) + bool(args.kwarg) > MAX_PARAMETERS):
        return None
    positional = [*args.posonlyargs, *args.args]
    skip = binding in ("instance", "classmethod")
    if skip and not positional:
        return None
    params = []
    for index, arg in enumerate(positional):
        if skip and index == 0:
            continue
        kind = Parameter.POSITIONAL_ONLY if index < len(args.posonlyargs) else Parameter.POSITIONAL_OR_KEYWORD
        optional = index >= len(positional) - len(args.defaults)
        params.append(Parameter(arg.arg, kind, default=None if optional else Parameter.empty))
    if args.vararg:
        params.append(Parameter(args.vararg.arg, Parameter.VAR_POSITIONAL))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        params.append(Parameter(arg.arg, Parameter.KEYWORD_ONLY, default=None if default is not None else Parameter.empty))
    if args.kwarg:
        params.append(Parameter(args.kwarg.arg, Parameter.VAR_KEYWORD))
    kind = "constructor" if node.name == "__init__" else "method" if method else "function"
    try:
        signature = Signature(params)
    except ValueError:
        return None
    if skip and positional[0].arg in signature.parameters:
        # ast.parse accepts duplicate names. The receiver was removed above.
        return None
    receiver = positional[0].arg if skip and not args.posonlyargs else None
    last = node.body[-1]
    returned = (isinstance(last, ast.Return) and last.value is not None
                and not (isinstance(last.value, ast.Constant) and last.value.value is None))
    initializers = None
    if method and kind == "constructor" and binding == "instance" and isinstance(node, ast.FunctionDef):
        initializers = collect_initializers(node, owner, positional[0].arg, check_cancelled)
    return Declaration(node.lineno, kind, binding, isinstance(node, ast.AsyncFunctionDef), signature, receiver,
                       last.lineno if returned else None, last.end_lineno if _open_end(last) else None, initializers)


def declarations(tree, check_cancelled):
    """Collect syntax only. Never evaluate decorators, annotations or defaults."""
    result, classes = {}, set()
    for item in tree.body:
        check_cancelled()
        if isinstance(item, ast.ClassDef):
            if item.name.startswith("_"):
                continue
            if item.name in classes or len(classes) >= MAX_DECLARATIONS:
                return None
            classes.add(item.name)
            owner, nodes = item.name, item.body
        else:
            owner, nodes = "", (item,)
        for index, node in enumerate(nodes):
            if index and index % 64 == 0:
                check_cancelled()
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name.startswith("_") and not (owner and node.name == "__init__"):
                continue
            check_cancelled()
            key = (owner, node.name)
            if len(result) >= MAX_DECLARATIONS:
                return None
            # An overload set or a decorated definition is not a known signature.
            result[key] = None if key in result else _declaration(node, item if owner else None, check_cancelled)
    return result


def _doc_headers(node, check_cancelled):
    """An apparent sibling definition still inside the opening string is inert."""
    text = ast.get_docstring(node, clean=False)
    if text is None or len(text) > MAX_DOCSTRING_CHARS:
        return None
    literal = node.body[0].value
    if (literal.col_offset <= node.col_offset or text.count("\n") != literal.end_lineno - literal.lineno
            or any(marker in text for marker in ("\t", "```", "~~~", "::", ">>>"))):
        return None  # Ambiguous indentation, escaped line boundaries or examples.
    if "def " not in text and "class " not in text:
        return {}
    headers = {}
    lines = text.split("\n")
    for index in range(1, len(lines) - 1):
        if index % 128 == 0:
            check_cancelled()
        line = lines[index]
        header = line.lstrip(" ")
        if len(line) - len(header) != node.col_offset:
            continue
        header = header.rstrip()
        if not header.endswith(":"):
            continue
        if header.startswith("async def "):
            header = header.removeprefix("async ")
        keyword, _, tail = header[:-1].partition(" ")
        if keyword not in ("def", "class"):
            continue
        name, paren, rest = tail.partition("(")
        name = name.strip()
        if not name.isidentifier() or (keyword == "def" and not paren) or (paren and ")" not in rest):
            continue
        body = lines[index + 1]
        if body.strip() and len(body) - len(body.lstrip(" ")) > node.col_offset:
            if len(headers) >= MAX_DECLARATIONS:
                return None
            headers["class" if keyword == "class" else "function", name] = literal.lineno + index
    return headers


def _documented_scopes(tree, check_cancelled):
    """Match existing classes, direct methods and functions independently of line shifts."""
    scopes = {}
    for offset, item in enumerate(tree.body):
        if offset % 64 == 0:
            check_cancelled()
        owner = item.name if isinstance(item, ast.ClassDef) else ""
        nodes = chain((item,), item.body) if owner else (item,)
        for index, node in enumerate(nodes):
            if index and index % 64 == 0:
                check_cancelled()
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            key = (owner if index else "", type(node), node.name)
            if len(scopes) >= MAX_DECLARATIONS:
                return {}
            scopes[key] = _doc_headers(node, check_cancelled) if key not in scopes else None
    return scopes


def _new_headers(before, after):
    changes = []
    for key, headers in after.items():
        previous = before.get(key)
        if previous is None or not headers:
            continue
        for (kind, name), line in headers.items():
            if (kind, name) not in previous:
                changes.append({"kind": kind, "line": line, "change": "inside_docstring",
                                "risks": ["not_a_definition"]})
    return changes


def _probes(signature):
    """Representative formerly valid calls, with inert values and no source text."""
    params = signature.parameters.values()
    for full in (False, True):
        for prefer_keywords in (False, True):
            args, kwargs = [], {}
            for p in params:
                if not full and p.default is not Parameter.empty:
                    continue
                if p.kind == Parameter.POSITIONAL_ONLY or (p.kind == Parameter.POSITIONAL_OR_KEYWORD
                                                            and not prefer_keywords):
                    args.append(None)
                elif p.kind in (Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY):
                    kwargs[p.name] = None
            yield args, kwargs


def _accepts(declaration, args, kwargs):
    if declaration.receiver_keyword in kwargs:
        return False  # The instance or class already filled this parameter.
    signature = declaration.signature
    # Signature.bind disagrees across Python versions on names reused after
    # '/'. Such keywords can only go to **kwargs, never to a positional slot.
    params = signature.parameters
    extra = {name for name in kwargs if name in params and params[name].kind == Parameter.POSITIONAL_ONLY}
    if extra:
        if not any(p.kind == Parameter.VAR_KEYWORD for p in params.values()):
            return False
        kwargs = {k: v for k, v in kwargs.items() if k not in extra}
    try:
        signature.bind(*args, **kwargs)
    except TypeError:
        return False
    return True


def _risks(old, new):
    risks = []
    if old.binding != new.binding:
        risks.append("binding_changed")
    if old.asynchronous != new.asynchronous:
        risks.append("async_changed")
    previous, current = old.signature, new.signature
    rejected = None
    for args, kwargs in _probes(previous):
        if not _accepts(new, args, kwargs):
            rejected = {"positional": len(args), "keywords": len(kwargs)}
            risks.append("old_call_rejected")
            break

    def positions(signature):
        return {p.name: i for i, p in enumerate(signature.parameters.values())
                if p.kind in (Parameter.POSITIONAL_ONLY, Parameter.POSITIONAL_OR_KEYWORD)}

    left, right = positions(previous), positions(current)
    if any(left[name] != right[name] for name in left.keys() & right.keys()):
        risks.append("positional_index_changed")
    for kind, label in ((Parameter.VAR_POSITIONAL, "varargs_removed"), (Parameter.VAR_KEYWORD, "kwargs_removed")):
        if (any(p.kind == kind for p in previous.parameters.values())
                and not any(p.kind == kind for p in current.parameters.values())):
            risks.append(label)
    if any(p.kind in (Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY)
           and (p.name not in current.parameters or current.parameters[p.name].kind
                not in (Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY))
           for p in previous.parameters.values()):
        risks.append("named_parameter_lost")
    return risks, rejected


class EditReview:
    """Consume the existing parses in order without retaining either syntax tree."""

    def __init__(self, check_cancelled, *, creating, previous_formats=(), binding_guard=None):
        self.check = check_cancelled
        self.binding_guard = binding_guard
        self.before = {} if creating else None
        self.references = References({}, {}) if creating else None
        self.docs = {}
        self.calls = None
        self.assertions = AssertionSnapshot() if creating else None
        self.expressions = {} if creating else None
        self.formats = {} if creating else None
        self.previous_formats = previous_formats
        self.active_formats = ()
        self.report = None

    def observe(self, tree):
        try:
            references = References.collect(tree, self.check)
            if self.binding_guard is not None:
                self.binding_guard.observe(tree, references)
            current = declarations(tree, self.check)
            if self.binding_guard is not None:
                self.binding_guard.check_calls(tree, current)
            if self.before is None:
                self.before = current
                self.references = references
                self.docs = _documented_scopes(tree, self.check)
                self.calls = call_pairs(tree, self.check)
                self.assertions = AssertionSnapshot.collect(tree, self.check)
                self.expressions = expression_issues(tree, self.check)
                self.formats = format_issues(tree, self.check)
            else:
                removed, unresolved = changed_references(self.references, references, self.check)
                duplicates = duplicate_imports(self.references, references, self.check)
                embedded = _new_headers(self.docs, _documented_scopes(tree, self.check)) if self.docs else []
                repeated = repeated_pairs(self.calls, call_pairs(tree, self.check)) if self.calls else []
                assertions = assertion_changes(self.assertions, AssertionSnapshot.collect(tree, self.check))
                expressions = added_expressions(self.expressions, expression_issues(tree, self.check))
                formats, active = changed_formats(self.formats, format_issues(tree, self.check), self.previous_formats)
                self.report = compare(self.before, current, self.check, removed, unresolved, embedded, repeated,
                                      assertions, formats, expressions, duplicates)
                if self.report:
                    self.active_formats = active
        except (MemoryError, RecursionError, TypeError, ValueError):
            self.before = None  # Optional feedback must not obscure syntax or the edit.


def compare(before, after, check_cancelled, removed=(), unresolved=(), embedded=(), repeated=(),
            assertions=(), formats=(), expressions=(), duplicates=()):
    if before is None or after is None:
        return None
    changes = []
    returns = []
    missing_initializers = []
    for key in dict.fromkeys((*before, *after)):
        check_cancelled()
        old, new = before.get(key), after.get(key)
        if (key in before and old is None) or (key in after and new is None):
            continue
        item = {"kind": (new or old).kind}
        if old:
            item["before_line"] = old.line
        if new:
            item["line"] = new.line
        if old and new and old.initializers:
            missing_initializers.extend(removed_initializers(old.initializers, new.initializers, new.line))
        if old and new and old.final_return and new.fallthrough:
            returns.append({"kind": new.kind, "before_line": old.final_return, "line": new.fallthrough,
                            "change": "final_return_removed", "risks": ["possible_implicit_none"]})
        if not old:
            item["change"] = "added"
        elif not new:
            item["change"] = "removed"
        elif (old.binding, old.asynchronous, old.signature) != (new.binding, new.asynchronous, new.signature):
            item["change"] = "signature_changed"
            risks, rejected = _risks(old, new)
            if risks:
                item["risks"] = risks
            if rejected:
                item["rejected_old_call"] = rejected
        else:
            continue
        changes.append(item)
    if not (changes or removed or returns or unresolved or embedded or repeated or assertions
            or missing_initializers or formats or expressions or duplicates):
        return None
    changes.sort(key=lambda row: (not (row.get("risks") or row["change"] == "removed"),
                                  row["kind"] != "constructor"))
    # Prefer a mix of regression types even during a broad cleanup.
    changes = [*assertions[:1], *formats[:1], *missing_initializers[:1], *embedded[:1], *removed[:1], *returns[:1],
               *unresolved[:1], *duplicates[:1], *repeated[:1], *expressions[:2], *changes, *expressions[2:],
               *duplicates[1:],
               *assertions[1:], *missing_initializers[1:],
               *embedded[1:], *unresolved[1:], *removed[1:], *returns[1:], *repeated[1:], *formats[1:]]
    advice = []
    if assertions:
        advice.append("Check whether the test can still fail for the wrong behavior.")
    if any(item["change"] == "parallel_punctuation" for item in formats):
        advice.append("Parallel messages differ in punctuation beside a field. Check the requested wording and tests. "
                      "The comparison cannot determine which style is intended.")
    if any(item["change"] != "parallel_punctuation" for item in formats):
        advice.append("Check format fields, escaped braces and arguments. Use numeric width values separate from display text.")
    if any(item.get("persisting") for item in formats):
        advice.append("An issue introduced earlier is still present at the updated lines. Check it against the failing input.")
    if any(item["change"] == "format_field_reused" for item in formats):
        advice.append("For example, '{0:<{1}}'.format(text, width) takes an independent integer width.")
    if missing_initializers:
        advice.append("Check whether the constructor still sets inherited state and forwards caller options.")
    if embedded:
        advice.append("Check indentation and closing quotes. A header inside a docstring defines nothing.")
    if any(item["change"] == "removed" for item in removed):
        advice.append("Check remaining references to deleted imports.")
    if any(item["change"] == "reexport_removed" for item in removed):
        advice.append("An explicit same-name re-export was removed. Check compatibility for external callers.")
    if duplicates:
        advice.append("Check repeated imports and whether the edit displaced a neighboring line.")
    if returns:
        advice.append("Check whether a previously valid path now returns None.")
    if unresolved:
        advice.append("New unbound references. Check definitions, renamed parameters and calls at the listed lines.")
    if repeated:
        advice.append("A pair of calls now occurs twice in one block. Check for an unintended repeated effect.")
    if expressions:
        advice.append("Review the new expressions for unintended text, redundant operations or overwritten names.")
    if not advice:
        advice.append("Check direct calls, keyword arguments and defaults against the requested contract.")
    return {"changes": changes[:MAX_CHANGES], "omitted": max(0, len(changes) - MAX_CHANGES),
            "review": "Static comparison only. " + " ".join(advice)}


def summary(review, *, allow_repair=True):
    """Short local feedback. Keep identifiers and the original code out of the transcript."""
    labels = []
    for item in review["changes"]:
        if item["kind"] == "expression":
            labels.append(f"L{item['line']} {EXPRESSION_LABELS[item['change']]}")
            continue
        if item["kind"] == "format":
            description = {"missing_format_argument": "missing format argument",
                           "invalid_format_template": "invalid format string or field numbering",
                           "parallel_punctuation": "parallel message punctuation differs",
                           "format_field_reused": "format field reused in its spec, check numeric width"}[item["change"]]
            relation = "compare" if item["change"] == "parallel_punctuation" else "used at"
            status = "still present, " if item.get("persisting") else ""
            labels.append(f"{status}L{item['line']} {description} ({relation} L{item['use_line']})")
            continue
        if item["change"] == "always_truthy":
            labels.append(f"L{item['line']} assertion cannot fail if the condition finishes evaluating")
            continue
        if item["change"] == "empty_test":
            labels.append(f"L{item['line']} test body now empty (assertion in old test at L{item['before_line']})")
            continue
        if item["change"] == "base_init_removed":
            labels.append(f"L{item['line']} lost a base initializer (old L{item['before_line']}). Check inherited state.")
            continue
        if item["change"] == "repeated_calls":
            labels.append(f"L{item['line']}-{item['end_line']} and L{item['other_line']}-{item['other_end_line']} "
                          "repeat the same calls (check intent)")
            continue
        if item["change"] == "inside_docstring":
            labels.append(f"L{item['line']} {item['kind']} header inside a docstring (not defined)")
            continue
        if item["change"] == "unresolved":
            labels.append(f"L{item['line']}:{item['column']} unresolved {item['kind']} (possible NameError)")
            if hint := item.get("sibling_import"):
                labels.append(f"possible definition in patch file {hint['file']} L{hint['definition_line']}, "
                              f"related import L{hint['related_import_line']}. Review with /changes repair-import")
            continue
        if item["change"] == "reexport_removed":
            labels.append(f"explicit re-export removed from old L{item['before_line']} (check public API)")
            continue
        if item["change"] == "duplicate_import":
            labels.append(f"L{item['line']} duplicate import (compare L{item['other_line']})")
            continue
        if item["kind"] == "import":
            labels.append(f"L{item['line']} uses import removed from old L{item['before_line']}")
            continue
        if item["change"] == "final_return_removed":
            labels.append(f"L{item['line']} {item['kind']} may fall through (old return L{item['before_line']})")
            continue
        line = item.get("line") or item["before_line"]
        label = f"L{line} {item['kind']} {item['change'].replace('_', ' ')}"
        if item.get("risks"):
            risks = ", ".join(item["risks"]).replace("_", " ")
            label += f" ({risks})"
        labels.append(label)
    if review["omitted"]:
        labels.append(f"+{review['omitted']} more")
    elif allow_repair and any(change["kind"] == "import" or change["change"] in ("final_return_removed", "base_init_removed")
                             for change in review["changes"]):
        labels.append("try /repair for the latest edit or /changes repair ID")
    return " | ".join(labels)


def repair_clue(item):
    """Exclude ordinary declaration churn from failed-check repair guidance."""
    return (item.get("change") in ("always_truthy", "empty_test", "repeated_calls", "inside_docstring",
                                    "unresolved", "final_return_removed", "base_init_removed", "duplicate_import")
            or item.get("kind") in {"import", "format", "expression"})


def approval_warning(review):
    """Line-only observations. Never replace or abbreviate the proposed diff."""
    issues = [row for row in review["changes"] if row["kind"] in {"format", "expression"} or row["change"] in (
        "always_truthy", "empty_test", "base_init_removed", "unresolved", "reexport_removed", "duplicate_import")]
    return "\n[Python review] " + summary({"changes": issues, "omitted": 0}, allow_repair=False) if issues else ""


def annotate(result, reviews):
    """Attach observations only to matching receipts, without modifying the stored result."""
    if (result.get("approved") is not True or result.get("changed") is not True or "error" in result
            or any(result.get(flag) for flag in ("cancelled", "partial", "outcome", "skipped", "interrupted"))):
        return None
    by_file = {(path, digest): report for path, digest, report in reviews}

    def attach(row):
        digest = row.get("sha256") or row.get("syntax", {}).get("sha256")
        review = by_file.get((row.get("path"), digest))
        if review and row.get("changed") is True:
            return {**row, "python_api_review": review}
        return row

    if "files" in result:
        files = [attach(row) for row in result["files"]]
        if files != result["files"]:
            return {**result, "files": files}
        return None
    value = attach(result)
    return value if value is not result else None
