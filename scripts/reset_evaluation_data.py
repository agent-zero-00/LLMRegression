"""Explicit administrative reset of this project's evaluation records only.

Dry run by default. Requires an exact database name/run count and an external
archive directory. Retains schema, migrations, constraints, triggers and cache.
"""
from __future__ import annotations
import argparse,hashlib,json,subprocess,sys
from datetime import datetime,timezone
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from psycopg import sql
from llmregression.postgres import ROOT,configured_store,DatabaseError
from llmregression.data import ValidationError
from llmregression.io_utils import atomic_text
from llmregression.logging_utils import configure_logging,get_logger

logger=get_logger(__name__)
TABLES=('runs','cases','responses','artifacts','capture_ids','evaluations','attempts','judge_reviews','judge_capture_ids')

def reject_active_judge():
    from llmregression.judge_jobs import execution_active
    if any(execution_active(folder) for folder in (ROOT/'results/judge_runs').glob('judge_*')):
        raise ValidationError('A local judge execution is active; finish or cancel it before administrative reset')

def counts(connection):
    return {name:connection.execute(sql.SQL('SELECT count(*) FROM {}').format(sql.Identifier('llmregression',name))).fetchone()[0] for name in TABLES}

def triggers(connection):
    return connection.execute("SELECT c.relname,t.tgname,t.tgenabled FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='llmregression' AND NOT t.tgisinternal ORDER BY c.relname,t.tgname").fetchall()

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute',action='store_true')
    parser.add_argument('--expected-database',required=True)
    parser.add_argument('--expected-host',choices=('127.0.0.1','localhost'),default='127.0.0.1')
    parser.add_argument('--expected-port',type=int,default=5433)
    parser.add_argument('--expected-runs',type=int,required=True)
    parser.add_argument('--archive-root',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args();configure_logging('INFO')
    store=configured_store()
    if not store:raise ValidationError('A configured PostgreSQL database is required')
    health=store.health()
    reject_active_judge()
    task_root=ROOT.resolve();archive_root=args.archive_root.resolve()
    if archive_root==task_root or task_root in archive_root.parents:
        raise ValidationError('Archive must be outside the project and its active import paths')
    stamp=datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    archive=archive_root/stamp
    if archive.exists():raise ValidationError('Reset archive must be a new directory')
    report={'started_at_utc':datetime.now(timezone.utc).isoformat(),'executed':False,'schema_version':health['schema_version'],'state':'preflight','archive':str(archive),'moves':[]}
    def save():atomic_text(args.out,json.dumps(report,indent=2,sort_keys=True)+'\n')
    with store.connection() as connection:
        if connection.info.host!=args.expected_host or connection.info.port!=args.expected_port:
            raise ValidationError('Connection differs from the explicitly expected local host/port')
        report.update(host=connection.info.host,port=connection.info.port)
        database=connection.execute('SELECT current_database()').fetchone()[0]
        if database!=args.expected_database:raise ValidationError('Connected database differs from the explicitly expected target')
        report['database']=database;report['before']=counts(connection)
        if report['before']['runs']!=args.expected_runs:raise ValidationError('Run count changed; inspect before resetting')
        if connection.execute("SELECT count(*) FROM llmregression.attempts WHERE status='running'").fetchone()[0]:
            raise ValidationError('An evaluation is running; wait or cancel before reset')
        actual={r[0] for r in connection.execute("SELECT tablename FROM pg_tables WHERE schemaname='llmregression'")}
        if actual!=set(TABLES)|{'schema_migrations'}:raise ValidationError('Unexpected schema tables; review the reset allowlist')
        for name in TABLES:
            if not connection.execute('SELECT has_table_privilege(current_user,%s,\'TRUNCATE\')',('llmregression.'+name,)).fetchone()[0]:
                raise ValidationError('Administrative TRUNCATE privilege is required; no privilege was changed')
    save()
    if not args.execute:
        print(json.dumps(report));return 0
    archive.mkdir(parents=True)
    try:
        with store.connection() as connection:
            connection.execute("SET LOCAL lock_timeout='5s'")
            connection.execute('SELECT pg_advisory_xact_lock(73013001)')
            connection.execute('SELECT pg_advisory_xact_lock(73013002)')
            connection.execute('SELECT pg_advisory_xact_lock(73013003)')
            reject_active_judge()
            names=sql.SQL(',').join(sql.Identifier('llmregression',name) for name in TABLES)
            connection.execute(sql.SQL('LOCK TABLE {} IN SHARE MODE').format(names))
            if counts(connection)!=report['before'] or connection.execute("SELECT count(*) FROM llmregression.attempts WHERE status='running'").fetchone()[0]:
                raise ValidationError('Evaluation data changed after preflight; reset aborted')
            # Scientific exposure survives row/file reset. Include SQL-backed suites
            # even when their local run directory has been removed.
            from llmregression.exposure_history import preserve_exposures
            from llmregression.gsm8k import _manifest
            stored = [(bytes(content), checksum) for content, checksum in connection.execute(
                "SELECT content,sha256 FROM llmregression.artifacts WHERE name='suite.json'")]
            report['source_exposures'] = preserve_exposures(_manifest(ROOT/'data/gsm8k_manifest.json'),
                ROOT/'results/live_runs', stored_suites=stored)
            original_migrations=connection.execute('SELECT version,sha256 FROM llmregression.schema_migrations ORDER BY version').fetchall()
            original_triggers=triggers(connection)
            result=subprocess.run([sys.executable,str(ROOT/'scripts/backup_database.py'),'--out',str(archive/'database')],capture_output=True,text=True,timeout=90)
            if result.returncode:raise ValidationError('Private backup failed; reset aborted before changing data')
            backup_info=json.loads(result.stdout.strip().splitlines()[-1])
            dump=Path(backup_info['backup']).resolve()
            if archive not in dump.parents or hashlib.sha256(dump.read_bytes()).hexdigest()!=backup_info['sha256']:
                raise ValidationError('Private backup location/checksum failed verification')
            listing=subprocess.run([r'C:\Program Files\PostgreSQL\18\bin\pg_restore.exe','--list',str(dump)],capture_output=True,timeout=30)
            if listing.returncode or any(('TABLE DATA llmregression '+name).encode() not in listing.stdout for name in TABLES):
                raise ValidationError('Private backup catalog is unreadable or incomplete')
            report.update(backup=backup_info,backup_catalog_verified=True,state='backed_up');save()
            # Exact paths are resolved and checked before each directory rename.
            for source in (ROOT/'results',ROOT/'work/dashboard_logs'):
                source=source.resolve()
                if source not in ((task_root/'results').resolve(),(task_root/'work/dashboard_logs').resolve()):
                    raise ValidationError('Unexpected source directory')
                if task_root not in source.parents:raise ValidationError('Source escapes the intended project')
                destination=(archive/source.name).resolve()
                if destination.parent!=archive.resolve() or destination.exists():raise ValidationError('Unsafe or occupied archive destination')
                if source.exists():
                    hashes={p.relative_to(source).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in source.rglob('*') if p.is_file()}
                    source.rename(destination)
                    report['moves'].append(dict(source=str(source),destination=str(destination),file_sha256=hashes))
                    for relative,digest in hashes.items():
                        if hashlib.sha256((destination/relative).read_bytes()).hexdigest()!=digest:
                            raise ValidationError('Archived file hash differs; reset aborted')
                    save()
            (ROOT/'results/live_runs').mkdir(parents=True,exist_ok=True)
            (ROOT/'work/dashboard_logs').mkdir(parents=True,exist_ok=True)
            connection.execute(sql.SQL('LOCK TABLE {} IN ACCESS EXCLUSIVE MODE').format(names))
            truncate_names=sql.SQL(',').join(sql.SQL('ONLY {}').format(sql.Identifier('llmregression',name)) for name in TABLES)
            connection.execute(sql.SQL('TRUNCATE TABLE {} RESTRICT').format(truncate_names))
            report['after']=counts(connection)
            if any(report['after'].values()):raise ValidationError('Reset did not empty every evaluation table')
            if connection.execute('SELECT version,sha256 FROM llmregression.schema_migrations ORDER BY version').fetchall()!=original_migrations or triggers(connection)!=original_triggers:
                raise ValidationError('Schema migration history or integrity triggers changed')
            report.update(schema_preserved=True,triggers_preserved=True,state='committing');save()
        report.update(executed=True,state='committed',finished_at_utc=datetime.now(timezone.utc).isoformat());save()
        logger.info('Evaluation reset committed database=%s prior_runs=%d current_runs=0; schema/triggers retained',database,args.expected_runs)
        print(json.dumps({k:v for k,v in report.items() if k!='moves'}));return 0
    except Exception as error:
        report.update(state='reset_failed_review_required',error_type=type(error).__name__)
        save()
        logger.error('Reset stopped; backup/archive retained for review. Error type=%s',type(error).__name__)
        raise

if __name__=='__main__':
    try:raise SystemExit(main())
    except (ValidationError,DatabaseError) as error:
        logger.error('%s',error);raise SystemExit(2) from None
