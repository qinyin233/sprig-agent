"""Goals follow the user's session, never grant permissions or assert success."""
from contextlib import closing
import copy
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import provider_messages
from sprig_agent.goals import GOAL_KEY, goal_state
from sprig_agent.session import SessionError, SessionStore, validate_history
from sprig_agent.summary import public_message
from sprig_agent.tools import Tools
from tests.test_tui import ScriptedProvider, call, response
from tests.test_requirement_edits import edit


def plan(identity='p', status='in_progress'):
    return call(identity, 'update_plan', {'plan': [{'step': 'next', 'status': status}]})


class GoalTests(unittest.TestCase):
    def setUp(self):
        parent = tempfile.TemporaryDirectory()
        self.addCleanup(parent.cleanup)
        self.parent = Path(parent.name)
        self.root = self.parent / 'repo'
        self.root.mkdir()
        self.history = []
        self.cancel = threading.Event()
        self.events = []
        self.prompts = []
        self.rows = []
        self.decision = True
        self.setup_agent()

    def setup_agent(self, **options):
        self.config = Config(self.root, 'fixture', **options)
        self.tools = Tools(self.config, lambda p: self.prompts.append(p) or self.decision, self.cancel)
        self.addCleanup(self.tools.close)
        self.agent = Agent(self.config, ScriptedProvider([]), self.tools, self.events.append,
                           checkpoint=lambda rows: self.rows.append(copy.deepcopy(rows)),
                           cancel_event=self.cancel)

    def run_task(self, prompt, *items, action='start'):
        self.agent.provider = ScriptedProvider(items)
        self.history, result = self.agent.run(prompt, self.history, goal=action)
        self.assertEqual(self.rows[-1], self.history)
        self.assertEqual(validate_history(self.history), self.history)
        return result

    def state(self):
        return goal_state(self.history)

    def test_answer_is_review_only_and_done_is_local(self):
        self.assertTrue(self.run_task('ship it', response('all verified')))
        state = self.state()
        self.assertEqual((state.status, state.reason, state.steps, state.revision), ('review', 'answer', 1, 1))
        self.assertEqual(state.text, 'ship it')
        self.agent.goal_control(self.history, 'done')
        self.assertEqual(self.state().status, 'done')
        with self.assertRaises(ValueError):
            self.agent.run(None, self.history, goal='resume')
        self.agent.goal_control(self.history, 'clear')
        self.assertIsNone(self.state())
        self.assertEqual(len(self.agent.provider.calls), 1)
        self.assertTrue(self.run_task('new', response()))
        self.assertEqual(self.state().revision, 1)

    def test_does_not_extend_the_step_budget_and_requires_explicit_resume(self):
        self.setup_agent(max_steps=1)
        self.assertFalse(self.run_task('work', plan()))
        state = self.state()
        self.assertEqual((state.status, state.reason, state.steps), ('paused', 'step_limit', 1))
        with self.assertRaises(ValueError):
            self.agent.goal_control(self.history, 'done')
        with self.assertRaises(ValueError):
            self.agent.run('replace', self.history, goal='start')
        self.assertTrue(self.run_task('different topic', response(), action=None))
        self.assertEqual(self.state(), state)
        self.assertTrue(self.run_task(None, response(), action='resume'))
        self.assertEqual((self.state().runs, self.state().steps, self.state().revision), (2, 2, 1))
        self.assertIn('work', self.agent.provider.calls[-1][-1]['content'])
        self.assertTrue(self.run_task('edited', response(), action='edit'))
        self.assertEqual((self.state().runs, self.state().steps, self.state().revision), (3, 3, 2))
        self.assertEqual(self.state().text, 'edited')

    def test_one_in_budget_review_only_for_this_segments_unfinished_plan(self):
        self.assertFalse(self.run_task('several tasks', plan(), response('done'), response('blocked')))
        self.assertEqual(len(self.agent.provider.calls), 3)
        self.assertIn('unfinished', self.agent.provider.calls[-1][-1]['content'])
        self.assertEqual(self.state().reason, 'open_plan')
        self.assertEqual(self.state().status, 'paused')
        self.assertTrue(self.run_task(None, response('continued'), action='resume'))
        self.assertEqual(len(self.agent.provider.calls), 1)
        self.assertTrue(self.run_task('new', plan('q', 'completed'), response(), action='edit'))
        self.assertEqual(len(self.agent.provider.calls), 2)
        self.assertEqual(self.state().reason, 'answer')

    def test_fixed_checks_are_observations_and_must_be_approved_each_run(self):
        self.setup_agent(checks=((sys.executable, '-I', '-c', 'pass'),))
        self.assertTrue(self.run_task('work', response()))
        self.assertEqual((self.state().status, self.state().reason), ('review', 'checks_passed'))
        self.decision = False
        self.assertFalse(self.run_task(None, response(), action='resume'))
        self.assertEqual((self.state().status, self.state().reason), ('paused', 'check_rejected'))
        self.assertEqual(len(self.prompts), 2)

    def test_a_human_refusal_pauses_the_goal_without_asking_again(self):
        self.decision = False
        self.assertFalse(self.run_task('change', edit('x', 'a', '', 'first')))
        self.assertEqual((self.state().status, self.state().reason), ('paused', 'declined'))
        self.assertFalse((self.root / 'a').exists())
        self.assertEqual(len(self.prompts), 1)
        self.decision = True
        self.assertTrue(self.run_task(None, edit('y', 'a', '', 'second'), response(), action='resume'))
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual((self.root / 'a').read_text(), 'second')

    def test_a_repeated_inspection_pauses_without_spending_the_whole_budget(self):
        (self.root / 'a').write_text('x')
        self.assertFalse(self.run_task('inspect', *(call('r'+str(i), 'read_file', {'path': 'a'}) for i in range(6))))
        self.assertEqual((self.state().status, self.state().reason), ('paused', 'stalled'))
        self.assertLessEqual(len(self.agent.provider.calls), 6)

    def test_local_history_round_trip_and_no_wire_metadata(self):
        self.assertTrue(self.run_task('任务', response()))
        with closing(SessionStore(self.parent / 'sessions', self.config)) as store:
            store.save('saved', self.history)
            restored = store.load('saved')
        self.assertEqual(goal_state(restored), self.state())
        for protocol in ('chat_completions', 'messages', 'responses'):
            projected = provider_messages(replace(self.config, wire_api=protocol), self.history)
            self.assertNotIn(GOAL_KEY, json.dumps(projected))
            self.assertEqual(projected[-1]['role'], 'assistant')
        self.assertNotIn(GOAL_KEY, json.dumps(list(map(public_message, self.history))))
        self.assertNotIn(GOAL_KEY, json.dumps(self.agent.provider.calls))

    def test_crash_snapshot_is_paused_and_never_replayed(self):
        self.assertTrue(self.run_task('work', response()))
        self.history = validate_history(self.rows[0])
        self.assertEqual((self.state().status, self.state().reason), ('paused', 'interrupted'))
        self.assertEqual(self.state().interrupted, 1)
        self.assertTrue(self.run_task(None, response(), action='resume'))
        self.assertEqual((self.state().steps, self.state().interrupted), (1, 1))

    def test_malformed_receipts_are_rejected(self):
        self.assertTrue(self.run_task('work', response()))
        for index, values in ((1, {'limit': True}), (1, {'action': 'edit'}), (-1, {'run': 999}),
                              (-1, {'steps': True}), (-1, {'reason': 'checks_passed'}),
                              (-1, {'reason': []}), (-1, {'steps': 120}), (-1, {'allow': True})):
            with self.subTest(values=values), self.assertRaises(SessionError):
                bad = copy.deepcopy(self.history)
                bad[index][GOAL_KEY].update(values)
                validate_history(bad)
        for index in (0, 2):
            with self.assertRaises(SessionError):
                bad = copy.deepcopy(self.history)
                bad[index][GOAL_KEY] = self.history[1][GOAL_KEY]
                validate_history(bad)
        with self.assertRaises(SessionError):
            validate_history(self.history + self.history[-1:])

    def test_bad_input_has_no_side_effects(self):
        for action, task in (('resume', None), ('edit', 'x'), ('start', ''), ('start', '测'*1400),
                             ('start', 'x\x1b[31m'), ('start', 'x\u202ey'), ('other', 'x')):
            with self.subTest(action=action, task=task[:8] if task else None), self.assertRaises(ValueError):
                self.agent.run(task, self.history, goal=action)
        self.assertEqual(self.history, [])
        self.assertFalse(self.rows)
        self.assertFalse(self.agent.provider.calls)

    def test_bounded_retry_uses_the_same_goal_on_all_transports(self):
        from itertools import product
        from sprig_agent.provider import Provider, ProviderError
        from tests.test_interrupted_task import unavailable
        from tests.test_transport import envelope, peer, reply
        for protocol, streamed in product(('messages', 'responses', 'chat_completions'), (True, False)):
            with self.subTest(protocol=protocol, stream=streamed):
                def script(handler, stopped):
                    if len(captured) == 1:
                        return unavailable(handler)
                    reply(handler, envelope(protocol, 'done', [], streamed))
                with peer(script) as (url, captured, *_):
                    self.setup_agent(wire_api=protocol, stream=streamed, base_url=url, api_key='private-fixture',
                                     proxy='direct', max_steps=2)
                    self.agent.provider = Provider(self.config)
                    messages = [{'role': 'system', 'content': 'initial'}]
                    with self.assertRaises(ProviderError):
                        self.agent.run('finish the docs', messages, goal='start')
                    self.assertEqual(goal_state(messages).reason, 'interrupted')
                    self.assertEqual(self.agent.retry_steps, 1)
                    history, done = self.agent.run(messages=validate_history(messages), retry=True)
                    self.assertTrue(done)
                    self.assertEqual((goal_state(history).runs, goal_state(history).steps), (1, 2))
                    self.assertFalse(self.agent.retry_steps)
                    self.assertIsNone(self.agent._goal_run)
                    self.assertEqual(len(captured), 2)
                    for _, body in captured:
                        self.assertNotIn(GOAL_KEY.encode(), body)
                        self.assertIn(b'Bounded goal run', body)
                        self.assertIn(b'finish the docs', body)

    def test_new_guidance_overrides_a_pending_goal_plan(self):
        self.agent.receive_input = lambda: ['stop after explaining'] if (
            self.rows and self.rows[-1][-1].get('role') == 'tool') else []
        self.assertTrue(self.run_task('work', plan(), response()))
        self.assertEqual(self.agent.provider.calls[-1][-1]['content'], 'stop after explaining')
        self.assertEqual(self.state().steps, 2)
        self.assertEqual(self.state().reason, 'answer')

    def test_cancelling_at_model_boundary_saves_only_a_paused_run(self):
        def cancelled(*args, **kwargs):
            self.cancel.set()
            return edit('z', 'danger', '', 'no')
        self.agent.provider.complete = cancelled
        with self.assertRaises(KeyboardInterrupt):
            self.agent.run('test', goal='start')
        self.cancel.clear()
        self.history = validate_history(self.rows[-1])
        self.assertEqual((self.state().status, self.state().reason), ('paused', 'cancelled'))
        self.assertEqual(self.state().steps, 1)
        self.assertFalse(self.prompts)
        self.assertFalse((self.root / 'danger').exists())

    def test_old_plan_never_arms_a_goal_review(self):
        self.assertTrue(self.run_task('previous work', plan(), response(), action=None))
        self.assertTrue(self.run_task('unrelated goal', response()))
        self.assertEqual(len(self.agent.provider.calls), 1)
        self.assertEqual((self.state().steps, self.state().reason), (1, 'answer'))
        self.assertTrue(self.run_task('regular task', response(), action=None))
        self.assertNotIn('Bounded goal run', json.dumps(self.agent.provider.calls))
        self.assertNotIn('[Local goal record]', json.dumps(self.agent.provider.calls))

    def test_rejection_does_not_leave_siblings_pending_or_request_more_approvals(self):
        self.decision = False
        actions = edit('a', 'a', '', '1')
        actions['tool_calls'] += edit('b', 'b', '', '2')['tool_calls']
        self.assertFalse(self.run_task('work', actions))
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.state().reason, 'declined')
        results = [r for r in self.history if r['role'] == 'tool']
        self.assertEqual(len(results), 2)
        self.assertTrue(json.loads(results[-1]['content'])['skipped'])
        self.assertFalse((self.root / 'b').exists())

    def test_failed_done_checkpoint_preserves_the_review_state(self):
        self.assertTrue(self.run_task('do it', response()))
        def fail(rows):
            raise OSError('device full')
        self.agent.checkpoint = fail
        with self.assertRaises(OSError):
            self.agent.goal_control(self.history, 'done')
        self.assertEqual(self.state().status, 'review')

    def test_objective_redaction_and_normal_read_only_rules(self):
        self.setup_agent(api_key='sample-secret-value', read_only=True)
        self.assertTrue(self.run_task('protect sample-secret-value', edit('x', 'oops', '', 'no'), response()))
        self.assertNotIn('sample-secret-value', json.dumps(self.rows))
        self.assertNotIn('sample-secret-value', json.dumps(self.agent.provider.calls))
        self.assertFalse(self.prompts)
        self.assertFalse((self.root / 'oops').exists())

    def test_failed_preflight_retains_original_history_without_a_goal(self):
        from sprig_agent.provider import ProviderError
        self.setup_agent(max_context_bytes=4096)
        with self.assertRaises(ProviderError):
            self.agent.run('x' * 4096, self.history, goal='start')
        self.assertFalse(self.history)
        self.assertFalse(self.rows)
        self.assertFalse(self.agent.provider.calls)
        self.assertIsNone(self.agent._goal_run)

    def test_a_claim_cannot_replace_evidence_from_the_final_checks(self):
        check = (sys.executable, '-I', '-c', 'pass')
        self.setup_agent(checks=(check, check))
        self.assertTrue(self.run_task('work', response()))
        self.assertEqual(self.state().checks, 2)
        for replacement in ({'approved': True, 'returncode': False}, {'approved': False, 'returncode': 0},
                            {'approved': True, 'returncode': 1}, {'approved': True, 'returncode': 0, 'cancelled': True}):
            bad = copy.deepcopy(self.history)
            bad[-4]['content'] = json.dumps(replacement)
            with self.assertRaises(SessionError):
                validate_history(bad)
        self.assertEqual(len(self.prompts), 2)

    def test_approval_cancellation_never_turns_intent_into_an_observation(self):
        def stop(prompt):
            raise KeyboardInterrupt
        self.tools.approve = stop
        self.agent.provider = ScriptedProvider([edit('a1', 'a', '', 'one')])
        with self.assertRaises(KeyboardInterrupt):
            self.agent.run('create', self.history, goal='start')
        self.history = validate_history(self.rows[-1])
        self.assertEqual(self.state().reason, 'interrupted')
        self.assertFalse((self.root / 'a').exists())
        self.assertTrue(self.run_task(None, response(), action='resume'))
        self.assertFalse((self.root / 'a').exists())
