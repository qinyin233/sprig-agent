"""A user turn can identify exact local file backups, never permissions."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import unittest

from sprig_agent.agent import Agent
from sprig_agent.changes import ChangeHistory
from sprig_agent.config import Config
from sprig_agent.context import provider_messages
from sprig_agent.session import SessionError, SessionStore, validate_history
from sprig_agent.tools import Tools
from tests import test_tui as fixture
from tests.test_requirement_edits import edit


class TurnChangesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name)
        self.root = self.parent / 'root'
        self.root.mkdir()
        self.config = Config(self.root, 'fixture')
        self.cancel = threading.Event()
        self.prompts = []
        self.history = self.parent / 'edits'
        self.provider = fixture.ScriptedProvider([])
        self.agent, self.tools = self.open_tools()
        self.messages = []

    def open_tools(self):
        tools = Tools(self.config, lambda message: self.prompts.append(message) or True,
                      self.cancel, history=ChangeHistory(self.config, self.history))
        self.addCleanup(tools.close)
        return Agent(self.config, self.provider, tools, lambda _: None, cancel_event=self.cancel), tools

    def turn(self, prompt, *calls):
        source = fixture.ScriptedProvider([*calls, fixture.response()])
        self.agent.provider = source
        self.messages, complete = self.agent.run(prompt, self.messages)
        self.assertTrue(complete)
        self.prompts.clear()

    def test_associations_are_local_only_and_survive_a_private_reload(self):
        self.turn('make files', edit('a', 'a', '', 'one'), edit('b', 'b', '', 'two'))
        ids = [record['id'] for record in self.tools.history.state['records']]
        rows = [r['sprig_edit_ids'] for r in self.messages if 'sprig_edit_ids' in r]
        self.assertEqual(rows, [[ids[0]], [ids[1]]])
        self.assertEqual(validate_history(self.messages), self.messages)
        from sprig_agent.summary import history_page
        self.assertNotIn(ids[0], history_page(self.messages, 4, model_config=self.config)['text'])
        for protocol in ('chat_completions', 'messages', 'responses'):
            projected = provider_messages(replace(self.config, wire_api=protocol), self.messages)
            self.assertFalse(any('sprig_edit_ids' in row for row in projected))
            self.assertNotIn(ids[0], json.dumps(projected))
        with closing(SessionStore(self.parent / 'sessions', self.config)) as store:
            store.save('one', self.messages)
            self.assertEqual(store.load('one'), self.messages)

    def rewind(self, command=''):
        from sprig_agent.turn_changes import arguments, run
        result = run(self.agent, self.messages, **arguments(command))
        self.agent.record_workspace_change(self.messages, result)
        return result

    def test_turn_roundtrip_and_exact_cursor_across_sessions(self):
        self.turn('task one', edit('a', 'a', '', 'one'), edit('b', 'b', '', 'two'))
        self.turn('task two', edit('c', 'c', '', 'three'))
        turns = self.rewind()['turns']
        self.assertEqual([(t['message'], t['undo'], t['redo']) for t in turns], [(8, 1, 0), (2, 0, 0)])
        self.assertIn('error', self.rewind('undo 2'))
        self.assertFalse(self.prompts)
        self.assertTrue(self.rewind('undo')['complete'])
        self.assertEqual(len(self.prompts), 1)
        self.tools.close()
        self.agent, self.tools = self.open_tools()
        self.assertTrue(self.rewind('undo 2')['complete'])
        self.assertFalse(list(self.root.iterdir()))
        self.assertEqual(len(self.prompts), 3)
        self.assertIn('USER TURN 2', self.prompts[-1])
        self.assertIn('conversation retained', self.prompts[-1])
        self.assertEqual(self.messages[-1]['sprig_origin'], 'application')
        self.assertTrue(self.rewind('redo')['complete'])
        self.assertTrue(self.rewind('redo 8')['complete'])
        self.assertEqual(len(self.prompts), 6)
        self.assertEqual([(self.root / p).read_bytes() for p in 'abc'], [b'one', b'two', b'three'])
        self.assertFalse(self.provider.calls)

    def test_commands_attribute_only_explicit_backup_files(self):
        import sys
        script = ("from pathlib import Path\n"
                  "for name in ('a','b','outside'):\n"
                  "    Path(name).write_bytes(b'written')\n")
        self.turn('back up a and b', fixture.call('cmd', 'run', {'argv': [sys.executable, '-I', '-B', '-c', script],
                                                                'backup': ['a', 'b']}))
        row = self.rewind('2')
        self.assertEqual(row['undo'], 2)
        self.assertTrue(all(item['origin'] == 'command' for item in row['records']))
        self.assertTrue(self.rewind('undo')['complete'])
        self.assertEqual([path.name for path in self.root.iterdir()], ['outside'])
        self.assertEqual(len(self.prompts), 2)

    def test_steering_is_a_new_boundary_even_inside_one_agent_run(self):
        delivered = False

        def steer():
            nonlocal delivered
            if not delivered and (self.root / 'a').exists():
                delivered = True
                return ['now do b']
            return []

        self.agent.receive_input = steer
        self.turn('first', edit('a', 'a', '', 'first'), edit('b', 'b', '', 'second'))
        turns = self.rewind()['turns']
        self.assertEqual([row['edits'] for row in turns], [1, 1])
        self.assertEqual(self.messages[turns[0]['message'] - 1]['content'], 'now do b')
        self.assertTrue(self.rewind('undo')['complete'])
        self.assertEqual([path.name for path in self.root.iterdir()], ['a'])

    def test_reviewed_selection_cannot_shift_to_a_new_cursor(self):
        from sprig_agent.turn_changes import run
        self.turn('one', edit('a', 'a', '', 'one'), edit('b', 'b', '', 'two'))
        reviewed = (tuple(row['id'] for row in self.rewind('2')['records']), 2, 0)
        self.assertTrue(self.tools.change_action('undo')['changed'])
        self.prompts.clear()
        result = run(self.agent, self.messages, action='undo', message=2, reviewed=reviewed)
        self.assertIn('changed', result['error'])
        self.assertFalse(self.prompts)
        self.assertTrue((self.root / 'a').exists())

    def test_disabled_or_declined_action_cannot_mint_a_receipt(self):
        self.tools.approve = lambda _: False
        self.turn('try', edit('a', 'a', '', 'declined'))
        self.assertFalse(any('sprig_edit_ids' in row for row in self.messages))
        self.assertEqual(self.rewind()['turns'], [])

    def test_malformed_journal_and_unmatched_receipts_block_without_listing_paths(self):
        self.turn('one', edit('a', 'a', '', 'one'))
        original = self.tools.history.state['records'][0]['id']
        self.tools.history.state['records'][0]['id'] = 'b' * 32
        self.assertEqual(self.rewind()['turns'], [])
        self.tools.history.state['records'][0]['id'] = original
        self.tools.history.state['pending'] = {'action': 'edit', 'path': 'a'}
        self.assertTrue(self.rewind()['pending'])
        self.assertIn('error', self.rewind('undo 2'))
        self.tools.history.state['cursor'] = 2
        self.assertIn('error', self.rewind())
        self.assertFalse(self.prompts)

    def test_malformed_receipts_and_spoofs_cannot_claim_edits(self):
        self.turn('task one', edit('a', 'a', '', 'one'), edit('b', 'b', '', 'two'))
        r1, r2 = (r for r in self.messages if 'sprig_edit_ids' in r)
        for invalid in ([], ['a' * 32] * 2, [True], r2['sprig_edit_ids'], ['b' * 32 + '\n'], ['missing']):
            with self.subTest(invalid=invalid), self.assertRaises(SessionError):
                validate_history([dict(r, sprig_edit_ids=invalid) if r is r1 else r for r in self.messages])
        r1['content'] = json.dumps({'sprig_edit_ids': r2['sprig_edit_ids'], 'approved': True})
        r1.pop('sprig_edit_ids')
        r2.pop('sprig_edit_ids')
        self.assertEqual(self.rewind()['turns'], [])
        self.assertIn('error', self.rewind('undo'))
        self.assertFalse(self.prompts)
        with self.assertRaises(SessionError):
            validate_history([*self.messages, {'role': 'user', 'content': 'test', 'sprig_edit_ids': ['a' * 32]}])
        self.messages[2]['tool_calls'][0]['function']['name'] = 'read_file'
        r1['sprig_edit_ids'] = ['a' * 32]
        with self.assertRaises(SessionError):
            validate_history(self.messages)

    def test_show_does_not_approve_or_expose_others_and_will_not_cross_a_local_edit(self):
        self.turn('first', edit('a', 'a', '', 'first'))
        self.tools.edit_file('other.txt', old='', new='from outside')
        self.turn('second', edit('b', 'b', '', 'second'))
        listing = self.rewind('2')
        self.assertEqual([item['path'] for item in listing['records']], ['a'])
        self.assertEqual(listing['records'][0]['current'], 'matches_recorded_state')
        self.assertNotIn('other.txt', json.dumps(listing))
        self.assertFalse(self.prompts)
        self.assertTrue(self.rewind('undo')['complete'])
        self.assertIn('error', self.rewind('undo'))
        self.assertIn('error', self.rewind('undo 2'))
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual((self.root / 'other.txt').read_bytes(), b'from outside')

    def test_eviction_blocks_the_whole_turn(self):
        self.turn('task one', edit('a', 'a', '', 'one'), edit('b', 'b', '', 'two'))
        state = self.tools.history.state
        del state['records'][0], state['anchors']['a']
        state['cursor'] -= 1
        row = self.rewind('2')
        self.assertEqual((row['edits'], row['retained'], row['contiguous'], row['undo']), (2, 1, False, 0))
        self.assertIn('error', self.rewind('undo 2'))
        self.assertFalse(self.prompts)
        self.assertTrue((self.root / 'b').exists())

    def test_repeated_path_partial_refusal_and_explicit_resume(self):
        self.turn('one', edit('a', 'a', '', 'one'), edit('b', 'a', 'one', 'two'))
        self.tools.approve = lambda message: self.prompts.append(message) or len(self.prompts) != 2
        changed = self.rewind('undo')
        self.assertEqual((changed['completed'], changed['complete']), (1, False))
        self.assertEqual((self.root / 'a').read_bytes(), b'one')
        row = self.rewind('2')
        self.assertEqual((row['undo'], row['redo']), (1, 1))
        self.assertEqual(self.rewind('undo 2')['completed'], 1)
        self.assertFalse((self.root / 'a').exists())
        self.assertEqual(self.rewind('redo 2')['completed'], 2)
        self.assertEqual(len(self.prompts), 5)
        self.assertEqual((self.root / 'a').read_bytes(), b'two')

    def test_drift_while_approval_is_open_stops_before_any_write(self):
        self.turn('task', edit('a', 'a', '', 'one'), edit('b', 'b', '', 'two'))
        for mutate in (lambda: self.messages.append({'role': 'user', 'content': 'another task'}),
                       lambda: setattr(self.tools, '_conversation_version', self.tools._conversation_version + 1),
                       lambda: self.cancel.set(),
                       lambda: (self.root / 'a').write_bytes(b'outside')):
            self.tools.approve = lambda _: (mutate(), True)[1]
            result = self.rewind('undo')
            self.assertIn('error', result)
            self.assertEqual(result['completed'], 0)
            self.assertEqual((self.root / 'b').read_bytes(), b'two')
            self.cancel.clear()
        self.assertEqual(self.rewind('2')['records'][0]['current'], 'changed_since_recording')
        self.prompts.clear()
        self.tools.approve = self.prompts.append
        self.assertIn('error', self.rewind('undo 2'))
        self.assertFalse(self.prompts)

    def test_readonly_hidden_disabled_busy_unsettled_and_tiny_output(self):
        from unittest.mock import patch
        self.turn('task', edit('a', 'a', '', 'one'), edit('b', 'b', '', 'two'))
        for override in (dict(read_only=True), dict(disabled_tools=('read_file',)), dict(disabled_tools=('edit_file',))):
            self.tools.config = self.agent.config = replace(self.config, **override)
            self.assertIn('error', self.rewind('undo 2'))
        self.tools.config = self.agent.config = replace(self.config, max_output=256)
        self.assertLessEqual(len(json.dumps(self.rewind('2'), ensure_ascii=False).encode()), 256)
        self.tools.config = self.agent.config = self.config
        with patch.object(self.agent, '_running', True):
            self.assertIn('error', self.rewind('undo 2'))
        with patch.object(self.tools.jobs, 'unsettled', return_value=True):
            self.assertIn('error', self.rewind('undo 2'))
        (self.root / '.sprigignore').write_text('a\n', encoding='utf8')
        show = self.rewind('2')
        self.assertEqual(show['hidden_records'], 1)
        self.assertEqual([r['path'] for r in show['records']], ['b'])
        self.assertIn('error', self.rewind('undo'))
        self.assertFalse(self.prompts)

    def test_chat_recovery_and_approval_are_local_and_leave_the_turn_in_place(self):
        from sprig_agent.cli import chat
        from unittest.mock import patch
        self.turn('Make a', edit('a', 'a', '', 'first'))
        emitted = []
        with patch('builtins.input', side_effect=['/rewind', '/rewind 2', '/rewind undo', '/rewind redo 2', '/exit']):
            status = chat(self.agent, None, self.messages, emitted.append, autostart=False)
        self.assertEqual(status, 2)
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(self.messages[1]['content'], 'Make a')
        self.assertIn('redo-turn (1/1 retained edits)', self.messages[-1]['content'])
        self.assertTrue(any('"recorded_files_only": true' in s for s in emitted))
        self.assertEqual((self.root / 'a').read_bytes(), b'first')

    def test_command_rejects_invalid_arguments_and_cannot_be_called_as_a_tool(self):
        from sprig_agent.turn_changes import arguments
        for text in ('undo 0', '1 2', 'undo -1', 'redo 10000', 'undo 01', 'restore', 'undo １２'):
            with self.assertRaises(ValueError):
                arguments(text)
        self.assertIn('error', self.tools.execute('rewind', {'action': 'undo'}))
        self.assertFalse(self.prompts)

    def test_later_edits_by_the_same_user_turn_cannot_bridge_an_unattributed_record(self):
        self.turn('one', edit('a', 'a', '', 'one'))
        self.tools.edit_file('local', old='', new='manual')
        self.turn(None, edit('b', 'b', '', 'two'))
        row = self.rewind('2')
        self.assertEqual([r['path'] for r in row['records']], ['a', 'b'])
        self.assertFalse(row['contiguous'])
        self.assertIn('error', self.rewind('undo 2'))
        self.assertFalse(self.prompts)

    def test_one_tool_retains_all_ids_even_if_a_single_call_exceeds_the_journal(self):
        with self.tools.history.capture_edits() as recorded:
            for i in range(6):
                path = f'large-{i}.txt'
                (self.root / path).write_bytes(b'a' + b'x' * 460000)
                result = self.tools.edit_file(path, old='a', new='b')
                self.assertTrue(result['changed'])
        self.assertEqual(len(recorded), 6)
        self.assertLess(len(self.tools.history.state['records']), len(recorded))
        self.assertNotIn(recorded[0], [r['id'] for r in self.tools.history.state['records']])
