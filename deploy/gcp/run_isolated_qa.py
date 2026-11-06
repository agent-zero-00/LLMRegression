"""Explicit disposable PostgreSQL QA on the prepared Linux host; zero inference."""
from __future__ import annotations
import argparse
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import uuid
from urllib.request import build_opener,ProxyHandler

APP=Path('/opt/llmregression/app')
PYTHON='/opt/llmregression/venv/bin/python'
SCRIPT=APP/'deploy/gcp/run_isolated_qa.py'
PRIMARY='llmregression'
ADMIN='host=/var/run/postgresql port=5432 user=postgres dbname='


def require(value,message):
    if not value:raise ValueError(message)


def validate_names(value):
    require(set(value)=={'database','role','password','report'},'Unexpected private QA fields')
    database,role=value['database'],value['role']
    require(re.fullmatch(r'llmregression_qa_[0-9a-f]{16}',database),'Invalid disposable QA database name')
    require(role=='llmreg_qa_'+database.removeprefix('llmregression_qa_'),'QA role/database identity differs')
    require(re.fullmatch(r'[A-Za-z0-9_-]{40,80}',value['password']),'Invalid private QA secret')
    report=Path(value['report'])
    require(report.parent==Path('/var/lib/llmregression/work/gcp_verify') and report.name==database+'.json','Invalid private QA report path')


def peer(mode,value):
    import pwd
    require(os.geteuid()==pwd.getpwnam('postgres').pw_uid,'Peer administration requires the actual postgres OS account')
    import psycopg
    from psycopg import sql
    if mode=='snapshot':
        with psycopg.connect(ADMIN+PRIMARY,connect_timeout=5) as c:
            require(c.execute('SELECT current_database(),current_user').fetchone()==(PRIMARY,'postgres'),'Unexpected primary snapshot connection')
            tables=[row[0] for row in c.execute("SELECT tablename FROM pg_tables WHERE schemaname='llmregression' ORDER BY tablename")]
            result={}
            for name in tables:
                rows=c.execute(sql.SQL('SELECT to_jsonb(t) FROM {}.{} t ORDER BY to_jsonb(t)::text').format(sql.Identifier('llmregression'),sql.Identifier(name))).fetchall()
                result[name]=dict(rows=len(rows),sha256=hashlib.sha256(json.dumps(rows,sort_keys=True,separators=(',',':')).encode()).hexdigest())
            ids=[row[0] for row in c.execute('SELECT run_id FROM llmregression.runs ORDER BY run_id')]
        return dict(tables=result,run_ids=ids)
    validate_names(value)
    database,role=value['database'],value['role']
    with psycopg.connect(ADMIN+'postgres',autocommit=True,connect_timeout=5) as c:
        if mode=='setup':
            require(not c.execute('SELECT EXISTS(SELECT FROM pg_database WHERE datname=%s)',(database,)).fetchone()[0],'QA database already exists; never reuse')
            require(not c.execute('SELECT EXISTS(SELECT FROM pg_roles WHERE rolname=%s)',(role,)).fetchone()[0],'QA role already exists; never reuse')
            verifier=c.pgconn.encrypt_password(value['password'].encode(),role.encode(),b'scram-sha-256').decode()
            created_role=False
            created_database=False
            try:
                c.execute(sql.SQL('CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 30 PASSWORD {}').format(sql.Identifier(role),sql.Literal(verifier)))
                created_role=True
                c.execute(sql.SQL('CREATE DATABASE {} OWNER {} TEMPLATE template0').format(sql.Identifier(database),sql.Identifier(role)))
                created_database=True
                c.execute(sql.SQL('REVOKE ALL ON DATABASE {} FROM PUBLIC').format(sql.Identifier(database)))
                require(c.execute('SELECT has_database_privilege(%s,%s,%s)',(role,PRIMARY,'CONNECT')).fetchone()[0] is False,'QA role must not connect to primary')
            except BaseException:
                if created_role:c.execute(sql.SQL('ALTER ROLE {} NOLOGIN').format(sql.Identifier(role)))
                if created_database:c.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(database)))
                if created_role:c.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)))
                raise
            return dict(created=True,database=database,role=role,primary_connect=False,superuser=False)
        require(mode=='cleanup','Unexpected peer operation')
        owner=c.execute('SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=%s',(database,)).fetchone()
        exists=c.execute('SELECT EXISTS(SELECT FROM pg_roles WHERE rolname=%s)',(role,)).fetchone()[0]
        require(owner is None or owner==(role,),'Refuse cleanup of a database with another owner')
        if exists:
            c.execute(sql.SQL('ALTER ROLE {} NOLOGIN').format(sql.Identifier(role)))
        if owner:
            c.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(database)))
        if exists:c.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)))
        require(not c.execute('SELECT EXISTS(SELECT FROM pg_database WHERE datname=%s)',(database,)).fetchone()[0],'Disposable DB cleanup incomplete')
        require(not c.execute('SELECT EXISTS(SELECT FROM pg_roles WHERE rolname=%s)',(role,)).fetchone()[0],'Disposable role cleanup incomplete')
        return dict(disposable_database_removed=True,disposable_role_removed=True)


