"""Immutable PostgreSQL projection and exact bytes for actual LLM-judge reviews."""
import hashlib
from contextlib import contextmanager
from .data import ValidationError
from .judge_protocol import digest, read_review_bytes, source_view,source_evidence_digest
from .postgres import DatabaseError
from .logging_utils import get_logger

logger=get_logger(__name__)


@contextmanager
def judge_lease(store):
    """Exclude administrative reset without an open transaction during inference."""
    if store is None:
        yield
        return
    with store.connection() as connection:
        connection.autocommit=True
        connection.execute("SET lock_timeout='5s'")
        connection.execute('SELECT pg_advisory_lock_shared(73013003)')
        try:yield
        finally:connection.execute('SELECT pg_advisory_unlock_shared(73013003)')


def preflight(store):
    if store is None:return
    store.health()
    with store.connection() as connection:
        if not connection.execute("SELECT has_table_privilege(current_user,'llmregression.judge_reviews','INSERT')").fetchone()[0]:
            raise DatabaseError('Runtime role lacks judge evidence INSERT privilege; no inference was sent')


def save_review(store,content):
    record=read_review_bytes(content)
    source_record=store.read_run(record['source']['run_id'])
    source=source_view(source_record,len(record['source']['cases']))
    if record['version']==2:
        from .model_roles import validate_independence
        validate_independence(record,source_record)
    if source_evidence_digest(source)!=source_evidence_digest(record['source']):raise ValidationError('Judge review does not match saved source comparison')
    from psycopg.types.json import Jsonb
    checksum=hashlib.sha256(content).hexdigest()
    with store.connection() as connection:
        connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',(record['id'],))
        previous=connection.execute('SELECT artifact_sha256 FROM llmregression.judge_reviews WHERE review_id=%s',(record['id'],)).fetchone()
        if previous:
            if previous[0]!=checksum:raise ValidationError('Judge review ID already stores different immutable evidence')
            return False
        connection.execute('''INSERT INTO llmregression.judge_reviews
            (review_id,run_id,judge_model,judge_digest,verdict,source_sha256,record,record_sha256,artifact,artifact_sha256)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
            (record['id'],source['run_id'],record['judge']['model'],record['judge']['model_digest'],record['summary']['verdict'],
             record['source_sha256'],Jsonb(record),digest(record),content,checksum))
        for obs in record['observations']:
            connection.execute('''INSERT INTO llmregression.judge_capture_ids(response_id,review_id,case_id,orientation)
                VALUES(%s,%s,%s,%s)''',(obs['response_id'],record['id'],obs['case_id'],obs['orientation']))
    logger.info('Persisted actual judge review=%s observations=%d',record['id'],len(record['observations']))
    return True


def read_review(store,identifier):
    with store.connection() as connection:
        row=connection.execute('''SELECT artifact,artifact_sha256,record,record_sha256,run_id,judge_model,judge_digest,verdict,source_sha256
            FROM llmregression.judge_reviews WHERE review_id=%s''',(identifier,)).fetchone()
        if row is None:raise ValidationError('Judge review is unavailable')
        content=bytes(row[0]);record=read_review_bytes(content)
        if (hashlib.sha256(content).hexdigest()!=row[1] or record!=row[2] or digest(record)!=row[3]
                or (record['source']['run_id'],record['judge']['model'],record['judge']['model_digest'],record['summary']['verdict'],record['source_sha256'])!=tuple(row[4:])):
            raise ValidationError('PostgreSQL judge evidence projection differs from original bytes')
        captures=connection.execute('SELECT response_id,case_id,orientation FROM llmregression.judge_capture_ids WHERE review_id=%s',(identifier,)).fetchall()
        if set(captures)!={(o['response_id'],o['case_id'],o['orientation']) for o in record['observations']}:
            raise ValidationError('Judge response identity projection differs')
    if source_evidence_digest(source_view(store.read_run(record['source']['run_id']),len(record['source']['cases'])))!=source_evidence_digest(record['source']):
        raise ValidationError('Judge source comparison identity differs')
    if record['version']==2:
        from .model_roles import validate_independence
        validate_independence(record,store.read_run(record['source']['run_id']))
    return record


def list_reviews(store):
    with store.connection() as connection:
        identifiers=[r[0] for r in connection.execute('SELECT review_id FROM llmregression.judge_reviews ORDER BY created_at DESC LIMIT 100')]
    # Each summary is derived from verified exact evidence, not trusted scalar rows.
    return [review_summary(read_review(store,identifier)) for identifier in identifiers]


def verify_reviews(store,run_id=None):
    with store.connection() as connection:
        query='SELECT review_id FROM llmregression.judge_reviews'
        identifiers=[r[0] for r in connection.execute(query+' WHERE run_id=%s' if run_id else query,(run_id,) if run_id else ())]
    records=[read_review(store,identifier) for identifier in identifiers]
    return dict(judge_reviews=len(records),judge_observations=sum(len(r['observations']) for r in records))


def review_summary(record):
    return dict(independence_status='dedicated_family_calibration_pending' if record['version']==2 else 'legacy_exploratory',
                cohort_sha256=record.get('independence',{}).get('cohort_sha256'),
                policy_sha256=record.get('independence',{}).get('policy_sha256'),
                id=record['id'],source_run=record['source']['run_id'],slot=record['source']['slot'],judge_model=record['judge']['model'],
                case_count=len(record['source']['cases']),finished_at_utc=record['finished_at_utc'],
                verdict=record['summary']['verdict'],summary=record['summary'],release_gate_enabled=False,
                self_judging=record['judge']['model'] in record['source']['generator_models'])
