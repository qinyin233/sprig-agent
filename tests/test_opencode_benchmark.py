"""Offline boundaries of the pinned native repository comparison."""
from copy import deepcopy
from http.client import HTTPConnection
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
        self.bridge.requests.append({"request_bytes": 1})
        with patch.object(self.bridge, 'send', return_value=reply):
            self.bridge.completion(deepcopy(self.request))

    def test_optional_mcp_stream_declines_only_on_the_private_mcp_route(self):
        with oc.Server(("127.0.0.1", 0), oc.Bridge) as server:
            server.timeout = 2
            server.broker, server.stopped = self.bridge, None
            endpoint = "/" + self.bridge.nonce + "/mcp"
            for path, headers, expected in (
                (endpoint, {"Accept": "text/event-stream"}, 405),
                (endpoint, {"Origin": "https://example.invalid"}, 403),
                (endpoint, {"Host": "example.invalid"}, 403),
                ("/wrong/mcp", {}, 403),
                ("/" + self.bridge.nonce + "/v1/chat/completions", {}, 403),
            ):
                with self.subTest(status=expected, headers=list(headers)):
                    client = HTTPConnection(*server.server_address, timeout=3)
                    try:
                        client.request("GET", path, headers=headers)
                        server.handle_request()
                        response = client.getresponse()
                        self.assertEqual(response.status, expected)
                        self.assertEqual(response.getheader("Allow"), "POST" if expected == 405 else None)
                        self.assertEqual(response.getheader("Connection"), "close")
                        self.assertEqual(response.read(), b"")
                    finally:
                        client.close()
            self.assertIsNone(server.stopped)
            self.assertFalse(self.bridge.requests)
            self.assertFalse(self.approvals)

    def test_cli_settings_limit_native_access(self):
        config = oc.settings('fixture', 'http://127.0.0.1:1234/fake', 2048)
        self.assertEqual(config["mcp"]["repo"]["headers"], {"Connection": "close"})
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

    def test_missing_catalog_requires_a_matching_startup_request(self):
        body = {k: v for k, v in self.request.items() if k not in ("tools", "tool_choice")}
        with self.assertRaisesRegex(Stop, "unexpected_payload"):
            self.bridge.completion(body)
        self.bridge.rpc({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        with self.assertRaisesRegex(Stop, "catalog_unavailable"):
            self.bridge.completion(body)
        for other in (body | {"tools": []}, body | {"metadata": {}}, body | {"stream": False},
                      body | {"messages": list(reversed(body["messages"]))}):
            with self.assertRaisesRegex(Stop, "unexpected_payload"):
                self.bridge.completion(other)
        self.bridge.rpc({"id": 2, "method": "tools/list"})
        with self.assertRaisesRegex(Stop, "unexpected_payload"):
            self.bridge.completion(body)
        self.assertFalse(self.bridge.requests)
        self.assertFalse(self.approvals)

    def test_catalog_restart_is_bounded_and_never_retries_a_model_turn(self):
        for cause, started, expected in (("catalog_unavailable", None, 2), ("catalog_unavailable", 0.0, 1),
                                         ("unexpected_payload", None, 1), ("provider_error", None, 1)):
            self.bridge.started = started
            self.bridge.auxiliary = {}
            with self.subTest(cause=cause, started=started), tempfile.TemporaryDirectory() as parent:
                with patch.object(oc, "_run_once", side_effect=Stop(cause)) as launch:
                    with self.assertRaisesRegex(Stop, cause):
                        oc.run_worker(None, self.bridge, Path(parent), "exercise")
                    self.assertEqual(launch.call_count, expected)
                    roots = {call.args[2] for call in launch.call_args_list}
                    self.assertEqual(len(roots), expected)
                    self.assertEqual(self.bridge.auxiliary.get("catalog_retry", 0), expected - 1)
        self.assertFalse(self.bridge.requests)
        self.assertFalse(self.approvals)

    def test_catalog_restart_stops_if_verifier_changes_during_the_first_launch(self):
        self.bridge.intact = lambda: False
        with patch.object(oc, "_run_once", side_effect=Stop("catalog_unavailable")) as launch:
            with self.assertRaisesRegex(Stop, "verifier_modified"):
                oc.run_worker(None, self.bridge, self.root, "exercise")
        launch.assert_called_once()
        self.assertFalse(self.bridge.requests)
        self.assertFalse(self.bridge.auxiliary)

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

    def test_each_approved_edit_becomes_a_version_but_an_external_change_does_not(self):
        self.source.write_bytes(b"\xef\xbb\xbfone\r\ntwo\r\n")
        self.respond('read', {'filePath': self.path})
        self.call('read', {'filePath': self.path})
        for old, new in (("one", "first"), ("two", "second"), ("first\nsecond", "a\nb")):
            args = {"filePath": self.path, "oldString": old, "newString": new}
            self.respond('edit', args)
            self.assertNotIn('isError', self.call('edit', args)['result'])
        self.assertEqual(self.source.read_bytes(), b"\xef\xbb\xbfa\r\nb\r\n")
        self.source.write_bytes(b"edited externally\n")
        args = {"filePath": self.path, "content": "next"}
        self.respond('write', args)
        self.assertTrue(self.call('write', args)['result']['isError'])
        self.assertEqual(len(self.approvals), 3)
        self.assertEqual(self.source.read_bytes(), b"edited externally\n")
        self.assertEqual(self.bridge.operations[-1]["reason"], "stale")

    def test_external_append_between_broker_validation_and_edit_never_enters_approval(self):
        self.respond('read', {'filePath': self.path})
        self.call('read', {'filePath': self.path})
        execute = self.bridge.tools.execute

        def changed(*args, **kwargs):
            self.source.write_bytes(b"original\nother\n")
            return execute(*args, **kwargs)

        args = {"filePath": self.path, "oldString": "original", "newString": "edited"}
        self.respond('edit', args)
        with patch.object(self.bridge.tools, "execute", side_effect=changed):
            self.assertTrue(self.call('edit', args)['result']['isError'])
        self.assertFalse(self.approvals)
        self.assertEqual(self.source.read_bytes(), b"original\nother\n")

    def test_not_found_and_duplicate_matches_are_distinct_without_source_text(self):
        self.source.write_bytes(b"private-test\nprivate-test\n")
        self.respond('read', {'filePath': self.path})
        self.call('read', {'filePath': self.path})
        for old, reason in (("private-test", "ambiguous"), ("private-test2", "not_found")):
            args = {"filePath": self.path, "oldString": old, "newString": "next"}
            self.respond('edit', args)
            result = self.call('edit', args)['result']
            self.assertTrue(result['isError'])
            self.assertEqual(self.bridge.operations[-1]['reason'], reason)
            self.assertNotIn("private-test", repr(result) + repr(self.bridge.operations))
        self.assertFalse(self.approvals)

    def test_premature_stream_cannot_supply_an_operation(self):
        raw = answer(API, True, calls=[("test", "repo_run_check", {})]).decode().split("data: [DONE]")[0]
        self.bridge.requests.append({"request_bytes": 1})
        with patch.object(self.bridge, 'send', return_value=raw), self.assertRaises(Stop):
            self.bridge.completion(self.request)
        self.assertEqual(self.bridge.requests[-1]['stream_error'], 'incomplete_stream')
        self.assertFalse(self.bridge.pending)
        self.assertFalse(self.approvals)

    def test_failed_second_stream_clears_unspent_calls_and_only_exports_safe_categories(self):
        for reason, code, label in (("length", "output_limit", "length"),
                                    ("private-test", "unsupported_finish_reason", "other")):
            with self.subTest(reason=reason):
                self.respond('run_check', {})
                data = {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
                        "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12,
                                  "completion_tokens_details": {"reasoning_tokens": 4}, "private-test": "never"}}
                self.bridge.requests.append({"request_bytes": 1})
                raw = "data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n"
                with patch.object(self.bridge, 'send', return_value=raw), self.assertRaisesRegex(Stop, 'provider_error'):
                    self.bridge.completion(deepcopy(self.request))
                info = self.bridge.requests[-1]
                self.assertEqual(info['stream_error'], code)
                self.assertEqual(info['finish_reason'], label)
                self.assertEqual(info['usage']['total_tokens'], 12)
                self.assertEqual(info['token_details'], {'reasoning_output_tokens': 4})
                self.assertNotIn('private-test', repr(info))
                self.assertNotIn('never', repr(info))
                with self.assertRaises(Stop):
                    self.call('run_check', {})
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
