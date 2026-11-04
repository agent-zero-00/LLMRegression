"""Privately verify runtime login; keep operator DPAPI credentials outside runtime .env."""
import argparse
import getpass
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from psycopg.conninfo import conninfo_to_dict,make_conninfo
from llmregression.environment import setting
from llmregression.postgres import ROOT,PostgresStore
from llmregression.io_utils import atomic_text


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--migrator-config',type=Path,required=True,help='Operator-bound DPAPI file outside the project and OneDrive')
    args=parser.parse_args()
    path=ROOT/'.env'
    original=path.read_text(encoding='utf-8')
    if args.migrator_config.exists():
        from llmregression.private_migrations import load
        saved_owner=load(args.migrator_config)
        owner_url=saved_owner['MIGRATION_DATABASE_URL']
        owner_password=saved_owner['MIGRATION_DATABASE_PASSWORD']
    else:
        owner_url=setting('MIGRATION_DATABASE_URL',ROOT) or setting('DATABASE_URL',ROOT)
        owner_password=setting('MIGRATION_DATABASE_PASSWORD',ROOT) or setting('DATABASE_PASSWORD',ROOT)
    options=conninfo_to_dict(owner_url)
    if options.get('user')=='llmregression_runtime':
        raise RuntimeError('The original owner/migrator URL must be configured before changing settings')
    owner_password=owner_password or options.pop('password','')
    options.pop('password',None)
    owner_url=make_conninfo(**options)
    password=getpass.getpass('Private runtime password for llmregression_runtime: ')
    repeated=getpass.getpass('Enter the same runtime password again: ')
    if not password or password!=repeated: raise RuntimeError('Passwords did not match; settings unchanged')
    runtime_url=make_conninfo(owner_url,user='llmregression_runtime')
    store=PostgresStore(runtime_url,password)
    health=store.health()
    with store.connection() as c:
        unsafe=c.execute("SELECT rolsuper OR rolcreatedb OR rolcreaterole FROM pg_roles WHERE rolname=current_user").fetchone()[0]
        owns=c.execute("SELECT EXISTS(SELECT FROM pg_class WHERE relowner=(SELECT oid FROM pg_roles WHERE rolname=current_user) AND relnamespace='llmregression'::regnamespace)").fetchone()[0]
    with store.connection() as c:
        additional_unsafe=c.execute("SELECT rolbypassrls OR EXISTS(SELECT FROM pg_auth_members WHERE member=pg_roles.oid) OR EXISTS(SELECT FROM pg_namespace WHERE nspowner=pg_roles.oid AND nspname='llmregression') FROM pg_roles WHERE rolname=current_user").fetchone()[0]
    if unsafe or owns or additional_unsafe: raise RuntimeError('Runtime role still has ownership, memberships or administrative privileges; settings unchanged')
    fields=dict(DATABASE_URL=runtime_url,DATABASE_PASSWORD=password)
    removed=set(fields)|{'MIGRATION_DATABASE_URL','MIGRATION_DATABASE_PASSWORD'}
    lines=[line for line in original.splitlines() if line.split('=',1)[0].strip() not in removed]
    for key,value in fields.items():
        if '\n' in value or '\r' in value: raise RuntimeError('Multiline private settings are unsupported')
        if value.startswith(('"',"'")) or value.endswith(('"',"'")) or value!=value.strip():
            raise RuntimeError('Use a runtime password without boundary quotes/whitespace; settings unchanged')
        lines.append(key+'='+value)
    if path.read_text(encoding='utf-8')!=original: raise RuntimeError('.env changed during configuration; retry privately')
    from llmregression.private_migrations import save
    save(args.migrator_config,dict(MIGRATION_DATABASE_URL=owner_url,MIGRATION_DATABASE_PASSWORD=owner_password),ROOT)
    if path.read_text(encoding='utf-8')!=original: raise RuntimeError('.env changed while protecting credentials; runtime settings unchanged')
    atomic_text(path,'\n'.join(lines)+'\n')
    print('Runtime login verified and saved without migration credentials. Operator-bound DPAPI file is separate. '+str(health['run_count'])+' existing runs available. Use scripts/run_database_migrations.py for future migrations.')


if __name__=='__main__':
    try: main()
    except Exception:
        print('Runtime setup failed; verify grants and enter the correct password privately. No connection details were printed.',file=sys.stderr)
        raise SystemExit(2) from None
