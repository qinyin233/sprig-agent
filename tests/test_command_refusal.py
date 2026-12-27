"""Model command refusals bind to an invocation, never a permission or a saved command."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_interrupted_task import unavailable
from tests.test_transport import envelope, peer, reply
from tests.test_tui import ScriptedProvider, call, response


class CommandRefusalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.argv = [sys.executable, '-I', '-B', '-c', "from pathlib import Path; Path('ran').touch()"]
        self.config = Config(self.root, 'offline', proxy='direct', max_output=256)
        self.prompts = []

    def denied(self, *calls):
        provider = ScriptedProvider([*calls, response()])
        with closing(Tools(self.config, lambda p: self.prompts.append(p) or False)) as tools:
            history, _ = Agent(self.config, provider, tools, lambda _: None).run('inspect')
        self.assertEqual(validate_history(history), history)
        return [json.loads(r['content']) for r in history if r['role'] == 'tool']

    def test_repeating_the_command_changes_no_permissions_even_with_new_timeout_or_background(self):
        self.config = replace(self.config, background_enabled=True)
        rows = self.denied(call('first', 'run', {'argv': self.argv}),
                           call('again', 'run', {'argv': self.argv, 'cwd': './.', 'timeout': 2}),
                           call('bg', 'run', {'argv': self.argv, 'background': True}))
        self.assertEqual(len(self.prompts), 1)
        self.assertFalse((self.root / 'ran').exists())
        self.assertIn('declined', rows[0]['guidance'])
        self.assertIn('file tools', rows[0]['guidance'])
        self.assertNotIn('skipped', rows[0])
        for item in rows[1:]:
            self.assertTrue(item['skipped'])
            self.assertFalse(item['approved'])
            self.assertIs(item['started'], False)
            self.assertIn('declined', item['error'])
        for item in rows:
            self.assertNotIn("Path('ran')", json.dumps(item))
            self.assertLessEqual(len(json.dumps(item).encode()), 256)

    def test_identical_action_in_the_same_batch_prompts_once_and_each_id_is_settled(self):
        pair = call('1', 'run', {'argv': self.argv})
        pair['tool_calls'].extend(call('2', 'run', {'argv': self.argv})['tool_calls'])
        results = self.denied(pair)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(self.prompts), 1)
        self.assertTrue(results[1]['skipped'])

    def test_new_cwd_or_different_argv_are_still_gated(self):
        (self.root / 'other').mkdir()
        results = self.denied(call('a', 'run', {'argv': self.argv}),
                              call('b', 'run', {'argv': self.argv, 'cwd': 'other'}),
                              call('c', 'run', {'argv': [*self.argv, 'different']}))
        self.assertEqual(len(self.prompts), 3)
        self.assertTrue(all(v['approved'] is False for v in results))

    def test_equivalent_model_check_is_suppressed_but_final_check_is_separate(self):
        self.config = replace(self.config, checks=(tuple(self.argv),))
        results = self.denied(call('a', 'run', {'argv': self.argv}),
                              call('b', 'run_check', {'index': 1}))
        self.assertEqual(len(self.prompts), 2)
        self.assertTrue(results[1]['skipped'])
        self.assertFalse(results[-1]['approved'])
        self.assertFalse((self.root / 'ran').exists())

    def test_unavailable_tools_and_policy_errors_are_not_user_decisions(self):
        for options in ({'model_commands': 'checks-only'}, {'read_only': True}, {'disabled_tools': ('run',)}):
            with self.subTest(options=options):
                self.config = Config(self.root, 'offline', **options)
                results = self.denied(call('a', 'run', {'argv': self.argv}), call('b', 'run', {'argv': self.argv}))
                self.assertEqual(self.prompts, [])
                self.assertNotIn('declined', json.dumps(results))
                self.assertNotIn('guidance', results[0])

    def test_steering_resets_refusals_but_does_not_supply_approval(self):
        inbox = []
        def approve(prompt):
            if not self.prompts:
                inbox.append('Reconsider that exact command')
            self.prompts.append(prompt)
            return False
        provider = ScriptedProvider([call('a', 'run', {'argv': self.argv}),
                                     call('b', 'run', {'argv': self.argv}), response()])
        with closing(Tools(self.config, approve)) as tools:
            agent = Agent(self.config, provider, tools, lambda _: None, receive_input=lambda: [inbox.pop()] if inbox else [])
            history, _ = agent.run('inspect')
            self.assertEqual(len(self.prompts), 2)
            agent.provider = ScriptedProvider([call('c', 'run', {'argv': self.argv}), response()])
            agent.run('another request', history)
            self.assertEqual(len(self.prompts), 3)
            self.assertFalse((self.root / 'ran').exists())

    def test_same_process_retry_cannot_reset_refusal_on_any_transport(self):
        for protocol, stream in product(('messages', 'responses', 'chat_completions'), (True, False)):
            with self.subTest(protocol=protocol, stream=stream):
                prompts = []
                def script(handler, stopped):
                    count = len(captured)
                    if count == 2:
                        return unavailable(handler)
                    if count in (1, 3):
                        return reply(handler, envelope(protocol, '', [('c'+str(count), 'run', {'argv': self.argv})], stream))
                    reply(handler, envelope(protocol, 'stopped', [], stream))
                with peer(script) as (url, captured, *_):
                    cfg = replace(self.config, wire_api=protocol, base_url=url, api_key='offline-key', stream=stream)
                    with closing(Tools(cfg, lambda desc: prompts.append(desc) or False)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history = [{'role': 'system', 'content': 'start'}]
                        with self.assertRaises(ProviderError):
                            agent.run('inspect', history)
                        rows, done = agent.run(messages=validate_history(history), retry=True)
                        self.assertTrue(done)
                self.assertEqual(len(prompts), 1)
                self.assertEqual(len(captured), 4)
                self.assertIn(b'declined', captured[-1][1])
                self.assertTrue(json.loads(rows[-2]['content'])['skipped'])
                self.assertFalse((self.root / 'ran').exists())
