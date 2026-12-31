"""Multi-file patches through existing revision, approval and provider boundaries."""

from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_size
from sprig_agent.provider import Provider
from sprig_agent.revisions import recent_visible_reads
from sprig_agent.session import SessionStore
from sprig_agent.tools import PATCH_FILES_SCHEMA, Tools
from sprig_agent.tui import ApprovalScreen, TaskInput
from tests import test_tui as ui
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend
from tests.test_named_reads import call


FILES = {"registry.py": "REGISTRY", "dispatch.py": "COMMAND", "exports.py": "PUBLIC"}


def manifest(identities):
    return [{"path": path, "read_id": identities[path], "patch": f'@@\n-{name} = "old"\n+{name} = "new"\n'}
            for path, name in FILES.items()]


def prepare(root):
    for index, (path, name) in enumerate(FILES.items()):
        ending = b"\r\n" if index == 1 else b"\n"
        (root / path).write_bytes(f'{name} = "old"'.encode() + ending)


def tool_result(history, identity):
    return next(json.loads(item["content"]) for item in history if item.get("tool_call_id") == identity)


def offered(payload):
    return {tool.get("function", tool).get("name") for tool in payload.get("tools", ())}


class MultiPatchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        prepare(self.root)
        self.config = Config(self.root, "fixture", api_key="fixture-patch-key")

    def source(self):
        return [(self.root / path).read_bytes() for path in FILES]

    def live_manifest(self, tools):
        return manifest({path: tools.read_file(path)["read_id"] for path in FILES})

    def test_last_step_can_keep_empty_context_in_a_checked_batch_across_protocols(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                prepare(self.root)
                paths = ("registry.py", "dispatch.py")
                for path, ending in zip(paths, (b"\n", b"\r\n")):
                    target = self.root / path
                    target.write_bytes(target.read_bytes() + ending + b"NEXT = 1" + ending)
                expected = [data.replace(b'"old"', b'"new"') for data in self.source()[:2]]
                check = (sys.executable, "-I", "-B", "-c", "from pathlib import Path\n"
                         f"assert [Path(p).read_bytes() for p in {paths!r}] == {expected!r}")
                requests, approvals = [], []

                def propose(payload):
                    ids = {row["path"]: row["read_id"] for row in values(payload)
                           if "content" in row and "read_id" in row}
                    files = [{"path": path, "read_id": ids[path], "patch":
                              f'{header}\n-{FILES[path]} = "old"\n+{FILES[path]} = "new"\n\n NEXT = 1\n'}
                             for path, header in zip(paths, ("@@ -1,3 +1,3 @@", "@@"))]
                    return answer(protocol, stream, calls=[("last", "patch_files", {"files": files})])

                reads = [(f"read{i}", "read_file", {"path": path}) for i, path in enumerate(paths)]
                with backend(protocol, [answer(protocol, stream, calls=reads), propose], requests, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, stream=stream,
                                  max_steps=2, max_context_bytes=16384, checks=(check,))
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Change both defaults, keeping the blank lines")
                self.assertTrue(done)
                self.assertEqual(len(requests), 2)
                self.assertTrue(all(request["bytes"] <= 16384 for request in requests))
                self.assertEqual(tool_result(history, "last")["changed_files"], 2)
                self.assertEqual(len(approvals), 3)
                self.assertIn("registry.py", approvals[0])
                self.assertIn("dispatch.py", approvals[1])
                self.assertEqual(self.source()[:2], expected)

    def test_bad_prefix_can_be_resubmitted_as_lines_without_rereading_or_replaying(self):
        check = (sys.executable, "-I", "-B", "-c", "from pathlib import Path; "
                 "assert 'new' in Path('registry.py').read_text(); "
                 "assert Path('dispatch.py').read_bytes() == b'COMMAND = \"new\"\\r\\n\\r\\nNEXT = 1\\r\\n'")
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                prepare(self.root)
                original = self.source()
                requests, approvals, entries, emitted = [], [], [], []

                def malformed(payload):
                    ids = {row["path"]: row["read_id"] for row in values(payload)
                           if "content" in row and "read_id" in row}
                    entries.extend(manifest(ids)[:2])
                    entries[1]["patch"] += "\n+NEXT = 1\n"
                    return answer(protocol, stream, calls=[("bad", "patch_files", {"files": entries})])

                def correct(payload):
                    self.assertEqual(approvals, [])
                    self.assertEqual(self.source(), original)
                    failed = next(row for row in values(payload) if row.get("stopped_file") == 2)
                    self.assertEqual(failed["edit_failure"]["reason"], "patch_prefix")
                    self.assertEqual(failed["edit_failure"]["patch_line"], 4)
                    self.assertIn("edits", failed["detail"])
                    self.assertTrue(any("[patch] File 2, hunk 1, patch line 4." in text for text in emitted))
                    self.assertEqual(failed["revalidated_read"]["path"], "dispatch.py")
                    key = "input_schema" if protocol == "messages" else "parameters"
                    specs = {t["name"]: t[key]["properties"] for t in
                             (tool.get("function", tool) for tool in payload["tools"])}
                    item = specs["patch_files"]["files"]["items"]
                    self.assertEqual(set(item["required"]), {"path", "read_id"})
                    single = specs["edit_lines"]["edits"]
                    self.assertEqual(set(single["items"]["properties"]), {"start_line", "end_line", "new", "lines"})
                    self.assertEqual(item["properties"]["edits"], single)
                    self.assertEqual(item["properties"]["read_id"], specs["edit_lines"]["read_id"])
                    entry = dict(failed["revalidated_read"])
                    entry["edits"] = [{"start_line": 1, "end_line": 1, "lines": ['COMMAND = "new"', "", "NEXT = 1"]}]
                    return answer(protocol, stream, calls=[("mixed", "patch_files", {"files": [entries[0], entry]})])

                reads = [(f"read{i}", "read_file", {"path": path}) for i, path in enumerate(FILES)]
                replies = [answer(protocol, stream, calls=reads), malformed, correct]
                with backend(protocol, replies, requests, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, stream=stream,
                                  max_steps=3, max_context_bytes=16384, checks=(check,))
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, emitted.append)
                        history, done = agent.run("Update registry and dispatch together")
                        self.assertEqual(len(tools.history.state["records"]), 2)
                self.assertTrue(done)
                self.assertEqual(len(requests), 3)
                self.assertTrue(all(request["bytes"] <= cfg.max_context_bytes for request in requests))
                self.assertEqual(len(approvals), 3)
                self.assertIn("registry.py", approvals[0])
                self.assertIn("dispatch.py", approvals[1])
                self.assertIn("+NEXT = 1", approvals[1])
                self.assertEqual(tool_result(history, "bad")["changed_files"], 0)
                self.assertNotIn("revalidated_read", json.dumps(history))
                self.assertEqual(tool_result(history, "mixed")["changed_files"], 2)
                self.assertEqual(agent.runtime_snapshot()["work"]["edit_outcomes"],
                                 {"preflight_failed": 1, "changed": 1})
                self.assertEqual(self.source()[2], original[2])

    def test_context_preconditions_gate_the_entire_batch_and_still_require_approval(self):
        path = self.root / "dispatch.py"
        path.write_bytes(b"# header\r\n" + path.read_bytes())
        original = self.source()
        approvals = []
        with closing(Tools(self.config, lambda prompt: approvals.append(prompt) or False)) as tools:
            first, second, _ = self.live_manifest(tools)
            body = second["patch"]
            second["patch"] = "@@\n # missing\n" + body
            result = tools.execute("patch_files", {"files": [first, second]})
            self.assertEqual(result["edit_failure"]["reason"], "patch_not_found")
            self.assertEqual(result["stopped_file"], 2)
            self.assertFalse(approvals)
            second["patch"] = "@@\n # header\n" + body
            denied = tools.execute("patch_files", {"files": [second, first]})
            self.assertFalse(denied["approved"])
            self.assertEqual(len(approvals), 1)
            self.assertIn("dispatch.py", approvals[0])
            self.assertEqual(self.source(), original)
            path.write_bytes(original[1] + b"# new\r\n")
            stale = tools.execute("patch_files", {"files": [first, second]})
            self.assertEqual(stale["edit_failure"]["reason"], "stale_revision")
            self.assertEqual(len(approvals), 1)

    def test_carriage_return_in_a_later_hunk_stops_the_whole_batch_before_approval(self):
        (self.root / "dispatch.py").write_bytes(b'COMMAND = "old"\r\nkeep\r\ntail\r\n')
        original = self.source()
        with closing(Tools(self.config, self.fail)) as tools:
            first, second, _ = self.live_manifest(tools)
            second["patch"] = '@@ -1 +1 @@\n-COMMAND = "old"\n+ok\n@@ -3 +3 @@\n-tail\n+new\rextra\n'
            failed = tools.execute("patch_files", {"files": [first, second]})
            self.assertEqual((failed["stopped_file"], failed["changed_files"]), (2, 0))
            self.assertEqual(failed["edit_failure"], {"source": "read_id", "reason": "patch_format",
                                                      "issue": "bare_cr", "hunk": 2, "patch_line": 6})
            self.assertFalse(tools.history.state["records"])
            self.assertEqual(self.source(), original)

    def test_suppressed_blanks_must_be_present_before_approval_and_still_require_consent(self):
        source = self.root / "dispatch.py"
        source.write_bytes(source.read_bytes() + b"\r\n")
        original = self.source()
        approvals = []
        with closing(Tools(self.config, lambda prompt: approvals.append(prompt) or False)) as tools:
            first, second, _ = self.live_manifest(tools)
            second["patch"] += "\n"
            wrong = {**second, "patch": second["patch"] + "\n"}
            rejected = tools.execute("patch_files", {"files": [first, wrong]})
            self.assertEqual(rejected["edit_failure"]["reason"], "patch_prefix")
            self.assertEqual((rejected["stopped_file"], rejected["changed_files"]), (2, 0))
            self.assertFalse(approvals)
            denied = tools.execute("patch_files", {"files": [second, first]})
            self.assertEqual(len(approvals), 1)
            self.assertIn("dispatch.py", approvals[0])
            self.assertFalse(denied["approved"])
            self.assertEqual(denied["changed_files"], 0)
            self.assertEqual(self.source(), original)
            source.write_bytes(original[1] + b"# external change\r\n")
            stale = tools.execute("patch_files", {"files": [first, second]})
            self.assertEqual(stale["edit_failure"]["reason"], "stale_revision")
            self.assertEqual((stale["stopped_file"], stale["changed_files"]), (2, 0))
            self.assertEqual(len(approvals), 1)
            self.assertEqual(self.source()[0], original[0])

    def test_bad_manifests_give_bounded_corrections_without_preflight_or_writes(self):
        original = self.source()
        with closing(Tools(replace(self.config, max_output=256), self.fail)) as tools:
            first, second, _ = self.live_manifest(tools)
            private = "never-echo-this"
            variants = [
                ({"files": [], "extra": private}, "files_field", None),
                ({"files": json.dumps([first, second])}, "files_array", None),
                ({"files": []}, "empty_files", None),
                ({"files": [{"path": first["path"]}]}, "file_entry", 1),
                ({"files": [{**first, "edits": []}]}, "file_entry", 1),
                ({"files": [{"path": first["path"], "read_id": first["read_id"], "edits": []}]}, "file_entry", 1),
                ({"files": [{"path": first["path"], "read_id": first["read_id"], "edits": private}]}, "file_entry", 1),
                ({"files": [first] * 17}, "too_many_files", None),
                ({"files": [first, {**second, private: True}]}, "file_entry", 2),
                ({"files": [first, {**second, "path": None}]}, "file_path", 2),
                ({"files": [first, {**second, "read_id": private}]}, "read_id", 2),
                ({"files": [first, {**second, "patch": ""}]}, "patch_text", 2),
                ({"files": [first, {**first, "path": "./registry.py"}]}, "duplicate_path", 2),
            ]
            for arguments, issue, index in variants:
                with self.subTest(issue=issue):
                    result = tools.execute("patch_files", arguments)
                    self.assertFalse(result.get("changed", True))
                    self.assertNotIn("batch_id", result)
                    self.assertNotIn("stopped_file", result)
                    failure = result["edit_failure"]
                    self.assertEqual(failure["reason"], "patch_manifest")
                    self.assertEqual(failure["issue"], issue)
                    self.assertEqual(failure.get("index"), index)
                    if issue == "files_array":
                        self.assertIn("without quoting", result["error"])
                        self.assertIn("edit_lines", result["error"])
                    raw = json.dumps(result)
                    self.assertLessEqual(len(raw.encode()), 256)
                    for value in (private, first["patch"], first["read_id"], first["path"]):
                        self.assertNotIn(value, raw)
            self.assertEqual(self.source(), original)
            self.assertEqual(tools.review_changes()["records"], [])

    def test_invalid_or_stale_line_edits_in_last_file_stop_all_previews_before_approval(self):
        original = self.source()
        with closing(Tools(replace(self.config, max_output=256), self.fail)) as tools:
            first, second, _ = self.live_manifest(tools)
            second.pop("patch")
            row = {"start_line": 1, "end_line": 1, "lines": ["private-new-content"]}
            for changes in ([row, row], [dict(row, start_line=True)], [dict(row, end_line=2)],
                            [dict(row, lines=["private-new-content\n"])], [dict(row, new="also literal")],
                            [row] * 33, [dict(row, lines=["x" * (512 * 1024)])]):
                failed = tools.execute("patch_files", {"files": [first, {**second, "edits": changes}]})
                self.assertEqual((failed["stopped_file"], failed["changed_files"]), (2, 0))
                self.assertNotIn("batch_id", failed)
                self.assertNotIn("private-new-content", json.dumps(failed))
                self.assertLessEqual(len(json.dumps(failed).encode()), 256)
                self.assertIsNone(tools._edit_batch)
            self.assertEqual(self.source(), original)
            (self.root / "dispatch.py").write_bytes(b'external change\n')
            failed = tools.execute("patch_files", {"files": [first, {**second, "edits": [row]}]})
            self.assertEqual(failed["edit_failure"]["reason"], "stale_revision")
            self.assertEqual(self.source()[0], original[0])
            self.assertEqual(tools.history.state["records"], [])

    def test_repeated_bom_in_second_file_blocks_batch_until_a_fresh_proposal(self):
        path = self.root / "dispatch.py"
        path.write_bytes(b'\xef\xbb\xbfCOMMAND = "old"\r\nSIZE = 3\r\n')
        original, approvals = self.source(), []
        with closing(Tools(self.config, lambda prompt: approvals.append(prompt) or True)) as tools:
            first, second, _ = self.live_manifest(tools)
            second.pop("patch")
            for body in ({"lines": ['\ufeffCOMMAND = "new"', "", "# selected"]},
                         {"new": '\ufeffCOMMAND = "new"\r\n\r\n# selected\r\n'}):
                edit = {"start_line": 1, "end_line": 1, **body}
                failed = tools.execute("patch_files", {"files": [first, {**second, "edits": [edit]}]})
                self.assertEqual(approvals, [])
                self.assertEqual(self.source(), original)
                self.assertEqual((failed["stopped_file"], failed["changed_files"]), (2, 0))
                self.assertEqual(failed["edit_failure"], {"reason": "duplicate_bom", "source": "read_id"})
                self.assertIn("U+FEFF", failed["detail"])
                self.assertNotIn("selected", json.dumps(failed))
                self.assertEqual(tools.history.state["records"], [])
            second["edits"] = [{"start_line": 1, "end_line": 1, "lines": ['COMMAND = "new"', "", "# selected"]}]
            self.assertEqual(tools.execute("patch_files", {"files": [first, second]})["changed_files"], 2)
            self.assertEqual(len(approvals), 2)
            self.assertEqual(path.read_bytes(), b'\xef\xbb\xbfCOMMAND = "new"\r\n\r\n# selected\r\nSIZE = 3\r\n')

    def test_structured_batch_uses_original_coordinates_and_only_compacts_valid_complete_edits(self):
        path = self.root / "registry.py"
        path.write_bytes(b"\xef\xbb\xbfstart\r\nmiddle\r\nend")
        with closing(Tools(self.config, lambda _: True)) as tools:
            first, second, _ = self.live_manifest(tools)
            first.pop("patch")
            second.pop("patch")
            first["edits"] = [{"start_line": 3, "end_line": 3, "new": "tail"},
                              {"start_line": 1, "end_line": 0, "lines": ["头", ""]},
                              {"start_line": 2, "end_line": 2, "lines": []}]
            second["edits"] = [{"start_line": 1, "end_line": 1, "lines": ["changed"]}]
            args = {"files": [first, second]}
            result = tools.execute("patch_files", args)
            self.assertEqual(result["changed_files"], 2)
            self.assertEqual(path.read_bytes(), "\ufeff头\r\n\r\nstart\r\ntail".encode())
            self.assertEqual(self.source()[1], b'changed\r\n')
            for valid in (True, False):
                if not valid:
                    second["edits"][0]["lines"] = ["bad\nline"]
                history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"},
                           call("group", "patch_files", args),
                           {"role": "tool", "tool_call_id": "group", "content": json.dumps(result)},
                           *({"role": "user", "content": "Later"} for _ in range(8))]
                projected, _ = prepare_context(self.config, history, [], compact=True, force=True)
                body = json.loads(projected[2]["tool_calls"][0]["function"]["arguments"])
                self.assertEqual(body.get("completed_files"), 2 if valid else None)
                self.assertEqual(json.loads(history[2]["tool_calls"][0]["function"]["arguments"]), args)
                if valid:
                    self.assertIn("error", tools.execute("patch_files", body))
                else:
                    self.assertEqual(body, args)

    def test_invalid_last_patch_or_stale_id_never_opens_first_approval(self):
        approvals = []
        source = self.source()
        with closing(Tools(self.config, lambda prompt: approvals.append(prompt) or True)) as tools:
            files = self.live_manifest(tools)
            malformed = [*files[:-1], {**files[-1], "patch": '@@\n-PUBLIC = "wrong"\n+PUBLIC = "new"\n'}]
            result = tools.execute("patch_files", {"files": malformed})
            self.assertEqual((result["error"], result["stopped_file"], result["changed_files"]),
                             ("Patch preflight failed", 3, 0))
            self.assertEqual(result["edit_failure"]["reason"], "patch_not_found")
            expired = [*files[:-1], {**files[-1], "read_id": files[0]["read_id"]}]
            failure = tools.execute("patch_files", {"files": expired})
            self.assertEqual(failure["stopped_file"], 3)
            self.assertEqual(failure["edit_failure"]["reason"], "unknown_read_id")
            alias = [files[0], {**files[0], "path": "./registry.py"}]
            self.assertIn("repeats", tools.execute("patch_files", {"files": alias})["error"])
            self.assertIsNone(tools._edit_batch)
            self.assertEqual(approvals, [])
            self.assertEqual(self.source(), source)

    def test_revalidate_an_omitted_or_malformed_manifest_id_before_a_new_batch(self):
        reads = [(f"r{i}", "read_file", {"path": name}) for i, name in enumerate(FILES)]
        for api, stream in product(("chat_completions", "messages", "responses"), (True, False)):
            with self.subTest(api=api, stream=stream):
                prepare(self.root)
                original = self.source()
                requests, approvals, entries = [], [], []

                def wrong(body):
                    ids = {r["path"]: r["read_id"] for r in values(body) if r.get("content") and r.get("read_id")}
                    entries.extend(manifest(ids))
                    bad = dict(entries[-1])
                    if stream:
                        bad.pop("read_id")
                    else:
                        bad["read_id"] = "bad"
                    return answer(api, stream, calls=[("bad", "patch_files", {"files": entries[:2] + [bad]})])

                def correct(body):
                    self.assertEqual(self.source(), original)
                    self.assertEqual(approvals, [])
                    failed, = [r for r in values(body) if r.get("edit_failure")]
                    issue = "file_entry" if stream else "read_id"
                    self.assertEqual(failed["edit_failure"], {"reason": "patch_manifest", "issue": issue, "index": 3})
                    self.assertEqual(failed["revalidated_read"], {k: entries[2][k] for k in ("path", "read_id")})
                    self.assertIn("approval", failed["error"])
                    self.assertNotIn("stopped_file", failed)
                    return answer(api, stream, calls=[("fix", "patch_files", {"files": entries})])

                replies = [answer(api, stream, calls=reads), wrong, correct, answer(api, stream, text="Done")]
                with backend(api, replies, requests, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, proxy="direct", wire_api=api, stream=stream,
                                  max_steps=5, max_context_bytes=24576)
                    with closing(Tools(cfg, lambda q: approvals.append(q) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Update registry")
                self.assertTrue(done)
                self.assertEqual(len(approvals), 3)
                self.assertNotIn("revalidated_read", repr(history))
                self.assertEqual(tool_result(history, "fix")["changed_files"], 3)
                self.assertEqual(self.source(), [v.replace(b"old", b"new") for v in original])

    def test_invalid_manifest_needs_a_fresh_request_and_approval_for_each_correction(self):
        reads = [(f"read{i}", "read_file", {"path": name}) for i, name in enumerate(FILES)]
        for protocol, stream in product(("chat_completions", "responses", "messages"), (True, False)):
            with self.subTest(protocol=protocol, stream=stream):
                prepare(self.root)
                requests, approvals, files = [], [], []

                def wrong(payload):
                    ids = {item["path"]: item["read_id"] for item in values(payload)
                           if "content" in item and "read_id" in item}
                    files.extend(manifest(ids))
                    args = [{**files[0], "patch": ""}] if stream else json.dumps(files[:2])
                    return answer(protocol, stream, calls=[("bad", "patch_files", {"files": args})])

                def correct(payload):
                    self.assertEqual(approvals, [])
                    failure = next(item for item in values(payload) if item.get("reason") == "patch_manifest")
                    self.assertEqual(failure["issue"], "patch_text" if stream else "files_array")
                    tool, args = ("edit_lines", files[0]) if stream else ("patch_files", {"files": files[:2]})
                    return answer(protocol, stream, calls=[("fix", tool, args)])

                replies = [answer(protocol, stream, calls=reads), wrong, correct,
                           answer(protocol, stream, text="Done")]
                with backend(protocol, replies, requests, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, proxy="direct", wire_api=protocol,
                                  stream=stream, max_steps=4, max_context_bytes=16384)
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Update the registry")
                self.assertTrue(done)
                self.assertTrue(all(r["bytes"] <= 16384 for r in requests))
                self.assertEqual(len(approvals), 1 if stream else 2)
                self.assertIn("nonempty patch" if stream else "JSON array", tool_result(history, "bad")["error"])
                self.assertTrue(tool_result(history, "fix")["changed"])
                self.assertEqual(agent.runtime_snapshot()["work"]["edit_outcomes"],
                                 {"invalid_arguments": 1, "changed": 1})
                self.assertEqual(self.source()[0], b'REGISTRY = "new"\n')
                self.assertEqual(self.source()[1], b'COMMAND = "old"\r\n' if stream else b'COMMAND = "new"\r\n')

    def test_single_patch_is_preflighted_and_keeps_the_feedback_turn(self):
        check = (sys.executable, "-I", "-B", "-c", "from pathlib import Path; "
                 "print('checked-registry'); assert 'new' in Path('registry.py').read_text()")
        for protocol, stream in product(("chat_completions", "messages", "responses"), (True, False)):
            with self.subTest(protocol=protocol, stream=stream):
                prepare(self.root)
                captured, approvals = [], []

                def propose(payload):
                    self.assertEqual(offered(payload), {"read_file", "edit_file", "edit_lines", "patch_files"})
                    schema = next(row.get("function", row) for row in payload["tools"]
                                  if row.get("function", row).get("name") == "patch_files")
                    parameters = schema["input_schema" if protocol == "messages" else "parameters"]
                    self.assertEqual(parameters["properties"]["files"]["minItems"], 1)
                    ids = {row["path"]: row["read_id"] for row in values(payload) if "content" in row and "read_id" in row}
                    return answer(protocol, stream, calls=[("one", "patch_files", {"files": manifest(ids)[:1]})])

                def feedback(payload):
                    self.assertEqual(len(approvals), 3)
                    self.assertTrue(any(value.get("returncode") == 0 and "checked-registry" in value.get("output", "")
                                        for value in values(payload)))
                    return answer(protocol, stream, text="Checked")

                replies = [answer(protocol, stream, calls=[(f"r{i}", "read_file", {"path": path})])
                           for i, path in enumerate(FILES)]
                replies.extend([propose, feedback])
                with backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.config, wire_api=protocol, stream=stream, base_url=url, proxy="direct",
                                  checks=(check,), check_before_task=True, check_after_edit=True, max_steps=5,
                                  max_context_bytes=32768)
                    with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Update only the registry")
                        record, = tools.history.state["records"]
                self.assertTrue(done)
                self.assertEqual(len(captured), 5)
                self.assertEqual(agent.work_progress.first_change_step, 4)
                self.assertEqual(len(approvals), 4)
                self.assertEqual([row["sprig_check"] for row in history if "sprig_check" in row],
                                 ["baseline", "edit-check", "acceptance"])
                result = tool_result(history, "one")
                self.assertEqual(record["batch"], {"id": result["batch_id"], "index": 1})
                self.assertEqual((result["requested_files"], result["changed_files"]), (1, 1))
                self.assertEqual(result["files"][0]["path"], "registry.py")
                self.assertEqual(self.source(), [b'REGISTRY = "new"\n', b'COMMAND = "old"\r\n', b'PUBLIC = "old"\n'])

    def test_single_patch_still_needs_a_current_version_and_an_approved_diff(self):
        source = self.source()
        approvals = []
        with closing(Tools(self.config, lambda prompt: approvals.append(prompt) or False)) as tools:
            first, second, _ = self.live_manifest(tools)
            for item, reason in (({**first, "read_id": second["read_id"]}, "unknown_read_id"),
                                 ({**first, "patch": "@@\n-missing\n+updated\n"}, "patch_not_found")):
                result = tools.execute("patch_files", {"files": [item]})
                self.assertEqual(result["edit_failure"]["reason"], reason)
                self.assertEqual(result["stopped_file"], 1)
                self.assertNotIn("batch_id", result)
            with tools.guard_patch(lambda: True):
                result = tools.execute("patch_files", {"files": [first]})
                self.assertIn("superseded", result["error"])
            self.assertFalse(approvals)
            result = tools.execute("patch_files", {"files": [first]})
            self.assertEqual(len(approvals), 1)
            self.assertFalse(result["approved"])
            self.assertFalse(result["partial"])
            self.assertEqual(result["changed_files"], 0)
            self.assertEqual(tools.history.state["records"], [])
            self.assertIsNone(tools._edit_batch)
            self.assertEqual(self.source(), source)

    def test_single_patch_rechecks_file_during_approval_and_supports_undo(self):
        original = self.source()
        path = self.root / "dispatch.py"
        approvals = []

        def decide(prompt):
            approvals.append(prompt)
            if len(approvals) == 1:
                path.write_bytes(b'external\r\n')
            return True

        with closing(Tools(self.config, decide)) as tools:
            args = {"files": self.live_manifest(tools)[1:2]}
            blocked = tools.execute("patch_files", args)
            self.assertEqual(blocked["changed_files"], 0)
            self.assertEqual(path.read_bytes(), b'external\r\n')
            self.assertEqual(tools.history.state["records"], [])
            stale = tools.execute("patch_files", args)
            self.assertEqual(stale["edit_failure"]["reason"], "stale_revision")
            self.assertEqual(len(approvals), 1)
            path.write_bytes(original[1])
            result = tools.execute("patch_files", {"files": self.live_manifest(tools)[1:2]})
            self.assertEqual(path.read_bytes(), b'COMMAND = "new"\r\n')
            self.assertTrue(result["approved"])
            self.assertTrue(tools.change_action("undo")["approved"])
            self.assertEqual(len(approvals), 3)
            self.assertEqual(self.source(), original)

    def test_single_patch_cannot_bypass_tool_availability_or_revocation(self):
        original = self.source()
        prompts = []

        def revoke(prompt):
            prompts.append(prompt)
            tools.config = replace(self.config, disabled_tools=("patch_files",))
            return True

        with closing(Tools(self.config, revoke)) as tools:
            agent = Agent(self.config, None, tools, lambda _: None)
            agent._offered_schemas = agent.schemas
            args = {"files": self.live_manifest(tools)[:1]}
            denied, _ = agent._apply_patch_files(args)
            self.assertIn("not offered", denied["error"])
            self.assertFalse(prompts)
            blocked = tools.execute("patch_files", args)
            self.assertIn("disabled", blocked["detail"])
            self.assertFalse(blocked["changed"])
            self.assertEqual(len(prompts), 1)
            self.assertEqual(tools.history.state["records"], [])
            self.assertEqual(self.source(), original)

    def test_minimum_output_preserves_failed_file_and_hunk_without_a_partial_write(self):
        (self.root / "dispatch.py").write_bytes(b"item\n" * 8)
        with closing(Tools(replace(self.config, max_output=256), lambda _: self.fail("unexpected approval"))) as tools:
            files = self.live_manifest(tools)
            files[1]["patch"] = "@@\n-item\n+updated\n"
            with tools.edit_batch([("edit_lines", item, None) for item in files], model_action=False) as blocked:
                self.assertLessEqual(len(json.dumps(blocked[1]).encode()), 256)
                self.assertEqual(blocked[1]["edit_failure"]["reason"], "patch_ambiguous")
            result = tools.execute("patch_files", {"files": files})
            self.assertLessEqual(len(json.dumps(result).encode()), 256)
            self.assertEqual((result["stopped_file"], result["changed_files"]), (2, 0))
            self.assertEqual(result["edit_failure"]["hunk"], 1)
            self.assertEqual(result["edit_failure"]["reason"], "patch_ambiguous")
            self.assertEqual(tools.review_changes()["records"], [])

    def test_streamed_failed_batch_rereads_both_candidates_then_repairs_only_selected_occurrence(self):
        original = b"version = 1\r\ndef old():\r\n    return False\r\n" + b"\r\n" * 5 + b"def active():\r\n    return False\r\n"
        check = (sys.executable, "-I", "-B", "-c",
                 "import sys; sys.path.insert(0,'.'); import dispatch as d, registry as r; "
                 "assert d.version == 2 and not d.old() and d.active() and r.REGISTRY == 'new'")
        for protocol in ("chat_completions", "messages", "responses"):
            with self.subTest(protocol=protocol):
                prepare(self.root)
                target = self.root / "dispatch.py"
                target.write_bytes(original)
                before = self.source()
                captured, approvals, files = [], [], []

                def propose(payload):
                    ids = {row["path"]: row["read_id"] for row in values(payload) if "content" in row and "read_id" in row}
                    files.extend([{"path": "registry.py", "read_id": ids["registry.py"],
                                   "patch": '@@\n-REGISTRY = "old"\n+REGISTRY = "new"\n'},
                                  {"path": "dispatch.py", "read_id": ids["dispatch.py"],
                                   "patch": "@@\n-version = 1\n+version = 2\n@@\n-    return False\n+    return True\n"}])
                    return answer(protocol, True, calls=[("bad", "patch_files", {"files": files})])

                def reread(payload):
                    rejected = next(row for row in values(payload) if row.get("stopped_file") == 2)
                    failure = rejected["edit_failure"]
                    self.assertEqual(failure["hunk"], 2)
                    self.assertEqual(failure["first_matches"], [3, 10])
                    self.assertEqual(self.source(), before)
                    self.assertFalse(approvals)
                    return answer(protocol, True, calls=[("reread", "read_file", {
                        "path": files[rejected["stopped_file"] - 1]["path"], "ranges": failure["read_ranges"]})])

                def correct(payload):
                    read = next(row for row in values(payload) if row.get("ranges") and "read_id" in row)
                    self.assertIn("2: def old():", read["content"])
                    self.assertIn("9: def active():", read["content"])
                    corrected = dict(files[1], read_id=read["read_id"],
                                     patch=files[1]["patch"].replace(
                                         "@@\n-    return", "@@\n def active():\n-    return"))
                    return answer(protocol, True, calls=[("fix", "patch_files", {"files": [files[0], corrected]})])

                reads = [(f"read{i}", "read_file", {"path": p}) for i, p in enumerate(("registry.py", "dispatch.py"))]
                replies = [answer(protocol, True, calls=reads), propose, reread, correct, answer(protocol, True, text="Done")]
                with backend(protocol, replies, captured, stream=True) as url:
                    config = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, stream=True,
                                     checks=(check,), max_steps=5, max_context_bytes=16384)
                    with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                        history, complete = Agent(config, Provider(config), tools, lambda _: None).run("Update active only")
                self.assertTrue(complete)
                self.assertTrue(all(row["bytes"] <= 16384 for row in captured))
                self.assertEqual(tool_result(history, "fix")["changed_files"], 2)
                self.assertEqual([prompt.split()[0] for prompt in approvals], ["WRITE", "WRITE", "RUN"])
                self.assertEqual(target.read_bytes(), original.replace(b"1", b"2").removesuffix(b"False\r\n") + b"True\r\n")

    def test_refusal_keeps_completed_prefix_and_reports_bounded_detail(self):
        approvals = []
        def decide(prompt):
            approvals.append(prompt)
            return len(approvals) == 1

        with closing(Tools(replace(self.config, max_output=256), decide)) as tools:
            result = tools.execute("patch_files", {"files": self.live_manifest(tools)})
            self.assertEqual((result["changed_files"], result["stopped_file"]), (1, 2))
            self.assertTrue(result["partial"])
            self.assertFalse(result["approved"])
            self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 256)
            self.assertIsNone(tools._edit_batch)
            retained = tools.history.state["records"]
            self.assertEqual([row["path"] for row in retained], ["registry.py"])
            self.assertEqual(retained[0]["batch"]["id"], result["batch_id"])
        self.assertEqual(len(approvals), 2)
        self.assertEqual(self.source(), [b'REGISTRY = "new"\n', b'COMMAND = "old"\r\n', b'PUBLIC = "old"\n'])

    def test_partial_receipts_exclude_uncertain_or_unsettled_entries(self):
        decisions = iter((True, False))
        with closing(Tools(self.config, lambda _: next(decisions))) as tools:
            arguments = {"files": self.live_manifest(tools)}
            result = tools.execute("patch_files", arguments)
        intent = call("partial", "patch_files", arguments)
        row = result["files"][0]
        for override in ({}, {"outcome": "uncertain"}, {"stopped_file": 3}, {"files": [{**row, "file": 2}]}):
            with self.subTest(override=override):
                history = [intent, {"role": "tool", "tool_call_id": "partial",
                                    "content": json.dumps({**result, **override})}]
                expected = [] if override else [(row["path"], row["sha256"], row["read_id"])]
                self.assertEqual(list(recent_visible_reads(history, lambda: None, include_edit_results=True)), expected)

    def test_external_change_during_approval_stops_before_any_patch_write(self):
        def decide(_):
            (self.root / "exports.py").write_bytes(b'PUBLIC = "external"\n')
            return True

        with closing(Tools(self.config, decide)) as tools:
            result = tools.execute("patch_files", {"files": self.live_manifest(tools)})
            self.assertEqual((result["changed_files"], result["stopped_file"]), (0, 1))
            self.assertIn("changed after edit batch preflight", result["detail"])
            self.assertEqual(tools.review_changes()["records"], [])
        self.assertEqual(self.source(), [b'REGISTRY = "old"\n', b'COMMAND = "old"\r\n', b'PUBLIC = "external"\n'])

    def test_tool_is_optional_and_never_bypasses_budget_or_write_settings(self):
        for disabled in ("read_file", "edit_file", "edit_lines", "patch_files"):
            config = replace(self.config, disabled_tools=(disabled,))
            with closing(Tools(config, lambda _: self.fail("unexpected approval"))) as tools:
                self.assertIn("disabled", tools.execute("patch_files", {"files": []})["error"])
        with closing(Tools(replace(self.config, read_only=True), lambda _: self.fail("unexpected approval"))) as tools:
            self.assertFalse(tools.execute("patch_files", {"files": []})["approved"])
        with closing(Tools(self.config, lambda _: self.fail("unexpected approval"))) as tools:
            agent = Agent(self.config, None, tools, lambda _: None)
            call = lambda path: {"id": path, "type": "function", "function": {
                "name": "read_file", "arguments": json.dumps({"path": path})}}
            history = [{"role": "system", "content": "fixture"}, {"role": "user", "content": "coordinate patch"},
                       {"role": "assistant", "content": None, "tool_calls": [call(path) for path in FILES]}]
            history.extend({"role": "tool", "tool_call_id": path, "content": json.dumps(tools.read_file(path))} for path in FILES)
            base_size = request_size(self.config, history, agent.schemas)
            report = {"budget_bytes": base_size, "after_bytes": base_size, "before_bytes": base_size}
            self.assertIs(agent._request_schemas(history, report), agent.schemas)
            report["budget_bytes"] = self.config.max_context_bytes
            self.assertEqual(agent._request_schemas(history, report)[-1], PATCH_FILES_SCHEMA)
            self.assertGreater(report["after_bytes"], base_size)
            single = [*history[:2], {**history[2], "tool_calls": history[2]["tool_calls"][:1]}, history[3]]
            self.assertIs(agent._request_schemas(single, report, resumed_paths=("./registry.py",)), agent.schemas)
            self.assertEqual(agent._request_schemas(single, report, resumed_paths=("dispatch.py",))[-1], PATCH_FILES_SCHEMA)

    def test_three_protocols_prepare_one_patch_with_independent_stage_and_final_checks(self):
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream):
                    prepare(self.root)
                    self.run_protocol(protocol, stream)

    def test_repair_unanchored_patch_with_the_same_grep_versions_without_extra_reads(self):
        check = (sys.executable, "-I", "-B", "-c", "from pathlib import Path; "
                 "assert Path('dispatch.py').read_bytes() == b'COMMAND = \"old\"\\r\\nadded = 1\\r\\n'")
        for protocol in ("chat_completions", "messages", "responses"):
            prepare(self.root)
            before = self.source()
            captured, approvals, proposed, emitted = [], [], [], []

            def propose(payload):
                schema = next(row.get("function", row) for row in payload["tools"]
                              if row.get("function", row).get("name") == "patch_files")
                self.assertIn("@@\n existing\n+added", schema["description"])
                result = next(row for row in values(payload) if "match_reads" in row)
                proposed.extend(manifest({row["path"]: row["read_id"] for row in result["match_reads"]}))
                proposed[1]["patch"] = "@@\n+added = 1\n"
                return answer(protocol, True, calls=[("bad", "patch_files", {"files": proposed})])

            def repair(payload):
                blocked = next(row for row in values(payload) if row.get("stopped_file") == 2)
                self.assertEqual(blocked["edit_failure"]["issue"], "missing_anchor")
                self.assertEqual(blocked["edit_failure"]["patch_line"], 1)
                self.assertIn("one space", blocked["detail"])
                self.assertEqual(self.source(), before)
                self.assertFalse(approvals)
                self.assertTrue(any("[patch] File 2, hunk 1, patch line 1." in line for line in emitted))
                proposed[1]["patch"] = '@@\n COMMAND = "old"\n+added = 1\n'
                return answer(protocol, True, calls=[("correct", "patch_files", {"files": proposed})])

            replies = [answer(protocol, True, calls=[("find", "grep", {"pattern": "old"})]), propose, repair]
            with self.subTest(protocol=protocol), backend(protocol, replies, captured, stream=True) as url:
                config = replace(self.config, wire_api=protocol, stream=True, base_url=url, proxy="direct",
                                 max_steps=3, max_context_bytes=16384, checks=(check,))
                with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                    history, done = Agent(config, Provider(config), tools, emitted.append).run("Update the three files")
                self.assertTrue(done)
                self.assertEqual(len(captured), 3)
                self.assertEqual(len(approvals), 4)
                self.assertEqual(tool_result(history, "correct")["changed_files"], 3)

    def test_one_default_grep_supports_a_final_three_file_patch_and_separate_check(self):
        check = (sys.executable, "-I", "-B", "-c", "from pathlib import Path; "
                 "assert all('new' in Path(p).read_text() for p in ('registry.py','dispatch.py','exports.py'))")
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                prepare(self.root)
                captured, approvals = [], []

                def propose(payload):
                    self.assertIn("patch_files", offered(payload))
                    result = next(row for row in values(payload) if "match_reads" in row)
                    self.assertEqual({hit["path"] for hit in result["matches"]}, set(FILES))
                    ids = {row["path"]: row["read_id"] for row in result["match_reads"]}
                    return answer(protocol, stream, calls=[("change", "patch_files", {"files": manifest(ids)})])

                args = {"pattern": "old"}
                if stream:
                    args["matches_per_file"] = 12
                replies = [answer(protocol, stream, calls=[("find", "grep", args)]), propose]
                with (self.subTest(protocol=protocol, stream=stream),
                      backend(protocol, replies, captured, stream=stream) as url):
                    config = replace(self.config, wire_api=protocol, stream=stream, base_url=url, proxy="direct",
                                     max_steps=2, max_context_bytes=16384, checks=(check,))
                    with closing(Tools(config, lambda description: approvals.append(description) or True)) as tools:
                        history, done = Agent(config, Provider(config), tools, lambda _: None).run("Update all three")
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 2)
                    self.assertEqual(len(approvals), 4)
                    self.assertTrue(all(b'"new"' in data for data in self.source()))
                    self.assertTrue(any(row.get("sprig_check") == "acceptance" for row in history))
                    self.assertEqual(tool_result(history, "change")["changed_files"], 3)
                    if stream:
                        self.assertEqual(tool_result(history, "find")["limited_files"], 0)

    def test_stage_failure_keeps_batch_repair_available_with_verified_edit_receipts(self):
        paths = tuple(FILES)[:2]
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream):
                    prepare(self.root)
                    captured, approvals = [], []

                    def patch(identity, previous, replacement, ids):
                        files = [{"path": path, "read_id": ids[path],
                                  "patch": f'@@\n-{FILES[path]} = "{previous}"\n+{FILES[path]} = "{replacement}"\n'}
                                 for path in paths]
                        return answer(protocol, stream, calls=[(identity, "patch_files", {"files": files})])

                    def first(payload):
                        ids = {row["path"]: row["read_id"] for row in values(payload)
                               if row.get("path") in paths and "read_id" in row}
                        return patch("first", "old", "draft", ids)

                    def repair(payload):
                        failure = next(row for row in values(payload) if row.get("returncode") == 1)
                        self.assertIn("INCOMPLETE_VARIANT", failure["output"])
                        if "patch_files" not in offered(payload):
                            return answer(protocol, stream, text="Batch repair unavailable")
                        receipt = next(row for row in values(payload) if row.get("changed_files") == 2 and "files" in row)
                        ids = {entry["path"]: entry["read_id"] for entry in receipt["files"]}
                        self.assertEqual(set(ids), set(paths))
                        return patch("repair", "draft", "new", ids)

                    reads = answer(protocol, stream, calls=[(f"read-{index}", "read_file", {"path": path})
                                                            for index, path in enumerate(paths)])
                    check = (sys.executable, "-I", "-B", "-c", "from pathlib import Path; import sys; "
                             f"ok = all('new' in Path(p).read_text() for p in {paths!r}); "
                             "print('PASS' if ok else 'INCOMPLETE_VARIANT'); sys.exit(0 if ok else 1)")
                    with backend(protocol, [reads, first, repair], captured, stream=stream) as url:
                        config = replace(self.config, base_url=url, wire_api=protocol, stream=stream, proxy="direct",
                                         checks=(check,), check_after_edit=True, max_steps=3, max_context_bytes=20000)
                        with closing(Tools(config, lambda text: approvals.append(text) or True)) as tools:
                            history, complete = Agent(config, Provider(config), tools, lambda _: None).run("Update both files")
                    self.assertTrue(complete)
                    self.assertEqual(len(captured), 3)
                    self.assertEqual(len(approvals), 6)
                    self.assertIn("patch_files", offered(captured[-1]["body"]))
                    self.assertEqual([row["sprig_check"] for row in history if "sprig_check" in row],
                                     ["edit-check", "acceptance"])
                    self.assertEqual(self.source(), [b'REGISTRY = "new"\n', b'COMMAND = "new"\r\n', b'PUBLIC = "old"\n'])

    def test_edit_receipts_need_visible_current_handles_for_batch_availability(self):
        with closing(Tools(self.config, lambda _: True)) as tools:
            agent = Agent(self.config, None, tools, lambda _: None)
            history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"}]
            paths = tuple(FILES)[:2]
            for index, path in enumerate(paths):
                arguments = {"path": path, "old": '"old"', "new": '"draft"'}
                result = tools.execute("edit_file", arguments)
                identity = f"edit-{index}"
                history.extend([call(identity, "edit_file", arguments),
                                {"role": "tool", "tool_call_id": identity, "content": json.dumps(result)}])

            def schemas(messages):
                size = request_size(self.config, messages, agent.schemas)
                return agent._request_schemas(messages, {"budget_bytes": self.config.max_context_bytes,
                                                         "after_bytes": size, "before_bytes": size})

            self.assertIn(PATCH_FILES_SCHEMA, schemas(history))
            self.assertEqual(list(agent._visible_edit_reads(history)), [])  # A receipt does not add visible source text.
            final = json.loads(history[-1]["content"])
            for override in ({"context_elided": True}, {"path": paths[0]}, {"partial": True}):
                visible = [*history[:-1], {**history[-1], "content": json.dumps({**final, **override})}]
                self.assertNotIn(PATCH_FILES_SCHEMA, schemas(visible))
            self.assertNotIn(PATCH_FILES_SCHEMA, schemas([*history, {"role": "user", "content": "next task"}]))

            recorded = tools.read_versions.snapshot()
            owner = (tools.config, tools._conversation_version)
            tools.read_versions.clear()
            (self.root / paths[1]).write_bytes(b'COMMAND = "external"\r\n')
            tools.revalidate_check_reads(recorded, owner, tools.jobs.revision)
            self.assertNotIn(PATCH_FILES_SCHEMA, schemas(history))
            self.assertIn(json.loads(history[3]["content"])["read_id"], dict(tools.read_versions.snapshot()))

    def test_saved_task_offers_multi_patch_with_revalidated_source_on_first_request(self):
        protocol, captured, approvals, old_ids = "chat_completions", [], [], {}
        history = [{"role": "system", "content": "fixture"}, {"role": "user", "content": "Coordinate the three files"}]
        with closing(Tools(self.config, self.fail)) as tools:
            for index, path in enumerate(FILES):
                identity = f"old-read-{index}"
                result = tools.read_file(path)
                old_ids[path] = result["read_id"]
                history.extend([call(identity, "read_file", {"path": path}),
                                {"role": "tool", "tool_call_id": identity, "content": json.dumps(result)}])

        def patch(payload):
            self.assertIn("patch_files", offered(payload))
            prompt = payload["messages"][0]["content"]
            rows = json.loads(prompt.rsplit("\n", 1)[-1])
            identities = {row["path"]: row["read_id"] for row in rows}
            self.assertEqual({row["path"]: row["previous_read_id"] for row in rows}, old_ids)
            self.assertTrue(set(identities.values()).isdisjoint(old_ids.values()))
            return answer(protocol, False, calls=[("resumed-patch", "patch_files", {"files": manifest(identities)})])

        checks = ((sys.executable, "-I", "-B", "-c",
                   "from pathlib import Path; assert all('new' in Path(p).read_text() for p in " + repr(list(FILES)) + ")"),)
        with tempfile.TemporaryDirectory() as folder, backend(protocol, [patch], captured) as url:
            config = replace(self.config, base_url=url, proxy="direct", checks=checks, max_steps=1)
            with closing(SessionStore(Path(folder) / "sessions", config)) as store:
                store.ensure_new("task")
                store.save("task", history)
                restored = store.load("task")
            with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                result, complete = Agent(config, Provider(config), tools, lambda _: None).run(messages=restored)
        self.assertTrue(complete)
        self.assertEqual(len(captured), 1)
        self.assertEqual(tool_result(result, "resumed-patch")["changed_files"], 3)
        self.assertEqual([prompt.split()[0] for prompt in approvals], ["WRITE", "WRITE", "WRITE", "RUN"])
        self.assertEqual([row["sprig_check"] for row in result if "sprig_check" in row], ["acceptance"])
        self.assertEqual(self.source(), [b'REGISTRY = "new"\n', b'COMMAND = "new"\r\n', b'PUBLIC = "new"\n'])

    def test_saved_patch_receipts_restore_current_versions_and_skip_a_changed_file(self):
        paths = tuple(FILES)
        for protocol, refused in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, refused=refused), tempfile.TemporaryDirectory() as folder:
                prepare(self.root)
                captured, approvals = [], []

                def repair(payload):
                    if "patch_files" not in offered(payload):
                        return answer(protocol, False, text="No batch repair available")
                    if protocol == "messages":
                        prompt = payload["system"][0]["text"]
                    else:
                        prompt = payload["input" if protocol == "responses" else "messages"][0]["content"]
                    rows = json.loads(prompt.rsplit("\n", 1)[-1])
                    self.assertEqual({row["path"]: row["previous_read_id"] for row in rows},
                                     {row["path"]: row["read_id"] for row in receipt["files"] if row["path"] in paths[:2]})
                    self.assertTrue(all(row["read_id"] != row["previous_read_id"] for row in rows))
                    proposals = [{"path": row["path"], "read_id": row["read_id"],
                                  "patch": f'@@\n-{FILES[row["path"]]} = "new"\n+{FILES[row["path"]]} = "final"\n'}
                                 for row in rows]
                    return answer(protocol, False, calls=[("repair", "patch_files", {"files": proposals})])

                check = (sys.executable, "-I", "-B", "-c", "from pathlib import Path; "
                         f"assert all('final' in Path(p).read_text() for p in {paths[:2]!r}); "
                         f"assert 'old' in Path({paths[2]!r}).read_text()")
                with backend(protocol, [repair], captured) as url:
                    config = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, checks=(check,), max_steps=1)
                    history = [{"role": "system", "content": "fixture"}, {"role": "user", "content": "Coordinate updates"}]
                    initial_approvals = []

                    def decide(prompt):
                        initial_approvals.append(prompt)
                        return not refused or len(initial_approvals) <= 2

                    with closing(Tools(config, decide)) as initial:
                        for index, path in enumerate(paths[:2] if refused else paths):
                            identity = f"read-{index}"
                            result = initial.read_file(path)
                            history.extend([call(identity, "read_file", {"path": path}),
                                            {"role": "tool", "tool_call_id": identity, "content": json.dumps(result)}])
                        args = {"files": self.live_manifest(initial)}
                        receipt = initial.execute("patch_files", args)
                        self.assertEqual(receipt["changed_files"], 2 if refused else 3)
                        self.assertEqual(receipt["approved"], not refused)
                        self.assertEqual(len(initial_approvals), 3)
                        if refused:
                            self.assertEqual(receipt["stopped_file"], 3)
                        history.extend([call("first", "patch_files", args),
                                        {"role": "tool", "tool_call_id": "first", "content": json.dumps(receipt)}])
                    with closing(SessionStore(Path(folder) / "sessions", config)) as store:
                        store.ensure_new("task")
                        store.save("task", history)
                        restored = store.load("task")
                    if not refused:
                        # The third file matches its older read, but not its latest edit receipt.
                        (self.root / paths[2]).write_bytes(b'PUBLIC = "old"\n')
                    with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                        result, done = Agent(config, Provider(config), tools, lambda _: None).run(messages=restored)
                self.assertTrue(done)
                self.assertEqual(len(captured), 1)
                self.assertEqual(tool_result(result, "repair")["changed_files"], 2)
                self.assertEqual(tool_result(result, "first"), receipt)
                self.assertEqual([prompt.split()[0] for prompt in approvals], ["WRITE", "WRITE", "RUN"])
                self.assertEqual(self.source(), [b'REGISTRY = "final"\n', b'COMMAND = "final"\r\n', b'PUBLIC = "old"\n'])

    def run_protocol(self, protocol, stream, *, steer=False):
        captured, approvals, pending, dispatched = [], [], [], []
        reads = [("read" + str(index), "read_file", {"path": path}) for index, path in enumerate(FILES)]
        patch_arguments = {}

        def patch(payload):
            self.assertIn("patch_files", offered(payload))
            identities = {item["path"]: item["read_id"] for item in values(payload)
                          if isinstance(item.get("read_id"), str) and item.get("path") in FILES}
            patch_arguments.update(files=manifest(identities))
            return answer(protocol, stream, calls=[("group", "patch_files", patch_arguments)])

        def done(payload):
            if steer:
                self.assertIn("Keep only the first file", json.dumps(payload, ensure_ascii=False))
            return answer(protocol, stream, text="Done")

        def approve(prompt):
            approvals.append(prompt)
            if steer and prompt.startswith('WRITE "registry.py"'):
                pending.append("Keep only the first file")
            return True

        def receive():
            queued = list(pending)
            pending.clear()
            return queued

        class ObservedTools(Tools):
            def execute(self, name, arguments):
                dispatched.append(name)
                return super().execute(name, arguments)

        checks = ((sys.executable, "-I", "-B", "-c",
                   "from pathlib import Path; assert all('new' in Path(p).read_text() for p in " + repr(list(FILES)) + ")"),)
        responses = [answer(protocol, stream, calls=reads), patch, done]
        with backend(protocol, responses, captured, stream=stream) as url:
            config = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, stream=stream,
                             checks=() if steer else checks, check_after_edit=not steer, max_steps=3,
                             max_context_bytes=16384)
            with closing(ObservedTools(config, approve)) as tools:
                agent = Agent(config, Provider(config), tools, lambda _: None, receive_input=receive)
                history, complete = agent.run("Coordinate changes across three files")
                self.assertIsNone(tools._patch_superseded)
        self.assertTrue(complete)
        work = agent.runtime_snapshot()["work"]
        self.assertEqual((work["edit_proposals"], work["first_change_step"]), (1, 2))
        self.assertEqual(work["edit_outcomes"], {"partial" if steer else "changed": 1})
        self.assertEqual(dispatched.count("patch_files"), 1)
        self.assertEqual(len(captured), 3)
        self.assertNotIn("patch_files", offered(captured[0]["body"]))
        self.assertTrue(all(row["bytes"] <= 16384 for row in captured))
        result = tool_result(history, "group")
        if steer:
            self.assertEqual((result["changed_files"], result["stopped_file"]), (1, 2))
            self.assertIn("user guidance", result["error"])
            self.assertEqual(len(approvals), 1)
            self.assertEqual(self.source(), [b'REGISTRY = "new"\n', b'COMMAND = "old"\r\n', b'PUBLIC = "old"\n'])
            return
        self.assertEqual(result["changed_files"], 3)
        self.assertEqual(len(approvals), 5)
        self.assertEqual([item["sprig_check"] for item in history if "sprig_check" in item], ["edit-check", "acceptance"])
        self.assertEqual(self.source(), [b'REGISTRY = "new"\n', b'COMMAND = "new"\r\n', b'PUBLIC = "new"\n'])
        if protocol == "chat_completions":
            tail = [{"role": "user", "content": f"Later task {index}"} for index in range(8)]
            compacted, _ = prepare_context(config, [*history, *tail], [], compact=True, force=True)
            old = next(call for row in compacted for call in row.get("tool_calls", []) if call["id"] == "group")
            self.assertEqual(json.loads(old["function"]["arguments"])["completed_files"], 3)

    def test_new_guidance_between_patch_files_settles_only_completed_prefix(self):
        self.run_protocol("chat_completions", True, steer=True)


class MultiPatchTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click

    async def test_real_tui_dispatch_opens_each_approval_and_keeps_rejected_suffix_untouched(self):
        await self.review_batch(structured=False)

    async def test_structured_proposal_still_asks_for_each_file_and_respects_escape(self):
        await self.review_batch(structured=True)

    async def review_batch(self, *, structured):
        prepare(self.root)
        protocol, captured = "responses", []
        reads = [(f"read-{index}", "read_file", {"path": path}) for index, path in enumerate(FILES)]

        def patch(payload):
            identities = {item["path"]: item["read_id"] for item in values(payload)
                          if isinstance(item.get("read_id"), str) and item.get("path") in FILES}
            entries = manifest(identities)
            if structured:
                for entry in entries[:2]:
                    entry.pop("patch")
                    entry["edits"] = [{"start_line": 1, "end_line": 1,
                                       "lines": [FILES[entry["path"]] + ' = "new"']}]
            return answer(protocol, True, calls=[("group", "patch_files", {"files": entries})])

        scripted = [answer(protocol, True, calls=reads), patch, answer(protocol, True, text="Reviewed")]
        with backend(protocol, scripted, captured, stream=True) as url:
            self.config = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, stream=True)
            app = self.app(Provider(self.config))
            async with app.run_test(size=(80, 24)) as pilot:
                editor = app.query_one("#task", TaskInput)
                editor.load_text("Coordinate the three fixture files")
                editor.focus()
                await pilot.press("enter")
                await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen) and "registry.py" in app.screen.description)
                await self.click(pilot, "#approve")
                await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen) and "dispatch.py" in app.screen.description)
                await pilot.press("escape")
                await self.until(pilot, lambda: not app.busy)
                result = tool_result(app.messages, "group")
                self.assertEqual((result["changed_files"], result["stopped_file"]), (1, 2))
                self.assertFalse(result["approved"])
        self.assertEqual((self.root / "registry.py").read_bytes(), b'REGISTRY = "new"\n')
        self.assertEqual((self.root / "dispatch.py").read_bytes(), b'COMMAND = "old"\r\n')
        self.assertEqual((self.root / "exports.py").read_bytes(), b'PUBLIC = "old"\n')
