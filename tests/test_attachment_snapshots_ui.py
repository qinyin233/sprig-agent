"""Large complete files use normal TUI selection and Enter admission."""
from dataclasses import replace
import json
import threading
import unittest

from sprig_agent.tui import TaskInput
from tests import test_tui as ui
from tests import test_mentions as mentions
from tests.test_attachment_snapshots import frames, large_text


class AttachmentSnapshotTuiTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=ui.TuiTests.asyncSetUp
    setUp=ui.TuiTests.setUp
    app=ui.TuiTests.app
    until=ui.TuiTests.until
    click=ui.TuiTests.click
    send_text=ui.TuiTests.send_text
    ready_picker=mentions.MentionTuiTests.ready_picker
    choose=mentions.MentionTuiTests.choose

    async def test_inline_tail_is_recaptured_on_enter_and_not_replayed_or_saved(self):
        filename = "打包 output.txt"
        path = self.root / filename
        path.write_bytes(b"old")
        provider = ui.ScriptedProvider([ui.response(), ui.response()])
        app = self.app(provider, save_session="tail-pick")
        async with app.run_test(size=(80, 24)) as pilot:
            editor = await self.choose(pilot, "Explain @打包#-2")
            self.assertEqual(editor.text, 'Explain @"打包 output.txt"#-2')
            self.assertFalse(provider.calls)
            path.write_bytes("hidden\nlast_marker🙂\r\nend".encode())
            await pilot.press("enter")
            await self.until(pilot, lambda: not app.busy and len(provider.calls) == 1)
            self.assertEqual(frames(provider.calls[0]), [
                {"path": filename, "tail": 2, "lines": [2, 3], "total_lines": 3, "content": "last_marker🙂\r\nend"}])
            await self.send_text(pilot, "Next")
            await self.until(pilot, lambda: not app.busy and len(provider.calls) == 2)
            self.assertEqual(frames(provider.calls[-1]), [])
            self.assertNotIn("last_marker", json.dumps(app.store.load("tail-pick")))

    async def test_add_tail_completion_keeps_options_and_waits_for_a_separate_task(self):
        filename = "build test.log"
        (self.root / filename).write_bytes(b"hidden\nlast_marker")
        provider = ui.ScriptedProvider([ui.response()])
        app = self.app(provider, save_session="tail-save")
        async with app.run_test(size=(80, 24)) as pilot:
            editor = await self.choose(pilot, "/add --tail 1 build")
            self.assertEqual(editor.text, "/add --tail 1 build test.log")
            await pilot.press("enter")
            await self.until(pilot, lambda: not app.busy and app.messages is not None)
            self.assertFalse(provider.calls)
            self.assertNotIn("last_marker", app.transcript)
            await self.send_text(pilot, "Explain the result")
            await self.until(pilot, lambda: not app.busy and len(provider.calls) == 1)
            self.assertEqual(frames(provider.calls[0]), [
                {"path": filename, "tail": 1, "lines": [2, 2], "total_lines": 2, "content": "last_marker"}])
            self.assertNotIn("hidden", json.dumps(frames(app.store.load("tail-save"))))

    async def test_invalid_tail_preserves_the_draft_without_a_model_request(self):
        provider = ui.ScriptedProvider([])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            draft = "/add --tail 0 test.log"
            await self.send_text(pilot, draft)
            await pilot.pause()
            self.assertEqual(app.query_one("#task", TaskInput).text, draft)
            self.assertFalse(provider.calls)
            self.assertFalse(app.busy)

    async def test_add_rejects_missing_lines_without_losing_a_correctable_command(self):
        (self.root / "build output").write_bytes(b"line one")
        provider = ui.ScriptedProvider([])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            draft = "/add --lines 2 3 build output"
            await self.send_text(pilot, draft)
            await self.until(pilot, lambda: not app.busy and "after EOF" in app.transcript)
            editor = app.query_one("#task", TaskInput)
            self.assertEqual(editor.text, draft)
            self.assertFalse(app.messages)
            await self.send_text(pilot, "/add --tail 1 build output")
            await self.until(pilot, lambda: not app.busy and bool(app.messages))
            self.assertEqual(editor.text, "")
            self.assertEqual(frames(app.messages)[0]["content"], "line one")
            self.assertFalse(provider.calls)

    async def test_slow_successful_add_cannot_clear_an_edited_draft(self):
        (self.root / "build output").write_bytes(b"line one")
        provider = ui.ScriptedProvider([])
        app = self.app(provider)
        started, release = threading.Event(), threading.Event()
        async with app.run_test(size=(80, 24)) as pilot:
            original = app.agent.attach_files

            def blocked(*args, **kwargs):
                started.set()
                if not release.wait(timeout=8):
                    raise AssertionError("attachment not released")
                return original(*args, **kwargs)

            app.agent.attach_files = blocked
            try:
                await self.send_text(pilot, "/add --tail 1 build output")
                await self.until(pilot, started.is_set)
                editor = app.query_one("#task", TaskInput)
                editor.load_text("Explain the last error")
            finally:
                release.set()
            await self.until(pilot, lambda: not app.busy and bool(app.messages))
            self.assertEqual(editor.text, "Explain the last error")
            self.assertFalse(provider.calls)

    async def test_add_large_snapshot_waits_for_a_task_and_does_not_print_its_body(self):
        source=large_text()
        (self.root/'large.txt').write_bytes(source.encode('utf-8'))
        self.config=replace(self.config,max_output=256,max_context_bytes=1048576)
        provider=ui.ScriptedProvider([ui.response()])
        app=self.app(provider,save_session='snapshot')
        async with app.run_test(size=(80,24)) as pilot:
            await self.send_text(pilot,'/add large.txt')
            await self.until(pilot,lambda:not app.busy and app.messages is not None)
            self.assertEqual(len(provider.calls),0)
            self.assertNotIn('BEGIN_SNAPSHOT',app.transcript)
            await self.send_text(pilot,'Explain selected file')
            await self.until(pilot,lambda:not app.busy and len(provider.calls)==1)
            received=frames(provider.calls[0])
            self.assertEqual(len(received),1)
            self.assertTrue(received[0]['content']==source,'TUI snapshot differs')
            restored=app.store.load('snapshot')
            self.assertTrue(any('TAIL_MARKER' in row.get('content','') for row in restored))

    async def test_picker_enter_uses_complete_run_only_context(self):
        source=large_text()
        (self.root/'large.txt').write_bytes(source.encode('utf-8'))
        self.config=replace(self.config,max_output=256,max_context_bytes=1048576)
        provider=ui.ScriptedProvider([ui.response()])
        app=self.app(provider)
        async with app.run_test(size=(80,24)) as pilot:
            editor=await self.choose(pilot,'Explain @lar')
            self.assertEqual(editor.files.paths(),('large.txt',))
            await pilot.press('enter')
            await self.until(pilot,lambda:not app.busy and len(provider.calls)==1)
            received=frames(provider.calls[0])
            self.assertEqual(len(received),1)
            self.assertTrue(received[0]['content']==source,'run-only snapshot differs')
            self.assertNotIn('TAIL_MARKER',json.dumps(app.messages))
            self.assertEqual(app.agent._context_files,[])

    async def test_inline_range_selects_only_that_snapshot_for_the_current_turn(self):
        filename = '编译 日志.txt'
        (self.root / filename).write_bytes(('outside ' + 'x' * 1200000 + '\r\n' + 'chosen_line🙂\r\nlast').encode('utf-8'))
        provider = ui.ScriptedProvider([ui.response(), ui.response()])
        app = self.app(provider, save_session='range-selection')
        async with app.run_test(size=(80, 24)) as pilot:
            editor = await self.choose(pilot, 'Explain @编译#2-2')
            self.assertEqual(editor.text, 'Explain @"编译 日志.txt"#2')
            self.assertEqual(provider.calls, [])
            await pilot.press('enter')
            await self.until(pilot, lambda: not app.busy and len(provider.calls) == 1)
            self.assertEqual(frames(provider.calls[0]),
                             [{'path': filename, 'lines': [2, 2], 'content': 'chosen_line🙂\r\n'}])
            await self.send_text(pilot, 'Next task')
            await self.until(pilot, lambda: not app.busy and len(provider.calls) == 2)
            self.assertEqual(frames(provider.calls[1]), [])
            self.assertNotIn('chosen_line', json.dumps(app.store.load('range-selection')))

    async def test_escaped_budget_failure_preserves_draft_and_selection_for_retry(self):
        path=self.root/'large.txt'
        path.write_text('"'*20000,encoding='utf-8')
        self.config=replace(self.config,max_output=256,max_context_bytes=65536)
        provider=ui.ScriptedProvider([ui.response()])
        app=self.app(provider)
        async with app.run_test(size=(80,24)) as pilot:
            editor=await self.choose(pilot,'Explain @lar')
            draft=editor.text
            await pilot.press('enter')
            await self.until(pilot,lambda:not app.busy)
            self.assertEqual(editor.text,draft)
            self.assertEqual(editor.files.paths(),('large.txt',))
            self.assertEqual(len(provider.calls),0)
            self.assertIsNone(app.messages)
            path.write_text('small retry',encoding='utf-8')
            editor.focus()
            await pilot.press('enter')
            await self.until(pilot,lambda:not app.busy and len(provider.calls)==1)
            users=[row['content'] for row in app.messages if row['role']=='user']
            self.assertEqual(users,[draft])
            self.assertEqual(frames(provider.calls[0]),[{'path':'large.txt','content':'small retry'}])
