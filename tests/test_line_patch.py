"""Real file mutations from compact hunks retain the existing approval boundary."""
from contextlib import closing
from dataclasses import replace
import difflib
import json
from pathlib import Path
import random
import tempfile
import threading
import unittest

from sprig_agent.config import Config
from sprig_agent.line_patch import _anchor_lines, apply
from sprig_agent.tools import MAX_FILE, Tools


def hunks(before, after):
    return ''.join(list(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True)))[2:])


class LinePatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root/'代码.txt'
        self.path.write_bytes(b'one\nkeep\nlast\n')
        self.prompts = []
        self.cancel = threading.Event()
        self.config = Config(self.root, 'fixture', api_key='private-credential-marker')
        self.tools = Tools(self.config, lambda prompt:self.prompts.append(prompt) or True, self.cancel)
        self.addCleanup(self.tools.close)

    def change(self, patch, **extra):
        observed = self.tools.read_file('代码.txt')
        return self.tools.execute('edit_lines', {'path':'代码.txt', 'read_id':observed['read_id'], 'patch':patch, **extra})

    def test_multiple_hunks_have_one_complete_diff_and_exact_undo_redo(self):
        original = ''.join(f'line {n}\n' for n in range(40))
        updated = original.replace('line 2\n','中🙂\n').replace('line 36\n','tail\n')
        self.path.write_bytes(original.encode())
        result = self.change(hunks(original, updated))
        self.assertTrue(result['changed'], result)
        self.assertEqual(self.path.read_bytes(), updated.encode())
        self.assertEqual(len(self.prompts), 1)
        self.assertIn('-line 2', self.prompts[0]);self.assertIn('-line 36', self.prompts[0])
        self.assertTrue(self.tools.change_action('undo')['changed'])
        self.assertEqual(self.path.read_bytes(), original.encode())
        self.assertTrue(self.tools.change_action('redo')['changed'])
        self.assertEqual(self.path.read_bytes(), updated.encode())

    def test_random_standard_unified_diffs_match_the_target_without_fuzzy_search(self):
        rng = random.Random(731)
        for iteration in range(100):
            before = [f'{rng.randrange(5)} 重复🙂\n' for _ in range(rng.randrange(1,60))]
            after = list(before)
            for _ in range(rng.randrange(1,8)):
                start = rng.randrange(len(after)+1)
                after[start:start+rng.randrange(4)] = [f'new {rng.randrange(100)}\n' for _ in range(rng.randrange(4))]
            if before == after:
                continue
            with self.subTest(iteration=iteration):
                patch = hunks(''.join(before), ''.join(after))
                self.assertEqual(apply(''.join(before),patch,MAX_FILE,lambda:None), ''.join(after))

    def test_bom_crlf_cr_and_unicode_physical_lines_keep_file_conventions(self):
        for ending in ('\n','\r\n','\r'):
            original = '\ufefffirst\u2028still first'+ending+'重复🙂'+ending+'last'+ending
            self.path.write_bytes(original.encode())
            patch = '@@ -1,3 +1,4 @@\n first\u2028still first\n-重复🙂\n+新🙂\n+insert\n last\n'
            result = self.change(patch)
            self.assertTrue(result.get('changed'),result)
            expected = '\ufefffirst\u2028still first'+ending+'新🙂'+ending+'insert'+ending+'last'+ending
            self.assertEqual(self.path.read_bytes(),expected.encode())

    def test_crlf_patch_framing_is_not_a_source_eol_change(self):
        result = self.change('@@ -1 +1 @@\r\n-one\r\n+new\r\n')
        self.assertTrue(result.get('changed'),result)
        self.assertEqual(self.path.read_bytes(),b'new\nkeep\nlast\n')

    def test_context_hunks_match_whole_lines_and_preserve_bom_and_endings(self):
        original = "\ufeffhead\r\nsame\r\n  anchor\r\nsame\r\ntail\r\n"
        self.path.write_bytes(original.encode())
        result = self.change("@@\n   anchor\n-same\n+unique界\n tail\n")
        self.assertTrue(result.get("changed"), result)
        self.assertEqual(self.path.read_bytes(), original.replace("same\r\ntail", "unique界\r\ntail").encode())
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("-same", self.prompts[0])
        self.assertIn("+unique界", self.prompts[0])

    def test_bare_cr_cannot_smuggle_extra_physical_lines_or_change_their_ending(self):
        for header in ("@@ -1 +1 @@", "@@"):
            for body in ("first\rhidden\n", "first\r\r\n", "first\r"):
                with self.subTest(header=header, body=repr(body)):
                    failure = self.change(f"{header}\n-one\n+{body}")
                    self.assertEqual(failure["edit_failure"], {"source": "read_id", "reason": "patch_format",
                                                               "issue": "bare_cr", "hunk": 1, "patch_line": 3})
                    self.assertNotIn("first", json.dumps(failure))
        self.assertFalse(self.prompts)
        self.assertEqual(self.path.read_bytes(), b"one\nkeep\nlast\n")
        # Only CR and LF delimit physical lines, not Unicode text separators.
        patch = "@@ -1 +1 @@\r\n-one\r\n+first\u2028next\r\n@@ -3 +3 @@\n-last\n+tail"
        self.assertEqual(apply("one\rkeep\rlast\r", patch, MAX_FILE, lambda: None), "first\u2028next\rkeep\rtail\r")

    def test_suppressed_empty_context_is_a_physical_line_in_both_hunk_formats(self):
        for header in ("@@ -1,5 +1,5 @@", "@@"):
            for ending in ("\n", "\r\n", "\r"):
                with self.subTest(header=header, ending=repr(ending)):
                    original = "\ufefftop\n\none\n\nlast\n".replace("\n", ending).encode()
                    self.path.write_bytes(original)
                    self.prompts.clear()
                    patch = header + "\r\n top\r\n\r\n-one\r\n+two\r\n\r\n last\r\n"
                    result = self.change(patch)
                    self.assertTrue(result.get("changed"), result)
                    self.assertEqual(self.path.read_bytes(), original.replace(b"one", b"two"))
                    self.assertEqual(len(self.prompts), 1)
                    self.assertIn("-one", self.prompts[0])
                    self.assertIn("+two", self.prompts[0])
                    self.assertTrue(self.tools.change_action("undo")["changed"])
                    self.assertEqual(self.path.read_bytes(), original)

    def test_suppressed_context_preserves_consecutive_blanks_and_counted_coordinates(self):
        before = "\n\nold\nmiddle\nlast\n\n"
        patch = "@@ -1,3 +1,4 @@\n\n\n-old\n+new\n+\n@@ -5,2 +6,2 @@\n-last\n+end\n\n"
        self.assertEqual(apply(before, patch, MAX_FILE, lambda: None), "\n\nnew\n\nmiddle\nend\n\n")
        # The last newline only terminates the payload. It cannot supply an extra line.
        self.path.write_bytes(before.encode())
        failed = self.change(patch[:-1])
        self.assertEqual(failed["edit_failure"]["reason"], "patch_counts")
        self.assertEqual(self.path.read_bytes(), before.encode())
        self.assertFalse(self.prompts)

    def test_bare_empty_context_never_invents_changes_or_skips_source_whitespace(self):
        for before, patch, reason in (
            ("old\nend\n", "@@ -1,2 +1,2 @@\n-old\n+private_new\n\n", "patch_mismatch"),
            ("old\n \n", "@@\n-old\n+private_new\n\n", "patch_prefix"),
            ("old\n\t\n", "@@ -1,2 +1,2 @@\n-old\n+private_new\n\n", "patch_mismatch"),
            ("old\n\n", "@@ -1 +1,2 @@\n-old\n+private_new\n\n", "patch_counts"),
            ("old\n\n", "@@ -1,2 +1 @@\n-old\n+private_new\n\n", "patch_counts"),
            ("old\n\n", "@@\n\n+private_new\n", "patch_prefix"),
            ("old\n\n", "@@\n-old\n+private_new\n\n\\ No newline at end of file\n", "patch_prefix"),
            ("old\n\nold\n\n", "@@\n-old\n+private_new\n\n", "patch_ambiguous"),
            ("old\n\n", "@@\n-old\nprivate_new\n\n", "patch_prefix"),
        ):
            with self.subTest(before=before, patch=patch):
                self.path.write_bytes(before.encode())
                result = self.change(patch)
                self.assertEqual(result["edit_failure"]["reason"], reason)
                self.assertNotIn("private_new", json.dumps(result))
                self.assertEqual(self.path.read_bytes(), before.encode())
                self.assertFalse(self.prompts)

    def test_multiple_context_hunks_use_original_source_and_allow_context_anchored_insertion(self):
        self.path.write_bytes(b"head\nfirst\nunchanged\nlast")
        patch = ("@@\n head\n+new\n-first\n@@\n unchanged\n+inserted\n last\n"
                 "\\ No newline at end of file\n")
        result = self.change(patch)
        self.assertTrue(result.get("changed"), result)
        self.assertEqual(self.path.read_bytes(), b"head\nnew\nunchanged\ninserted\nlast")
        self.assertEqual(len(self.prompts), 1)

    def test_context_before_separate_change_is_an_exact_source_precondition(self):
        before = "\ufeffclass A:\r\n    # 中\r\n    x = 2\r\nclass B:\r\n    y = 3\r\n"
        self.path.write_bytes(before.encode())
        patch = ("@@\n class A:\n@@\n-    x = 2\n+    x = 4\n"
                 "@@\n class B:\n@@\n     y = 3\n+    z = 5\n")
        result = self.change(patch)
        self.assertTrue(result.get("changed"), result)
        self.assertEqual(self.path.read_bytes(), (before.replace("x = 2", "x = 4") + "    z = 5\r\n").encode())
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("+    x = 4", self.prompts[0])
        self.assertIn("+    z = 5", self.prompts[0])
        self.assertTrue(self.tools.change_action("undo")["changed"])
        self.assertEqual(self.path.read_bytes(), before.encode())

    def test_separate_context_cannot_guess_a_target_or_hide_a_bad_hunk(self):
        original = b"def f():\n    old\ngap\n    old\nend\n\n"
        self.path.write_bytes(original)
        for prefix, suffix, reason in (
            (" def f():", "-    old\n+new", "patch_ambiguous"),
            ("     old", "-end\n+new", "patch_ambiguous"),
            (" def nope():", "-end\n+new", "patch_not_found"),
            (" def f():", "+new", "patch_format"),
            (" def f():", "-def f():\n+new", "patch_coordinates"),
            (" end", "-gap\n+new", "patch_coordinates"),
            (" ", "-end\n+new", "patch_format"),
            (" def f():\n@@\n gap", "-end\n+new", "patch_format"),
            (" def f():", " gap", "patch_format"),
        ):
            with self.subTest(prefix=prefix, suffix=suffix):
                result = self.change(f"@@\n{prefix}\n@@\n{suffix}\n")
                self.assertEqual(result["edit_failure"]["reason"], reason, result)
                self.assertEqual(self.path.read_bytes(), original)
                self.assertFalse(self.prompts)

    def test_source_preconditions_count_toward_hunk_limit(self):
        source = "".join(f"function {n}\nbody {n}\n" for n in range(17))
        pairs = [f"@@\n function {n}\n@@\n-body {n}\n+result {n}\n" for n in range(17)]
        changed = apply(source, "".join(pairs[:16]), MAX_FILE, self.cancel.is_set)
        self.assertEqual(changed, source.replace("body", "result", 16))
        with self.assertRaisesRegex(ValueError, "1-32"):
            apply(source, "".join(pairs), MAX_FILE, self.cancel.is_set)

    def test_context_hunk_format_identifies_the_proposal_line_without_echoing_payload(self):
        original = self.path.read_bytes()
        for payload, issue in (("+private_addition\n", "missing_anchor"),
                               (" private_original\n", "missing_change"), ("", "empty_hunk")):
            with self.subTest(issue=issue):
                result = self.change("@@\r\n-one\r\n+first\r\n@@\r\n" + payload)
                self.assertEqual(result["edit_failure"], {"reason": "patch_format", "hunk": 2, "source": "read_id",
                                                         "patch_line": 4, "issue": issue})
                self.assertNotIn("private_", json.dumps(result))
                self.assertIn("requires", result["error"])
                self.assertEqual(self.path.read_bytes(), original)
                self.assertFalse(self.prompts)

    def test_context_hunks_refuse_ambiguous_missing_unanchored_or_overlapping_matches(self):
        original = b"same\nsame\nsame\n  exact\nlast\n"
        self.path.write_bytes(original)
        cases = [
            ("@@\n-same\n same\n+new\n", "ambiguous"),
            ("@@\n-exact\n+new\n", "not found"),
            ("@@\n+new\n", "requires"),
            ("@@\n last\n", "requires"),
            ("@@\n   exact\n-last\n+new\n@@\n-last\n+again\n", "overlap"),
            ("@@\n-last\n+new\n@@ -4 +4 @@\n-  exact\n+new\n", "mix"),
        ]
        for patch, expected in cases:
            with self.subTest(expected=expected):
                result = self.change(patch)
                self.assertIn(expected, result["error"])
                self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(self.prompts)

    def test_ambiguous_hunk_reports_overlapping_physical_starts_and_bounded_reread(self):
        original = "\ufeffhead\u2028extra\r\nrepeat\rrepeat\nrepeat\n"
        self.path.write_bytes(original.encode())
        failed = self.change("@@\n-head\u2028extra\n@@\n-repeat\n repeat\n+new\n")
        detail = failed["edit_failure"]
        self.assertEqual((detail["reason"], detail["hunk"]), ("patch_ambiguous", 2))
        self.assertEqual(detail["first_matches"], [2, 3])
        self.assertEqual(detail["read_ranges"], [[1, 4]])
        self.assertNotIn("repeat", json.dumps(failed))
        self.assertEqual(self.path.read_bytes(), original.encode())
        self.assertFalse(self.prompts)

    def test_missing_patch_uses_rare_anchor_only_for_a_fresh_read(self):
        original = ("common\r\n" * 1800 + "    unique_source_marker\r\ncommon\r\n").encode()
        self.path.write_bytes(original)
        observed = self.tools.read_file(self.path.name, limit=1)
        args = {"path": self.path.name, "read_id": observed["read_id"],
                "patch": "@@\n common\n-unique_source_marker\n+private_proposal\n"}
        failed = self.tools.execute("edit_lines", args)
        detail = failed["edit_failure"]
        self.assertEqual(detail["reason"], "patch_not_found")
        self.assertEqual(detail["anchor_lines"], [1801])
        self.assertNotIn("unique_source_marker", json.dumps(failed))
        self.assertNotIn("private_proposal", json.dumps(failed))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(self.prompts)
        read = self.tools.read_file(self.path.name, ranges=detail["read_ranges"])
        self.assertIn("1801:     unique_source_marker\r\n", read["content"])
        self.path.write_bytes(b"new external version\n")
        stale = self.tools.execute("edit_lines", args)
        self.assertEqual(stale["edit_failure"], {"reason": "stale_revision", "source": "read_id"})
        self.assertFalse(self.prompts)

    def test_rejected_numbered_hunk_reports_actual_counts_line_or_prefix(self):
        for patch, facts in [
            ("@@ -1,1 +1,1 @@\n-one\n+new\n keep\n+extra\n", {"reason": "patch_counts", "payload_old": 2, "payload_new": 3}),
            ("@@ -1 +1 @@\n-wrong\n+new\n", {"reason": "patch_mismatch", "line": 1, "eof_marker_mismatch": False}),
            ("@@ -3 +3 @@\n-last\n\\ No newline at end of file\n+new\n",
             {"reason": "patch_mismatch", "line": 3, "eof_marker_mismatch": True}),
            ("@@ -1 +1 @@\n-one\nnew\n", {"reason": "patch_prefix", "patch_line": 3}),
            ("@@ -1 +2 @@\n-one\n+new\n", {"reason": "patch_coordinates"}),
        ]:
            with self.subTest(reason=facts["reason"]):
                failed = self.change(patch)
                self.assertEqual(failed["edit_failure"]["hunk"], 1)
                self.assertTrue(facts.items() <= failed["edit_failure"].items(), failed)
        self.assertEqual(self.path.read_bytes(), b"one\nkeep\nlast\n")
        self.assertFalse(self.prompts)

    def test_bad_header_hint_requires_the_entire_reproposal_to_match(self):
        first = "@@ -1 +1,2 @@\n-one\n+A\n+extra\n"
        for patch, line, hint, expected in (
            ("@@ -1 +1 @@\n-one\n+A\n keep\n", 1, "@@ -1,2 +1,2 @@", b"A\nkeep\nlast\n"),
            (first + "@@ -3 +3 @@\n-last\n+C\n", 5, "@@ -3,1 +4,1 @@", b"A\nextra\nkeep\nC\n"),
            ("@@ -1 +1 @@\n-one\n", 1, "@@ -1,1 +0,0 @@", b"keep\nlast\n"),
        ):
            with self.subTest(line=line, hint=hint):
                self.prompts.clear()
                failed = self.change(patch)
                self.assertFalse(failed["changed"])
                self.assertFalse(self.prompts)
                self.assertEqual(self.path.read_bytes(), b"one\nkeep\nlast\n")
                self.assertEqual(failed["edit_failure"]["patch_line"], line)
                self.assertEqual(failed["edit_failure"]["suggested_header"], hint)
                corrected = patch.split("\n")
                corrected[line - 1] = hint
                self.assertTrue(self.change("\n".join(corrected))["changed"])
                self.assertEqual(len(self.prompts), 1)
                self.assertEqual(self.path.read_bytes(), expected)
                self.assertTrue(self.tools.change_action("undo")["changed"])

    def test_no_header_suggestion_when_recounting_is_not_enough(self):
        bad = "@@ -1 +1 @@\n-one\n+A\n keep\n"
        for patch in (bad.replace("one", "wrong"), bad.replace("-1 ", "-8 "),
                      bad + "@@ -2 +2 @@\n-keep\n+overlap\n",
                      bad + "@@\n-last\n+mixed\n", bad + "@@ -3 +3 @@\n-wrong\n+tail\n",
                      bad.replace("+A", "+A\0"), bad.replace("A", "x" * (MAX_FILE - len(bad) + 1)),
                      "@@ -1,0 +2,3 @@\n+insert\n", "@@ -1 +1 @@\n+insert\n",
                      "@@ -1 +9 @@\n-one\n+A\n\\ No newline at end of file\n"):
            with self.subTest(patch=patch[:64]):
                self.assertNotIn("suggested_header", self.change(patch)["edit_failure"])
        self.assertFalse(self.prompts)

    def test_missing_hunk_navigation_is_cancellable_and_limited(self):
        source = [("marker", "\n")] * 2000
        anchors = [("  marker", False)]
        self.assertEqual(_anchor_lines(source, anchors, lambda: None), [1, 2, 3])
        def cancel():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            _anchor_lines(source, anchors, cancel)

    def test_insertion_deletion_existing_empty_file_and_new_coordinates(self):
        for before,patch,after in [
            ('','@@ -0,0 +1,2 @@\n+first\n+second\n','first\nsecond\n'),
            ('one\n','@@ -1 +0,0 @@\n-one\n',''),
            ('one\n','@@ -0,0 +1 @@\n+first\n@@ -1,0 +3 @@\n+last\n','first\none\nlast\n'),
            ('one\nkeep\nlast\n','@@ -1 +0,0 @@\n-one\n@@ -3 +2 @@\n-last\n+tail\n','keep\ntail\n')]:
            self.path.write_bytes(before.encode())
            result = self.change(patch)
            self.assertTrue(result.get('changed'), result)
            self.assertEqual(self.path.read_bytes(),after.encode())

    def test_explicit_no_newline_markers_preserve_or_change_eof_exactly(self):
        marker = '\\ No newline at end of file\n'
        for before,patch,after in [
            ('last','@@ -1 +1 @@\n-last\n'+marker+'+tail\n'+marker,'tail'),
            ('last','@@ -1 +1 @@\n-last\n'+marker+'+tail\n','tail\n'),
            ('last\n','@@ -1 +1 @@\n-last\n+tail\n'+marker,'tail'),
            ('first\nlast','@@ -1,2 +1,3 @@\n first\n+insert\n last\n'+marker,'first\ninsert\nlast')]:
            self.path.write_bytes(before.encode())
            result = self.change(patch)
            self.assertTrue(result.get('changed'), result)
            self.assertEqual(self.path.read_bytes(),after.encode())

    def test_mixed_eol_additions_refuse_without_normalizing_existing_bytes(self):
        original = b'one\r\nkeep\nlast\r'
        self.path.write_bytes(original)
        result = self.change('@@ -1 +1 @@\n-one\n+new\n')
        self.assertIn('mixed',result['error'])
        self.assertEqual(self.path.read_bytes(),original)
        self.assertFalse(self.prompts)
        result = self.change('@@ -2 +1,0 @@\n-keep\n')
        self.assertTrue(result.get('changed'),result)
        self.assertEqual(self.path.read_bytes(),b'one\r\nlast\r')

    def test_invalid_incomplete_ambiguous_and_routing_payloads_never_ask_approval(self):
        original = self.path.read_bytes()
        bad = ['',None,7,'```diff\n@@ -1 +1 @@\n-one\n+new\n```',
            '--- 代码.txt\n+++ elsewhere\n@@ -1 +1 @@\n-one\n+new\n',
            '@@ -1 +1 @@\n- one\n+new\n',  # Exact whitespace, no trim.
            '@@ -2 +2 @@\n-one\n+new\n',  # No offset search.
            '@@ -1,2 +1 @@\n-one\n+new\n',
            '@@ -1 +1,2 @@\n-one\n+new\n',
            '@@ -0 +1 @@\n-one\n+new\n',
            '@@ -1 +9 @@\n-one\n+new\n',
            '@@ -1,0 +1 @@\n+new\n',
            '@@ -1 +1 @@\n-one\n+new\n@@ -1 +1 @@\n-one\n+again\n',
            '@@ -1 +1 @@\n-one\n\\ No newline at end of file\n+new\n',
            '@@ -1 +1 @@\n-one\n+new\n\\ No newline at end of file\n',
            '@@ -1 +1 @@\n-one\n+new\x00\n',
            '@@ -1 +1 @@\n-one\n+new\n\\ No newline at end of file\n\\ No newline at end of file\n',
            '@@ -10000000 +1 @@\n-one\n+new\n','x'*(MAX_FILE+1)]
        for patch in bad:
            with self.subTest(patch_type=type(patch).__name__,size=len(patch) if isinstance(patch,str) else 0):
                result = self.change(patch)
                self.assertIn('error',result)
                self.assertEqual(self.path.read_bytes(),original)
        self.assertFalse(self.prompts)
        self.assertEqual(self.tools.history.summary()['records'],[])

    def test_missing_or_both_modes_refuse_and_existing_edits_remain_valid(self):
        read_id = self.tools.read_file('代码.txt')['read_id']
        for extra in ({}, {'patch':'@@ -1 +1 @@\n-one\n+new\n','edits':[]}):
            result = self.tools.execute('edit_lines',{'path':'代码.txt','read_id':read_id,**extra})
            self.assertIn('error',result)
        self.assertFalse(self.prompts)
        result = self.tools.execute('edit_lines',{'path':'代码.txt','read_id':read_id,
            'edits':[{'start_line':1,'end_line':1,'new':'new\n'}]})
        self.assertTrue(result['changed'],result)

    def test_stale_path_changed_content_and_expired_read_id_never_execute(self):
        arguments = {'path':'代码.txt','read_id':self.tools.read_file('代码.txt')['read_id'],
            'patch':'@@ -1 +1 @@\n-one\n+new\n'}
        self.path.write_bytes(b'ONE\nkeep\nlast\n')
        self.assertEqual(self.tools.execute('edit_lines',arguments)['edit_failure']['reason'],'stale_revision')
        self.path.write_bytes(b'one\nkeep\nlast\n')
        (self.root/'other.txt').write_bytes(self.path.read_bytes())
        self.assertIn('error',self.tools.execute('edit_lines',{**arguments,'path':'other.txt'}))
        self.tools.read_versions.clear()
        self.assertEqual(self.tools.execute('edit_lines',arguments)['edit_failure']['reason'],'unknown_read_id')
        self.assertFalse(self.prompts)

    def test_refusal_readonly_disabled_privacy_and_cancellation_preserve_source(self):
        patch = '@@ -1 +1 @@\n-one\n+new\n'
        self.tools.approve = lambda _:False
        self.assertIs(self.change(patch)['approved'],False)
        self.assertEqual(self.path.read_bytes(),b'one\nkeep\nlast\n')
        for config in (replace(self.config,read_only=True),replace(self.config,disabled_tools=('edit_lines',))):
            with closing(Tools(config,lambda _:self.fail('unexpected approval'))) as tools:
                observed = tools.read_file('代码.txt')
                self.assertIn('error',tools.execute('edit_lines',{'path':'代码.txt','read_id':observed['read_id'],'patch':patch}))
        self.tools.approve = lambda _:self.fail('unexpected approval')
        self.assertIn('error',self.change(patch.replace('+new','+'+self.config.api_key)))
        self.assertNotIn(self.config.api_key,json.dumps(self.change(patch.replace('+new','+'+self.config.api_key))))
        self.cancel.set()
        with self.assertRaises(KeyboardInterrupt):self.tools.execute('edit_lines',{})

    def test_approval_race_and_late_bad_hunk_have_no_candidate_writes(self):
        original = self.path.read_bytes()
        result = self.change('@@ -1 +1 @@\n-one\n+new\n@@ -3 +3 @@\n-wrong\n+tail\n')
        self.assertIn('error',result)
        self.assertEqual(self.path.read_bytes(),original)
        self.assertFalse(self.prompts)
        def changed(_):
            self.path.write_bytes(b'external\n')
            return True
        self.tools.approve = changed
        result = self.change('@@ -1 +1 @@\n-one\n+new\n')
        self.assertIn('error',result)
        self.assertEqual(self.path.read_bytes(),b'external\n')

    def test_hunk_limit_and_cancellation_during_parsing_are_effective(self):
        before = ''.join(f'{n}\n' for n in range(40))
        patch = ''.join(f'@@ -{n+1} +{n+1} @@\n-{n}\n+x\n' for n in range(33))
        with self.assertRaises(ValueError):apply(before,patch,MAX_FILE,lambda:None)
        count = 0
        def check():
            nonlocal count
            count += 1
            if count == 4:raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):apply('line\n'*1000,'@@ -1 +1 @@\n-line\n+new\n',MAX_FILE,check)

    def test_context_only_is_a_noop_and_no_newline_cannot_hide_a_following_line(self):
        result = self.change('@@ -1 +1 @@\n one\n')
        self.assertEqual(result,{'changed':False})
        self.assertFalse(self.prompts)
        for patch in ('@@ -1,2 +1,2 @@\n-one\n-keep\n+new\n\\ No newline at end of file\n+tail\n',
                      '@@ -1 +1 @@\n-one\n+new\n\\ No newline at end of file\n'):
            self.assertIn('error',self.change(patch))
            self.assertEqual(self.path.read_bytes(),b'one\nkeep\nlast\n')


if __name__ == '__main__':unittest.main()
