"""Only explicit, unambiguous ES module calls can break task-map ties."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.config import Config
from sprig_agent.index import SymbolIndex
from sprig_agent.tools import Tools
from tests.test_task_map import declarations


EXPORT = "export function parseEntry(x) {return x}\n"


class ScriptLinkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.tools = Tools(Config(self.root, "fixture", read_only=True, max_output=512), self.fail)
        self.addCleanup(self.tools.close)
        self.wrong = self.write("src/a.ts", EXPORT)
        self.right = self.write("src/feature/z.ts", EXPORT)

    def write(self, path, content):
        source = self.root / path
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(content.encode())
        return path

    def order(self, task="fix parseEntry"):
        with self.tools.map_task(task, related_only=True):
            result = self.tools.project_map()
        self.assertIn("ranked_by", result)
        payload = json.dumps(result, ensure_ascii=False).encode()
        self.assertLessEqual(len(payload), 512)
        self.assertNotIn(b"read_id", payload)
        self.assertNotIn(b"private-note", payload)
        self.assertFalse(self.tools.read_versions.snapshot())
        return [path for path, name in declarations(result) if name == "parseEntry"]

    def test_named_alias_namespace_and_js_specifier_of_ts_source(self):
        for code in (
            "import {parseEntry} from '../feature/z'; parseEntry(0)",
            "import {parseEntry as read} from '../feature/z.js'; read?.(0)",
            "import { type T, parseEntry as read } from '../feature/z.ts'; (read)(0)",
            "import * as api from '../feature/z'; api.parseEntry<string>('private-note')",
            "import * as api from '../feature/z'; api?.parseEntry(1)",
        ):
            with self.subTest(code=code):
                self.write("src/ui/job.tsx", code)
                self.assertEqual(self.order(), [self.right, self.wrong])
                with patch.object(self.tools.index.syntax, "parse", side_effect=AssertionError("extra parse")):
                    self.assertEqual(self.order(), [self.right, self.wrong])

    def test_renamed_named_export_default_export_and_new_expression(self):
        for target, importer in (
            ("export default function parseEntry(x) {return x}", "import read from './feature/z'; read(1)"),
            ("export default class parseEntry {}", "import Reader from './feature/z'; new Reader()"),
            ("const parseEntry = x => x; export {parseEntry as decode}",
             "import {decode as read} from './feature/z'; read(0)"),
            ("export const parseEntry = (x: string) => x", "import {parseEntry} from './feature/z'; parseEntry(1)"),
        ):
            with self.subTest(target=target):
                self.write(self.right, target)
                self.write("src/app.mjs", importer)
                self.assertEqual(self.order(), [self.right, self.wrong])

    def test_shadow_types_packages_escaped_paths_and_dynamic_forms_have_no_vote(self):
        for code in (
            "import type {parseEntry} from './feature/z'; parseEntry(0)",
            "import {type parseEntry} from './feature/z'; parseEntry(0)",
            "import {parseEntry} from 'feature/z'; parseEntry(0)",
            r"import {parseEntry} from './feature/\x7a'; parseEntry(0)",
            "import {parseEntry} from '../../src/feature/z'; parseEntry(0)",
            "import {parseEntry} from './feature/z'; console.log('parseEntry()')",
            "import {parseEntry} from './feature/z'; obj.parseEntry()",
            "import {parseEntry} from './feature/z'; function f(parseEntry: any){parseEntry(1)}",
            "import {parseEntry} from './feature/z'; const f = (parseEntry) => parseEntry(1)",
            "import {parseEntry} from './feature/z'; try {} catch(parseEntry) {parseEntry()}",
            "import {parseEntry} from './feature/z'; {const {x:parseEntry}=y; parseEntry(2)}",
            "import {parseEntry} from './feature/z'; {const {parseEntry}=y; parseEntry(2)}",
            "import {parseEntry} from './feature/z'; {function parseEntry(){}; parseEntry()}",
            "import * as api from './feature/z'; api = other; api.parseEntry(0)",
            "import * as api from './feature/z'; api['parseEntry'](0)",
            "import * as api from './feature/z'; obj.api.parseEntry()",
            "import('./feature/z').then(x=>x.parseEntry())",
        ):
            with self.subTest(code=code):
                self.write("src/app.ts", code)
                self.assertEqual(self.order(), [self.wrong, self.right])

    def test_no_vote_when_target_does_not_export_the_referenced_declaration(self):
        self.write("src/app.ts", "import { parseEntry } from './feature/z'; parseEntry(0)")
        for target in ("function parseEntry(){ }", "export default function parseEntry(){}",
                       "function parseEntry(){}; export {parseEntry} from './other'",
                       "function parseEntry(){}; export {parseEntry as renamed}"):
            with self.subTest(target=target):
                self.write(self.right, target)
                self.assertEqual(self.order(), [self.wrong, self.right])

    def test_ambiguous_file_directory_and_emitted_extension_are_left_unranked(self):
        self.write("src/feature/z/index.ts", EXPORT)
        self.write("src/app.js", "import {parseEntry} from './feature/z'; parseEntry(1)")
        self.assertEqual(self.order()[0], self.wrong)
        self.write("src/app.js", "import {parseEntry} from './feature/z.js'; parseEntry(1)")
        self.assertEqual(self.order()[0], self.right)
        self.write("src/feature/z.js", EXPORT)
        self.assertEqual(self.order()[0], self.wrong)
        (self.root / "src/feature/z.js").unlink()
        (self.root / self.right).unlink()
        self.write("src/app.js", "import {parseEntry} from './feature/z'; parseEntry(1)")
        self.assertEqual(self.order()[0], "src/feature/z/index.ts")

    def test_hint_from_a_named_caller_can_cross_one_link_without_overriding_a_qualified_request(self):
        self.write("src/app.tsx", "import {renderPanel} from './entry'; renderPanel(0)")
        self.write("src/entry.ts", "import {parseEntry} from './feature/z'; "
                                    "export function renderPanel(x) {return parseEntry(x)}")
        for n in (1, 2):
            self.write(f"src/other{n}.ts", "import {parseEntry} from './a'; parseEntry(0)")
        self.assertEqual(self.order()[0], self.wrong)
        self.assertEqual(self.order("parseEntry from app.tsx")[0], self.right)
        self.assertEqual(self.order("fix parseEntry in renderPanel")[0], self.right)
        self.assertEqual(self.order("app.tsx needs a.parseEntry")[0], self.wrong)

    def test_moved_or_ignored_importer_cannot_reuse_resolved_paths(self):
        path = self.write("src/app.js", "import {parseEntry as read} from './feature/z'; read(0)")
        self.assertEqual(self.order()[0], self.right)
        with patch.object(self.tools.index.syntax, "parse", side_effect=AssertionError("unexpected reparse")):
            shifted = (self.root / path).rename(self.root / "app.js")
            self.assertEqual(self.order()[0], self.wrong)
            shifted.rename(self.root / path)
            self.assertEqual(self.order()[0], self.right)
            self.write(".sprigignore", path + "\n")
            self.assertEqual(self.order()[0], self.wrong)

    def test_jsx_and_tsx_resolve_imported_components_but_skip_intrinsic_elements(self):
        self.write(self.right, "export default function parseEntry() {return null}")
        self.write("src/view.tsx", "import Card from './feature/z'; const view = <Card id='private-note' />")
        self.assertEqual(self.order()[0], self.right)
        self.write("src/view.tsx", "import card from './feature/z'; const view = <card />")
        self.assertEqual(self.order()[0], self.wrong)
        self.write(self.right, EXPORT)
        self.write("src/view.jsx", "import * as widgets from './feature/z'; "
                                   "const view = <widgets.parseEntry>child</widgets.parseEntry>")
        self.assertEqual(self.order()[0], self.right)
        self.write("src/view.jsx", "import * as widgets from './feature/z'; "
                                   "const view = widgets => <widgets.parseEntry />")
        self.assertEqual(self.order()[0], self.wrong)

    def test_mixed_dialects_budget_cutoffs_and_syntax_errors(self):
        self.write("src/view.tsx", "import {parseEntry as read} from './feature/z'; read(1)")
        self.write("src/a.js", EXPORT)
        self.assertEqual(self.order()[0], self.right)
        with patch("sprig_agent.task_map.MAX_CALL_FILES", 2):
            self.assertEqual(self.order()[0], "src/a.js")
        self.write("src/view.tsx", "import {parseEntry as read} from './feature/z'; read(1")
        self.assertEqual(self.order()[0], "src/a.js")
        self.write("src/view.tsx", "import {parseEntry as read} from './feature/z'; read(1)")
        with patch("sprig_agent.index.MAX_CACHE_BYTES", 1):
            self.tools.index.clear()
            self.assertEqual(self.order()[0], self.right)
            self.assertFalse(self.tools.index.entries)

    def test_explicit_barrel_aliases_follow_the_target_without_voting_for_star_or_cyclic_exports(self):
        self.write("src/main.tsx", "import {load as read} from './api'; read(1)")
        for bridge in ("export {parseEntry as load} from '../feature/z.js'",
                       "import {parseEntry as parser} from '../feature/z'; export {parser as load}",
                       "export {load} from '../entry'"):
            with self.subTest(bridge=bridge):
                self.write("src/api/index.ts", bridge)
                self.write("src/entry.ts", "export {parseEntry as load} from './feature/z'")
                self.assertEqual(self.order()[0], self.right)
        for bridge in ("export * from '../entry'", "export {load} from '../api'",
                       "export type {parseEntry as load} from '../feature/z.js'",
                       "export {type parseEntry as load} from '../feature/z.js'"):
            with self.subTest(bridge=bridge):
                self.write("src/api/index.ts", bridge)
                self.assertEqual(self.order()[0], self.wrong)

    def test_explicit_import_boundaries_cancel_without_a_partial_hint(self):
        source = "import {parseEntry as read} from './z'; read(1)"
        for bound in ("MAX_CALL_LINKS", "MAX_IMPORTS", "MAX_LABEL"):
            with self.subTest(bound=bound), patch("sprig_agent.script_links." + bound, 0):
                links = []
                self.assertEqual(SymbolIndex().call_names(source, "typescript", lambda: None, imports=links), ["read"])
                self.assertEqual(links, [])

    def test_calls_cache_contains_no_literal_paths_or_call_arguments(self):
        source = "import { parseEntry as read } from './private-note/module'; read('opaque-value')"
        index = SymbolIndex()
        index.symbols(source, "javascript")
        links = []
        self.assertEqual(index.call_names(source, "javascript", lambda: None, imports=links), ["read"])
        self.assertTrue(links)
        for token in ("private-note", "opaque-value", "module"):
            self.assertNotIn(token, repr(index.entries))
        found = []
        index.call_names(source, "javascript", lambda: None, imports=found)
        self.assertEqual(links, found)
