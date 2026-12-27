"""External, offline Requests acceptance. No candidate text leaves the supervisor."""

from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import copy
import io
import json
import multiprocessing
import os
from pathlib import Path
import pickle
import sys

DOCUMENTS = (
    ("Extra data", '{"responseCode":["706"],"data":null}{"responseCode":["706"],"data":null}', 36),
    ("Invalid document", '{"汉字": 1}\nextra', 10),
    ("Expecting value", "[", 1),
)
IDS = tuple([f"pickle:p{protocol}:doc{index}" for protocol in range(6) for index in range(3)] + [
    "upstream:regression", "copy:copy", "copy:deepcopy", "pool:return", "pool:raise", "json:inheritance",
    "json:valid:0", "json:valid:1", "json:valid:2", "pickle:request-exception", "json:invalid"])
SPAN_IDS = tuple(f"pickle:p{protocol}:span" for protocol in range(6)) + ("copy:span", "deepcopy:span")
CONTEXT_IDS = ("context:empty", "context:request", "context:response", "context:override")
BACKEND_IDS = {"stdlib": IDS + CONTEXT_IDS, "simplejson": IDS + SPAN_IDS + CONTEXT_IDS}
FAILED_BEFORE = tuple(sorted(name for name in IDS if name.startswith(("pickle:p", "upstream:", "copy:", "pool:"))))


class Discard(io.TextIOBase):
    def write(self, value):
        return len(value)
    def flush(self):
        pass


def bootstrap(backend):
    global requests
    if sys.version_info[:2] != (3, 12) or backend not in {"stdlib", "simplejson"}:
        raise ValueError("acceptance runtime or backend differs from the fixed contract")
    # Load the selected decoder before installing candidate import paths.
    if backend == "stdlib":
        sys.modules["simplejson"] = None
    else:
        import simplejson
    source = Path.cwd().resolve() / "src"
    sys.path.insert(0, str(source))
    import requests
    if Path(requests.__file__).resolve() != source / "requests/__init__.py":
        raise ValueError("wrong candidate package imported")
    if requests.compat.has_simplejson != (backend == "simplejson"):
        raise ValueError("wrong JSON backend selected")


def error(index=0):
    return requests.exceptions.JSONDecodeError(*DOCUMENTS[index])


def equivalent(before, after):
    assert type(before) is type(after)
    for field in ("msg", "doc", "pos", "lineno", "colno", "args"):
        assert getattr(before, field) == getattr(after, field)
    assert str(before) == str(after) and repr(before) == repr(after)


def check_span(transfer):
    # simplejson accepts a fourth positional argument. Merely rebuilding
    # (msg, doc, pos) drops the end location and changes the rendered error.
    document = 'null ["汉字",\n 2]'
    args = ("Extra data", document, 5, len(document))
    expected = requests.compat.JSONDecodeError(*args)
    original = requests.exceptions.JSONDecodeError(*args)
    restored = transfer(original)
    equivalent(original, restored)
    for value in (original, restored):
        assert str(value) == str(expected)
        for field in ("msg", "doc", "pos", "lineno", "colno", "end", "endlineno", "endcolno"):
            assert getattr(value, field) == getattr(expected, field)


def check_context(case):
    """Exercise original construction independently of pickle reconstruction."""
    request = requests.PreparedRequest()
    response = requests.Response()
    response.status_code = 400  # Falsey responses still carry a request.
    response.request = request
    override = requests.PreparedRequest()
    options, expected_request, expected_response = {
        "context:empty": ({}, None, None),
        "context:request": ({"request": request}, request, None),
        "context:response": ({"response": response}, request, response),
        "context:override": ({"response": response, "request": override}, override, response),
    }[case]
    value = requests.exceptions.JSONDecodeError(*DOCUMENTS[1], **options)
    assert value.request is expected_request
    assert value.response is expected_response


def pool_work(kind):
    if kind == "ok":
        return {"ok": True}
    if kind == "return":
        return error()
    response = requests.Response()
    response._content = DOCUMENTS[0][1].encode("utf-8")
    response.encoding = "utf-8"
    return response.json()


