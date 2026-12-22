"""Bounded, static call-shape comparisons for approved Python edits."""
import ast
from dataclasses import dataclass
from inspect import Parameter, Signature


MAX_DECLARATIONS = 512
MAX_PARAMETERS = 64
MAX_CHANGES = 3


@dataclass(frozen=True)
class Declaration:
    line: int
    kind: str
    binding: str
    asynchronous: bool
    signature: Signature
    receiver_keyword: str | None


def _declaration(node, method):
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
    return Declaration(node.lineno, kind, binding, isinstance(node, ast.AsyncFunctionDef), signature, receiver)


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
            result[key] = None if key in result else _declaration(node, bool(owner))
    return result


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


def compare(before, after, check_cancelled):
    if before is None or after is None:
        return None
    changes = []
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
    if not changes:
        return None
    changes.sort(key=lambda row: (not (row.get("risks") or row["change"] == "removed"),
                                  row["kind"] != "constructor"))
    return {"changes": changes[:MAX_CHANGES], "omitted": max(0, len(changes) - MAX_CHANGES),
            "review": "Static comparison only. Check direct calls, keyword arguments and defaults "
                      "against the requested contract."}


def summary(review):
    """Short local feedback. Keep identifiers and the original code out of the transcript."""
    labels = []
    for item in review["changes"]:
        line = item.get("line") or item["before_line"]
        label = f"L{line} {item['kind']} {item['change'].replace('_', ' ')}"
        if item.get("risks"):
            risks = ", ".join(item["risks"]).replace("_", " ")
            label += f" ({risks})"
        labels.append(label)
    if review["omitted"]:
        labels.append(f"+{review['omitted']} more")
    return " | ".join(labels)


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
