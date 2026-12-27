"""Configured favorites and recent destinations stay local until an approved model switch."""

from dataclasses import replace
import json
import unittest
from unittest.mock import Mock, patch

from jsonschema import Draft202012Validator
from textual.widgets import Input, OptionList
from sprig_agent import cli
from sprig_agent.configuration_schema import configuration_schema
from sprig_agent.model_selection import ModelSelection, ModelSwitch
from sprig_agent.picker import PickerScreen
from sprig_agent.settings import Settings, load_settings
from sprig_agent.tui import ApprovalScreen, TaskInput
from tests import test_model_catalog_refresh as catalog
from tests import test_model_selection as models
from tests import test_tui as ui


def keys(selection, view="all"):
    return [row["key"] for row in selection.catalog(view)]


class PreferencesTests(unittest.TestCase):
    setUp = catalog.CatalogRefreshTests.setUp
    write = catalog.CatalogRefreshTests.write
    loaded = catalog.CatalogRefreshTests.loaded
    update = catalog.CatalogRefreshTests.update

    def test_favorite_is_a_boolean_in_trusted_model_entries_only(self):
        text = catalog.document(target_url="http://127.0.0.1:2/v1")
        agent, selection = self.loaded(text + "favorite=true\n")
        self.assertEqual(keys(selection, "favorites"), ["b/main"])
        self.assertEqual(keys(selection)[0], "b/main")
        self.assertEqual(keys(selection, "recent"), ["@startup"])
        self.assertEqual(agent.config.model, "initial-model")
        self.update(text + "favorite=false\n")
        without, _ = load_settings(self.path).resolve({"workdir": self.root}, {})
        self.assertEqual(agent.config.binding(), without.binding())
        self.assertTrue(next(row["favorite"] for row in agent.config.model_catalog if row["id"] == "target-model"))
        schema = Draft202012Validator(configuration_schema())
        for setting, valid in ((True, True), (False, True), (1, False), ("true", False)):
            data = {"providers": {"a": {"models": {"m": {"id": "i", "favorite": setting}}}}}
            self.assertEqual(schema.is_valid(data), valid)
            self.update(text + "favorite=" + json.dumps(setting) + "\n")
            if valid:
                load_settings(self.path, required=True)
            else:
                with self.assertRaises(ValueError):
                    load_settings(self.path, required=True)
        self.update(text + "favorite=true\n")
        with self.assertRaises(ValueError):
            load_settings(self.path, required=True, project=True)

    def test_recent_list_moves_only_after_successful_commit_and_deduplicates_keys(self):
        agent, selection = self.loaded(catalog.document(target_url="http://127.0.0.1:2/v1"))
        original = self.path.read_bytes()
        refused = ModelSwitch(selection, agent, [], "b/main", provider_factory=lambda _: Mock())
        self.assertFalse(refused.preflight(lambda _: False, self.parent))
        self.assertEqual(keys(selection, "recent"), ["@startup"])
        for target in ("b/main", "@startup", "b/main"):
            proposal = ModelSwitch(selection, agent, [], target, provider_factory=lambda _: Mock())
            self.assertTrue(proposal.preflight(lambda _: True, self.parent))
            self.assertNotEqual(keys(selection, "recent")[0], target)
            agent, _, _, _ = proposal.commit(self.parent)
        self.assertEqual(keys(selection, "recent"), ["b/main", "@startup"])
        self.assertTrue(selection.catalog("recent")[0]["active"])
        self.assertNotIn("active", selection.catalog("recent")[1])
        self.assertEqual(self.path.read_bytes(), original)

    def test_failed_persistence_and_unchanged_switch_do_not_record_new_visits(self):
        agent, selection = self.loaded(catalog.document(target_url="http://127.0.0.1:2/v1"))
        same = ModelSwitch(selection, agent, [], "@startup")
        self.assertFalse(same.preflight(self.fail, self.parent))
        change = ModelSwitch(selection, agent, [], "b/main", saving=True, provider_factory=lambda _: Mock())
        self.assertTrue(change.preflight(lambda _: True, self.parent))
        with patch("sprig_agent.model_selection.SessionStore", side_effect=OSError("test")), self.assertRaises(OSError):
            change.commit(self.parent)
        self.assertEqual(keys(selection, "recent"), ["@startup"])

    def test_local_overrides_survive_failed_refresh_but_cannot_jump_to_reused_aliases(self):
        agent, selection = self.loaded(catalog.document(target_url="http://127.0.0.1:2/v1"))
        self.assertTrue(selection.set_favorite("b/main", True))
        self.assertTrue(selection.set_favorite("b/main", True))
        copy = selection.catalog()
        copy[0]["id"] = "mutated"
        self.assertNotIn("mutated", repr(selection.catalog()))
        self.update("broken=[\n")
        with self.assertRaises(ValueError):
            selection.refresh(agent)
        self.assertEqual(keys(selection, "favorites"), ["b/main"])
        self.update(catalog.document(target_url="http://127.0.0.1:3/v1").replace("target-model", "replacement"))
        selection.refresh(agent)
        self.assertEqual(keys(selection, "favorites"), [])
        self.assertEqual(keys(selection, "recent"), ["@startup"])
        self.assertNotIn(catalog.NEW, repr(selection.catalog()))

    def test_chat_filters_and_marks_are_local_no_disk_or_provider_calls(self):
        agent, selection = self.loaded(catalog.document(target_url="http://127.0.0.1:2/v1"))
        original = self.path.read_bytes()
        output = []
        with patch("builtins.input", side_effect=[
            "/models favorite b/main", "/models favorites", "/models recent", "/models unfavorite b/main",
            "/models favorite " + catalog.NEW, "/models favorite b/main extra", "/exit",
        ]):
            cli.chat(agent, "", [], output.append, autostart=False, model_selection=selection)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(keys(selection, "favorites"), [])
        self.assertNotIn(catalog.NEW, repr(output))
        self.assertNotIn(catalog.OLD, repr(output))
        views = [json.loads(item)["models"] for item in output if item.startswith('{"models"')]
        self.assertEqual([[r["key"] for r in rows] for rows in views], [["b/main"], ["@startup"]])
        self.assertFalse(agent.provider.mock_calls)

    def test_credentials_in_aliases_fields_or_destinations_cannot_be_selected_by_preferences(self):
        agent, selection = self.loaded(catalog.document())
        text = catalog.document(target_url="http://127.0.0.1:2/v1")
        for doc in (text.replace('id="target-model"', 'id="' + catalog.NEW + '"'),
                    text.replace(catalog.NEW, "main"), text.replace(catalog.NEW, "key")):
            self.update(doc + "favorite=true\n")
            selection.refresh(agent)
            self.assertNotIn("b/main", keys(selection))
            self.assertEqual(keys(selection, "favorites"), [])
            with self.assertRaises(ValueError):
                selection.set_favorite("b/main", True)

    def test_recent_history_is_bounded_and_ignores_hidden_invalid_or_duplicate_targets(self):
        text = catalog.document() + "".join(f'[providers.a.models.m{i}]\nid="model{i}"\n' for i in range(18))
        agent, selection = self.loaded(text)
        for i in range(18):
            change = ModelSwitch(selection, agent, [], f"a/m{i}", provider_factory=lambda _: Mock())
            self.assertTrue(change.preflight(lambda _: True, self.parent))
            agent, _, _, _ = change.commit(self.parent)
        self.assertEqual(keys(selection, "recent"), [f"a/m{i}" for i in range(17, 7, -1)])
        for key in ("unknown", catalog.OLD, "a/m0\n", "a/m0 hidden"):
            with self.assertRaises(ValueError) as captured:
                selection.set_favorite(key, True)
            self.assertNotIn(key, str(captured.exception))
        self.assertNotIn("a/m0", keys(selection, "favorites"))
        self.assertIn("@startup", keys(selection))


class PreferencesTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    app = models.ModelSelectionTuiTests.app

    async def test_picker_favorite_and_f2_previous_model_preserve_approval_and_unsent_input(self):
        config, selection, _, _ = models.configured(self.root)
        first = ui.ScriptedProvider([])
        other = ui.ScriptedProvider([])
        app = self.app(config, selection, provider=first, provider_factory=lambda _: other)
        async with app.run_test(size=(80, 24)) as pilot:
            main = app.query_one("#task", TaskInput)
            main.load_text("DRAFT 保留")
            await pilot.press("f2")
            await self.until(pilot, lambda: isinstance(app.screen, PickerScreen))
            query = app.screen.query_one("#picker-query", Input)
            query.value = "b/main"
            await self.until(pilot, lambda: app.screen.values == ["b/main"])
            await pilot.press("ctrl+f")
            await self.until(pilot, lambda: keys(selection, "favorites") == ["b/main"])
            self.assertEqual(query.value, "b/main")
            self.assertEqual(app.screen.values, ["b/main"])
            self.assertIs(app.config, config)
            await pilot.press("enter")
            await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
            await pilot.press("f2", "escape")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(keys(selection, "recent"), ["@startup"])
            await pilot.press("f2")
            await self.until(pilot, lambda: isinstance(app.screen, PickerScreen))
            self.assertEqual(app.screen.values[0], "b/main")
            await pilot.press("enter")
            await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy and app.config.model == "b-main")
            await pilot.press("f2")
            await self.until(pilot, lambda: isinstance(app.screen, PickerScreen))
            self.assertEqual(app.screen.values, ["@startup", "b/main"])
            await pilot.press("enter")
            await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
            self.assertIn("a-fast", app.screen.description)
            await pilot.press("escape")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(app.config.model, "b-main")
            self.assertEqual(main.text, "DRAFT 保留")
            self.assertEqual((first.calls, other.calls), ([], []))

    async def test_large_catalog_paging_exact_match_and_stable_favorite_cursor(self):
        entries = {f"m{i}": {"id": f"variant-{i}"} for i in range(45)}
        entries["target"] = {"id": "variant"}
        settings = Settings(data={"provider": "local", "providers": {
            "local": {"model": "m0", "models": entries, "api_key_env": "A_FIXTURE"},
        }})
        args, env = {"workdir": self.root}, {"A_FIXTURE": "fixture-catalog-marker"}
        config, _ = settings.resolve(args, env)
        selection = ModelSelection(settings, args, env, config)
        provider = ui.ScriptedProvider([])
        app = self.app(config, selection, provider=provider)
        async with app.run_test(size=(80, 24)) as pilot:
            app.choose_model()
            await self.until(pilot, lambda: isinstance(app.screen, PickerScreen) and len(app.screen.values) == 20)
            first = list(app.screen.values)
            await pilot.press("pagedown")
            second = list(app.screen.values)
            self.assertEqual(len(second), 20)
            self.assertTrue(set(first).isdisjoint(second))
            await pilot.press("down", "ctrl+f")
            self.assertEqual(keys(selection, "favorites"), [second[1]])
            self.assertEqual(app.screen.values, second)
            self.assertEqual(app.screen.query_one("#picker-options", OptionList).highlighted, 1)
            await pilot.press("pagedown")
            self.assertEqual(first + second + app.screen.values, list(dict.fromkeys(first + second + app.screen.values)))
            self.assertEqual(set(first + second + app.screen.values), set(keys(selection)))
            await pilot.press("pageup")
            self.assertEqual(second, app.screen.values)
            app.screen.query_one("#picker-query", Input).value = "variant"
            await self.until(pilot, lambda: app.screen.values[0] == "local/target")
            await pilot.press("escape")
            app.slash_command("/models favorites")
            await self.until(pilot, lambda: isinstance(app.screen, PickerScreen) and app.screen.values == [second[1]])
            await pilot.press("ctrl+f", "escape")
            self.assertEqual(keys(selection, "favorites"), [])
            self.assertEqual(provider.calls, [])

    async def test_stale_picker_cannot_switch_or_favorite_after_refresh(self):
        app = self.app(*models.configured(self.root)[:2], provider=ui.ScriptedProvider([]))
        selection = app.model_selection
        async with app.run_test(size=(80, 24)) as pilot:
            for action in ("ctrl+f", "enter"):
                app.choose_model()
                await self.until(pilot, lambda: isinstance(app.screen, PickerScreen))
                app.screen.query_one("#picker-query", Input).value = "b/main"
                await self.until(pilot, lambda: app.screen.values == ["b/main"])
                with patch("sprig_agent.model_selection.load_settings", return_value=selection._snapshot[0]):
                    selection.refresh(app.agent, selection._snapshot[1])
                await pilot.press(action)
                await self.until(pilot, lambda: not isinstance(app.screen, PickerScreen))
                self.assertNotIsInstance(app.screen, ApprovalScreen)
                self.assertFalse(app.busy)
                self.assertEqual(app.config.model, "a-fast")
                self.assertFalse(keys(selection, "favorites"))

    async def test_empty_aliases_disable_default_and_an_existing_f2_assignment_is_not_stolen(self):
        for aliases in ((("recent_models", ()),), (("help", ("f2",)),)):
            config, selection, _, _ = models.configured(self.root)
            app = self.app(replace(config, tui_keybindings=aliases), selection, provider=ui.ScriptedProvider([]))
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("f2")
                self.assertNotIsInstance(app.screen, PickerScreen)
                if aliases[0][0] == "help":
                    self.assertIn("/models", app.transcript)

    async def test_existing_f2_alias_wins_and_configured_shortcut_can_open_picker(self):
        config, selection, _, _ = models.configured(self.root)
        config = replace(config, tui_keybindings=(("help", ("f2",)), ("recent_models", ("f8",))))
        app = self.app(config, selection, provider=ui.ScriptedProvider([]))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("f2")
            self.assertIn("/models", app.transcript)
            self.assertNotIsInstance(app.screen, PickerScreen)
            await pilot.press("f8")
            self.assertIsInstance(app.screen, PickerScreen)
            await pilot.press("escape")
            self.assertEqual(app.query_one("#task", TaskInput).text, "")
