"""Real HTTP origin/Host boundary checks; no model calls, DB or fake clients."""
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
import threading
import unittest

from llmregression.dashboard import DashboardHandler, LocalDashboardServer, validate_public_origin
from llmregression.data import ValidationError

ORIGIN = 'https://portfolio.example.org'


@contextmanager
def actual_server(origin):
    previous = os.environ.get('LLMREGRESSION_PUBLIC_ORIGIN')
    if origin is None:
        os.environ.pop('LLMREGRESSION_PUBLIC_ORIGIN', None)
    else:
        os.environ['LLMREGRESSION_PUBLIC_ORIGIN'] = origin
    try:
        server = LocalDashboardServer(('127.0.0.1', 0), DashboardHandler)
    finally:
        if previous is None:
            os.environ.pop('LLMREGRESSION_PUBLIC_ORIGIN', None)
        else:
            os.environ['LLMREGRESSION_PUBLIC_ORIGIN'] = previous
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def rejected_action(server, origin=None, extra=None):
    connection = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
    headers = {'Content-Type': 'application/json', **(extra or {})}
    if origin is not None:
        headers['Origin'] = origin
    try:
        # This is deliberately invalid operator input, not an LLM response or
        # a job. Existing validation must reject it BEFORE accessing QA state.
        connection.request('POST', '/api/qa', json.dumps({'command': 'not-permitted'}), headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


class DashboardHttpsOriginTests(unittest.TestCase):
    def test_default_local_boundary_and_public_origin_rejected(self):
        with actual_server(None) as server:
            for origin in (None, f'http://127.0.0.1:{server.server_port}', f'http://localhost:{server.server_port}'):
                self.assertEqual(rejected_action(server, origin)[0], 400)
            self.assertEqual(rejected_action(server, ORIGIN)[0], 403)

    def test_only_exact_configured_https_origin_is_added(self):
        with actual_server(ORIGIN) as server:
            status, body = rejected_action(server, ORIGIN)
            self.assertEqual(status, 400)
            self.assertIn('empty object only', body['error'])
            for value in ('http://portfolio.example.org', ORIGIN + ':443', ORIGIN + '/',
                          ORIGIN + '.attacker.example', 'https://sub.portfolio.example.org',
                          'null', 'https://attacker.example'):
                with self.subTest(origin=value):
                    self.assertEqual(rejected_action(server, value)[0], 403)
            self.assertEqual(rejected_action(server, f'http://127.0.0.1:{server.server_port}')[0], 400)

    def test_forwarded_headers_do_not_override_host_or_origin(self):
        with actual_server(ORIGIN) as server:
            forwarded = {'X-Forwarded-Host': 'portfolio.example.org', 'X-Forwarded-Proto': 'https',
                         'Forwarded': 'host=portfolio.example.org;proto=https'}
            self.assertEqual(rejected_action(server, 'https://attacker.example', forwarded)[0], 403)
            self.assertEqual(rejected_action(server, ORIGIN, {'Host': 'portfolio.example.org'})[0], 403)

    def test_duplicate_origins_still_fail_request_framing(self):
        with actual_server(ORIGIN) as server:
            connection = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
            try:
                connection.putrequest('POST', '/api/qa')
                connection.putheader('Content-Type', 'application/json')
                connection.putheader('Content-Length', '2')
                connection.putheader('Origin', ORIGIN)
                connection.putheader('Origin', ORIGIN)
                connection.endheaders(b'{}')
                response = connection.getresponse()
                self.assertEqual(response.status, 400)
                self.assertIn('framing', json.loads(response.read())['error'])
            finally:
                connection.close()

    def test_malformed_hosting_settings_rejected_before_binding(self):
        self.assertIsNone(validate_public_origin(None))
        self.assertIsNone(validate_public_origin(''))
        self.assertEqual(validate_public_origin(ORIGIN), ORIGIN)
        invalid = ('http://portfolio.example.org', ORIGIN + '/', ORIGIN + ':443', ORIGIN + '?q=1',
                   ORIGIN + '#fragment', 'https://operator:secret@portfolio.example.org',
                   'https://*.example.org', 'https://localhost', 'https://127.0.0.1',
                   'https://Portfolio.example.org', ' ' + ORIGIN, ORIGIN + '\n',
                   'https://-bad.example.org', 'https://bad_.example.org', 'https://a..org')
        previous = os.environ.get('LLMREGRESSION_PUBLIC_ORIGIN')
        try:
            for value in invalid:
                with self.subTest(configuration=value):
                    os.environ['LLMREGRESSION_PUBLIC_ORIGIN'] = value
                    with self.assertRaises(ValidationError):
                        LocalDashboardServer(('127.0.0.1', 0), DashboardHandler)
        finally:
            if previous is None:
                os.environ.pop('LLMREGRESSION_PUBLIC_ORIGIN', None)
            else:
                os.environ['LLMREGRESSION_PUBLIC_ORIGIN'] = previous