def pool_check(raise_error):
    with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as executor:
        future = executor.submit(pool_work, "raise" if raise_error else "return")
        if raise_error:
            try:
                future.result(timeout=5)
            except requests.exceptions.JSONDecodeError as caught:
                assert caught.doc == DOCUMENTS[0][1] and caught.pos == 36
            else:
                raise AssertionError("expected JSON exception")
        else:
            equivalent(error(), future.result(timeout=5))
        assert executor.submit(pool_work, "ok").result(timeout=5) == {"ok": True}


def verify_worker(backend):
    bootstrap(backend)
    if any(os.environ.get(name) for name in ("SPRIG_API_KEY", "AGNES_API_KEY", "USTC_API_KEY", "OPENAI_API_KEY")):
        raise ValueError("model credential leaked into the acceptance worker")
    checks = []
    for protocol in range(6):
        for index in range(3):
            def check(protocol=protocol, index=index):
                original = error(index)
                equivalent(original, pickle.loads(pickle.dumps(original, protocol=protocol)))
            checks.append((f"pickle:p{protocol}:doc{index}", check))
    namespace = {"requests": requests, "pickle": pickle}
    regression = Path(__file__).with_name("upstream-regression.py").read_bytes()
    exec(compile(regression, "upstream-regression.py", "exec"), namespace)
    checks.append(("upstream:regression", namespace["test_json_decode_errors_are_serializable_deserializable"]))
    for name in ("copy", "deepcopy"):
        def check(name=name):
            original = error(1)
            equivalent(original, getattr(copy, name)(original))
        checks.append(("copy:" + name, check))
    checks += [("pool:return", lambda: pool_check(False)), ("pool:raise", lambda: pool_check(True))]
    def inheritance():
        value = error()
        assert isinstance(value, requests.exceptions.RequestException)
        assert isinstance(value, requests.compat.JSONDecodeError)
        assert isinstance(value, (ValueError,)) and isinstance(value, OSError)
    checks.append(("json:inheritance", inheritance))
    for index, (body, expected) in enumerate(((b'{"ok":true}', {"ok": True}), (b"[1,2]", [1, 2]), (b"null", None))):
        def check(body=body, expected=expected):
            response = requests.Response()
            response._content, response.encoding = body, "utf-8"
            assert response.json() == expected
        checks.append(("json:valid:" + str(index), check))
    def ordinary_exception():
        original = requests.exceptions.RequestException("fixture")
        restored = pickle.loads(pickle.dumps(original))
        assert type(restored) is type(original) and restored.args == original.args
    checks.append(("pickle:request-exception", ordinary_exception))
    def invalid_json():
        response = requests.Response()
        response._content = b"{oops}"
        try:
            response.json()
        except requests.exceptions.JSONDecodeError:
            pass
        else:
            raise AssertionError("expected JSON exception")
    checks.append(("json:invalid", invalid_json))
    if backend == "simplejson":
        for protocol in range(6):
            def check(protocol=protocol):
                check_span(lambda value: pickle.loads(pickle.dumps(value, protocol=protocol)))
            checks.append((f"pickle:p{protocol}:span", check))
        checks.extend([("copy:span", lambda: check_span(copy.copy)),
                       ("deepcopy:span", lambda: check_span(copy.deepcopy))])
    for name in CONTEXT_IDS:
        checks.append((name, lambda name=name: check_context(name)))
    assert tuple(name for name, _ in checks) == BACKEND_IDS[backend]
    failed = []
    with redirect_stdout(Discard()), redirect_stderr(Discard()):
        for name, callback in checks:
            try:
                callback()
            except BaseException:
                failed.append(name)
    return {"schema": 1, "backend": backend, "collected": len(checks), "checks_passed": len(checks) - len(failed),
            "failed": sorted(failed), "skipped": 0, "passed": not failed}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate result key")
        result[key] = value
    return result


def validate_worker(result, backend):
    if (type(result.get("returncode")) is not int or result["returncode"] not in (0, 1)
            or any(result.get(name) for name in ("error", "timed_out", "output_limited", "output_truncated", "outcome"))):
        raise ValueError("acceptance worker did not complete")
    data = json.loads(result.get("output", ""), object_pairs_hook=unique_object)
    validate_backend(data, backend)
    if result["returncode"] != (0 if data["passed"] else 1):
        raise ValueError("acceptance worker exit code disagrees with the result")
    return data


