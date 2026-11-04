"""Private Windows PostgreSQL backup with a checksum; no password in command text."""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime,timezone
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from llmregression.environment import setting
from llmregression.postgres import ROOT,configured_store
from llmregression.logging_utils import configure_logging,get_logger
from psycopg.conninfo import conninfo_to_dict

logger=get_logger(__name__)


def main():
    parser=argparse.ArgumentParser(description='Create a private backup; no deletion/retention purge is performed')
    parser.add_argument('--out',type=Path,required=True,help='private backup directory, preferably outside OneDrive')
    parser.add_argument('--pg-bin',type=Path,default=Path(r'C:\Program Files\PostgreSQL\18\bin'))
    args=parser.parse_args()
    configure_logging('INFO')
    store=configured_store(ROOT)
    if not store: raise RuntimeError('DATABASE_URL is not configured')
    health=store.health()
    options=conninfo_to_dict(setting('DATABASE_URL',ROOT))
    password=setting('DATABASE_PASSWORD',ROOT) or options.pop('password','')
    options.pop('password',None)
    target=args.out.resolve()
    target.mkdir(parents=True,exist_ok=True)
    stamp=datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    backup=target/f'llmregression_{stamp}.dump'
    command=[str(args.pg_bin/'pg_dump.exe'),'-h',options.get('host','127.0.0.1'),'-p',options.get('port','5432'),
             '-U',options['user'],'-d',options['dbname'],'-Fc','-f',str(backup)]
    result=subprocess.run(command,env={**os.environ,'PGPASSWORD':password},capture_output=True)
    if result.returncode: raise RuntimeError('Backup failed; inspect PostgreSQL service/role access. Driver output suppressed to keep credentials private.')
    digest=hashlib.sha256(backup.read_bytes()).hexdigest()
    manifest=dict(created_at_utc=datetime.now(timezone.utc).isoformat(),sha256=digest,bytes=backup.stat().st_size,
                  schema_version=health['schema_version'],runs_at_preflight=health['run_count'],
                  contains_database_evidence=True,contains_env_file=False,restore_verified=False)
    backup.with_suffix('.manifest.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
    logger.info('Private backup created path=%s bytes=%d sha256=%s; restore verification is separate',backup,manifest['bytes'],digest)
    print(json.dumps(dict(backup=str(backup),**manifest)))


if __name__=='__main__':
    try: main()
    except Exception:
        print('Private backup failed; verify service, role and output directory. Credentials/driver output suppressed.',file=sys.stderr)
        raise SystemExit(2) from None
