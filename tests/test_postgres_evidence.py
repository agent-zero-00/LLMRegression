"""Opt-in integration checks against PostgreSQL and existing genuine live runs.

Requires DATABASE_URL and LLMREGRESSION_DATABASE_TESTS=1. Never calls a model,
uses no authored responses, and never changes an existing captured run.
"""
from __future__ import annotations

import json
import os
import threading
import unittest
import uuid
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from llmregression.data import ValidationError
from llmregression.postgres import DatabaseError, configured_store
from llmregression.run_records import load_run_directory


@unittest.skipUnless(os.getenv("LLMREGRESSION_DATABASE_TESTS") == "1", "opt-in real PostgreSQL integration")
class PostgresEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from llmregression.qa import require_isolated_database
        require_isolated_database()
        cls.store = configured_store()
        if cls.store is None:
            raise RuntimeError("DATABASE_URL is required for the opt-in test")
        cls.store.initialize()
        root = Path(__file__).resolve().parents[1] / "results" / "live_runs"
        cls.paths = sorted(p for p in root.iterdir() if (p / "comparison" / "metrics.json").exists())
        if not cls.paths:
            raise RuntimeError("No genuine completed runs are available; generate them before this test")
        cls.import_visibility = []
        for path in cls.paths:
            imported = cls.store.import_run(path)
            if imported:
                cls.import_visibility.append(path.name in {row['id'] for row in cls.store.summaries()})

    def test_fresh_import_is_visible_before_detail_reads_or_restart(self):
        if not self.import_visibility:
            self.skipTest('This isolated target already imported all genuine runs before this class')
        self.assertTrue(all(self.import_visibility))

    def test_bounded_evidence_cache_evicts_without_changing_verified_records(self):
        from llmregression.postgres import PostgresStore
        if len(self.paths) < 3:
            self.skipTest('Three genuine comparisons needed for cache eviction')
        small = PostgresStore(self.store._dsn, self.store._password, cache_limit=2)
        first = None
        for path in self.paths[:3]:
            record = small.read_run(path.name)
            self.assertLessEqual(len(small._cache), 2)
            if first is None: first = record
        self.assertNotIn(self.paths[0].name, small._cache)
        self.assertEqual(small.read_run(self.paths[0].name), first)
        self.assertLessEqual(len(small._cache), 2)

    def test_missing_local_request_ledger_cannot_reset_resume_allowance(self):
        from llmregression.dashboard import DashboardState,RUNS
        original=next((p for p in self.paths if json.loads((p/'baseline.metadata.json').read_text(encoding='utf-8')).get('source')=='ollama_native_chat'),None)
        if original is None:self.skipTest('Genuine local capture required; no response is fabricated')
        metadata=json.loads((original/'candidate.metadata.json').read_text(encoding='utf-8'))
        suite=json.loads((original/'suite.json').read_text(encoding='utf-8'))
        frozen=json.loads((original/'run_config/request.json').read_text(encoding='utf-8'))
        request=dict(provider=metadata['provider_slot'],model=metadata['requested_model'],case_count=metadata['case_count'],
                     selection_seed=suite['source']['selection_seed'],max_output_tokens=metadata['max_output_tokens_per_case'],
                     limits=frozen['limits'],ollama=frozen['ollama'])
        if frozen['models']['baseline']!=frozen['models']['candidate']:
            request.update(baseline_model=frozen['models']['baseline'],candidate_model=frozen['models']['candidate'])
        # Copy actual evidence into a disposable fault-test folder; never change
        # the original captures or invent a new model response.
        with tempfile.TemporaryDirectory(prefix='missing_ledger_',dir=RUNS) as temporary:
            target=Path(temporary)
            for name in ('suite.json','baseline.jsonl','candidate.jsonl','baseline.metadata.json','candidate.metadata.json'):
                shutil.copy2(original/name,target/name)
            shutil.copytree(original/'run_config',target/'run_config')
            token=self.store.begin_attempt(target.name,request)
            self.store.finish_attempt(target.name,'error','Missing-ledger fault test; zero inference',claim_token=token)
            state=DashboardState()
            with self.assertRaisesRegex(ValidationError,'ledger is missing'):
                state.resume({'run_id':target.name})
            self.assertFalse((target/'run_control.json').exists())
            with self.store.connection() as connection:
                status=connection.execute('SELECT status FROM llmregression.attempts WHERE run_id=%s',(target.name,)).fetchone()[0]
            self.assertEqual(status,'error')

    def test_exact_roundtrip_idempotency_and_relational_projection(self):
        for path in self.paths:
            with self.subTest(run=path.name):
                self.assertFalse(self.store.import_run(path))
                self.assertEqual(self.store.read_run(path.name), load_run_directory(path))
                counts = self.store.verify_run(path.name)
                self.assertEqual(counts["responses"], 2 * counts["cases"])
                self.assertEqual(counts["artifacts"], 11)
        self.assertTrue(set(p.name for p in self.paths).issubset(self.store.list_ids()))

    def test_immutable_evidence_and_transaction_rollback(self):
        run_id = self.paths[0].name
        with self.assertRaises(DatabaseError):
            with self.store.connection() as connection:
                connection.execute("UPDATE llmregression.runs SET model=model WHERE run_id=%s", (run_id,))
        with self.assertRaises(DatabaseError):
            with self.store.connection() as connection:
                connection.execute("DELETE FROM llmregression.artifacts WHERE run_id=%s", (run_id,))
        # Copy genuine rows under the same primary key: constraint failure rolls
        # back the transaction, preserving all previously committed evidence.
        before = self.store.read_run(run_id)
        rollback_id = "rollback_check_" + uuid.uuid4().hex
        with self.assertRaises(DatabaseError):
            with self.store.connection() as connection:
                connection.execute("INSERT INTO llmregression.attempts(run_id,request,status) SELECT %s,summary,'running' FROM llmregression.runs WHERE run_id=%s",
                                   (rollback_id, run_id))
                connection.execute("INSERT INTO llmregression.responses SELECT * FROM llmregression.responses WHERE run_id=%s", (run_id,))
        with self.store.connection() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM llmregression.attempts WHERE run_id=%s", (rollback_id,)).fetchone())
        self.assertEqual(self.store.read_run(run_id), before)

    def test_changed_evidence_cannot_overwrite_existing_run(self):
        path = self.paths[0]
        from llmregression.postgres import ARTIFACTS
        bundle = {name: (path / name).read_bytes() for name in ARTIFACTS}
        # Alter only report whitespace, preserving all genuine response bytes.
        bundle["comparison/experiment_summary.md"] += b"\n"
        with self.store.materialize(bundle, path.name) as altered:
            with self.assertRaises(ValidationError):
                self.store.import_run(altered)
        self.assertEqual(self.store.read_run(path.name), load_run_directory(path))

    def test_replay_cannot_add_independent_capture(self):
        from llmregression.postgres import ARTIFACTS
        path = self.paths[0]
        bundle = {name: (path / name).read_bytes() for name in ARTIFACTS}
        before = self.store.list_ids()
        with self.store.materialize(bundle, "replay_rejected_" + uuid.uuid4().hex) as duplicate:
            with self.assertRaises((ValidationError, DatabaseError)):
                self.store.import_run(duplicate)
        self.assertEqual(self.store.list_ids(), before)

    def test_reimport_preserves_actual_terminal_attempt_times(self):
        with self.store.connection() as c:
            before = c.execute("SELECT run_id,status,started_at,finished_at FROM llmregression.attempts WHERE status IN ('passed','gate_failed') ORDER BY run_id").fetchall()
        for path in self.paths:
            self.store.import_run(path)
        with self.store.connection() as c:
            after = c.execute("SELECT run_id,status,started_at,finished_at FROM llmregression.attempts WHERE status IN ('passed','gate_failed') ORDER BY run_id").fetchall()
        self.assertEqual(before, after)

    def test_actual_database_connection_error_is_internal_not_evaluation_failure(self):
        import tempfile
        from psycopg.conninfo import make_conninfo
        from llmregression.postgres import PostgresStore, ROOT
        from llmregression.provider_errors import write_failure
        from llmregression.outcomes import classify_outcome
        target = make_conninfo(self.store._dsn,dbname='missing_outcome_check_'+uuid.uuid4().hex)
        missing = PostgresStore(target,self.store._password)
        with self.assertRaises(DatabaseError) as rejected:
            missing.health()
        parent = ROOT/'work/outcome_error_tests'
        parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as temporary:
            facts = write_failure(Path(temporary)/'failure.json',rejected.exception,'gemini','database_preflight')
            outcome = classify_outcome('error',facts)
        self.assertEqual(outcome['kind'],'technical_error')
        self.assertEqual(outcome['origin'],'internal')
        self.assertFalse(outcome['evaluation_completed'])

    def test_provider_claims_overlap_and_duplicate_claim_is_rejected(self):
        # Operational claims use existing real request settings. No HTTP/model
        # request is sent and no generated response is invented.
        requests = {}
        for path in self.paths:
            s = load_run_directory(path)['summary']
            requests.setdefault(s['provider'],dict(provider=s['provider'],model=s['model'],case_count=s['case_count'],selection_seed=s['seed'],max_output_tokens=s['max_output_tokens']))
        if not {'ollama_a','ollama_b'}<=set(requests):
            self.skipTest('Both genuine local model captures are required for the claim overlap check')
        requests = {name:requests[name] for name in ('ollama_a','ollama_b')}
        ids = {name:'claim_check_'+name+'_'+uuid.uuid4().hex for name in requests}
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = {name:pool.submit(self.store.begin_attempt,ids[name],request) for name,request in requests.items()}
                tokens = {name:future.result() for name,future in futures.items()}
            active = {row['id'] for row in self.store.attempts() if row['status']=='running'}
            self.assertTrue(set(ids.values()).issubset(active))
            with self.assertRaises(ValidationError):
                self.store.begin_attempt('duplicate_claim_'+uuid.uuid4().hex,requests['ollama_a'])
            self.assertEqual(self.store.begin_attempt(ids['ollama_a'],requests['ollama_a'],tokens['ollama_a']),tokens['ollama_a'])
            with self.assertRaises(ValidationError):
                self.store.begin_attempt(ids['ollama_a'],requests['ollama_a'],uuid.uuid4().hex)
        finally:
            for id in ids.values():
                self.store.finish_attempt(id,'error','Claim verification ended; zero model requests sent.')

    @unittest.skipUnless(os.getenv('LLMREGRESSION_ISOLATED_TESTS')=='1','Only an isolated disposable database may exercise trigger bypass')
    def test_corrupted_scalar_is_detected_and_restored(self):
        id=self.paths[0].name
        try:
            with self.store.connection() as c:
                c.execute('ALTER TABLE llmregression.runs DISABLE TRIGGER immutable_runs')
                c.execute('UPDATE llmregression.runs SET case_count=case_count+1 WHERE run_id=%s',(id,))
                c.execute('ALTER TABLE llmregression.runs ENABLE TRIGGER immutable_runs')
            with self.assertRaises(ValidationError):
                self.store.verify_run(id)
        finally:
            with self.store.connection() as c:
                c.execute('ALTER TABLE llmregression.runs DISABLE TRIGGER immutable_runs')
                c.execute('UPDATE llmregression.runs SET case_count=case_count-1 WHERE run_id=%s',(id,))
                c.execute('ALTER TABLE llmregression.runs ENABLE TRIGGER immutable_runs')
        self.store.verify_run(id)

    def test_database_dashboard_http_and_secret_absence(self):
        from llmregression.dashboard import DashboardHandler, DashboardState, ROOT
        state = DashboardState()
        self.assertIsNotNone(state.store)
        handler = type("DatabaseCheckHandler", (DashboardHandler,), {"state": state})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urlopen(base + "/api/state", timeout=30) as response:
                raw = response.read().decode()
            snapshot = json.loads(raw)
            self.assertEqual(snapshot["storage"]["mode"], "postgresql")
            self.assertEqual(snapshot["dashboard_schema"], 8)
            self.assertTrue(all(r['provider'] in ('ollama_a','ollama_b') for r in snapshot['runs']))
            with urlopen(base+'/api/archive',timeout=10) as response:
                archive=json.load(response)
            self.assertTrue(archive['read_only'])
            self.assertTrue(all(r['provider'] not in ('ollama_a','ollama_b') for r in archive['runs']))
            for attempt in snapshot['attempts']:
                kind = attempt['outcome']['kind']
                if attempt['status']=='gate_failed':
                    self.assertEqual(kind,'evaluation_failure')
                elif attempt['status']=='error':
                    self.assertIn(kind,('technical_error','cancelled'))
                    self.assertFalse(attempt['outcome']['evaluation_completed'])
            for run in snapshot["runs"]:
                with urlopen(base + "/api/runs/" + run["id"], timeout=10) as response:
                    detail = json.load(response)
                # HTTP adds logs and derived answer explanations to immutable SQL
                # evidence. Verify the display additions, then exact original rows.
                operational = detail.pop('execution_log')
                self.assertEqual(detail.pop('case_diagnostics_api_version'),1)
                for case in detail['cases']:
                    for version in ('baseline','candidate'):
                        explanation=case[version].pop('diagnostics')
                        self.assertEqual(explanation['expected'],case['expected'])
                        self.assertEqual(explanation['status'],'passed' if case[version]['passed'] else 'failed')
                        self.assertEqual(explanation['method'],detail['evaluation']['answer_kind'])
                self.assertEqual(detail, self.store.read_run(run["id"]))
                self.assertEqual(operational['run_id'], run['id'])
                self.assertEqual(operational['line_limit'], 12)
                self.assertEqual(operational['line_character_limit'], 400)
                self.assertLessEqual(len(operational['lines']), 12)
                self.assertTrue(all(len(line) <= 400 for line in operational['lines']))
                self.assertIs(type(operational['available']), bool)
            for provider in ("gemini", "openrouter"):
                key = __import__('llmregression.environment',fromlist=['setting']).setting({'gemini':'GOOGLE_API_KEY','openrouter':'OPENROUTER_API_KEY'}[provider],ROOT)
                if key:
                    self.assertNotIn(key, raw)
            password = os.getenv("DATABASE_PASSWORD")
            if password:
                self.assertNotIn(password, raw)
            with self.assertRaises(HTTPError) as rejected:
                urlopen(base + "/api/runs/../../.env")
            self.assertEqual(rejected.exception.code, 404)
            completed = self.paths[0].name
            request = Request(base+'/api/resume',data=json.dumps({'run_id':completed}).encode(),
                              headers={'Content-Type':'application/json'},method='POST')
            with self.assertRaises(HTTPError) as rejected:
                urlopen(request,timeout=10)
            self.assertEqual(rejected.exception.code,400)
            # Invalid current API controls must fail before claiming an attempt
            # or dispatching a provider request; no fake client is installed.
            attempts_before = len(self.store.attempts())
            configuration = dict(provider='ollama_a',model='llama3.2:3b',
                                 case_count=1,selection_seed='contract-check',max_output_tokens=128)
            invalid = [
                dict(limits=dict(max_requests=0,max_prompt_bytes=4096,max_reserved_output_tokens=256)),
                dict(limits=dict(max_requests=1,max_prompt_bytes=4096,max_reserved_output_tokens=256)),
                dict(limits=dict(max_requests=2,max_prompt_bytes=4096,max_reserved_output_tokens=128)),
                dict(baseline_model='invalid model'),
                dict(candidate_model='different-model'),
                dict(openrouter_reasoning='disabled'),
            ]
            for fields in invalid:
                with self.subTest(fields=fields):
                    request=Request(base+'/api/runs',data=json.dumps({**configuration,**fields}).encode(),
                                    headers={'Content-Type':'application/json'},method='POST')
                    with self.assertRaises(HTTPError) as rejected:
                        urlopen(request,timeout=10)
                    self.assertEqual(rejected.exception.code,400)
            self.assertEqual(len(self.store.attempts()),attempts_before)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