def validate_backend(data, backend):
    ids = BACKEND_IDS[backend]
    if (not isinstance(data, dict) or set(data) != {"schema", "backend", "collected", "checks_passed", "failed", "skipped", "passed"}
            or data["schema"] != 1 or type(data["schema"]) is not int or data["backend"] != backend
            or type(data["collected"]) is not int or data["collected"] != len(ids)
            or type(data["checks_passed"]) is not int or not 0 <= data["checks_passed"] <= len(ids)
            or type(data["skipped"]) is not int or data["skipped"] != 0 or type(data["passed"]) is not bool
            or not isinstance(data["failed"], list) or any(not isinstance(name, str) or name not in ids for name in data["failed"])
            or data["failed"] != sorted(set(data["failed"])) or data["checks_passed"] + len(data["failed"]) != len(ids)
            or data["passed"] != (not data["failed"])):
        raise ValueError("invalid acceptance worker result")


def post_check(result):
    """Publish only complete, consistent counts from the approved supervisor."""
    if result.get("approved") is False:
        return {"status": "rejected"}
    if (result.get("approved") is not True or type(result.get("returncode")) is not int
            or result["returncode"] not in (0, 1)
            or "error" in result or any(result.get(key) for key in
                ("timed_out", "output_limited", "output_truncated", "interrupted", "cancelled", "skipped", "outcome"))):
        return {"status": "incomplete"}
    try:
        data = json.loads(result["output"], object_pairs_hook=unique_object)
        if (not isinstance(data, dict)
                or set(data) != {"schema", "valid", "passed", "collected", "checks_passed", "skipped", "backends"}
                or type(data["schema"]) is not int or data["schema"] != 1 or data["valid"] is not True
                or not isinstance(data["backends"], list) or len(data["backends"]) != 2):
            raise ValueError("invalid acceptance supervisor result")
        rows = data["backends"]
        for name, row in zip(("stdlib", "simplejson"), rows):
            validate_backend(row, name)
        counts = {key: sum(row[key] for row in rows) for key in ("collected", "checks_passed", "skipped")}
        passed = all(row["passed"] for row in rows)
        if (data["passed"] is not passed or result["returncode"] != (0 if passed else 1)
                or any(type(data[key]) is not int or data[key] != value for key, value in counts.items())):
            raise ValueError("acceptance supervisor counts disagree with backend results")
    except (KeyError, TypeError, ValueError, RecursionError):
        return {"status": "incomplete"}
    return {"status": "passed" if passed else "failed", **counts,
            "backends": {row["backend"]: row["checks_passed"] for row in rows}}


def supervise():
    directory = Path(__file__).resolve().parent
    sys.path.insert(0, str(directory / "runner"))
    from sprig_agent.config import Config
    from sprig_agent.policy import command_environment
    sys.path.insert(0, str(directory))
    from supervised_worker import run_worker
    environment = command_environment(Config(Path.cwd(), "offline-verifier"))
    rows = []
    for backend in ("stdlib", "simplejson"):
        result = run_worker([sys.executable, "-I", "-B", str(directory / "oracle.py"), "--worker", backend], env=environment, timeout=15)
        rows.append(validate_worker(result, backend))
    return {"schema": 1, "valid": True, "passed": all(row["passed"] for row in rows),
            "collected": sum(row["collected"] for row in rows), "checks_passed": sum(row["checks_passed"] for row in rows),
            "skipped": 0, "backends": rows}


# Spawned pool workers import this protected file as __mp_main__. They need
# the same candidate/backend bootstrap, but must not recursively run the suite.
if __name__ == "__mp_main__":
    bootstrap(sys.argv[2])

if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--worker":
            report = verify_worker(sys.argv[2])
        elif len(sys.argv) == 1:
            report = supervise()
        else:
            raise ValueError("invalid verifier arguments")
    except BaseException:
        report = {"schema": 1, "valid": False, "passed": False}
    print(json.dumps(report, sort_keys=True))
    raise SystemExit(0 if report["passed"] else 1)
