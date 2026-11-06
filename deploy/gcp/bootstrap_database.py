"""Linux operator bootstrap: peer-authenticated migrations, restricted runtime.

Use --initialize once on the new VM. Existing managed databases/roles/configs
are refused. No password is printed or placed in command arguments. A private
pending file retains the generated secret if a partial setup needs investigation.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys

APP = Path('/opt/llmregression/app')
PYTHON = '/opt/llmregression/venv/bin/python'
SCRIPT = APP/'deploy/gcp/bootstrap_database.py'
PRIVATE = Path('/etc/llmregression')
DATABASE = 'llmregression'
OWNER = 'llmregression_app'
RUNTIME = 'llmregression_runtime'
ADMIN_DSN = 'host=/var/run/postgresql port=5432 user=postgres dbname='
RUNTIME_DSN = 'postgresql://llmregression_runtime@127.0.0.1:5432/llmregression'
IMPORT_ROOT = Path(__file__).resolve().parents[2]
if not (IMPORT_ROOT/'llmregression').is_dir():
    IMPORT_ROOT = APP
sys.path.insert(0, str(IMPORT_ROOT))
from llmregression.logging_utils import configure_logging, get_logger

logger = get_logger('llmregression.gcp.bootstrap_database')


def private_write(path, text, mode, gid=0):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        os.fchown(output.fileno(), 0, gid)
        output.write(text)
        output.flush()
        os.fsync(output.fileno())
        os.fchmod(output.fileno(), mode)
        os.fsync(output.fileno())
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def owner_store():
    from psycopg import sql
    from llmregression.postgres import PostgresStore

    class OwnerStore(PostgresStore):
        @contextmanager
        def connection(self):
            with super().connection() as connection:
                connection.execute(sql.SQL('SET ROLE {}').format(sql.Identifier(OWNER)))
                if connection.execute('SELECT current_user').fetchone()[0] != OWNER:
                    raise ValueError('Migration session did not assume the declared owner')
                yield connection

    return OwnerStore(ADMIN_DSN + DATABASE)


def admin_probe():
    import psycopg
    with psycopg.connect(ADMIN_DSN+'postgres', autocommit=True, connect_timeout=5) as connection:
        actor, version, port, listen = connection.execute(
            "SELECT current_user,current_setting('server_version_num')::int,"
            "current_setting('port')::int,current_setting('listen_addresses')").fetchone()
        if actor != 'postgres' or version//10000 != 18 or port != 5432 or listen != 'localhost':
            raise ValueError('Unexpected administrator/server/listening configuration')
        roles = connection.execute('SELECT rolname FROM pg_roles WHERE rolname IN (%s,%s)', (OWNER,RUNTIME)).fetchall()
        exists = connection.execute('SELECT EXISTS(SELECT FROM pg_database WHERE datname=%s)', (DATABASE,)).fetchone()[0]
        return {'server_version_num': version, 'database_exists': exists,
                'managed_roles_present': [row[0] for row in roles]}


def migrate_and_grant():
    import psycopg
    from psycopg import sql
    store = owner_store()
    store.initialize()  # Original checksummed migration pipeline, not a second schema implementation.
    with psycopg.connect(ADMIN_DSN+DATABASE, autocommit=True, connect_timeout=5) as connection:
        connection.execute((APP/'config/runtime_grants.sql').read_text(encoding='utf-8'))
        with connection.transaction():
            connection.execute(sql.SQL('REVOKE ALL ON DATABASE {} FROM PUBLIC').format(sql.Identifier(DATABASE)))
            connection.execute(sql.SQL('GRANT CONNECT ON DATABASE {} TO {}, {}').format(
                sql.Identifier(DATABASE), sql.Identifier(OWNER), sql.Identifier(RUNTIME)))
            connection.execute('REVOKE ALL ON SCHEMA public FROM PUBLIC')
        db_owner = connection.execute('SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=%s', (DATABASE,)).fetchone()[0]
        schema_owner = connection.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname='llmregression'").fetchone()[0]
        relation_owners = connection.execute("SELECT DISTINCT pg_get_userbyid(relowner) FROM pg_class WHERE relnamespace=to_regnamespace('llmregression')").fetchall()
        function_owners = connection.execute("SELECT DISTINCT pg_get_userbyid(proowner) FROM pg_proc WHERE pronamespace=to_regnamespace('llmregression')").fetchall()
        owner_login = connection.execute('SELECT rolcanlogin FROM pg_roles WHERE rolname=%s', (OWNER,)).fetchone()[0]
        if (db_owner != OWNER or schema_owner != OWNER or owner_login
                or any(row[0] != OWNER for row in relation_owners + function_owners)):
            raise ValueError('Migration/evidence ownership or NOLOGIN policy differs')
    return {'database_owner': db_owner, 'schema_owner': schema_owner,
            'owner_can_login': owner_login, 'health': store.health()}


def peer_action(mode, payload):
    import pwd
    import psycopg
    from psycopg import sql
    if os.geteuid() != pwd.getpwnam('postgres').pw_uid:
        raise ValueError('Peer mode requires the actual PostgreSQL OS account')
    if mode == 'probe':
        return admin_probe()
    if mode == 'migrate':
        return migrate_and_grant()
    password = payload.get('runtime_password')
    if not isinstance(password, str) or not re.fullmatch(r'[A-Za-z0-9_-]{40,80}', password):
        raise ValueError('Invalid private runtime secret input')
    probe = admin_probe()
    if probe['database_exists'] or probe['managed_roles_present']:
        raise ValueError('Managed database/roles already exist; existing objects were preserved')
    with psycopg.connect(ADMIN_DSN+'postgres', autocommit=True, connect_timeout=5) as connection:
        verifier = connection.pgconn.encrypt_password(password.encode(), RUNTIME.encode(), b'scram-sha-256').decode()
        if not verifier.startswith('SCRAM-SHA-256$'):
            raise ValueError('libpq did not return the required SCRAM verifier')
        with connection.transaction():
            connection.execute(sql.SQL('CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS').format(sql.Identifier(OWNER)))
            connection.execute(sql.SQL('CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}').format(sql.Identifier(RUNTIME),sql.Literal(verifier)))
        connection.execute(sql.SQL("CREATE DATABASE {} OWNER {} ENCODING 'UTF8'").format(sql.Identifier(DATABASE),sql.Identifier(OWNER)))
    return migrate_and_grant()


def run_child(mode, payload=None):
    account = 'llmregression' if mode == 'runtime' else 'postgres'
    arguments = ['--verify-runtime'] if mode == 'runtime' else ['--peer',mode]
    home = '/var/lib/llmregression' if mode == 'runtime' else '/var/lib/postgresql'
    env = {'PATH':'/usr/sbin:/usr/bin:/sbin:/bin', 'HOME':home,
           'LANG':'C.UTF-8', 'PYTHONUNBUFFERED':'1', 'PYTHONNOUSERSITE':'1'}
    child = subprocess.Popen(['/usr/sbin/runuser','-u',account,'--',PYTHON,str(SCRIPT),*arguments],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, cwd=APP, env=env, start_new_session=True)
    try:
        output, diagnostic = child.communicate(json.dumps(payload or {}), timeout=120)
    except subprocess.TimeoutExpired:
        # Only this invocation's dedicated child process group, never the DB service.
        os.killpg(child.pid, signal.SIGTERM)
        try:
            child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.communicate(timeout=5)
        raise ValueError('Owned peer stage exceeded its deadline; private state preserved') from None
    # Peer mode below emits only controlled/sanitized diagnostics, never SQL or payloads.
    if diagnostic:
        sys.stderr.write(diagnostic)
    if child.returncode:
        raise ValueError(f'PostgreSQL peer stage {mode} failed; private pending state was preserved')
    return json.loads(output)


def runtime_permissions():
    from llmregression.postgres import configured_store
    store = configured_store()
    if store is None:
        raise ValueError('Runtime database configuration was not loaded')
    health = store.health()
    with store.connection() as connection:
        actor, administrative, membership, db_create, schema_create, public_create = connection.execute(
            "SELECT current_user,rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls OR rolinherit,"
            "EXISTS(SELECT FROM pg_auth_members WHERE member=pg_roles.oid),"
            "has_database_privilege(current_user,current_database(),'CREATE'),"
            "has_schema_privilege(current_user,'llmregression','CREATE'),"
            "has_schema_privilege(current_user,'public','CREATE') FROM pg_roles WHERE rolname=current_user").fetchone()
        protected = ('runs','cases','responses','artifacts','capture_ids','evaluations',
                     'judge_reviews','judge_capture_ids','schema_migrations')
        immutable = all(not any(connection.execute(
            "SELECT has_table_privilege(current_user,%s,'UPDATE'),has_table_privilege(current_user,%s,'DELETE')",
            (f'llmregression.{table}',f'llmregression.{table}')).fetchone()) for table in protected)
        migrations_insert = connection.execute("SELECT has_table_privilege(current_user,'llmregression.schema_migrations','INSERT')").fetchone()[0]
        attempts_update = connection.execute("SELECT has_table_privilege(current_user,'llmregression.attempts','UPDATE')").fetchone()[0]
    checks = {'runtime_login_verified': actor == RUNTIME,
              'runtime_not_administrative': not administrative,
              'runtime_has_no_memberships': not membership,
              'runtime_cannot_create_objects': not (db_create or schema_create or public_create),
              'runtime_cannot_update_delete_evidence': immutable,
              'runtime_cannot_insert_migrations': not migrations_insert,
              'runtime_can_update_attempt_progress': attempts_update}
    if not all(checks.values()):
        raise ValueError('Actual runtime privileges differ from the restricted policy')
    return {'health':health,'permission_checks':checks}


def verify_runtime():
    import pwd
    account = pwd.getpwnam('llmregression')
    if os.geteuid() != account.pw_uid or os.geteuid() == 0:
        raise ValueError('Runtime verification requires the actual non-root application account')
    path = PRIVATE/'runtime.env'
    info = path.stat()
    if info.st_uid != 0 or info.st_gid != account.pw_gid or stat.S_IMODE(info.st_mode) != 0o640:
        raise ValueError('Private runtime credential-file ownership/mode differs')
    values = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        key, value = line.split('=',1)
        if key in values:
            raise ValueError('Duplicate runtime configuration key')
        values[key] = value
    if (set(values) != {'DATABASE_URL','DATABASE_PASSWORD','OLLAMA_BASE_URL'}
            or values['DATABASE_URL'] != RUNTIME_DSN
            or values['OLLAMA_BASE_URL'] != 'http://127.0.0.1:11434'
            or not re.fullmatch(r'[A-Za-z0-9_-]{40,80}',values['DATABASE_PASSWORD'])):
        raise ValueError('Runtime file fields or endpoint differ from the declared local configuration')
    os.environ.update(values)
    report = runtime_permissions()
    report['runtime_os_user_verified'] = True
    report['migration_credentials_in_runtime'] = any(key.startswith('MIGRATION_DATABASE_') for key in os.environ)
    if report['migration_credentials_in_runtime']:
        raise ValueError('Operator migration configuration leaked into runtime')
    return report


def initialize():
    import pwd
    if os.geteuid() != 0:
        raise ValueError('Initialization requires the SSH operator via sudo')
    if not (APP/'config/runtime_grants.sql').is_file() or not Path(PYTHON).is_file():
        raise ValueError('Verified application layout/virtualenv are required first')
    if PRIVATE.exists():
        raise ValueError('Private database configuration already exists; inspect it instead of reinitializing')
    runtime_account = pwd.getpwnam('llmregression')
    if runtime_account.pw_uid == 0:
        raise ValueError('Runtime OS account must not be root')
    source = Path(__file__).resolve()
    if source != SCRIPT:
        if SCRIPT.exists():
            raise ValueError('Installed database operator helper already exists; inspect before changing it')
        shutil.copyfile(source, SCRIPT)
        SCRIPT.chmod(0o644)
    probe = run_child('probe')
    if probe['database_exists'] or probe['managed_roles_present']:
        raise ValueError('Managed database/roles already exist; no existing objects changed')
    PRIVATE.mkdir(mode=0o750)
    os.chown(PRIVATE, 0, runtime_account.pw_gid)
    PRIVATE.chmod(0o750)
    password = secrets.token_urlsafe(32)
    pending = PRIVATE/'bootstrap.pending.json'
    private_write(pending, json.dumps({'version':1,'runtime_password':password})+'\n', 0o600)
    logger.info('Initializing fresh cloud database with a NOLOGIN owner and separate restricted runtime')
    owner = run_child('initialize', {'runtime_password':password})
    env_text = ('DATABASE_URL='+RUNTIME_DSN+'\nDATABASE_PASSWORD='+password+'\n'
                'OLLAMA_BASE_URL=http://127.0.0.1:11434\n')
    env_path = PRIVATE/'runtime.env'
    private_write(env_path, env_text, 0o640, runtime_account.pw_gid)
    info = env_path.stat()
    if stat.S_IMODE(info.st_mode) != 0o640 or info.st_uid != 0 or info.st_gid != runtime_account.pw_gid:
        raise ValueError('Runtime credential-file permission verification failed')
    observed = run_child('runtime')
    report = {'owner':owner, **observed, 'credential_file':'/etc/llmregression/runtime.env',
              'credential_mode':'0640 root:llmregression',
              'operator_migrations':'Linux postgres peer account with explicit SET ROLE; owner has no login/password',
              'model_requests':0}
    private_write(PRIVATE/'bootstrap_receipt.json', json.dumps(report,indent=2)+'\n', 0o600)
    pending.unlink()  # Only this invocation's freshly created private journal.
    logger.info('Schema and actual runtime grants verified; private credential values omitted')
    print(json.dumps(report,indent=2))


def main():
    configure_logging('INFO')
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--initialize', action='store_true')
    mode.add_argument('--verify-runtime', action='store_true', help='Read-only check as the actual application account')
    mode.add_argument('--peer', choices=('probe','initialize','migrate'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != 'linux':
        parser.exit(2, 'Linux-only operator tool; no database operation attempted.\n')
    try:
        if args.peer:
            payload = json.loads(sys.stdin.read(4097))
            if not isinstance(payload, dict):
                raise ValueError('Private operator input must be an object')
            print(json.dumps(peer_action(args.peer,payload)))
        elif args.verify_runtime:
            print(json.dumps(verify_runtime()))
        else:
            initialize()
        return 0
    except Exception as exc:
        # Never emit driver SQL/connection text, subprocess payloads or a traceback
        # whose locals could contain the generated secret/verifier.
        from llmregression.postgres import DatabaseError
        detail = str(exc) if type(exc) is ValueError or isinstance(exc, DatabaseError) else type(exc).__name__
        sqlstate = getattr(exc, 'sqlstate', None)
        if isinstance(sqlstate, str) and re.fullmatch(r'[0-9A-Z]{5}', sqlstate):
            detail += ' SQLSTATE=' + sqlstate
        logger.error('Database operator stage failed: %s; inspect protected state before retrying', detail)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
