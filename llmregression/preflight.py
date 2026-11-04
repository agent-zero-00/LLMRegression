"""Read-only readiness checks. Never generate, migrate, rotate or deploy implicitly."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

from .data import ValidationError
from .io_utils import atomic_text
from .logging_utils import configure_logging, get_logger
from .qa import source_snapshot, read_report
from .settings import operations, generation_options
from .environment import setting

ROOT = Path(__file__).resolve().parents[1]
logger = get_logger(__name__)


def inspect(target='local'):
    if target not in ('local', 'render'):
        raise ValidationError('Unsupported deployment target')
    checks = []

    def add(name, passed, detail):
        checks.append(dict(name=name, status='passed' if passed else 'blocked', detail=detail))

    operations()
    generation_options()
    add('configuration', True, 'Operational/scientific configuration validated; secret values omitted')
    add('migration_credentials_absent_from_runtime', not (setting('MIGRATION_DATABASE_URL') or setting('MIGRATION_DATABASE_PASSWORD')),
        'Runtime must not receive operator migration credentials; use the separate protected operator tool')
    dependencies = subprocess.run([sys.executable, '-m', 'pip', 'check'], cwd=ROOT,
                                   capture_output=True, timeout=30)
    add('installed_dependencies', dependencies.returncode == 0, 'Actual pip check; package diagnostics omitted')
    snapshot = source_snapshot()
    for profile in ('source_and_genuine_evidence', 'isolated_integration'):
        matching = []
        for path in (ROOT/'results/software_qa').glob('qa_*.json'):
            try:
                report = read_report(path)
            except (ValidationError, OSError, KeyError, TypeError):
                continue
            if report.get('profile') == profile and report['source_snapshot']['sha256'] == snapshot['sha256']:
                matching.append((report['finished_at_utc'], path.name, report))
        latest = max(matching, key=lambda row: row[0]) if matching else None
        passed = bool(latest and latest[2]['successful'])
        add(profile, passed, dict(report=latest[1], counts=latest[2]['counts']) if latest else 'No current-source measured report')
    try:
        from .ollama_local import catalog
        from .model_roles import policy
        actual = catalog()
        roles = policy()
        pinned = all(actual['models'].get(item['tag'], {}).get('digest') == item['digest'] for item in roles['models'])
        runtime = json.loads((ROOT/'.ollama-runtime.json').read_text(encoding='utf-8-sig'))
        add('local_model_runtime_pins', pinned and actual['runtime_version'] == runtime['version'],
            'Installed catalog checked against declared model/runtime pins; no inference sent')
    except (ValidationError, OSError, KeyError, TypeError, ValueError):
        add('local_model_runtime_pins', False, 'Configured local runtime/catalog unavailable or invalid; no recovery/download attempted')
    try:
        from .postgres import configured_store, DatabaseError
        store = configured_store()
        if not store:
            raise ValidationError('PostgreSQL required')
        health = store.health()
        add('database_schema', True, health)
        with store.connection() as connection:
            unsafe = connection.execute("""SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls
                OR EXISTS(SELECT FROM pg_namespace WHERE nspname='llmregression' AND nspowner=pg_roles.oid)
                OR EXISTS(SELECT FROM pg_class WHERE relnamespace=to_regnamespace('llmregression') AND relowner=pg_roles.oid)
                OR EXISTS(SELECT FROM pg_auth_members WHERE member=pg_roles.oid)
                FROM pg_roles WHERE rolname=current_user""").fetchone()[0]
        add('runtime_database_least_privilege', not unsafe,
            'Runtime must not own evidence/schema, have administrative flags or inherit another role; no role changes made')
    except (DatabaseError, ValidationError):
        add('database_schema', False, 'Database/schema unavailable; credentials and driver output omitted')
    if target == 'render':
        add('hosted_security_and_worker', False,
            'Render connection and authenticated outbound laptop-worker deployment have not been verified. Loopback dashboard must not be publicly exposed.')
        add('durable_hosted_operations', False,
            'Free Render service files are ephemeral and free Postgres expires after30days. Recovery/retention and hosted acceptance require real evidence.')
    return dict(target=target, checked_at_utc=datetime.now(timezone.utc).isoformat(),
                ready=all(row['status'] == 'passed' for row in checks), checks=checks,
                source_sha256=snapshot['sha256'], model_requests=0,
                scope='Engineering readiness only; model quality and human judge calibration are separate, unestablished release criteria')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', choices=('local', 'render'), default='local')
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    configure_logging('WARNING')
    try:
        report = inspect(args.target)
        text = json.dumps(report, indent=2, sort_keys=True)+'\n'
        if args.out: atomic_text(args.out, text)
        print(text, end='')
        return 0 if report['ready'] else 2
    except (ValidationError, OSError, ValueError, subprocess.TimeoutExpired):
        logger.error('Preflight could not complete; inspect configuration and local services privately')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
