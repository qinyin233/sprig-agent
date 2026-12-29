"""One trusted coding preset with explicit precedence, no new approvals or extra sharing."""
from contextlib import closing
import json
import os
import sys
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator

from sprig_agent.agent import Agent
from sprig_agent.configuration_schema import configuration_schema
from sprig_agent.settings import Settings, TEMPLATE, load_settings, public_config
from sprig_agent.tools import Tools
from tests import test_settings as fixture, test_tui as tui
from tests.test_requirement_edits import edit


FIELDS = ("compact_context", "deduplicate_reads", "stable_prefix", "syntax_guard", "python_binding_guard", "recover_output_limit")


class CodingPresetTests(unittest.TestCase):
    setUp = fixture.SettingsTests.setUp
    write = fixture.SettingsTests.write
    resolve = fixture.SettingsTests.resolve
    invoke = fixture.SettingsTests.invoke

    def test_builtins_and_generated_template_are_unchanged_until_selected(self):
        self.write(TEMPLATE)
        with patch.dict(os.environ, {"AGNES_API_KEY": self.secret}):
            for settings in (Settings(), load_settings(self.path)):
                original, _ = self.resolve(settings, model="fixture")
                self.assertFalse(any(getattr(original, name) for name in FIELDS))
                picked, details = self.resolve(settings, model="fixture", preset="coding")
                self.assertTrue(all(getattr(picked, name) for name in FIELDS))
                self.assertFalse(picked.check_after_edit)
                for name in ("api_key", "base_url", "model", "provider_name", "max_steps", "request_usage", "stream",
                             "max_tokens", "max_context_bytes", "retry_attempts", "request_deadline", "wire_api",
                             "read_only", "model_commands", "auto_save_session", "check_before_task", "checks",
                             "check_source_paths", "task_map_bytes", "reference_files", "explore_enabled", "web_enabled",
                             "preserve_reasoning", "inherit_env", "recover_context_budget", "compact_recent_edits"):
                    self.assertEqual(getattr(original, name), getattr(picked, name), name)
                report = public_config(picked, details)
                self.assertEqual(report["preset"], "coding")
                self.assertEqual(report["setting_sources"]["preset"], "CLI")
                self.assertNotIn(self.secret, json.dumps(report))

    def test_each_selector_applies_only_at_its_own_precedence(self):
        self.write('preset="coding"\n[agent]\nsyntax_guard=false\n'
                   '[context]\nstable_prefix=false\n'
                   '[profiles.fast]\npreset="coding"\n[profiles.fast.agent]\nrecover_output_limit=false\n'
                   '[profiles.plain]\npreset="none"\n[profiles.plain.agent]\ncompact_context=true\n')
        settings = load_settings(self.path)
        user, _ = self.resolve(settings, model="fixture")
        self.assertFalse(user.syntax_guard or user.stable_prefix)
        self.assertTrue(user.recover_output_limit)
        self.assertEqual(dict(user.setting_sources)["deduplicate_reads"], "user preset")
        fast, _ = self.resolve(settings, profile="fast", model="fixture")
        self.assertTrue(fast.syntax_guard and fast.stable_prefix)
        self.assertFalse(fast.recover_output_limit)
        self.assertEqual(dict(fast.setting_sources)["syntax_guard"], "profile preset")
        plain, _ = self.resolve(settings, profile="plain", model="fixture")
        self.assertFalse(plain.deduplicate_reads or plain.recover_output_limit)
        self.assertTrue(plain.compact_context)
        cli, _ = self.resolve(settings, profile="fast", preset="none", model="fixture")
        self.assertFalse(any(getattr(cli, name) for name in FIELDS))

    def test_project_cannot_supply_preset_weaken_trusted_checks_or_break_other_policy(self):
        self.write('preset="coding"\n[agent]\nchecks=[["approved-by-user"]]\n'
                   '[tools]\nedit_file=false\n[files]\nexclude=["private"]')
        settings = load_settings(self.path)
        for i, data in enumerate(('preset="coding"', 'preset="none"', '[agent]\ncheck_after_edit=false')):
            project = self.write(data, self.parent / f"bad{i}.toml")
            with self.assertRaises(ValueError):
                self.resolve(settings.with_project(project), model="fixture")
        project = self.write('[files]\nexclude=["other"]\n[agent]\ncompact_context=false', self.parent / "safe.toml")
        cfg, _ = self.resolve(settings.with_project(project), model="fixture")
        self.assertFalse(cfg.compact_context)
        self.assertTrue(cfg.check_after_edit)
        self.assertFalse(cfg.model_tool_enabled("edit_lines"))
        self.assertEqual(cfg.excluded_paths, ("private", "other"))

    def test_explicit_flags_win_in_either_order_and_doctor_runs_offline(self):
        self.write('provider="local"\n[providers.local]\nmodel="fake"\nbase_url="http://127.0.0.1:8331/v1"\n'
                   '[agent]\nchecks=[["unrunnable"]]\nrecover_output_limit=false\n')
        flags = ["--no-deduplicate-reads", "--no-check-after-edit", "--no-compact-context"]
        for options in (["--preset", "coding", *flags], [*flags, "--preset", "coding"]):
            for action in ("--show-config", "--doctor"):
                with patch("sprig_agent.cli.Provider") as provider, patch("subprocess.Popen") as proc:
                    code, output, error = self.invoke(["--config", str(self.path), action, *options])
                    self.assertEqual(code, 0, error)
                    provider.assert_not_called()
                    proc.assert_not_called()
                data = json.loads(output)
                shown = data.get("config", data)
                self.assertTrue(shown["agent"]["recover_output_limit"])
                self.assertFalse(shown["agent"]["check_after_edit"])
                self.assertFalse(shown["context"]["deduplicate_reads"])
                self.assertFalse(shown["context"]["compact"])
                self.assertEqual(shown["setting_sources"]["recover_output_limit"], "CLI preset")
                self.assertEqual(shown["setting_sources"]["deduplicate_reads"], "CLI")

    def test_invalid_selections_rejected_even_in_unselected_profiles_and_schema(self):
        schema = Draft202012Validator(configuration_schema())
        for i, value in enumerate(("none", "coding", "full", False, "", 1)):
            for name in ("user", "profile"):
                layer = {"preset": value}
                data = layer if name == "user" else {"profiles": {"fast": layer}}
                valid = value in ("coding", "none")
                self.assertEqual(schema.is_valid(data), valid)
                text = ("[profiles.fast]\n" if name == "profile" else "") + "preset=" + json.dumps(value)
                path = self.write(text, self.parent / f"value{i}{name}.toml")
                if valid:
                    load_settings(path)
                else:
                    with self.assertRaisesRegex(ValueError, "preset"):
                        load_settings(path)

    def test_fresh_check_approval_and_disabled_auto_checks_follow_the_selected_config(self):
        self.write('preset="coding"\n[agent]\nmax_steps=2')
        settings = load_settings(self.path)
        for allow_write in (True, False):
            prompts = []
            file = self.root / "code.py"
            file.write_bytes(b"result = 0\n")
            provider = tui.ScriptedProvider([edit("edit", "code.py", "result = 0", "result = 1"), tui.response()])
            cfg, _ = self.resolve(settings, model="fixture", checks=[[sys.executable, "-I", "-B", "code.py"]])
            self.assertTrue(cfg.check_after_edit)
            self.assertFalse(cfg.check_before_task)
            with closing(Tools(cfg, lambda req: prompts.append(req.split()[0]) or allow_write)) as tools:
                Agent(cfg, provider, tools, lambda _: None).run("Fix the result")
            self.assertEqual(prompts[0], "WRITE")
            self.assertEqual(file.read_bytes(), b"result = 1\n" if allow_write else b"result = 0\n")
            if allow_write:
                self.assertEqual(prompts[:2], ["WRITE", "RUN"])
                self.assertIn("code.py", repr(provider.calls[-1]))
        cfg, _ = self.resolve(settings, model="fixture", checks=[], check_after_edit=None)
        self.assertFalse(cfg.check_after_edit)

    def test_read_only_and_session_binding_follow_effective_options(self):
        cfg, _ = self.resolve(Settings(), model="fixture", read_only=True, preset="coding")
        explicit, _ = self.resolve(Settings(), model="fixture", read_only=True, **dict.fromkeys(FIELDS, True))
        self.assertEqual(cfg.binding(), explicit.binding())
        self.assertTrue(cfg.read_only)
        with closing(Tools(cfg, lambda _: self.fail("cannot approve in read-only mode"))) as tools:
            provider = tui.ScriptedProvider([edit("edit", "code.py", "foo", "bar"), tui.response()])
            Agent(cfg, provider, tools, lambda _: None).run("Check code")
        self.assertFalse((self.root / "code.py").exists())

    def test_preset_does_not_mask_missing_checks_or_force_project_conflicts_without_checks(self):
        self.write('preset="coding"\n[profiles.strict.agent]\ncheck_after_edit=true')
        settings = load_settings(self.path)
        with self.assertRaisesRegex(ValueError, "check-after-edit"):
            self.resolve(settings, profile="strict", preset="coding", model="fixture")
        project = self.write("[agent]\ncheck_after_edit=false", self.parent / "none.toml")
        cfg, _ = self.resolve(settings.with_project(project), model="fixture")
        self.assertFalse(cfg.check_after_edit)
        with self.assertRaisesRegex(ValueError, "cannot disable trusted edit checks"):
            self.resolve(settings.with_project(project), model="fixture", checks=[["approved-by-user"]])
