"""Execute measured software checks; default mode sends no model/DB requests."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import unittest
import math
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .data import ValidationError, strict_json_loads
from .io_utils import atomic_text
from .logging_utils import configure_logging, get_logger

logger = get_logger(__name__)
ROOT = Path(__file__).resolve().parents[1]
FLAGS = ('LLMREGRESSION_DATABASE_TESTS', 'LLMREGRESSION_DATABASE_PROTOCOL_TESTS',
         'LLMREGRESSION_ISOLATED_TESTS', 'LLMREGRESSION_RUNTIME_TESTS')


def validate_isolated_target(dsn, name=None):
    """Reject URI overrides too: libpq query parameters can replace the hostname."""
    try:
        target = urlsplit(dsn)
        actual = target.path.removeprefix('/')
        valid = (target.scheme in ('postgresql', 'postgres') and target.hostname in ('127.0.0.1', 'localhost')
                 and (target.port is None or 1 <= target.port <= 65535)
                 and not target.query and not target.fragment and re.fullmatch(r'[a-z][a-z0-9_]*', actual)
                 and '_qa_' in actual and (name is None or actual == name))
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise ValidationError('Integration QA requires an exact loopback _qa_ database URI without query overrides; no connection made')
    return actual


def require_isolated_database(name=None):
    if os.environ.get('LLMREGRESSION_ISOLATED_TESTS') != '1':
        raise ValidationError('Integration QA requires explicit isolated opt-in; no connection made')
    target = os.environ.get('DATABASE_URL', '')
    result = validate_isolated_target(target, name)
    migration = os.environ.get('MIGRATION_DATABASE_URL', '')
    if migration and migration != target:
        raise ValidationError('Integration QA refuses different inherited migration credentials; no connection made')
    return result


def check_concerns(identifier):
    """Declared test inventory classification; not an inferred test verdict."""
    module = identifier.split('.')[0]
    primary = ('persistence' if module in ('test_database_protocol', 'test_postgres_evidence') or '.JudgeDatabaseTests.' in identifier
               else 'reliability' if module in ('test_live_recovery', 'test_outcomes', 'test_provider_failure_flow',
                                                'test_remediation_contracts', 'test_runtime_lifecycle', 'test_judge_dispatch','test_dashboard_observability')
               else 'security' if module in ('test_ollama_local','test_model_roles') else 'functional')
    concerns = [primary]
    if primary != 'security' and any(word in identifier for word in
        ('tampering', 'private_', 'cannot_select', 'remote_references', 'instructions_in_candidate',
         'immutable', 'corrupted', 'claim', 'checksum', 'model_role')):
        concerns.append('security')
    return concerns


def source_snapshot(root=ROOT):
    paths = []
    for folder in ('llmregression', 'tests', 'config', 'migrations', '.github', 'scripts', 'deploy'):
        paths.extend(p for p in (root / folder).rglob('*') if p.is_file()
                     and '__pycache__' not in p.parts and p.suffix in ('.py', '.js', '.cjs', '.css', '.html', '.sql', '.json', '.txt', '.yml', '.yaml', '.toml', '.ps1', '.sh', '.Modelfile'))
    paths.extend(root.glob('requirements*.txt'))
    paths.extend((root / 'data').glob('*manifest.json'))
    hashes = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}
    return dict(sha256=hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(), files=hashes)


def record_digest(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def read_report(path):
    envelope = strict_json_loads(path.read_text(encoding='utf-8'), 'software QA report')
    if not isinstance(envelope, dict) or not isinstance(envelope.get('record'), dict):
        raise ValidationError('Software QA report structure is invalid')
    record = envelope['record']
    if envelope.get('sha256') != record_digest(record):
        raise ValidationError('Software QA report checksum differs')
    if (record.get('kind') != 'software_qa' or not isinstance(record.get('checks'), list)
            or not isinstance(record.get('counts'), dict) or not isinstance(record.get('source_snapshot'), dict)
            or type(record.get('successful')) is not bool):
        raise ValidationError('Software QA record fields are invalid')
    outcomes = ('passed', 'failed', 'error', 'skipped')
    counts = {name: 0 for name in outcomes}
    for check in record['checks']:
        if (not isinstance(check, dict) or not isinstance(check.get('id'), str)
                or check.get('status') not in outcomes
                or type(check.get('duration_seconds')) not in (int, float)
                or not math.isfinite(check['duration_seconds']) or check['duration_seconds'] < 0):
            raise ValidationError('Software QA check fields are invalid')
        counts[check['status']] += 1
    expected_status = ('passed_with_skips' if counts['skipped'] else 'passed') if record['successful'] else 'failed'
    if (record['counts'] != counts or record.get('status') != expected_status
            or not isinstance(record['source_snapshot'].get('sha256'), str)
            or not isinstance(record['source_snapshot'].get('files'), dict)
            or (record['successful'] and (counts['failed'] or counts['error']
                                         or record.get('source_unchanged_during_run') is not True))):
        raise ValidationError('Software QA summary disagrees with measured checks')
    files = record['source_snapshot']['files']
    if (not all(isinstance(name, str) and isinstance(digest, str)
                and re.fullmatch('[0-9a-f]{64}', digest) for name, digest in files.items())
            or record['source_snapshot']['sha256'] != hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()):
        raise ValidationError('Software QA source snapshot checksum differs')
    return record


def safe_reason(value):
    text = str(value).splitlines()[0][:500] if str(value) else ''
    text = re.sub(r'postgres(?:ql)?://\S+', '[private connection]', text, flags=re.I)
    return re.sub(r'(?:sk-[A-Za-z0-9_-]+|AIza[A-Za-z0-9_-]+|gsk_[A-Za-z0-9_-]+)', '[redacted]', text)


class MeasuredResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = []
        self.started = {}

    def startTest(self, test):
        self.started[test.id()] = time.perf_counter()
        super().startTest(test)

    def record(self, test, status, reason=None):
        finished = time.perf_counter()
        started = self.started.get(test.id())
        # unittest may skip a whole evidence class before startTest is called.
        # Such a skip has no individual test interval; report zero, not the
        # negative interval produced by evaluating a later fallback timestamp.
        duration = 0.0 if started is None else round(finished - started, 6)
        self.records.append(dict(id=test.id(), concerns=check_concerns(test.id()), status=status, reason=safe_reason(reason) if reason else None,
                                 duration_seconds=duration))

    def addSuccess(self, test):
        self.record(test, 'passed')
        super().addSuccess(test)

    def addSkip(self, test, reason):
        self.record(test, 'skipped', reason)
        super().addSkip(test, reason)

    def addFailure(self, test, err):
        self.record(test, 'failed', err[1])
        super().addFailure(test, err)

    def addError(self, test, err):
        self.record(test, 'error', err[1])
        super().addError(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.record(subtest, 'failed' if issubclass(err[0], test.failureException) else 'error', err[1])
        super().addSubTest(test, subtest, err)


def prepare_check_environment(isolated_database=None):
    # Test HTTP servers use the default local/operator profile. This is the QA
    # child process only; the live host retains its public admission policy.
    # Public boundary tests explicitly configure their own real public state.
    os.environ['LLMREGRESSION_PUBLIC_DEMO'] = '0'
    profile = 'source_and_genuine_evidence'
    if isolated_database is None:
        for name in FLAGS:
            os.environ.pop(name, None)
        # Explicit empty process settings also prevent private .env fallback.
        for name in ('DATABASE_URL', 'DATABASE_PASSWORD', 'MIGRATION_DATABASE_URL', 'MIGRATION_DATABASE_PASSWORD'):
            os.environ[name] = ''
    else:
        require_isolated_database(isolated_database)
        profile = 'isolated_integration'
    return profile


def run_checks(out, *, isolated_database=None):
    profile = prepare_check_environment(isolated_database)
    before = source_snapshot()
    started = datetime.now(timezone.utc).isoformat()
    suite = unittest.defaultTestLoader.discover(str(ROOT / 'tests'))
    result = unittest.TextTestRunner(verbosity=2, resultclass=MeasuredResult).run(suite)
    after = source_snapshot()
    counts = {name: sum(row['status'] == name for row in result.records) for name in ('passed', 'failed', 'error', 'skipped')}
    successful = result.wasSuccessful() and before == after
    status = ('passed_with_skips' if counts['skipped'] else 'passed') if successful else 'failed'
    record = dict(kind='software_qa', profile=profile, status=status, successful=successful,
                  started_at_utc=started, finished_at_utc=datetime.now(timezone.utc).isoformat(),
                  python=sys.version.split()[0], tests_run=result.testsRun, counts=counts,
                  checks=result.records, source_snapshot=before, source_unchanged_during_run=before == after,
                  model_requests=0, mocking_used=False,
                  enabled_integration_suites={name:os.environ.get(name)=='1' for name in FLAGS},
                  integration_scope='explicit disposable database' if isolated_database else 'Database/runtime opt-in suites disabled; skips are not passes')
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_text(out, json.dumps(dict(record=record, sha256=record_digest(record)), indent=2, sort_keys=True)+'\n')
    read_report(out)
    logger.info('Software QA finished profile=%s status=%s tests=%d output=%s', profile, status, result.testsRun, out)
    return 0 if successful else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--isolated-database', help='Explicit disposable _qa_ DB name; never accepted by browser controls')
    parser.add_argument('--log-level',choices=('DEBUG','INFO','WARNING','ERROR'),default='INFO')
    args = parser.parse_args()
    configure_logging(args.log_level)
    try:
        return run_checks(args.out, isolated_database=args.isolated_database)
    except (ValidationError, OSError, ValueError) as exc:
        logger.error('Software QA could not execute: %s', safe_reason(exc))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
