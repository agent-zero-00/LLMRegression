"""Install the reviewed first private dashboard service; no generation or DB reset."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
import zipfile

APP = Path('/opt/llmregression/app')
PYTHON = Path('/opt/llmregression/venv/bin/python')
UNIT = Path('/etc/systemd/system/llmreg-dashboard.service')
SERVICE = 'llmreg-dashboard.service'
STATE = Path('/var/lib/llmregression')
UNIT_TEXT = '''[Unit]
Description=LLMRegression private dashboard
Wants=network-online.target llmreg-ollama.service postgresql@18-main.service
After=network-online.target llmreg-ollama.service postgresql@18-main.service
StartLimitIntervalSec=120
StartLimitBurst=3

[Service]
Type=exec
User=llmregression
Group=llmregression
WorkingDirectory=/opt/llmregression/app
EnvironmentFile=/etc/llmregression/runtime.env
Environment=LLMREGRESSION_RUNTIME_MANAGER=external
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1
Environment=HOME=/var/lib/llmregression
Environment=OMP_NUM_THREADS=1
Environment=OPENBLAS_NUM_THREADS=1
Environment=MKL_NUM_THREADS=1
Environment=NUMEXPR_NUM_THREADS=1
ExecStart=/opt/llmregression/venv/bin/python -m llmregression.dashboard --port 8766 --no-auto-start-runtime --json-logs --log-file /var/lib/llmregression/work/logs/dashboard.log
Restart=on-failure
RestartSec=5
TimeoutStopSec=30
KillMode=control-group
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/llmregression /opt/llmregression/app/data
CapabilityBoundingSet=
UMask=0077

[Install]
WantedBy=multi-user.target
'''


def digest(data):
    return hashlib.sha256(data).hexdigest()


def command(args, *, cwd=None, timeout=90):
    result = subprocess.run(args, cwd=cwd, check=False, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, timeout=timeout)
    if result.returncode:
        # Never echo an arbitrary child's output: it could contain private values.
        raise RuntimeError(f'Operator command failed: {Path(args[0]).name}; exit={result.returncode}. Inspect the service journal locally.')
    return result.stdout


def atomic(path, data, mode=0o644):
    fd, temporary = tempfile.mkstemp(prefix='.llmreg-install-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def payload(archive, app=APP):
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        if len(names) != len(set(names)):
            raise ValueError('Duplicate archive entries')
        manifest = json.loads(bundle.read('patch_manifest.json'))
        if set(manifest) != {'kind', 'files'} or manifest['kind'] != 'llmreg_private_dashboard_v1':
            raise ValueError('Unexpected manifest')
        records = manifest['files']
        if not isinstance(records, dict) or not 1 <= len(records) <= 20:
            raise ValueError('Invalid payload count')
        if set(names) != {'install_dashboard.py', 'patch_manifest.json'} | {'payload/' + name for name in records}:
            raise ValueError('Unreviewed archive member')
        result = {}
        for name, record in records.items():
            pure = PurePosixPath(name)
            if pure.is_absolute() or '..' in pure.parts or '\\' in name or not name.startswith(('llmregression/', 'tests/', 'deploy/gcp/')):
                raise ValueError('Payload path is outside reviewed source areas')
            if set(record) != {'before_sha256', 'after_sha256'}:
                raise ValueError('Unexpected file identity fields')
            raw = bundle.read('payload/' + name)
            if len(raw) > 1024 * 1024 or digest(raw) != record['after_sha256']:
                raise ValueError('Payload checksum mismatch')
            target = app / name
            if target.resolve() != target or target.parent.resolve() != target.parent:
                raise ValueError('Refusing symlinked application source')
            actual = digest(target.read_bytes()) if target.exists() else None
            if actual not in (record['before_sha256'], record['after_sha256']):
                raise ValueError(f'Installed source differs from reviewed versions: {name}')
            result[name] = (raw, record, actual)
        return result


def request_json(opener, path):
    request = Request('http://127.0.0.1:8766' + path, headers={'Accept': 'application/json'})
    with opener.open(request, timeout=15) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
        if response.status != 200 or len(raw) > 2 * 1024 * 1024:
            raise ValueError('Unexpected private API response')
        return json.loads(raw)


def ready():
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 75
    state = None
    while time.monotonic() < deadline:
        try:
            state = request_json(opener, '/api/state')
            break
        except (URLError, HTTPError, TimeoutError, ConnectionError):
            time.sleep(1)
    if state is None:
        raise RuntimeError('Private readiness deadline exceeded. Inspect journalctl -u llmreg-dashboard.service; no generation was sent.')
    storage = state['storage']
    if not storage['connected'] or storage['mode'] != 'postgresql' or storage['schema_version'] != 7:
        raise ValueError('Private dashboard did not load the expected SQL schema')
    control = state['runtime_control']
    if control.get('manager') != 'external' or control.get('can_start') is not False:
        raise ValueError('Dashboard must not control the host Ollama service')
    if not state['local_runtime']['available']:
        raise ValueError('Native runtime metadata is unavailable')
    # This checks only actual native catalog metadata. It sends no chat/generation.
    command(['runuser', '-u', 'llmregression', '--', str(PYTHON),
             str(APP / 'deploy/gcp/cache_models.py')], cwd=APP)
    for provider in ('ollama_a', 'ollama_b'):
        item = state['providers'][provider]
        if not item['available'] or not item['model_installed']:
            raise ValueError(f'Approved generator is unavailable: {provider}')
    routes = ['/', *state['page_routes']]
    for route in routes:
        if not isinstance(route, str) or not route.startswith('/') or route.startswith('//') or '?' in route or '#' in route:
            raise ValueError('Unexpected page route')
        with opener.open('http://127.0.0.1:8766' + route, timeout=15) as response:
            raw = response.read(1024 * 1024 + 1)
            if response.status != 200 or 'text/html' not in response.headers.get('Content-Type', '') or len(raw) > 1024 * 1024:
                raise ValueError(f'Concern page failed: {route}')
    sockets = command(['ss', '-ltnH', 'sport = :8766'])
    rows = sockets.splitlines()
    if not rows or any(row.split()[3] != '127.0.0.1:8766' for row in rows):
        raise ValueError('Dashboard is not restricted to IPv4 loopback')
    return dict(storage=storage, runtime_manager=control['manager'],
                runtime_version=state['local_runtime']['runtime_version'],
                approved_models_installed=True, metadata_pins_verified=True,
                page_http_checks=len(routes), browser_interactions_verified=False,
                model_requests=0, public_ingress_configured=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != 'linux' or os.geteuid() != 0:
        parser.error('Run only via sudo on the prepared Linux host')
    import grp
    import pwd
    if UNIT.exists():
        raise ValueError('Dashboard unit already exists; inspect it rather than reinstalling')
    if not PYTHON.is_file() or not APP.is_dir():
        raise ValueError('Prepared application and virtualenv are required')
    account = pwd.getpwnam('llmregression')
    if account.pw_uid == 0 or account.pw_gid != grp.getgrnam('llmregression').gr_gid:
        raise ValueError('Unexpected runtime OS account')
    private = Path('/etc/llmregression/runtime.env').stat()
    if private.st_uid != 0 or private.st_gid != account.pw_gid or private.st_mode & 0o777 != 0o640:
        raise ValueError('Private runtime credential ownership/mode differs')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 8766))
    for service in ('llmreg-ollama.service', 'postgresql@18-main.service'):
        command(['systemctl', 'is-active', '--quiet', service])
    command(['runuser', '-u', 'llmregression', '--', str(PYTHON),
             str(APP / 'deploy/gcp/bootstrap_database.py'), '--verify-runtime'], cwd=APP)
    files = payload(args.bundle)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup = Path('/var/cache/llmregression') / ('dashboard-bootstrap-' + stamp)
    backup.mkdir(mode=0o700)
    atomic(backup / 'pending.json', json.dumps({'files': {name: record for name, (_, record, _) in files.items()}, 'model_requests': 0}, indent=2).encode(), 0o600)
    for name, (raw, record, actual) in files.items():
        target = APP / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if actual != record['after_sha256']:
            if target.exists():
                saved = backup / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                atomic(saved, target.read_bytes(), 0o600)
            atomic(target, raw)
    (STATE / 'work/logs').mkdir(parents=True, exist_ok=True)
    os.chown(STATE / 'work/logs', account.pw_uid, account.pw_gid)
    os.chmod(STATE / 'work/logs', 0o700)
    # Compile without writing root-owned bytecode into the source tree.
    command([str(PYTHON), '-c', 'import ast,pathlib,sys; [ast.parse(pathlib.Path(p).read_text()) for p in sys.argv[1:]]',
             *[str(APP / name) for name in files if name.endswith('.py')]], cwd=APP)
    candidate = backup / SERVICE
    atomic(candidate, UNIT_TEXT.encode())
    command(['systemd-analyze', 'verify', str(candidate)])
    atomic(UNIT, UNIT_TEXT.encode())
    command(['systemctl', 'daemon-reload'])
    command(['systemctl', 'enable', '--now', SERVICE])
    report = ready()
    report.update(service=SERVICE, service_active=command(['systemctl', 'is-active', SERVICE]).strip(),
                  patched_files=len(files), backup_directory=str(backup),
                  checked_at_utc=datetime.now(timezone.utc).isoformat())
    atomic(backup / 'completed.json', json.dumps(report, indent=2).encode(), 0o600)
    (backup / 'pending.json').unlink()
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        print(f'Private dashboard setup did not complete ({type(exc).__name__}: {exc}). Existing evidence and model caches were not reset. Inspect the root-only bootstrap journal and service status locally; do not paste private credentials.', file=sys.stderr)
        raise SystemExit(1)
