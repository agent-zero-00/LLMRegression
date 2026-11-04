"""Run explicit migrations as the Windows operator; never change runtime settings."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from llmregression.private_migrations import load


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--migrator-config',type=Path,required=True)
    args=parser.parse_args()
    credentials=load(args.migrator_config)
    result=subprocess.run([sys.executable,'-m','llmregression','db','init'],cwd=ROOT,
                          env={**os.environ,**credentials},stdin=subprocess.DEVNULL,timeout=300)
    return result.returncode


if __name__=='__main__':
    try: raise SystemExit(main())
    except Exception:
        print('Operator migration failed; inspect the protected file/account and sanitized database logs. No runtime settings changed.',file=sys.stderr)
        raise SystemExit(2) from None
