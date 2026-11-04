"""Real processes/files and explicit malformed metadata; no model calls or mocks."""
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
import uuid
from llmregression.logging_utils import configure_logging,get_logger,set_log_context,worker_environment
from llmregression.worker_logs import relay_worker_log
from llmregression.dashboard_events import BrowserEvents
from llmregression.dashboard import ASSETS,PAGES,LocalDashboardServer,DashboardHandler
from llmregression.data import ValidationError

ROOT=Path(__file__).resolve().parents[1]


class DashboardObservabilityTests(unittest.TestCase):
    def test_generator_deadlines_cover_all_declared_requests_and_peer_queue(self):
        from llmregression.dashboard import generation_execution_deadline, GENERATION_QUEUE_WAIT_SECONDS
        from llmregression.ollama_local import (WORKER_WAIT_SECONDS, GENERATION_RESPONSE_TIMEOUT_SECONDS,
                                               NATIVE_METADATA_TIMEOUT_SECONDS)
        for count in range(1, 9):
            for interval in (0, 6, 60):
                with self.subTest(count=count, interval=interval):
                    permitted_work = WORKER_WAIT_SECONDS + 2 * count * (GENERATION_RESPONSE_TIMEOUT_SECONDS
                        + interval + 4 * NATIVE_METADATA_TIMEOUT_SECONDS)
                    deadline = generation_execution_deadline(count, interval)
                    self.assertGreater(deadline, permitted_work)
                    self.assertGreater(GENERATION_QUEUE_WAIT_SECONDS, deadline)
        for count in (True, 0, -1, 9, 1.0, '8'):
            with self.assertRaises(ValidationError):generation_execution_deadline(count)
        for interval in (True, -1, 61, float('nan'), float('inf'), '6'):
            with self.assertRaises(ValidationError):generation_execution_deadline(8, interval)

    def test_real_exclusive_listener_rejects_a_competing_reusable_socket(self):
        with LocalDashboardServer(('127.0.0.1',0),DashboardHandler) as server:
            with socket.socket() as competing:
                competing.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                with self.assertRaises(OSError):competing.bind(server.server_address)
            if os.name=='nt':self.assertEqual(server.socket.getsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE),1)

    def test_real_module_entrypoint_logs_bind_failure_to_terminal_and_utf8_file(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as temporary, socket.socket() as held:
            held.bind(('127.0.0.1',0));held.listen()
            path=Path(temporary)/'session.log'
            env={**os.environ,'DATABASE_URL':'','DATABASE_PASSWORD':'','PYTHONIOENCODING':'utf-8'}
            result=subprocess.run([sys.executable,'-m','llmregression.dashboard','--no-auto-start-runtime',
                '--port',str(held.getsockname()[1]),'--log-file',str(path)],cwd=ROOT,env=env,
                capture_output=True,text=True,encoding='utf-8',timeout=30)
            self.assertEqual(result.returncode,2)
            self.assertIn('dashboard.py:main:',result.stderr)
            self.assertIn('could not bind/start',result.stderr)
            self.assertEqual(path.read_text(encoding='utf-8'),result.stderr)

    def test_real_child_log_relay_preserves_file_and_only_forwards_new_utf8_bytes(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as temporary:
            directory=Path(temporary);source=directory/'worker.log';session=directory/'session.log'
            source.write_text('older operational record\n',encoding='utf-8');offset=source.stat().st_size
            stream=io.StringIO();request_id=uuid.uuid4().hex
            try:
                configure_logging('INFO',stream=stream,log_file=session)
                set_log_context(request_id=request_id)
                with source.open('a',encoding='utf-8') as output:
                    with relay_worker_log(source,'actual_process_contract','software_qa',offset=offset):
                        result=subprocess.run([sys.executable,'-c',
                            'import os; print("actual process pid="+str(os.getpid())+" UTF8=é漢"); print("final unterminated record",end="")'],
                            stdout=output,stderr=subprocess.STDOUT,env=worker_environment(),timeout=15)
                self.assertEqual(result.returncode,0)
                original=source.read_text(encoding='utf-8');forwarded=stream.getvalue()
                self.assertTrue(original.startswith('older operational record\n'))
                self.assertNotIn('older operational record',forwarded)
                self.assertIn('actual process pid=',forwarded);self.assertIn('UTF8=é漢',forwarded)
                self.assertIn('final unterminated record',forwarded);self.assertIn(request_id,forwarded)
                self.assertEqual(session.read_text(encoding='utf-8'),forwarded)
            finally:configure_logging('INFO')

    def test_actual_json_log_redacts_private_negative_input_and_preserves_correlation(self):
        stream=io.StringIO();request_id=uuid.uuid4().hex
        try:
            configure_logging('DEBUG',stream=stream,json_format=True)
            set_log_context(request_id=request_id,run_id='privacy_contract')
            get_logger('llmregression.privacy_contract').warning('private negative input: password=never_log_this postgres://user:secret@localhost/db Authorization: Bearer never_log_bearer\nFORGED\x1b[31m')
            record=json.loads(stream.getvalue())
            self.assertNotIn('never_log_this',record['message']);self.assertNotIn('user:secret',record['message'])
            self.assertNotIn('never_log_bearer',record['message'])
            self.assertNotIn('\n',record['message']);self.assertNotIn('\x1b',record['message'])
            self.assertEqual(record['request_id'],request_id)
            self.assertEqual(record['run_id'],'privacy_contract')
            self.assertEqual(record['file'],Path(__file__).name)
        finally:configure_logging('INFO')

    def test_browser_events_reject_free_text_invalid_identity_and_bound_real_collection(self):
        events=BrowserEvents(ASSETS,PAGES)
        event=dict(page='/compare',action='click',control='run-both')
        for changed in ({**event,'value':'private note'}, {**event,'page':'/outside'},
            {**event,'control':'forged\nline'},{**event,'entity_id':'../../.env'},
            {**event,'case_id':'gsm8k_0591\nFORGED'},{**event,'action':{}}):
            with self.assertRaises(ValidationError):events.record(changed)
        self.assertEqual(len(events.recent),0)
        for _ in range(120):self.assertTrue(events.record(event))
        self.assertFalse(events.record(event));self.assertEqual(len(events.recent),120)
