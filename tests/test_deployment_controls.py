"""Actual configuration files, sockets and PostgreSQL faults; no model stand-ins."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from dataclasses import replace

from llmregression.data import ValidationError
from llmregression.settings import operations, generation_options, validate_generation_options
from llmregression.dashboard import LocalDashboardServer, DashboardHandler, DashboardState

ROOT = Path(__file__).resolve().parents[1]


class DeploymentControlTests(unittest.TestCase):

    def test_actual_workflow_yaml_parses_and_live_runner_is_manual_trusted_only(self):
        import re
        import yaml
        # BaseLoader keeps GitHub's "on" key as text rather than YAML1.1 boolean.
        workflow=yaml.load((ROOT/'.github/workflows/ci.yml').read_text(encoding='utf-8'),Loader=yaml.BaseLoader)
        self.assertEqual(workflow['permissions'],{'contents':'read'})
        self.assertEqual(set(workflow['jobs']),{'source-checks','database-checks','local-live-gate'})
        self.assertEqual(workflow['on']['workflow_dispatch']['inputs']['execute_local']['default'],'false')
        for job in workflow['jobs'].values():
            commands=[step['run'] for step in job['steps'] if 'run' in step]
            self.assertTrue(all(isinstance(command,str) for command in commands))
            self.assertEqual(sum('requirements-tooling.txt' in command for command in commands),1)
            for step in job['steps']:
                if 'uses' in step:
                    self.assertRegex(step['uses'],r'^actions/[a-z-]+@[0-9a-f]{40}$')
        live=workflow['jobs']['local-live-gate']
        for guard in ('workflow_dispatch','inputs.execute_local','default_branch'):
            self.assertIn(guard,live['if'])
        self.assertEqual(live['environment'],'local-evaluation')
        self.assertIn('self-hosted',live['runs-on'])
        for name in ('source-checks','database-checks'):
            self.assertFalse(any('--execute-local' in step.get('run','') for step in workflow['jobs'][name]['steps']))

    def test_isolated_target_rejects_primary_remote_and_libpq_query_overrides(self):
        from llmregression.qa import validate_isolated_target
        for target in ('postgresql://127.0.0.1/llmregression',
                       'postgresql://remote.example/llmregression_qa_guard',
                       'postgresql://127.0.0.1/llmregression_qa_guard?host=remote.example',
                       'postgresql://127.0.0.1/llmregression_qa_guard?dbname=llmregression',
                       'postgresql://127.0.0.1/llmregression_qa_guard#fragment'):
            with self.assertRaises(ValidationError): validate_isolated_target(target)
        self.assertEqual(validate_isolated_target('postgresql://127.0.0.1/llmregression_qa_guard'), 'llmregression_qa_guard')

    @unittest.skipUnless(os.name == 'nt', 'Actual Windows DPAPI protection requires Windows')
    def test_actual_windows_operator_protection_roundtrip_and_corruption_refusal(self):
        from llmregression.private_migrations import _crypt
        value = uuid.uuid4().bytes + uuid.uuid4().bytes
        protected = _crypt(value)
        self.assertNotEqual(protected, value)
        self.assertEqual(_crypt(protected, decrypt=True), value)
        with self.assertRaises(ValidationError): _crypt(protected[:len(protected)//2], decrypt=True)

    def test_configuration_is_strict_and_environment_overrides_private_file(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as directory:
            root = Path(directory)
            (root/'config').mkdir()
            for name in ('operations.json', 'generation.json'):
                (root/'config'/name).write_bytes((ROOT/'config'/name).read_bytes())
            key = 'LLMREGRESSION_HTTP_MAX_CONNECTIONS'
            original = os.environ.get(key)
            try:
                (root/'.env').write_text(key+'=6\n', encoding='utf-8')
                os.environ.pop(key, None)
                self.assertEqual(operations(root).http_max_connections, 6)
                os.environ[key] = '4'
                self.assertEqual(operations(root).http_max_connections, 4)
                for value in ('0', '129', '-1', 'NaN', 'private-invalid-value'):
                    os.environ[key] = value
                    with self.assertRaises(ValidationError) as rejected:
                        operations(root)
                    self.assertNotIn(value, str(rejected.exception))
                os.environ.pop(key, None)
                document = json.loads((root/'config/operations.json').read_text())
                document['unknown'] = 1
                (root/'config/operations.json').write_text(json.dumps(document))
                with self.assertRaises(ValidationError): operations(root)
                self.assertEqual(generation_options(root), json.loads((ROOT/'config/generation.json').read_text()))
            finally:
                if original is None: os.environ.pop(key, None)
                else: os.environ[key] = original
        for options in ({'num_ctx': 999999, 'temperature': .2}, {'num_ctx': 2048, 'temperature': float('nan')},
                        {'num_ctx': True, 'temperature': .2}, {'num_ctx': 2048, 'temperature': .2, 'extra': 1}):
            with self.assertRaises(ValidationError): validate_generation_options(options)

    def test_real_http_rejects_ambiguous_and_incomplete_payloads_before_dispatch(self):
        # The actual state/handler are used; no fabricated upstream response.
        state = DashboardState()
        handler = type('ActualDeploymentHandler', (DashboardHandler,), {'state': state})
        with LocalDashboardServer(('127.0.0.1', 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port
                for header, body in (
                    ('Content-Length: 2\r\nContent-Length: 2', b'{}'),
                    ('Content-Length: 2\r\nTransfer-Encoding: chunked', b'{}'),
                    ('Content-Length: +2', b'{}'),
                    ('Content-Length: 20', b'{}'),
                    ('Content-Length: 2\r\nOrigin: http://a\r\nOrigin: http://b', b'{}'),
                    ('Content-Length: 2001', b'['*1000+b'0'+b']'*1000),
                ):
                    with socket.create_connection(server.server_address, timeout=3) as peer:
                        peer.sendall((f'POST /api/runs HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n{header}\r\n\r\n').encode()+body)
                        peer.shutdown(socket.SHUT_WR)
                        response = peer.recv(4096)
                    self.assertIn(b'400 Bad Request', response)
                self.assertEqual(state.jobs, {})
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def test_real_http_connection_saturation_releases_slots_and_recovers(self):
        limits = replace(operations(), http_max_connections=2, http_timeout_seconds=1)
        with LocalDashboardServer(('127.0.0.1', 0), DashboardHandler, limits=limits) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            clients = []
            try:
                for _ in range(2):
                    clients.append(socket.create_connection(server.server_address, timeout=3))
                    clients[-1].sendall(b'GET /compare HTTP/1.0\r\n')
                # Native semaphore state is the resource under test; wait for acceptance.
                until = time.monotonic()+3
                while server._connections._value and time.monotonic() < until: time.sleep(.01)
                self.assertEqual(server._connections._value, 0)
                with socket.create_connection(server.server_address, timeout=3) as peer:
                    self.assertIn(b'503 Service Unavailable', peer.recv(4096))
                for client in clients: client.close()
                until = time.monotonic()+3
                while server._connections._value != 2 and time.monotonic() < until: time.sleep(.01)
                self.assertEqual(server._connections._value, 2)
                with socket.create_connection(server.server_address, timeout=3) as peer:
                    peer.sendall(f'GET /compare HTTP/1.0\r\nHost: 127.0.0.1:{server.server_port}\r\n\r\n'.encode())
                    self.assertIn(b'200 OK', peer.recv(4096))
            finally:
                for client in clients: client.close()
                server.shutdown()
                thread.join(timeout=5)


@unittest.skipUnless(os.getenv('LLMREGRESSION_DATABASE_PROTOCOL_TESTS') == '1'
                     and os.getenv('LLMREGRESSION_ISOLATED_TESTS') == '1', 'Actual timeout injection requires isolated PostgreSQL')
class DatabaseDeadlineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from llmregression.qa import require_isolated_database
        require_isolated_database()

    @unittest.skipUnless(os.name == 'nt', 'Operator migration uses actual Windows DPAPI')
    @unittest.skipUnless(os.getenv('LLMREGRESSION_QA_PRIVATE_DIR'), 'Explicit writable private test directory outside the project required')
    def test_operator_migration_uses_protected_actual_isolated_credentials(self):
        from llmregression.private_migrations import load, save
        from llmregression.postgres import configured_store
        # Real disposable-database credentials, never an authored service/client.
        credentials = dict(MIGRATION_DATABASE_URL=os.environ['DATABASE_URL'],
                           MIGRATION_DATABASE_PASSWORD=os.environ['DATABASE_PASSWORD'])
        parent=Path(os.environ['LLMREGRESSION_QA_PRIVATE_DIR']).resolve()
        if parent.is_relative_to(ROOT): raise ValidationError('Private test directory must be outside the repository')
        parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            path=Path(directory)/'operator.dpapi.json'
            save(path,credentials,ROOT)
            self.assertEqual(load(path),credentials)
            self.assertNotIn(credentials['MIGRATION_DATABASE_PASSWORD'],path.read_text())
            result=subprocess.run([sys.executable,str(ROOT/'scripts/run_database_migrations.py'),
                                   '--migrator-config',str(path)],cwd=ROOT,capture_output=True,timeout=40)
            self.assertEqual(result.returncode,0)
        self.assertEqual(configured_store().health()['schema_version'],7)

    def test_connection_is_idle_before_session_lease_autocommit(self):
        from llmregression.postgres import configured_store
        from psycopg.pq import TransactionStatus
        with configured_store().connection() as connection:
            self.assertEqual(connection.info.transaction_status, TransactionStatus.IDLE)
            connection.autocommit = True
            self.assertTrue(connection.execute('SELECT pg_try_advisory_lock(%s)', (72301023,)).fetchone()[0])
            self.assertTrue(connection.execute('SELECT pg_advisory_unlock(%s)', (72301023,)).fetchone()[0])

    def test_actual_statement_timeout_rolls_back_and_next_connection_recovers(self):
        from llmregression.postgres import configured_store, DatabaseError
        store = configured_store()
        with self.assertRaises(DatabaseError):
            with store.connection() as connection:
                connection.execute("SELECT set_config('statement_timeout','100',true)")
                connection.execute('SELECT pg_sleep(1)')
        with store.connection() as connection:
            self.assertEqual(connection.execute('SELECT 1').fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT setting::int FROM pg_settings WHERE name='statement_timeout'").fetchone()[0], operations().database_statement_timeout_ms)


class OriginDrainDeadlineTests(unittest.TestCase):
    def test_rejected_origin_slow_body_has_total_deadline_and_no_dispatch(self):
        state=DashboardState()
        handler=type('ActualSlowRejectedHandler',(DashboardHandler,),{'state':state})
        with LocalDashboardServer(('127.0.0.1',0),handler) as server:
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            stopped=threading.Event()
            try:
                with socket.create_connection(server.server_address,timeout=2) as peer:
                    headers=(f'POST /api/runs HTTP/1.0\r\nHost: 127.0.0.1:{server.server_port}\r\n'
                             'Origin: https://example.invalid\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n')
                    peer.sendall(headers.encode())
                    def drip():
                        for _ in range(100):
                            if stopped.wait(.04):break
                            try:peer.sendall(b' ')
                            except OSError:break
                    writer=threading.Thread(target=drip,daemon=True);writer.start()
                    began=time.monotonic()
                    response=peer.recv(4096)
                    elapsed=time.monotonic()-began
                    stopped.set();writer.join(timeout=1)
                    self.assertIn(b'403 Forbidden',response)
                    self.assertLess(elapsed,1,'Rejected body exceeded a bounded total drain deadline')
                    self.assertEqual(state.jobs,{})
            finally:
                stopped.set();server.shutdown();thread.join(timeout=5);state.runtime.close()


class AbsoluteInputDeadlineTests(unittest.TestCase):
    def test_actual_slow_headers_and_body_cannot_extend_input_deadline(self):
        state = DashboardState()
        handler = type('ActualAbsoluteInputHandler', (DashboardHandler,), {'state': state})
        limits = replace(operations(), http_max_connections=2, http_timeout_seconds=1)
        with LocalDashboardServer(('127.0.0.1', 0), handler, limits=limits) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            try:
                for kind in ('headers', 'body'):
                    stopped = threading.Event()
                    with socket.create_connection(server.server_address, timeout=3) as peer:
                        port = server.server_port
                        if kind == 'body':
                            headers = (f'POST /api/runs HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n'
                                       'Content-Type: application/json\r\nContent-Length: 5\r\n\r\n')
                            peer.sendall(headers.encode() + b'{')
                            pieces = [b' ', b' ', b' ', b'}']
                        else:
                            peer.sendall(b'POST /api/runs HTTP/1.0\r\n')
                            pieces = [f'Host: 127.0.0.1:{port}\r\n'.encode(),
                                      b'Content-Type: application/json\r\n', b'Content-Length: 2\r\n\r\n{}']
                        def drip():
                            for piece in pieces:
                                if stopped.wait(.4): return
                                try: peer.sendall(piece)
                                except OSError: return
                        writer = threading.Thread(target=drip, daemon=True); began = time.monotonic(); writer.start()
                        response = peer.recv(4096)
                        stopped.set(); writer.join(timeout=1)
                        self.assertLess(time.monotonic() - began, 2)
                        if kind == 'body': self.assertIn(b'408 Request Timeout', response)
                        else: self.assertTrue(not response or b'408 Request Timeout' in response)
                self.assertEqual(state.jobs, {})
                with socket.create_connection(server.server_address, timeout=3) as peer:
                    peer.sendall(f'GET /compare HTTP/1.0\r\nHost: 127.0.0.1:{server.server_port}\r\n\r\n'.encode())
                    self.assertIn(b'200 OK', peer.recv(4096))
            finally:
                server.shutdown(); thread.join(timeout=5); state.runtime.close()
