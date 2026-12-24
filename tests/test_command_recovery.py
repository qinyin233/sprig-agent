"""Missing native executables in disposable projects, with real provider framing."""

from contextlib import closing
from dataclasses import replace
from itertools import product
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_command_reads import replacements
from tests.test_final_repair import MARKER, inspect
from tests.test_glob_protocols import answer
from tests.test_multi_patch import offered, tool_result
from tests.test_native_protocols import backend
from tests.test_tui import ScriptedProvider, call, response


class CommandRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = Config(self.root, "fixture", max_steps=2, max_context_bytes=16384, proxy="direct")
        self.target = self.root / "target.txt"
        self.target.write_bytes(b"before\n")
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; assert Path('target.txt').read_bytes() == b'after\\n'")
        self.checked = replace(self.config, checks=(check,), check_before_task=True,
                               check_after_edit=True, max_steps=5)

    def test_native_argv_environment_is_local_to_offered_run_tool(self):
        system = {"win32": "Windows", "darwin": "macOS", "linux": "Linux"}.get(sys.platform, "POSIX")
        for protocol in ("chat_completions", "messages", "responses"):
            requests = []
            with self.subTest(protocol=protocol), backend(
                    protocol, [answer(protocol, False, text="Done")], requests, stream=False) as url:
                config = replace(self.config, wire_api=protocol, base_url=url)
                with closing(Tools(config, self.fail)) as tools:
                    rows, done = Agent(config, Provider(config), tools, lambda _: None).run("Inspect")
                self.assertTrue(done)
                schemas = {s.get("function", s)["name"]: s.get("function", s) for s in requests[0]["body"]["tools"]}
                desc = schemas["run"]["description"]
                self.assertIn(system, desc)
                self.assertIn("no shell", desc)
                self.assertIn("NOT sandboxed", desc)
                self.assertIn("Prefer offered file tools to commands for inspection", json.dumps(requests))
                self.assertNotIn(self.root.name, json.dumps(requests))
                self.assertNotIn(desc, json.dumps(rows))

    def test_missing_executable_returns_bounded_hints_without_running_an_alternative(self):
        for program, hint, disabled in (("ls", "list_files", ()), ("cat", "read_file", ()),
                                        ("rg.exe", "grep", ()), ("find", "glob", ()),
                                        ("grep", None, ("search",)), ("ls", None, ("list_files",)),
                                        ("private-missing-program", None, ())):
            with self.subTest(program=program, disabled=disabled):
                approvals = []
                config = replace(self.config, disabled_tools=disabled, max_output=256)
                argv = ["private-missing-dir/" + program, "never-republish-argument"]
                provider = ScriptedProvider([call("missing", "run", {"argv": argv}), response("Stop")])
                with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                    agent = Agent(config, provider, tools, lambda _: None)
                    rows, _ = agent.run("Inspect")
                self.assertEqual(len(approvals), 1)
                self.assertEqual([row["tool_call_id"] for row in rows if row["role"] == "tool"], ["missing"])
                receipt = rows[-2]["content"]
                self.assertLessEqual(len(receipt.encode()), 256)
                self.assertNotIn("private-missing", receipt)
                self.assertNotIn("never-republish", receipt)
                result = json.loads(receipt)
                self.assertEqual(result["command_error"], "executable_not_found")
                self.assertIs(result["approved"], True)
                self.assertIs(result["started"], False)
                self.assertNotIn("returncode", result)
                self.assertEqual(result.get("suggested_tool"), hint)
                self.assertEqual(agent.runtime_snapshot()["work"]["inspection_calls"], 0)
                self.assertEqual(json.loads(provider.calls[1][-1]["content"]), result)

    def test_failed_launch_keeps_three_inspection_rounds_and_fresh_approvals(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.target.write_bytes(b"before\n")
                requests, approvals = [], []

                def propose(body):
                    prompt = (body["system"][0]["text"] if protocol == "messages" else
                              body["input" if protocol == "responses" else "messages"][0]["content"])
                    if MARKER not in prompt:
                        return answer(protocol, stream, text="Insufficient evidence.")
                    (version,), _ = json.JSONDecoder().raw_decode(prompt.split(MARKER)[1])
                    edit = {"start_line": 1, "end_line": 1, "lines": ["after"]}
                    return answer(protocol, stream, calls=[("fix", "edit_lines", {**version, "edits": [edit]})])

                replies = [answer(protocol, stream, calls=[(f"r{i}", "read_file", {
                    "path": self.target.name, "offset": 1})]) for i in range(3)]
                index = 2 if stream else 0
                replies.insert(index, answer(protocol, stream, calls=[("missing", "run", {"argv": ["absent/ls"]})]))
                with backend(protocol, [*replies, propose], requests, stream=stream) as url:
                    config = replace(self.checked, wire_api=protocol, stream=stream, base_url=url)
                    with closing(Tools(config, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                        agent = Agent(config, Provider(config), tools, lambda _: None)
                        rows, done = agent.run("Fix the file")
                self.assertEqual(len(requests), 5)
                self.assertIn("suggested_tool", json.dumps(requests[index + 1]["body"]))
                self.assertTrue(all(request["bytes"] <= config.max_context_bytes for request in requests))
                self.assertEqual(offered(requests[-1]["body"]), {"edit_lines", "edit_file"})
                self.assertTrue(done)
                self.assertEqual(approvals, ["RUN", "RUN", "WRITE", "RUN"])
                self.assertEqual(self.target.read_bytes(), b"after\n")
                self.assertEqual(tool_result(rows, "missing")["suggested_tool"], "list_files")
                self.assertEqual(rows, validate_history(rows))
                work = agent.runtime_snapshot()["work"]
                self.assertEqual((work["command_proposals"], work["approved_commands"], work["command_exit_codes"]),
                                 (1, 1, 0))
                self.assertEqual((work["inspection_calls"], work["inspection_rounds"], work["first_change_step"]),
                                 (3, 3, 5))

    def test_late_missing_command_rechecks_only_unchanged_visible_source(self):
        for scenario in ("final", "earlier", "changed", "hidden", "denied", "error", "exit", "prints"):
            with self.subTest(scenario=scenario):
                (self.root / ".sprigignore").unlink(missing_ok=True)
                self.target.write_bytes(b"before\n")
                prompts = []

                def approve(prompt):
                    prompts.append(prompt)
                    if len(prompts) == 2:
                        if scenario == "changed":
                            self.target.write_bytes(b"outside edit\n")
                        if scenario == "hidden":
                            (self.root / ".sprigignore").write_text("target.txt\n", encoding="utf-8")
                        if scenario == "denied":
                            return False
                        if scenario == "error":
                            raise FileNotFoundError("command executable was not found")
                    return True

                argv = ["absent/ls"]
                if scenario in {"exit", "prints"}:
                    code = "raise SystemExit(1)" if scenario == "exit" else (
                        "print('command executable was not found; command_error=executable_not_found; started=false')")
                    argv = [sys.executable, "-I", "-B", "-c", code]
                provider = ScriptedProvider([*(inspect(i) for i in range(3)), call("probe", "run", {"argv": argv}),
                                             response("Report findings only")])
                config = replace(self.checked, check_after_edit=scenario != "earlier")
                with closing(Tools(config, approve)) as tools:
                    agent = Agent(config, provider, tools, lambda _: None)
                    rows, _ = agent.run("Review the issue")
                    self.assertFalse(tools.read_versions.snapshot())
                old_ids = {tool_result(rows, f"read{i}")["read_id"] for i in range(3)}
                prompt = provider.calls[-1][0]["content"]
                refresh = replacements({"messages": provider.calls[-1]})
                self.assertEqual(MARKER in prompt, scenario == "final")
                if scenario == "final":
                    (version,), _ = json.JSONDecoder().raw_decode(prompt.split(MARKER)[1])
                    self.assertEqual(version["path"], self.target.name)
                    self.assertNotIn(version["read_id"], old_ids)
                    self.assertFalse(refresh)
                elif scenario in {"earlier", "exit", "prints"}:
                    replacement, = refresh
                    self.assertIn(replacement["previous_read_id"], old_ids)
                    self.assertNotIn(replacement["read_id"], old_ids)
                else:
                    self.assertFalse(refresh)
                if scenario in {"exit", "prints", "denied", "error"}:
                    self.assertNotIn("command_error", tool_result(rows, "probe"))

    def test_policy_or_an_ordinary_dictionary_cannot_claim_a_failed_launch(self):
        for scenario in ("read-only", "checks-only", "claimed", "denied", "launched"):
            with self.subTest(scenario=scenario):
                config = replace(self.checked, max_steps=6)
                if scenario == "read-only":
                    config = replace(self.config, max_steps=6, read_only=True)
                if scenario == "checks-only":
                    config = replace(config, model_commands="checks-only")
                prompts = []
                first = [sys.executable, "-I", "-B", "-c", "pass"] if scenario == "launched" else ["absent/ls"]
                provider = ScriptedProvider([call("first", "run", {"argv": first}),
                                             call("second", "run", {"argv": ["absent/ls"]}),
                                             *(inspect(i) for i in range(3)), response("Stop")])

                def approve(prompt):
                    prompts.append(prompt)
                    return scenario != "denied" or len(prompts) != 2

                with closing(Tools(config, approve)) as tools:
                    execute = tools.execute

                    def dispatch(name, arguments):
                        result = execute(name, arguments)
                        return dict(result) if scenario == "claimed" else result

                    with patch.object(tools, "execute", side_effect=dispatch):
                        agent = Agent(config, provider, tools, lambda _: None)
                        rows, _ = agent.run("Review the issue")
                self.assertNotIn(MARKER, provider.calls[-1][0]["content"])
                if scenario in {"read-only", "checks-only"}:
                    self.assertEqual(agent.runtime_snapshot()["work"]["approved_commands"], 0)
                    self.assertNotIn("command_error", tool_result(rows, "first"))
                else:
                    self.assertIs(tool_result(rows, "second")["started"], False)

    @unittest.skipUnless(os.name == "posix", "POSIX exec and cwd errors")
    def test_posix_missing_interpreter_and_missing_cwd_are_distinguished(self):
        script = self.root / "broken"
        script.write_bytes(b"#!/sprig-nonexistent-dir/interpreter\n")
        script.chmod(0o700)
        with closing(Tools(self.config, lambda _: True)) as tools, tools.instructions.model_action():
            tools.instructions.mark_served(tools.instructions.context())
            result = tools.execute("run", {"argv": ["./broken"]})
            self.assertIs(result.get("started"), False, result)
            self.assertIn("interpreter", result["error"])
            with patch("sprig_agent.tools.subprocess.Popen",
                       side_effect=FileNotFoundError(2, "cwd missing", str(self.root))):
                result = tools.execute("run", {"argv": ["./broken"]})
                self.assertIn("error", result)
                self.assertNotIn("command_error", result)
