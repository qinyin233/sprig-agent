"""The source shown for the next proposal must point at the checked revision."""

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_size
from sprig_agent.provider import Provider
from sprig_agent.revisions import rechecked_source_results
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_command_reads import probe, replacements
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import tool_result
from tests.test_native_protocols import backend
from tests.test_read_versions import model_call


class RecheckedSourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "target.txt"
        check = "from pathlib import Path; assert Path('target.txt').read_bytes() == b'after\\r\\n'"
        self.config = Config(self.root, "fixture", checks=(tuple(probe(check)["argv"]),),
                             check_before_task=True, check_after_edit=True, proxy="direct", max_steps=3,
                             max_context_bytes=16384, compact_context=True)

    def test_copying_the_id_next_to_source_after_a_probe_works_on_the_last_request(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(b"before\r\n")
                captured, approvals, seen = [], [], []

                def copy_location(body):
                    source = next(row for row in values(body) if "sha256" in row and "content" in row)
                    seen.append(source)
                    return answer(protocol, stream, calls=[("fix", "edit_lines", {
                        "path": self.path.name, "read_id": source["read_id"],
                        "edits": [{"start_line": 1, "end_line": 1, "lines": ["after"]}],
                    })])

                replies = [answer(protocol, stream, calls=[("read", "read_file", {"path": self.path.name})]),
                           answer(protocol, stream, calls=[("probe", "run", probe("print(7)"))]), copy_location]
                with backend(protocol, replies, captured, stream=stream) as url:
                    config = replace(self.config, base_url=url, stream=stream, wire_api=protocol)
                    with closing(Tools(config, lambda p: approvals.append(p.split()[0]) or True)) as tools:
                        history, done = Agent(config, Provider(config), tools, lambda _: None).run("Fix the value")
                self.assertTrue(done, tool_result(history, "fix"))
                self.assertEqual(approvals, ["RUN", "RUN", "WRITE", "RUN"])
                self.assertEqual(self.path.read_bytes(), b"after\r\n")
                self.assertEqual(len(captured), 3)
                self.assertTrue(all(row["bytes"] <= config.max_context_bytes for row in captured))
                saved = tool_result(history, "read")
                mapping, = replacements(captured[-1]["body"])
                self.assertEqual(saved["read_id"], mapping["previous_read_id"])
                self.assertNotEqual(saved["read_id"], mapping["read_id"])
                self.assertEqual(seen, [{**saved, "read_id": mapping["read_id"]}])
                self.assertEqual(history, validate_history(history))

    def test_wider_id_fits_by_removing_json_spaces_with_exact_wire_accounting(self):
        self.path.write_bytes("示例\n".encode())
        for protocol in ("chat_completions", "messages", "responses"):
            config = replace(self.config, wire_api=protocol)
            with self.subTest(protocol=protocol), closing(Tools(config, self.fail)) as tools:
                agent = Agent(config, None, tools, self.fail)
                for index in range(8):
                    tools.read_versions.remember(("earlier",), str(index))
                result = tools.read_file(self.path.name)
                self.assertTrue(result["read_id"].endswith("-9"))
                key = self.path.name, result["sha256"]
                tools.read_versions.clear()
                agent._resumed_reads = tools.revalidate_resume_reads([(*key, result["read_id"])])
                current, parts = agent._resumed_reads[key]
                self.assertTrue(current.endswith("-10"))
                offered = [{"path": self.path.name, "read_id": current}]
                for compact in (False, True):
                    body = json.dumps(result, ensure_ascii=False, separators=(",", ":") if compact else None)
                    history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"},
                               model_call("read", "read_file", {"path": self.path.name}),
                               {"role": "tool", "tool_call_id": "read", "content": body}]
                    messages, report = prepare_context(config, history, agent.schemas)
                    report["budget_bytes"] = report["after_bytes"]
                    agent._align_source_ids(messages, report, offered)
                    self.assertEqual(report["after_bytes"], request_size(config, messages, agent.schemas))
                    self.assertLessEqual(report["after_bytes"], report["budget_bytes"])
                    projected = tool_result(messages, "read")
                    self.assertEqual(projected, result if compact else {**result, "read_id": current})
                    self.assertEqual(tool_result(history, "read"), result)
                    self.assertIsNone(tools.read_versions.resolve(result["read_id"], parts))

    def test_only_matching_observations_in_this_task_change_and_never_their_text(self):
        old, current = "r123456789abc-1", "r123456789abc-2"
        path, digest = "visible.py", "a" * 64
        source = {"path": path, "sha256": digest, "read_id": old, "content": old, "range_complete": True}
        metadata = {key: source[key] for key in ("path", "sha256", "read_id")}
        replaced = {**source, "read_id": current}
        history = [{"role": "system", "content": "system"}]

        def add(name, args, result):
            identity = "tool-" + str(len(history))
            history.extend([model_call(identity, name, args),
                            {"role": "tool", "tool_call_id": identity, "content": json.dumps(result)}])
            return len(history) - 1

        add("read_file", {"path": path}, source)
        history.append({"role": "user", "content": "new task"})
        read = add("read_file", {"path": path}, source)
        window = add("search", {"output_mode": "windows"}, {"output_mode": "windows", "files": [source]})
        hits = [{"path": path, "line": 1, "text": old}]
        match = add("grep", {}, {"matches": hits, "match_reads": [metadata]})
        add("read_file", {"path": "wrong.py"}, source)
        add("read_file", {"path": path}, {**source, "sha256": "b" * 64})
        add("read_file", {"path": path}, {**source, "context_retained": True})
        add("read_file", {"path": path}, {**source, "line_truncated": True})
        add("grep", {}, {"matches": [], "match_reads": [metadata]})
        add("edit_lines", {"path": path, "read_id": old}, {**source, "changed": True, "approved": True})
        add("run", {}, source)
        add("read_file", {"path": path}, source)
        history[-1]["tool_call_id"] = "mismatch"
        saved = deepcopy(history)
        updates = rechecked_source_results(history, {(path, digest): current}, lambda: None)
        self.assertEqual(updates, {read: replaced, window: {"output_mode": "windows", "files": [replaced]},
                                   match: {"matches": hits, "match_reads": [{**metadata, "read_id": current}]}})
        self.assertEqual(history, saved)
