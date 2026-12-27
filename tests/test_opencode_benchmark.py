"""Offline boundaries of the pinned native repository comparison."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'benchmarks' / 'clients'))
import opencode_task as oc
from repository_broker import Stop
from sprig_agent.config import Config
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer

API = "chat_completions"


class OpenCodeBoundaryTests(unittest.TestCase):
    def setUp(self):
        parent = tempfile.TemporaryDirectory()
        self.addCleanup(parent.cleanup)
        self.root = Path(parent.name).resolve()
        self.source = self.root / 'src/click/example.py'
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b'original\n')
        self.path = 'src/click/example.py'
        self.config = Config(self.root, 'fixture', max_steps=3, api_key='local-test-key', max_tokens=2048)
        self.approvals = []
        tools = Tools(self.config, lambda prompt: self.approvals.append(prompt) or True)
        self.addCleanup(tools.close)
        self.bridge = oc.OpenCodeBroker(self.config, tools, [self.path], Mock(), lambda: True, self.root)
        self.bridge.start(self.root, 'private-endpoint-test')
        self.request = {
            'model': 'fixture', 'max_tokens': 2048, 'stream': True, 'tool_choice': 'auto',
            'tools': [{'function': {'name': name}, 'type': 'function'} for name in sorted(oc.TOOL_NAMES)],
            'messages': [{'role': 'system', 'content': f'workspace {self.root}'}, {'role': 'user', 'content': 'help'}],
        }

    def call(self, name, arguments):
        return self.bridge.rpc({'id': 1, 'method': 'tools/call',
                                'params': {'name': name, 'arguments': arguments}})

    def respond(self, name, arguments):
        reply = answer(API, True, calls=[("test", "repo_" + name, arguments)]).decode()
        with patch.object(self.bridge, 'send', return_value=reply):
            self.bridge.completion(deepcopy(self.request))
        self.bridge.requests.append({})

    def test_cli_settings_limit_native_access(self):
        config = oc.settings('fixture', 'http://127.0.0.1:1234/fake', 2048)
        self.assertEqual(config['permission'], {'*': 'deny', 'repo_*': 'allow'})
        self.assertFalse(config['snapshot'])
        self.assertFalse(config['lsp'])
        self.assertFalse(config['formatter'])
        self.assertFalse(config['compaction']['auto'])
        self.assertEqual(config['enabled_providers'], ['controlled'])
        self.assertNotIn(self.config.api_key, json.dumps(config))

    def test_private_prompt_menu_and_automatic_title_never_trigger_http(self):
        with patch.object(self.bridge, 'send', side_effect=AssertionError('no remote call')):
            for mutate in ('private', 'unoffered', 'larger', 'other'):
                body = deepcopy(self.request)
                if mutate == 'private':
                    body['messages'][1]['content'] = self.bridge.nonce
                elif mutate == 'unoffered':
                    body['tools'][0]['function']['name'] = 'bash'
                elif mutate == 'larger':
                    body['max_tokens'] += 1
                else:
                    body['metadata'] = {'anything': 'wrong'}
                with self.subTest(mutate=mutate), self.assertRaises(Stop):
                    self.bridge.completion(body)
            data = {key: value for key, value in self.request.items() if key not in ('tools', 'tool_choice')}
            data['messages'].append({'role': 'user', 'content': 'title'})
            self.assertIn(b'[DONE]', self.bridge.completion(data))
            self.assertEqual(self.bridge.auxiliary, {"title": 1})

    def test_no_spontaneous_action_and_no_replay_or_type_coercion(self):
        args = {'filePath': self.path, 'limit': 1}
        with self.assertRaises(Stop):
            self.call('read', args)
        self.respond('read', args)
        with self.assertRaises(Stop):
            self.call('read', {**args, 'limit': True})
        data = self.call('read', args)
        self.assertIn('original', data['result']['content'][0]['text'])
        with self.assertRaises(Stop):
            self.call('read', args)
        with self.assertRaises(Stop):
            self.call('run_check', {})
        self.assertFalse(self.approvals)

    def test_stale_content_and_unread_files_never_reach_approval(self):
        proposal = {'filePath': self.path, 'content': 'edited'}
        for step in ('unread', 'stale'):
            with self.subTest(step=step):
                if step == 'stale':
                    self.respond('read', {'filePath': self.path})
                    self.call('read', {'filePath': self.path})
                    self.source.write_bytes(b'external')
                self.respond('write', proposal)
                self.assertTrue(self.call('write', proposal)['result']['isError'])
        self.assertFalse(self.approvals)
        self.assertEqual(self.source.read_bytes(), b'external')

    def test_premature_stream_cannot_supply_an_operation(self):
        raw = answer(API, True, calls=[("test", "repo_run_check", {})]).decode().split("data: [DONE]")[0]
        with patch.object(self.bridge, 'send', return_value=raw), self.assertRaises(Stop):
            self.bridge.completion(self.request)
        self.assertFalse(self.bridge.pending)
        self.assertFalse(self.approvals)

    def test_oversized_and_private_payload_fail_before_pacing(self):
        for text in ('x' * (self.config.max_context_bytes + 1), self.config.api_key, str(self.root.parent / 'private')):
            body = deepcopy(self.request)
            body['messages'][1]['content'] = text
            with self.assertRaises(Stop):
                self.bridge.completion(body)
        self.bridge.pacer.wait.assert_not_called()
        self.assertFalse(self.bridge.requests)

    def test_extra_parameters_on_check_and_non_fixture_paths_cannot_execute(self):
        for name, args in [('run_check', {'command': 'ignored'}), ('read', {'filePath': '../file'}),
                           ('read', {'filePath': '/elsewhere/src/click/example.py'}),
                           ('read', {'filePath': self.path, 'image': True})]:
            self.respond(name, args)
            self.assertTrue(self.call(name, args)['result']['isError'])
        self.assertFalse(self.approvals)
