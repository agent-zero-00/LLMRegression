"""Transactional PostgreSQL storage of verified real captures and exact evidence bytes."""
from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import uuid
from datetime import datetime
from collections import OrderedDict
from copy import deepcopy
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .data import ValidationError
from .environment import setting
from .logging_utils import get_logger
from .run_records import RUN_ID, load_run_directory

logger = get_logger(__name__)
ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = (
    "suite.json", "baseline.jsonl", "candidate.jsonl", "baseline.metadata.json",
    "candidate.metadata.json", "run_config/baseline_instructions.txt",
    "run_config/candidate_instructions.txt", "run_config/gate.json",
    "comparison/metrics.json", "comparison/case_results.jsonl", "comparison/experiment_summary.md",
)


class DatabaseError(RuntimeError):
    """Sanitized database error safe for terminal and dashboard output."""


def _database_error(exc: Exception) -> str:
    """Prefer SQLSTATE; classify libpq failures without exposing driver text."""
    code = getattr(exc, "sqlstate", None)
    messages = {
        "28P01": "PostgreSQL rejected the configured login password. Verify the runtime role and private DATABASE_PASSWORD.",
        "28000": "PostgreSQL rejected the login. Check the application role and authentication rules.",
        "3D000": "The configured database does not exist. Create llmregression owned by llmregression_app.",
        "42501": "PostgreSQL denied permission. Check runtime grants; keep schema/evidence ownership with the separate migrator role.",
        "42P01": "Required PostgreSQL tables are missing. Use scripts/run_database_migrations.py with the private operator configuration; do not run db init as the restricted runtime role.",
        "3F000": "Required PostgreSQL schema is missing. Use the separate private operator migration tool.",
        "23505": "PostgreSQL rejected a duplicate identifier; existing evidence was preserved.",
        "23503": "PostgreSQL rejected an invalid evidence association; the transaction rolled back.",
        "23514": "PostgreSQL rejected evidence that violates a schema check; the transaction rolled back.",
        "P0001": "PostgreSQL rejected an operation protected by a trigger; the transaction rolled back.",
    }
    if code in messages:
        return messages[code] + " No file fallback was used."
    # libpq authentication errors can arrive without a retained SQLSTATE.
    text = str(exc).lower()
    if "no password supplied" in text:
        return "DATABASE_PASSWORD is empty or unavailable. Enter the application password privately in .env or use scripts/configure_runtime_database.py with the documented private operator configuration. No file fallback was used."
    if "password authentication failed" in text:
        return messages["28P01"] + " No file fallback was used."
    if "database" in text and "does not exist" in text:
        return messages["3D000"] + " No file fallback was used."
    if "connection refused" in text or "timeout" in text or "timed out" in text:
        return "PostgreSQL connection is unavailable. Check the Windows service and configured address/port. No file fallback was used."
    if isinstance(exc, ValueError):
        return "DATABASE_URL is not a valid PostgreSQL connection string. No file fallback was used."
    return "PostgreSQL operation failed. Check connection and schema configuration. No file fallback was used."


def configured_store(root: Path = ROOT) -> PostgresStore | None:
    dsn = setting("DATABASE_URL", root)
    return PostgresStore(dsn, setting("DATABASE_PASSWORD", root)) if dsn else None


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _capture_namespace(provider: str) -> str:
    # Both local dashboard slots share the same real serving provider.
    return 'ollama' if provider in ('ollama_a','ollama_b') else provider


def _manifest(bundle: dict[str, bytes]) -> str:
    return _sha(json.dumps({name: _sha(content) for name, content in bundle.items()},
                           sort_keys=True, separators=(",", ":")).encode())


def migrations() -> list[tuple[int, Path, str]]:
    files = sorted((ROOT / "migrations").glob("[0-9][0-9][0-9]_*.sql"))
    result = [(int(p.name[:3]), p, _sha(p.read_bytes())) for p in files]
    if [version for version, _, _ in result] != list(range(1, len(result) + 1)):
        raise DatabaseError("Migration versions must be unique, ordered and contiguous")
    return result