def worker(value):
    import pwd
    require(os.geteuid()==pwd.getpwnam('llmregression').pw_uid,'QA worker requires the actual app OS account')
    validate_names(value)
    database,role=value['database'],value['role']
    for key in tuple(os.environ):
        if ('DATABASE' in key or key.startswith(('PG','LLMREGRESSION_'))):os.environ.pop(key,None)
    os.environ.update(DATABASE_URL=f'postgresql://{role}@127.0.0.1:5432/{database}',DATABASE_PASSWORD=value['password'],
        MIGRATION_DATABASE_URL='',MIGRATION_DATABASE_PASSWORD='',LLMREGRESSION_ISOLATED_TESTS='1',
        LLMREGRESSION_DATABASE_TESTS='1',LLMREGRESSION_DATABASE_PROTOCOL_TESTS='1',PYTHONDONTWRITEBYTECODE='1')
    sys.path.insert(0,str(APP))
    from llmregression.qa import require_isolated_database,run_checks
    require(require_isolated_database(database)==database,'Target validation differs')
    from llmregression.postgres import configured_store
    with configured_store().connection() as c:
        require(c.execute('SELECT current_database(),current_user').fetchone()==(database,role),'Actual QA connection identity differs')
        attributes=c.execute('SELECT rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls FROM pg_roles WHERE rolname=current_user').fetchone()
        require(attributes==(False,False,False,False,False),'QA worker has administrative capabilities')
        require(c.execute('SELECT has_database_privilege(current_user,%s,%s)',(PRIMARY,'CONNECT')).fetchone()[0] is False,'QA worker can connect to primary')
        require(c.execute('SELECT count(*) FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=current_user)').fetchone()[0]==0,'QA role has unexpected memberships')
    return run_checks(Path(value['report']),isolated_database=database)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--execute',action='store_true')
    mode.add_argument('--peer',choices=('setup','cleanup','snapshot'))
    mode.add_argument('--worker',action='store_true')
    args=parser.parse_args()
    require(sys.platform=='linux','Use only the prepared Linux host')
    if args.peer:
        result=peer(args.peer,json.load(sys.stdin));print(json.dumps(result));return 0
    if args.worker:return worker(json.load(sys.stdin))
    require(os.geteuid()==0,'Explicit isolated QA orchestration requires sudo')
    require(Path(__file__).resolve()==SCRIPT,'Install the reviewed helper at its protected app path first')
    payload=lambda value:json.dumps(value)
    environment={key:value for key,value in os.environ.items() if key in ('PATH','LANG','LC_ALL','TZ','SYSTEMROOT')}
    environment['PYTHONDONTWRITEBYTECODE']='1'
    def admin(action,value):
        result=subprocess.run(['runuser','-u','postgres','--',PYTHON,str(SCRIPT),'--peer',action],
            input=payload(value),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env=environment,cwd=APP,timeout=35)
        require(result.returncode==0,'Peer '+action+' did not complete; no private child output was printed')
        return json.loads(result.stdout)
    with build_opener(ProxyHandler({})).open('http://127.0.0.1:8766/api/state',timeout=30) as response:current=json.load(response)
    require(current['storage']['connected'] and current['storage']['run_count']==2,'Expected the two verified primary comparisons')
    require(not any(row['status']=='running' for row in current['jobs'].values()),'Do not run isolated QA while original generation is active')
    with build_opener(ProxyHandler({})).open('http://127.0.0.1:8766/api/judge',timeout=30) as response:judges=json.load(response)
    require(not any(row['status'] in ('preparing','queued','running') for row in judges['jobs']),'Wait for original judging to stop')
    before=admin('snapshot',{})
    require(len(before['run_ids'])==2,'Unexpected primary evidence count')
    paths=[]
    for identifier in before['run_ids']:
        require(re.fullmatch(r'[A-Za-z0-9_-]{1,100}',identifier),'Invalid primary run identifier')
        paths.extend(p for p in (APP/'results/live_runs'/identifier).rglob('*') if p.is_file() and not p.name.endswith('.lock'))
    paths.extend(p for p in (APP/'results/judge_runs').rglob('*') if p.is_file() and not p.name.endswith('.lock'))
    file_hashes={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    identity=uuid.uuid4().hex[:16]
    database='llmregression_qa_'+identity
    value=dict(database=database,role='llmreg_qa_'+identity,password=secrets.token_urlsafe(40),
               report='/var/lib/llmregression/work/gcp_verify/'+database+'.json')
    validate_names(value)
    backup=Path('/var/cache/llmregression')/database
    backup.mkdir(mode=0o700)
    result=dict(kind='isolated_linux_database_qa',started_at_utc=datetime.now(timezone.utc).isoformat(),
                database=database,role=value['role'],model_requests=0,successful=False,
                primary_snapshot_before=before,report=value['report'],diagnostic_log=str(backup/'actual_tests.log'))
    qa_exit=None
    try:
        result['setup']=admin('setup',value)
        with (backup/'actual_tests.log').open('x',encoding='utf-8') as log:
            os.chmod(backup/'actual_tests.log',0o600)
            process=subprocess.Popen(['runuser','-u','llmregression','--',PYTHON,str(SCRIPT),'--worker'],
                stdin=subprocess.PIPE,stdout=log,stderr=subprocess.STDOUT,text=True,env=environment,cwd=APP,start_new_session=True)
            try:
                process.communicate(payload(value),timeout=300)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid,signal.SIGTERM)
                try:process.wait(timeout=10)
                except subprocess.TimeoutExpired:os.killpg(process.pid,signal.SIGKILL);process.wait(timeout=10)
                raise TimeoutError('Owned disposable QA process group exceeded300seconds')
            qa_exit=process.returncode
        result['qa_exit_code']=qa_exit
        report_path=Path(value['report'])
        if report_path.exists():
            sys.path.insert(0,str(APP))
            from llmregression.qa import read_report
            report=read_report(report_path)
            result['qa']={key:report[key] for key in ('profile','status','successful','tests_run','counts','model_requests','source_unchanged_during_run')}
            result['failed_checks']=[row for row in report['checks'] if row['status'] in ('failed','error')]
        require(qa_exit==0,'Isolated QA reported failure; inspect its retained private report/log')
        require(result.get('qa',{}).get('successful') and result['qa']['model_requests']==0,'QA report did not establish successful zero-inference verification')
        result['successful']=True
    except Exception as error:
        result['error_type']=type(error).__name__;result['error']=str(error)
    finally:
        try:
            if result.get('setup',{}).get('created'):result['cleanup']=admin('cleanup',value)
            else:result['cleanup']=dict(no_successful_setup=True,preexisting_resources_not_touched=True)
        except Exception as error:result['cleanup_error']=type(error).__name__;result['successful']=False
        try:
            after=admin('snapshot',{})
            result['primary_sql_unchanged']=before==after
            result['original_evidence_files_unchanged']=all(p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest()==file_hashes[str(p)] for p in paths)
            require(result['primary_sql_unchanged'] and result['original_evidence_files_unchanged'],'Original primary SQL or saved evidence changed during QA')
        except Exception as error:result['primary_check_error']=type(error).__name__;result['successful']=False
        result['finished_at_utc']=datetime.now(timezone.utc).isoformat()
        receipt=backup/'receipt.json'
        receipt.write_text(json.dumps(result,indent=2)+'\n');os.chmod(receipt,0o600)
        print(json.dumps(result,indent=2))
    return 0 if result['successful'] else 1


if __name__=='__main__':
    try:raise SystemExit(main())
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as error:
        print(f'Isolated QA stopped ({type(error).__name__}); no private credentials were printed. Preserve the operator receipt/log.',file=sys.stderr)
        raise SystemExit(2)
