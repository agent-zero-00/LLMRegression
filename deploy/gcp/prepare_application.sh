#!/usr/bin/env bash
# First-install code/state layout. Does not create DB roles, serve HTTP or infer.
set -euo pipefail

archive="$HOME/llmregression-source.zip"
checksum=e215b57ba98d235bba624d7603f93937f3c4bdff9f8bbd8a65312535195f694b
app=/opt/llmregression/app
staging=/opt/llmregression/code-staging
state=/var/lib/llmregression
python=/opt/llmregression/venv/bin/python

printf "%s  %s\n" "$checksum" "$archive" | sha256sum --check
printf "%s  %s\n" \
  d08dddbb0820e3b50da0535425af22381711a44e9e236c4d0b06335068d2002c \
  "$HOME/install_postgres.sh" | sha256sum --check
sudo test -x "$python"
if sudo test -e "$app" || sudo test -e "$staging" || sudo test -e "$state"; then
  printf "Application code/state path already exists; inspect before changing it.\n" >&2
  exit 1
fi
if id -u llmregression >/dev/null 2>&1; then
  printf "Application account already exists; inspect before changing it.\n" >&2
  exit 1
fi

sudo install -d -m0755 "$staging"
sudo unzip -q "$archive" -d "$staging"
sudo mv -- "$staging/llmregression" "$app"
sudo rmdir -- "$staging"
sudo find "$app" -type d -exec chmod 0755 {} +
sudo find "$app" -type f -exec chmod 0644 {} +
sudo install -m0644 "$HOME/install_postgres.sh" "$app/deploy/gcp/install_postgres.sh"
sudo install -m0644 "${BASH_SOURCE[0]}" "$app/deploy/gcp/prepare_application.sh"
sudo useradd --system --user-group --create-home \
  --home-dir "$state" --shell /usr/sbin/nologin llmregression
sudo install -d -o llmregression -g llmregression -m0750 \
  "$state/work" "$state/results" "$state/data" "$state/data/external"
sudo ln -s "$state/work" "$app/work"
sudo ln -s "$state/results" "$app/results"
sudo ln -s "$state/data/external" "$app/data/external"

# Allow the app-owned atomic exposure ledger/lock while protecting root-owned
# public manifests against writes/unlink/rename by the runtime account.
sudo chgrp llmregression "$app/data"
sudo chmod 1770 "$app/data"

sudo "$python" - "$app" <<'PY'
from pathlib import Path
import hashlib
import json
import os
import sys
root = Path(sys.argv[1])
manifest = json.loads((root/'deploy/gcp/runtime_manifest.json').read_text())
binary = Path(manifest['executable'])
if hashlib.sha256(binary.read_bytes()).hexdigest() != manifest['executable_sha256']:
    raise SystemExit('Runtime executable changed; private config not written')
runtime = {key: manifest[key] for key in ('version','executable','executable_sha256','models_directory')}
config = root/'.ollama-runtime.json'
with config.open('x', encoding='utf-8') as handle:
    json.dump(runtime, handle, indent=2)
    handle.write('\n')
os.chmod(config, 0o644)
build = json.loads((root/'config/judge_build.json').read_text())
if hashlib.sha256((root/'config'/build['modelfile']).read_bytes()).hexdigest() != build['modelfile_sha256']:
    raise SystemExit('Judge recipe bytes changed during installation')
print('Installed runtime configuration and exact judge recipe verified')
PY

(
  cd "$app"
  sudo -u llmregression "$python" - <<'PY'
import json
import os
from pathlib import Path
import tempfile
from llmregression.local_runtime import LocalRuntime

root = Path.cwd()
checks = {'non_root_runtime': os.geteuid() != 0,
          'code_not_writable': not os.access(root/'llmregression/dashboard.py', os.W_OK),
          'config_not_writable': not os.access(root/'config/model_roles.json', os.W_OK),
          'manifest_parent_sticky': bool((root/'data').stat().st_mode & 0o1000),
          'manifest_parent_root_owned': (root/'data').stat().st_uid == 0,
          'model_cache_not_writable': not os.access(Path('/var/lib/llmreg-ollama/models'), os.W_OK)}
for path in sorted((root/'data').glob('*manifest.json')):
    checks['manifest_protected:'+path.name] = path.stat().st_uid == 0 and not os.access(path, os.W_OK)
for label, path in [('work',root/'work'), ('results',root/'results'),
                    ('external_data',root/'data/external'), ('exposure_ledger_parent',root/'data')]:
    with tempfile.TemporaryDirectory(prefix='install-check-',dir=path):
        checks[label+'_writable'] = True
LocalRuntime(root).configuration()
checks['pinned_runtime_config_accessible'] = True
print(json.dumps(checks, indent=2))
if not all(checks.values()):
    raise SystemExit('Application layout permission validation failed')
PY
  sudo -u llmregression "$python" -m llmregression --help >/dev/null
)
printf "Application CLI loads under the separate runtime account.\n"
