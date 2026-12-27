"""Exact text edits can share a manifest with version-pinned line changes."""
from contextlib import closing
from dataclasses import replace
from itertools import product
from pathlib import Path
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context_edits import completed_paths
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import FILES, manifest, prepare, tool_result
from tests.test_native_protocols import backend


class BoundReplacementsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.cfg = Config(self.root, "fixture", proxy="direct", syntax_guard=True, max_steps=3)
        self.prompts = []
        self.tools = Tools(self.cfg, lambda p: self.prompts.append(p) or True)
        self.addCleanup(self.tools.close)
        prepare(self.root)

    @staticmethod
    def mixed(ids):
        first, second, third = manifest(ids)
        second.pop("patch")
        second["replacements"] = [{"old": "COMMAND", "new": "名称"}, {"old": '"old"', "new": '"新"'}]
        third.pop("patch")
        third["edits"] = [{"start_line": 1, "end_line": 1, "lines": ['PUBLIC = "new"']}]
        return {"files": [first, second, third]}

    def proposal(self, tools=None):
        tools = tools or self.tools
        return self.mixed({name: tools.read_file(name)["read_id"] for name in FILES})

    def snapshot(self):
        return [(self.root / name).read_bytes() for name in FILES]

    def test_exact_substitutions_and_numbered_lines_share_preflight_receipts_and_undo(self):
        previous = self.snapshot()
        args = self.proposal()
        receipt = self.tools.execute("patch_files", args)
        self.assertEqual(receipt.get("changed_files"), 3, receipt)
        self.assertEqual(len(self.prompts), 3)
        self.assertIn('名称 = "新"', self.prompts[1])
        self.assertEqual(self.snapshot()[1], '名称 = "新"\r\n'.encode())
        self.assertEqual(completed_paths("patch_files", args, receipt, self.tools._check_cancelled),
                         {"paths": list(FILES)})
        self.assertEqual({row["batch"]["id"] for row in self.tools.history.state["records"]}, {receipt["batch_id"]})
        self.assertTrue(all("read_id" in row for row in receipt["files"]))
        self.assertEqual(self.tools.change_action("undo-batch")["completed"], 3)
        self.assertEqual(len(self.prompts), 6)
        self.assertEqual(self.snapshot(), previous)

    def test_unique_text_is_still_rejected_if_source_changes_outside_the_match(self):
        args = self.proposal()
        path = self.root / "dispatch.py"
        path.write_bytes(path.read_bytes() + b"# updated elsewhere\r\n")
        current = self.snapshot()
        result = self.tools.execute("patch_files", args)
        self.assertEqual(result["stopped_file"], 2)
        self.assertEqual(result["edit_failure"]["reason"], "stale_revision")
        self.assertFalse(self.prompts)
        self.assertEqual(self.snapshot(), current)
        self.assertFalse(self.tools.history.state["records"])

    def test_optional_read_id_on_edit_file_cannot_create_or_mix_revisions(self):
        path = self.root / "registry.py"
        first = self.tools.read_file(path.name)
        args = {"path": path.name, "read_id": first["read_id"], "old": "old", "new": "first"}
        for extra in ({"read_id": None}, {"path": "not-there.txt", "old": ""},
                      {"read_id": self.tools.read_file("dispatch.py")["read_id"]}, {"sha256": first["sha256"]},
                      {"line_edits": []}, {"line_patch": "@@\n-old\n+new"}):
            with self.subTest(extra=extra):
                self.assertIn("error", self.tools.execute("edit_file", {**args, **extra}))
        self.assertFalse(self.prompts)
        self.assertFalse((self.root / "not-there.txt").exists())
        written = self.tools.execute("edit_file", args)
        self.assertTrue(written["changed"])
        self.assertEqual(completed_paths("edit_file", args, written, self.tools._check_cancelled), {"path": path.name})
        self.assertIn("error", self.tools.execute("edit_file", args))
        self.assertEqual(path.read_bytes(), b'REGISTRY = "first"\n')
        self.assertEqual(len(self.prompts), 1)

    def test_bad_arguments_never_bypass_preflight_or_mutate_the_first_file(self):
        original = self.snapshot()
        for edits in ([], "not an array", [{"old": "", "new": "invalid"}], [{"old": "COMMAND", "new": 1}],
                      [{"old": "not present", "new": "a"}], [{"old": "M", "new": "z"}],
                      [{"old": "COMMAND", "new": "bad("}],
                      [{"old": "COMMAND", "new": "other"}, {"old": "MAND", "new": "tail"}],
                      [{"old": "COMMAND", "new": "other", "extra": "private-value"}],
                      [{"old": "COMMAND", "new": "other"}] * 33):
            with self.subTest(edits=edits):
                args = self.proposal()
                args["files"][1]["replacements"] = edits
                result = self.tools.execute("patch_files", args)
                self.assertIn("error", result)
                self.assertNotIn("private-value", str(result))
                self.assertFalse(self.prompts)
                self.assertEqual(self.snapshot(), original)
        args = self.proposal()
        args["files"][1]["edits"] = []
        self.assertIn("error", self.tools.execute("patch_files", args))
        self.assertFalse(self.prompts)

    def test_decline_and_version_retirement_during_approval_block_the_suffix(self):
        for expire in (True, False):
            prepare(self.root)
            prompts = []

            def decide(text):
                prompts.append(text)
                if len(prompts) == 2 and expire:
                    tools.read_versions.discard(("dispatch.py",))
                return len(prompts) != 2 or expire

            with closing(Tools(self.cfg, decide)) as tools:
                original = self.snapshot()
                result = tools.execute("patch_files", self.proposal(tools))
            self.assertTrue(result["partial"])
            self.assertEqual(result["changed_files"], 1)
            self.assertEqual(result["stopped_file"], 2)
            self.assertEqual(len(prompts), 2)
            self.assertEqual(self.snapshot()[1:], original[1:])

    def test_read_only_and_disabled_tools_cannot_use_bound_replacements(self):
        original = self.snapshot()
        for name in ("read_file", "edit_file", "edit_lines", "patch_files", "read_only"):
            cfg = replace(self.cfg, read_only=True) if name == "read_only" else replace(
                self.cfg, disabled_tools=(name,))
            with self.subTest(name=name), closing(Tools(cfg, self.fail)) as tools:
                ids = {path: "r0123456789ab-1" for path in FILES} if name == "read_file" else {
                    path: tools.read_file(path)["read_id"] for path in FILES}
                result = tools.execute("patch_files", self.mixed(ids))
                self.assertIn("error", result)
                if name != "patch_files":
                    result = tools.execute("edit_file", {"path": "registry.py", "read_id": ids["registry.py"],
                                                         "old": "old", "new": "unsafe"})
                    self.assertIn("error", result)
                self.assertEqual(self.snapshot(), original)

    def test_pinned_substitution_cannot_add_a_second_byte_order_mark(self):
        path = self.root / "dispatch.py"
        marker = b"\xef\xbb\xbf"
        path.write_bytes(marker + path.read_bytes())
        args = self.proposal()
        args["files"][1]["replacements"][0]["new"] = "\ufeffCOMMAND"
        before = self.snapshot()
        result = self.tools.execute("patch_files", args)
        self.assertEqual(result["edit_failure"]["reason"], "duplicate_bom")
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.prompts)

    def test_pinned_edit_retries_only_with_an_independently_visible_file_version(self):
        captured = []

        def retry(body):
            correction = next(r["revalidated_read"] for r in values(body) if "revalidated_read" in r)
            return answer("messages", True, calls=[
                ("fixed", "edit_file", {**correction, "old": "old", "new": "updated"})])

        args = {"path": "registry.py", "read_id": "r0123456789ab-1", "old": "old", "new": "bad"}
        replies = [answer("messages", True, calls=[("read", "read_file", {"path": "registry.py"})]),
                   answer("messages", True, calls=[("stale", "edit_file", args)]), retry,
                   answer("messages", True, text="Done.")]
        with backend("messages", replies, captured, stream=True) as url:
            cfg = replace(self.cfg, base_url=url, wire_api="messages", stream=True, max_steps=4)
            with closing(Tools(cfg, lambda p: self.prompts.append(p) or True)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Update registry.")
        self.assertTrue(done)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(tool_result(history, "stale")["edit_failure"]["reason"], "unknown_read_id")
        self.assertNotIn("revalidated_read", tool_result(history, "stale"))
        self.assertEqual(self.snapshot()[0], b'REGISTRY = "updated"\n')

    def test_three_protocols_review_each_diff_and_validate_each_result(self):
        for protocol, stream in product(("messages", "responses", "chat_completions"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                prepare(self.root)
                proposals, captured = [], []

                def propose(payload):
                    props = {t["name"]: t.get("parameters", t.get("input_schema"))["properties"] for t in
                             (tool.get("function", tool) for tool in payload["tools"])}
                    self.assertIn("read_id", props["edit_file"])
                    self.assertIn("replacements", props["patch_files"]["files"]["items"]["properties"])
                    ids = {v["path"]: v["read_id"] for v in values(payload)
                           if isinstance(v.get("path"), str) and v["path"] in FILES and "read_id" in v}
                    return answer(protocol, stream, calls=[("combined", "patch_files", self.mixed(ids))])

                reads = [(f"read{i}", "read_file", {"path": p}) for i, p in enumerate(FILES)]
                with backend(protocol, [answer(protocol, stream, calls=reads), propose,
                                        answer(protocol, stream, text="Done.")], captured, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=protocol, stream=stream, base_url=url)
                    with closing(Tools(cfg, lambda p: proposals.append(p) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Update the three files")
                self.assertTrue(done)
                self.assertEqual(len(proposals), 3)
                self.assertEqual(tool_result(history, "combined")["changed_files"], 3)
                self.assertEqual(self.snapshot()[1], '名称 = "新"\r\n'.encode())
