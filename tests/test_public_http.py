"""Real HTTP permission checks with actual state and invalid operator inputs; zero inference."""
from http.client import HTTPConnection
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
import unittest

from llmregression.dashboard import DashboardState, DashboardHandler, LocalDashboardServer
from llmregression.public_demo import PublicDemo


class PublicHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        prior = {key: os.environ.get(key) for key in ('DATABASE_URL', 'LLMREGRESSION_PUBLIC_DEMO')}
        os.environ.update(DATABASE_URL='', LLMREGRESSION_PUBLIC_DEMO='0')
        try:
            cls.state = DashboardState()
        finally:
            for key, value in prior.items():
                if value is None: os.environ.pop(key, None)
                else: os.environ[key] = value
        cls.temporary = tempfile.TemporaryDirectory(prefix='llmreg-public-http-')
        # Real configured admission object, not a substitute client or response.
        cls.state.public_demo = PublicDemo(Path(cls.temporary.name), enabled=True,
            policy=dict(daily_requests=4, case_count=1, max_output_tokens=2048,
                        max_prompt_bytes=65536, min_interval_seconds=6))
        handler = type('PublicHttpVerificationHandler', (DashboardHandler,), {'state': cls.state})
        cls.server = LocalDashboardServer(('127.0.0.1', 0), handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown(); cls.server.server_close(); cls.thread.join(timeout=5)
        cls.state.judge.close(); cls.state.runtime.close(); cls.temporary.cleanup()

    def request(self, path, payload=None, role=None):
        headers = {'Origin': f'http://127.0.0.1:{self.server.server_port}'}
        if role: headers['X-LLMRegression-Access'] = role
        if payload is not None: headers['Content-Type'] = 'application/json'
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=30)
        try:
            connection.request('GET' if payload is None else 'POST', path,
                               json.dumps(payload) if payload is not None else None, headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if 'application/json' in response.getheader('Content-Type', '') else raw
        finally:
            connection.close()

    def test_operator_qa_child_isolates_host_access_before_real_http_checks(self):
        program = r"""
import json, os, threading
from http.client import HTTPConnection
from llmregression.qa import prepare_check_environment
from llmregression.dashboard import DashboardState, DashboardHandler, LocalDashboardServer
profile = prepare_check_environment()
state = DashboardState()
handler = type('IsolatedQaAccessHandler', (DashboardHandler,), {'state': state})
server = LocalDashboardServer(('127.0.0.1', 0), handler)
thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
thread.start()
connection = HTTPConnection('127.0.0.1', server.server_port, timeout=10)
try:
    # Invalid operator input reaches normal local validation, never QA dispatch.
    connection.request('POST', '/api/qa', json.dumps({'command': 'not-permitted'}),
        {'Content-Type': 'application/json', 'Origin': f'http://127.0.0.1:{server.server_port}'})
    response = connection.getresponse()
    body = json.loads(response.read())
    print(json.dumps({'profile': profile, 'public_enabled': state.public_demo.enabled,
        'database_disabled': os.environ['DATABASE_URL'] == '',
        'http_status': response.status, 'error': body['error']}))
finally:
    connection.close(); server.shutdown(); server.server_close(); thread.join(timeout=5)
    state.judge.close(); state.runtime.close()
"""
        environment = {**os.environ, 'LLMREGRESSION_PUBLIC_DEMO': '1',
                       'DATABASE_URL': 'postgresql://invalid.example/unintended_target'}
        result = subprocess.run([sys.executable, '-c', program],
            cwd=Path(__file__).resolve().parents[1], env=environment,
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        measured = json.loads(result.stdout)
        self.assertFalse(measured['public_enabled'])
        self.assertTrue(measured['database_disabled'])
        self.assertEqual(measured['http_status'], 400)
        self.assertIn('empty object only', measured['error'])
        self.assertTrue(self.state.public_demo.enabled)
        self.assertFalse(self.state.public_demo.path.exists())

    def test_public_reads_work_without_an_operator_role(self):
        for page in ('/compare', '/history', '/diagnostics', '/evaluations', '/qa'):
            with self.subTest(page=page): self.assertEqual(self.request(page)[0], 200)
        code, state = self.request('/api/state')
        self.assertEqual(code, 200)
        self.assertTrue(state['access']['enabled'])
        self.assertFalse(state['access']['operator'])
        self.assertEqual(state['access']['remaining_requests'], 4)
        self.assertFalse(self.state.public_demo.path.exists())

    def test_privileged_mutations_denied_before_dispatch(self):
        for role in (None, 'public', 'operator, public', 'Operator'):
            for path in ('/api/qa', '/api/runtime/start', '/api/resume', '/api/cancel',
                         '/api/judge', '/api/judge/both', '/api/judge/cancel'):
                with self.subTest(path=path, role=role):
                    code, body = self.request(path, {}, role)
                    self.assertEqual(code, 403)
                    self.assertEqual(body['category'], 'access_denied')
        self.assertFalse(self.state.public_demo.path.exists())

    def test_trusted_operator_header_reaches_existing_input_validation(self):
        # Header trust is safe ONLY behind the private gateway which overwrites
        # it. Its resistance to public header forgery is tested at actual Caddy.
        code, body = self.request('/api/qa', {'command': 'not-permitted'}, 'operator')
        self.assertEqual(code, 400)
        self.assertIn('empty object only', body['error'])

    def test_public_escalation_rejected_without_native_calls_or_reservations(self):
        original = dict(provider='ollama_a', model='llama3.2:3b', case_count=1,
                        selection_seed='public-input-validation', max_output_tokens=2048)
        for changes in ({'case_count': 8}, {'model': 'llmreg-phi4-mini:3.8b'},
                        {'max_output_tokens': 32}, {'baseline_model': 'qwen2.5:3b'},
                        {'limits': {'max_requests': 100}}):
            with self.subTest(changes=changes):
                code, body = self.request('/api/runs', {**original, **changes})
                self.assertEqual(code, 400)
                self.assertIn('Public runs', body['error'])
        self.assertFalse(self.state.public_demo.path.exists())
        self.assertFalse(self.state.jobs)


if __name__ == '__main__': unittest.main()