class PostgresStore:
    def __init__(self, dsn: str, password: str = "", *, cache_limit: int = 128) -> None:
        if type(cache_limit) is not int or not 1 <= cache_limit <= 1024:
            raise ValidationError('Evidence cache limit must be between1and1024')
        self._dsn, self._password = dsn, password
        self._cache = OrderedDict()
        self._cache_limit = cache_limit
        self._cache_lock = threading.Lock()
        self._leases: dict[str, tuple[str,threading.Event]] = {}

    @contextmanager
    def connection(self):
        try:
            import psycopg
        except ImportError:
            raise DatabaseError("Install requirements-database.txt in the project virtual environment.") from None
        try:
            from .settings import operations
            from psycopg.conninfo import conninfo_to_dict
            limits = operations()
            options = {"password": self._password} if self._password else {}
            # Startup parameters preserve an idle connection. Issuing SET/SELECT
            # here would implicitly open a transaction and break lease callers
            # that deliberately switch to autocommit before taking session locks.
            startup = conninfo_to_dict(self._dsn).get('options', '')
            options['options'] = (startup + f' -c statement_timeout={limits.database_statement_timeout_ms}'
                                  + f' -c lock_timeout={limits.database_lock_timeout_ms}').strip()
            connection = psycopg.connect(self._dsn, connect_timeout=5,
                                         application_name="LLMRegression", **options)
        except (psycopg.Error, ValueError) as exc:
            raise DatabaseError(_database_error(exc)) from None
        try:
            with connection:
                yield connection
        except ValidationError:
            raise
        except psycopg.Error as exc:
            # Driver messages can contain connection strings; never expose them.
            raise DatabaseError(_database_error(exc)) from None

    def initialize(self) -> None:
        scripts = migrations()
        with self.connection() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(73013001)")
            connection.execute("CREATE SCHEMA IF NOT EXISTS llmregression")
            connection.execute("""CREATE TABLE IF NOT EXISTS llmregression.schema_migrations (
                version integer PRIMARY KEY, sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())""")
            applied = dict(connection.execute("SELECT version,sha256 FROM llmregression.schema_migrations"))
            if any(version not in {v for v, _, _ in scripts} for version in applied):
                raise DatabaseError("Database has migrations absent from this checkout")
            for version, path, digest in scripts:
                if version in applied and applied[version] != digest:
                    raise DatabaseError("Applied migration checksum differs; preserve the original migration and add a new version.")
                if version not in applied:
                    connection.execute(path.read_text(encoding="utf-8"))
                    connection.execute("INSERT INTO llmregression.schema_migrations(version,sha256) VALUES(%s,%s)", (version,digest))
            from psycopg.types.json import Jsonb
            for (run_id,) in connection.execute("SELECT run_id FROM llmregression.runs WHERE NOT EXISTS (SELECT 1 FROM llmregression.evaluations e WHERE e.run_id=runs.run_id AND evaluator_id='import_projection')").fetchall():
                record = self._projection(connection,run_id)
                connection.execute("INSERT INTO llmregression.evaluations(run_id,evaluator_id,identity,record,record_sha256) VALUES(%s,'import_projection',%s,%s,%s)",
                                   (run_id,Jsonb({'kind':'historical_import_projection','version':'unidentified'}),Jsonb(record),self._record_digest(record)))
        logger.info("PostgreSQL schema initialized version=%d", scripts[-1][0])

    def health(self) -> dict[str, Any]:
        with self.connection() as connection:
            applied = dict(connection.execute("SELECT version,sha256 FROM llmregression.schema_migrations"))
            scripts = migrations()
            if applied != {version:digest for version,_,digest in scripts}:
                raise DatabaseError("Database migration is missing or changed. Use scripts/run_database_migrations.py with the separate private operator configuration.")
            count = connection.execute("SELECT count(*) FROM llmregression.runs").fetchone()[0]
            attempts = connection.execute("SELECT status,count(*) FROM llmregression.attempts GROUP BY status").fetchall()
        return {"mode": "postgresql", "connected": True, "schema_version": scripts[-1][0],
                "run_count": count, "attempts": dict(attempts)}

    @contextmanager
    def materialize(self, bundle: dict[str, bytes], run_id: str):
        if set(bundle) != set(ARTIFACTS) or not RUN_ID.fullmatch(run_id):
            raise ValidationError("Database evidence bundle is incomplete or has unexpected paths")
        parent = ROOT / "work" / "database_read"
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            path = Path(directory) / run_id
            for name, content in bundle.items():
                file = path / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(content)
            yield path

    def import_run(self, path: Path) -> bool:
        run_id = path.name
        bundle = {name: (path / name).read_bytes() for name in ARTIFACTS}
        with self.materialize(bundle, run_id) as snapshot:
            record = load_run_directory(snapshot, run_id)
        summary = record["summary"]
        if not summary["inputs_snapshotted"]:
            raise ValidationError("Database import requires exact instruction and gate snapshots")
        from psycopg.types.json import Jsonb
        digest = _manifest(bundle)
        with self.connection() as connection:
            # Lock imports of the same identifier, including first insert.
            connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (run_id,))
            row = connection.execute("SELECT manifest_sha256 FROM llmregression.runs WHERE run_id=%s", (run_id,)).fetchone()
            if row:
                if row[0] != digest:
                    raise ValidationError("Run ID already stores different evidence; it cannot be overwritten")
                self._complete_attempt(connection, run_id, summary["gate_passed"])
                return False
            ids = [case[version]["response_id"] for case in record["cases"] for version in ("baseline","candidate")]
            reused = connection.execute("SELECT 1 FROM llmregression.capture_ids WHERE provider=%s AND response_id=ANY(%s) LIMIT 1", (_capture_namespace(summary["provider"]),ids)).fetchone()
            if reused:
                raise ValidationError("Provider capture already belongs to another run; replay cannot create fresh evidence")
            connection.execute("""INSERT INTO llmregression.runs
                (run_id,provider,model,captured_at,suite_sha256,case_count,max_output_tokens,manifest_sha256,summary)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""", (
                run_id, summary["provider"], summary["model"], summary["captured_at_utc"],
                summary["alignment"][0], summary["case_count"], summary["max_output_tokens"], digest, Jsonb(summary)))
            for position, case in enumerate(record["cases"]):
                connection.execute("""INSERT INTO llmregression.cases
                    (run_id,case_id,position,prompt,expected,change) VALUES(%s,%s,%s,%s,%s,%s)""",
                    (run_id, case["id"], position, case["prompt"], Jsonb(case["expected"]), case["change"]))
                for version in ("baseline", "candidate"):
                    response = case[version]
                    connection.execute("""INSERT INTO llmregression.responses
                        (run_id,case_id,version,output,passed,reason,response_id,latency_ms,usage)
                        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""", (
                        run_id, case["id"], version, response["output"], response["passed"], response["reason"],
                        response["response_id"], response["latency_ms"], Jsonb(response["usage"])))
                    connection.execute("INSERT INTO llmregression.capture_ids(provider,response_id,run_id) VALUES(%s,%s,%s)",
                                       (_capture_namespace(summary["provider"]),response["response_id"],run_id))
            for name, content in bundle.items():
                connection.execute("INSERT INTO llmregression.artifacts(run_id,name,content,sha256) VALUES(%s,%s,%s,%s)",
                                   (run_id, name, content, _sha(content)))
            projection = dict(summary=record['summary'],cases=record['cases'])
            connection.execute("INSERT INTO llmregression.evaluations(run_id,evaluator_id,identity,record,record_sha256) VALUES(%s,'import_projection',%s,%s,%s)",
                               (run_id,Jsonb(record['evaluation']['current']),Jsonb(projection),self._record_digest(projection)))
            # Make CLI/imported evidence visible to an already-running overview
            # in this same transaction; no detail read/restart is required.
            identity = record['evaluation']['current']
            connection.execute("INSERT INTO llmregression.evaluations(run_id,evaluator_id,identity,record,record_sha256) VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (run_id,identity['id'],Jsonb(identity),Jsonb(projection),self._record_digest(projection)))
            self._complete_attempt(connection, run_id, summary["gate_passed"])
        logger.info("Stored verified run=%s provider=%s cases=%d artifacts=%d", run_id,
                    summary["provider"], len(record["cases"]), len(bundle))
        return True

    @staticmethod
    def _complete_attempt(connection, run_id: str, passed: bool) -> None:
        # Recover an interrupted persistence attempt in the same transaction as
        # its verified evidence, without inventing attempts for historical imports.
        connection.execute("UPDATE llmregression.attempts SET status=%s,error=NULL,finished_at=now() WHERE run_id=%s AND status IN ('running','error')",
                           ("passed" if passed else "gate_failed", run_id))

    def list_ids(self) -> list[str]:
        with self.connection() as connection:
            return [row[0] for row in connection.execute("SELECT run_id FROM llmregression.runs ORDER BY captured_at DESC")]

    def read_run(self, run_id: str) -> dict[str, Any]:
        if not RUN_ID.fullmatch(run_id):
            raise ValidationError("invalid run identifier")
        with self.connection() as connection:
            row = connection.execute("SELECT manifest_sha256 FROM llmregression.runs WHERE run_id=%s", (run_id,)).fetchone()
            if not row:
                raise ValidationError("Run was not found in PostgreSQL")
            artifacts = connection.execute("SELECT name,content,sha256 FROM llmregression.artifacts WHERE run_id=%s", (run_id,)).fetchall()
        bundle = {name: bytes(content) for name, content, digest in artifacts}
        if any(_sha(bytes(content)) != digest for name, content, digest in artifacts) or _manifest(bundle) != row[0]:
            raise ValidationError("Stored artifact checksum verification failed")
        from .evaluation_identity import evaluator_identity
        cache_key = (row[0], evaluator_identity()['id'])
        with self._cache_lock:
            cached = self._cache.get(run_id)
            if cached and cached[0] == cache_key:
                self._cache.move_to_end(run_id)
                return deepcopy(cached[1])
        with self.materialize(bundle, run_id) as path:
            record = load_run_directory(path, run_id)
        from psycopg.types.json import Jsonb
        identity = record['evaluation']['current']
        projection = dict(summary=record['summary'],cases=record['cases'])
        digest = self._record_digest(projection)
        with self.connection() as c:
            c.execute("INSERT INTO llmregression.evaluations(run_id,evaluator_id,identity,record,record_sha256) VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",(run_id,identity['id'],Jsonb(identity),Jsonb(projection),digest))
            existing = c.execute("SELECT record_sha256,record FROM llmregression.evaluations WHERE run_id=%s AND evaluator_id=%s",(run_id,identity['id'])).fetchone()
            if existing != (digest,projection):
                raise ValidationError('Identified evaluator produced different stored results for the same evidence')
        with self._cache_lock:
            self._cache[run_id] = (cache_key, record)
            self._cache.move_to_end(run_id)
            while len(self._cache) > self._cache_limit:
                self._cache.popitem(last=False)
        return deepcopy(record)

    def verify_run(self, run_id: str) -> dict[str, Any]:
        record = self.read_run(run_id)
        with self.connection() as connection:
            summary = connection.execute("SELECT summary FROM llmregression.runs WHERE run_id=%s", (run_id,)).fetchone()[0]
            scalars = connection.execute("SELECT provider,model,captured_at,suite_sha256,case_count,max_output_tokens FROM llmregression.runs WHERE run_id=%s", (run_id,)).fetchone()
            cases = connection.execute("SELECT case_id,prompt,expected,change FROM llmregression.cases WHERE run_id=%s ORDER BY position", (run_id,)).fetchall()
            responses = connection.execute("SELECT case_id,version,output,passed,reason,response_id,latency_ms,usage FROM llmregression.responses WHERE run_id=%s", (run_id,)).fetchall()
            historical = connection.execute("SELECT record,record_sha256 FROM llmregression.evaluations WHERE run_id=%s AND evaluator_id='import_projection'",(run_id,)).fetchone()
            projection = self._projection(connection,run_id)
            evaluations = connection.execute("SELECT record,record_sha256 FROM llmregression.evaluations WHERE run_id=%s",(run_id,)).fetchall()
            capture_ids = connection.execute('SELECT provider,response_id FROM llmregression.capture_ids WHERE run_id=%s',(run_id,)).fetchall()
        if not historical or historical != (projection,self._record_digest(projection)):
            raise ValidationError('SQL projection differs from its immutable historical evaluation')
        if any(self._record_digest(value) != digest for value,digest in evaluations):
            raise ValidationError('Stored evaluation checksum differs')
        s = record["summary"]
        expected_scalars = (s["provider"],s["model"],datetime.fromisoformat(s["captured_at_utc"]),s["alignment"][0],s["case_count"],s["max_output_tokens"])
        if scalars != expected_scalars:
            raise ValidationError("Relational run columns differ from verified capture evidence")
        if set(capture_ids) != {(_capture_namespace(s['provider']),item[version]['response_id']) for item in record['cases'] for version in ('baseline','candidate')}:
            raise ValidationError('Global capture identity registry differs from verified evidence')
        expected_cases = [(c["id"], c["prompt"], c["expected"]) for c in record["cases"]]
        expected_responses = {(c["id"], version): c[version] for c in record["cases"] for version in ("baseline", "candidate")}
        if [row[:3] for row in cases] != expected_cases or len(responses) != len(expected_responses):
            raise ValidationError("Relational case projection differs from verified evidence")
        for case_id, version, output, passed, reason, response_id, latency, usage in responses:
            actual = dict(output=output, passed=passed, reason=reason, response_id=response_id, latency_ms=latency, usage=usage)
            expected = expected_responses.get((case_id, version))
            if expected is None or any(expected[key] != actual[key] for key in ('output','response_id','latency_ms','usage')):
                raise ValidationError("Relational response projection differs from verified evidence")
        return {"id": run_id, "cases": len(cases), "responses": len(responses), "artifacts": len(ARTIFACTS)}

    @staticmethod
    def _record_digest(record):
        return _sha(json.dumps(record,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode())

    @staticmethod
    def _projection(c,run_id):
        summary = c.execute('SELECT summary FROM llmregression.runs WHERE run_id=%s',(run_id,)).fetchone()[0]
        cases = []
        responses = {(row[0],row[1]):dict(zip(('output','passed','reason','response_id','latency_ms','usage'),row[2:])) for row in c.execute('SELECT case_id,version,output,passed,reason,response_id,latency_ms,usage FROM llmregression.responses WHERE run_id=%s',(run_id,))}
        for id,prompt,expected,change in c.execute('SELECT case_id,prompt,expected,change FROM llmregression.cases WHERE run_id=%s ORDER BY position',(run_id,)):
            cases.append(dict(id=id,prompt=prompt,expected=expected,change=change,baseline=responses[id,'baseline'],candidate=responses[id,'candidate']))
        return dict(summary=summary,cases=cases)

    def begin_attempt(self, run_id: str, request: dict[str, Any], claim_token: str | None = None, *, resume: bool = False) -> str:
        if not RUN_ID.fullmatch(run_id):
            raise ValidationError("Database live-run directory name must be a valid run identifier")
        from psycopg.types.json import Jsonb
        token = claim_token or uuid.uuid4().hex
        with self.connection() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(73013002)")
            connection.execute("UPDATE llmregression.attempts SET status='error',finished_at=now(),error='Worker heartbeat expired; partial captures retained.' WHERE status='running' AND heartbeat_at < now()-interval '120 seconds'")
            if claim_token:
                row = connection.execute("SELECT request,status,claim_token FROM llmregression.attempts WHERE run_id=%s", (run_id,)).fetchone()
                if row != (request, 'running', claim_token):
                    raise ValidationError("Dashboard claim does not match this live request")
                return token
            if connection.execute("SELECT 1 FROM llmregression.runs WHERE run_id=%s", (run_id,)).fetchone():
                raise ValidationError("Run ID is already stored in PostgreSQL; choose a fresh output directory name")
            active = connection.execute("SELECT run_id FROM llmregression.attempts WHERE status='running' AND request->>'provider'=%s", (request['provider'],)).fetchone()
            if active:
                raise ValidationError(f"{request['provider']} already has an active run; the other provider can run independently")
            if resume:
                row = connection.execute("SELECT request,status FROM llmregression.attempts WHERE run_id=%s",(run_id,)).fetchone()
                if row and row != (request,'error'):
                    old,status=row
                    core=('provider','model','case_count','selection_seed','max_output_tokens')
                    legacy_upgrade=(status=='error' and 'limits' not in old and 'limits' in request and
                                    all(old.get(k)==request.get(k) for k in core) and
                                    request.get('baseline_model',old['model'])==old['model'] and
                                    request.get('candidate_model',old['model'])==old['model'])
                    if not legacy_upgrade:
                        raise ValidationError('Resume requires a failed attempt with the original request')
                    connection.execute('UPDATE llmregression.attempts SET request=%s WHERE run_id=%s',(Jsonb(request),run_id))
                if row:
                    connection.execute("UPDATE llmregression.attempts SET status='running',error=NULL,finished_at=NULL,heartbeat_at=now(),claim_token=%s WHERE run_id=%s",(token,run_id))
                    return token
            connection.execute("INSERT INTO llmregression.attempts(run_id,request,status,claim_token) VALUES(%s,%s,'running',%s)",
                               (run_id, Jsonb(request),token))
        return token

    def maintain_lease(self, run_id: str, token: str) -> None:
        stop = threading.Event()
        self._leases[run_id] = (token,stop)
        def renew():
            while not stop.wait(15):
                try:
                    with self.connection() as c:
                        row = c.execute("UPDATE llmregression.attempts SET heartbeat_at=now() WHERE run_id=%s AND claim_token=%s AND status='running' RETURNING run_id", (run_id,token)).fetchone()
                        if not row:
                            return
                except DatabaseError:
                    logger.error("Could not renew live worker lease run=%s", run_id)
        threading.Thread(target=renew,daemon=True).start()

    def attempts(self) -> list[dict[str, Any]]:
        with self.connection() as c:
            c.execute("UPDATE llmregression.attempts SET status='error',finished_at=now(),error='Worker heartbeat expired; partial captures retained.' WHERE status='running' AND heartbeat_at < now()-interval '120 seconds'")
            rows = c.execute("SELECT run_id,request,status,started_at,finished_at,error FROM llmregression.attempts ORDER BY (status='running') DESC,COALESCE(finished_at,heartbeat_at,started_at) DESC LIMIT 100").fetchall()
        return [dict(id=id,**request,status=status,started_at_utc=start.isoformat(),
                     finished_at_utc=finish.isoformat() if finish else None,error=error) for id,request,status,start,finish,error in rows]

    def summaries(self) -> list[dict[str, Any]]:
        """Read identified evaluation summaries; full byte verification is on detail/verify."""
        from .evaluation_identity import evaluator_identity
        summaries = []
        with self.connection() as c:
            with c.cursor(name='overview_' + uuid.uuid4().hex) as cursor:
                cursor.itersize = 64
                cursor.execute("SELECT e.record,e.record_sha256 FROM llmregression.runs r JOIN llmregression.evaluations e ON e.run_id=r.run_id AND e.evaluator_id=%s ORDER BY r.captured_at DESC,r.run_id DESC", (evaluator_identity()['id'],))
                for record, digest in cursor:
                    if self._record_digest(record) != digest:
                        raise ValidationError('Overview evaluation checksum differs')
                    summaries.append(record['summary'])
        return summaries

    def refresh_evaluations(self) -> None:
        from .evaluation_identity import evaluator_identity
        with self.connection() as c:
            ids = [row[0] for row in c.execute("SELECT r.run_id FROM llmregression.runs r WHERE NOT EXISTS (SELECT 1 FROM llmregression.evaluations e WHERE e.run_id=r.run_id AND evaluator_id=%s)",(evaluator_identity()['id'],))]
        for run_id in ids:
            self.read_run(run_id)

    def finish_attempt(self, run_id: str, status: str, error: str | None = None, *, claim_token: str | None = None) -> None:
        lease=self._leases.get(run_id)
        if lease and (claim_token is None or lease[0]==claim_token):
            self._leases.pop(run_id,None)
            lease[1].set()
        with self.connection() as connection:
            connection.execute("UPDATE llmregression.attempts SET status=%s,error=%s,finished_at=now() WHERE run_id=%s AND status IS DISTINCT FROM %s AND (%s::text IS NULL OR claim_token=%s)",
                               (status,error,run_id,status,claim_token,claim_token))


def database_command(args) -> int:
    if args.run_id and not RUN_ID.fullmatch(args.run_id):
        raise ValidationError("invalid run identifier")
    store = configured_store()
    if args.db_action=='init' and setting('MIGRATION_DATABASE_URL',ROOT):
        store=PostgresStore(setting('MIGRATION_DATABASE_URL',ROOT),setting('MIGRATION_DATABASE_PASSWORD',ROOT))
    if store is None:
        raise DatabaseError("Set DATABASE_URL and private DATABASE_PASSWORD in the ignored .env first.")
    if args.db_action == "init":
        store.initialize()
    elif args.db_action == "import-runs":
        store.health()
        imported = existing = incomplete = 0
        paths = [args.runs_dir / args.run_id] if args.run_id else sorted(args.runs_dir.iterdir())
        for path in paths:
            if not path.is_dir() or not (path / "comparison" / "metrics.json").exists():
                incomplete += 1
                continue
            if store.import_run(path):
                imported += 1
            else:
                existing += 1
        print(json.dumps(dict(imported=imported, already_present=existing, incomplete_skipped=incomplete)))
    elif args.db_action == "verify":
        store.health()
        ids = [args.run_id] if args.run_id else store.list_ids()
        results = [store.verify_run(run_id) for run_id in ids]
        from .judge_store import verify_reviews
        judge_evidence=verify_reviews(store,args.run_id)
        print(json.dumps({"verified_runs": len(results), "cases": sum(r["cases"] for r in results),
                          "responses": sum(r["responses"] for r in results), "artifacts": sum(r["artifacts"] for r in results),**judge_evidence}))
    print(json.dumps(store.health(), sort_keys=True))
    return 0
