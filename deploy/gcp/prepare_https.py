#!/usr/bin/env python3
"""Prepare and verify an authenticated HTTPS proxy while public ingress stays closed."""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import getpass
import grp
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener
import warnings
import zipfile

APP = Path('/opt/llmregression/app')
PYTHON = '/opt/llmregression/venv/bin/python'
SERVICE = 'llmreg-dashboard.service'
BASE = 'http://127.0.0.1:8766'
HOSTNAME = 'llmregression.34-29-156-220.sslip.io'
ORIGIN = 'https://' + HOSTNAME
AUTH = Path('/etc/caddy/llmregression.auth')
CONFIG = Path('/etc/caddy/Caddyfile')
DROPIN = Path('/etc/systemd/system/llmreg-dashboard.service.d/20-https-origin.conf')
MARKER = Path('/var/cache/llmregression/https-prepared.json')
SNAPSHOT_TOOL = APP / 'deploy/gcp/run_isolated_qa.py'
SNAPSHOT_SHA = '5c69a978ca75cb00931a97083e0432532ac4e9573c220c898ad07410a45f06f9'
CADDY_SHA = 'a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf'

# Every protected route, asset and API uses the same authentication middleware.
# Origin is deliberately preserved, while the upstream Host stays loopback.
GLOBAL = '''{
    admin off
    persist_config off
    servers {
        protocols h1 h2
        max_header_size 16KiB
        timeouts {
            read_header 10s
            read_body 15s
            write 90s
            idle 60s
        }
    }
__EXTRA__}
'''
SITE = '''__SITE__ {
__TLS__    basic_auth argon2id LLMRegression {
        import /etc/caddy/llmregression.auth
    }
    request_body {
        max_size 2048
    }
    header {
        Cache-Control "no-store"
        X-Content-Type-Options "nosniff"
        Referrer-Policy "no-referrer"
        Strict-Transport-Security "max-age=86400"
        -Server
    }
    reverse_proxy 127.0.0.1:8766 {
        header_up Host 127.0.0.1:8766
        header_up -Authorization
        transport http {
            dial_timeout 5s
            response_header_timeout 45s
            read_timeout 60s
            write_timeout 15s
            max_conns_per_host 32
        }
    }
}
'''


class PreparationError(Exception):
    """Messages contain only reviewed, secret-free operator guidance."""


def require(value, message):
    if not value:
        raise PreparationError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def command(args, *, timeout=60, input=None, env=None):
    result = subprocess.run(args, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, timeout=timeout, check=False, cwd=APP, env=env)
    require(result.returncode == 0, f'Private operator command failed: {Path(args[0]).name}; exit={result.returncode}')
    return result.stdout


def atomic(path, raw, mode=0o644, group=None):
    descriptor, temporary = tempfile.mkstemp(prefix='.llmreg-https-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            if group is not None:
                os.fchown(stream.fileno(), 0, group)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def gateway_stopped():
    for unit in ('caddy.service', 'caddy-api.service'):
        enabled = subprocess.run(['systemctl', 'is-enabled', unit], capture_output=True, text=True, timeout=15)
        active = subprocess.run(['systemctl', 'is-active', unit], capture_output=True, text=True, timeout=15)
        require(enabled.stdout.strip() == 'masked' and active.stdout.strip() == 'inactive',
                'Both gateway units must remain masked/inactive during private preparation')
    require(not command(['ss', '-H', '-ltn', '( sport = :80 or sport = :443 )']).strip(),
            'A public HTTP/TLS listener already exists; inspect before continuing')


def request(path, *, opener=None, base=BASE, auth=None, origin=None, payload=None):
    headers = {}
    if auth is not None:
        headers['Authorization'] = auth
    if origin is not None:
        headers['Origin'] = origin
    raw = None
    if payload is not None:
        raw = json.dumps(payload).encode()
        headers['Content-Type'] = 'application/json'
    try:
        with (opener or build_opener(ProxyHandler({}))).open(Request(base + path, data=raw, headers=headers), timeout=60) as response:
            return response.status, response.read(8 * 1024 * 1024), response.headers
    except HTTPError as error:
        return error.code, error.read(8 * 1024 * 1024), error.headers


def state():
    code, raw, _ = request('/api/state')
    require(code == 200, 'Private dashboard state is unavailable')
    return json.loads(raw)


def idle():
    current = state()
    require(current['storage']['connected'] and current['storage']['run_count'] == 2,
            'Expected exactly the two already verified primary comparisons')
    require(not any(row['status'] == 'running' for row in current['jobs'].values()), 'Wait for model generation to finish')
    code, raw, _ = request('/api/judge')
    require(code == 200, 'Private judge state is unavailable')
    judge = json.loads(raw)
    require(judge['release_gate_enabled'] is False, 'Judge gate policy differs from the verified advisory setup')
    require(not any(row['status'] in ('preparing', 'queued', 'running') for row in judge['jobs']), 'Wait for judging to finish')
    code, raw, _ = request('/api/qa')
    require(code == 200 and (json.loads(raw).get('job') or {}).get('status') != 'running', 'Wait for software QA to finish')
    return current


def wait_ready():
    until = time.monotonic() + 75
    while time.monotonic() < until:
        try:
            return idle()
        except (URLError, ConnectionError, TimeoutError):
            time.sleep(.5)
    raise TimeoutError('Dashboard did not return after the guarded service restart')


def sql_snapshot():
    require(SNAPSHOT_TOOL.is_file() and sha(SNAPSHOT_TOOL.read_bytes()) == SNAPSHOT_SHA, 'Reviewed read-only SQL snapshot helper differs')
    return json.loads(command(['runuser', '-u', 'postgres', '--', PYTHON, str(SNAPSHOT_TOOL), '--peer', 'snapshot'], input='{}', timeout=45))


def evidence_files():
    values = {}
    for folder in (APP / 'results/live_runs', APP / 'results/judge_runs'):
        for path in sorted(folder.rglob('*')):
            if path.is_file() and not path.name.endswith('.lock'):
                values[str(path)] = sha(path.read_bytes())
    return values


def proxy_text(*, port=None):
    global_text = GLOBAL.replace('__EXTRA__', '    auto_https disable_redirects\n    skip_install_trust\n' if port else '')
    return global_text + SITE.replace('__SITE__', f'https://localhost:{port}' if port else ORIGIN).replace('__TLS__', '    bind 127.0.0.1\n    tls internal\n' if port else '')


def verify_proxy(backup, caddy_gid, password, current):
    # Root-owned shared-readable test configuration, with a separate disposable
    # Caddy CA/storage directory. No OS/browser trust installation or public bind.
    sandbox = Path(tempfile.mkdtemp(prefix='llmreg-https-', dir='/var/cache/llmregression'))
    os.chown(sandbox, 0, caddy_gid)
    os.chmod(sandbox, 0o750)
    data = sandbox / 'data'
    config_home = sandbox / 'config'
    import pwd
    caddy_uid = pwd.getpwnam('caddy').pw_uid
    for folder in (data, config_home):
        folder.mkdir(mode=0o700)
        os.chown(folder, caddy_uid, caddy_gid)
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1', 0))
        port = reservation.getsockname()[1]
    test_config = sandbox / 'Caddyfile'
    atomic(test_config, proxy_text(port=port).encode(), 0o640, caddy_gid)
    environment = {key: value for key, value in os.environ.items() if key in ('PATH', 'LANG', 'LC_ALL', 'TZ')}
    environment.update(XDG_DATA_HOME=str(data), XDG_CONFIG_HOME=str(config_home), HOME=str(sandbox))
    log = (backup / 'private_proxy.log').open('wb')
    process = subprocess.Popen(['runuser', '-u', 'caddy', '--', '/usr/bin/caddy', 'run', '--config', str(test_config), '--adapter', 'caddyfile'],
                               cwd='/var/lib/caddy', env=environment, stdin=subprocess.DEVNULL,
                               stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    result = {'private_tls_only': True, 'public_certificate_verified': False, 'model_requests': 0}
    try:
        root_ca = data / 'caddy/pki/authorities/local/root.crt'
        until = time.monotonic() + 40
        opener = None
        while time.monotonic() < until:
            require(process.poll() is None, 'Owned private Caddy process exited; inspect its root-only diagnostic log')
            if root_ca.is_file():
                context = ssl.create_default_context(cafile=str(root_ca))
                opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context))
                try:
                    code, _, _ = request('/compare', opener=opener, base=f'https://localhost:{port}')
                    if code == 401:
                        break
                except (URLError, OSError):
                    pass
            time.sleep(.25)
        else:
            raise TimeoutError('Owned private TLS/auth proxy did not become ready')
        private_base = f'https://localhost:{port}'
        auth = 'Basic ' + base64.b64encode(('operator:' + password).encode()).decode()
        invalid = 'Basic ' + base64.b64encode(('operator:' + password + '-invalid').encode()).decode()
        for route in ('/compare', '/api/state', '/dashboard.js'):
            require(request(route, opener=opener, base=private_base)[0] == 401, 'Unauthenticated read was not denied')
        require(request('/api/qa', opener=opener, base=private_base, payload={'command': 'not-permitted'})[0] == 401,
                'Unauthenticated mutation was not denied')
        require(request('/compare', opener=opener, base=private_base, auth=invalid)[0] == 401, 'Invalid operator password was not denied')
        result['authentication_denial_checks'] = 5
        pages = ['/', *current['page_routes']]
        for route in pages:
            code, raw, headers = request(route, opener=opener, base=private_base, auth=auth)
            require(code == 200 and b'<!doctype html>' in raw.lower(), 'Authenticated concern page failed')
            require("frame-ancestors 'none'" in headers.get('Content-Security-Policy', ''), 'Application security headers were lost')
        result['authenticated_page_checks'] = len(pages)
        for route in ('/dashboard.css', '/dashboard.js', '/assurance.js', '/judge.js', '/observability.js', '/api/state', '/api/judge', '/api/qa', '/api/evaluations'):
            require(request(route, opener=opener, base=private_base, auth=auth)[0] == 200, 'Authenticated asset/evidence endpoint failed')
        for run in current['runs']:
            route = '/api/runs/' + run['id']
            direct = request(route)
            proxied = request(route, opener=opener, base=private_base, auth=auth)
            require(direct[0] == proxied[0] == 200 and json.loads(direct[1]) == json.loads(proxied[1]), 'Proxy changed saved comparison evidence')
        result['saved_comparisons_unchanged_through_proxy'] = len(current['runs'])
        for origin, expected in ((ORIGIN, 400), ('https://untrusted.example', 403)):
            code, raw, _ = request('/api/qa', opener=opener, base=private_base, auth=auth, origin=origin, payload={'command': 'not-permitted'})
            require(code == expected, 'Exact HTTPS Origin boundary failed through the actual authenticated proxy')
            if expected == 400:
                require('empty object only' in json.loads(raw)['error'], 'Allowed Origin did not reach existing non-executing input validation')
        result['origin_checks'] = 2
        return result
    finally:
        if process.poll() is None:
            require(os.getpgid(process.pid) == process.pid, 'Refusing to signal an unexpected process group')
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        log.close()
        # Retain private diagnostics and CA material for investigation, with
        # no service using them; do not delete an inferred filesystem tree.
        os.chmod(sandbox, 0o700)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    args = parser.parse_args()
    require(sys.platform == 'linux' and os.geteuid() == 0, 'Run through sudo on the prepared Linux VM')
    os.umask(0o077)
    require(sys.stdin.isatty() and sys.stderr.isatty(), 'Use an interactive SSH terminal: -- -t')
    require(not MARKER.exists() and not DROPIN.exists() and not DROPIN.is_symlink(), 'HTTPS preparation already exists; inspect before repeating')
    require(sha(Path('/usr/bin/caddy').read_bytes()) == CADDY_SHA, 'Installed Caddy identity differs')
    caddy_gid = grp.getgrnam('caddy').gr_gid
    auth_stat = AUTH.stat()
    require(not AUTH.is_symlink() and stat.S_ISREG(auth_stat.st_mode) and auth_stat.st_uid == 0
            and auth_stat.st_gid == caddy_gid and stat.S_IMODE(auth_stat.st_mode) == 0o640, 'Private authentication file permissions differ')
    require(re.fullmatch(r'operator \$argon2id\$[^\s]+\n', AUTH.read_text(encoding='ascii')), 'Private authentication file format differs')
    conffiles = command(['dpkg-query', '-W', '-f=${Conffiles}', 'caddy'])
    expected = re.findall(r'^\s*/etc/caddy/Caddyfile ([0-9a-f]{32})\s*$', conffiles, flags=re.M)
    require(len(expected) == 1 and CONFIG.is_file() and not CONFIG.is_symlink()
            and hashlib.md5(CONFIG.read_bytes(), usedforsecurity=False).hexdigest() == expected[0], 'Caddyfile differs from the unused package default; inspect before replacing it')
    gateway_stopped()
    current = idle()
    originals = {}
    with zipfile.ZipFile(args.bundle) as archive:
        require(len(archive.namelist()) == len(set(archive.namelist())), 'Duplicate bundle entries')
        manifest = json.loads(archive.read('manifest.json'))
        records = manifest['files']
        require(manifest['kind'] == 'llmreg_full_site_https_v1' and set(records) == {
            'llmregression/dashboard.py', 'tests/test_dashboard_https_origin.py', 'deploy/gcp/prepare_https.py'}, 'Unexpected bundle scope')
        require(set(archive.namelist()) == {'prepare_https.py', 'manifest.json'} | {'payload/' + name for name in records}, 'Unexpected bundle entries')
        require(sha(Path(__file__).read_bytes()) == sha(archive.read('prepare_https.py')), 'Running helper differs from the reviewed bundle')
        unit = Path('/etc/systemd/system') / SERVICE
        require(sha(unit.read_bytes()) == manifest['dashboard_unit_sha256'], 'Dashboard service identity differs')
        payloads = {}
        for name, identity in records.items():
            require(not PurePosixPath(name).is_absolute() and '..' not in PurePosixPath(name).parts, 'Unsafe bundle path')
            target = APP / name
            require(target.resolve() == target and not target.is_symlink(), 'Refuse symlinked code paths')
            originals[name] = target.read_bytes() if target.exists() else None
            require((sha(originals[name]) if originals[name] is not None else None) == identity['before_sha256'], 'Installed source preimage differs: ' + name)
            payloads[name] = archive.read('payload/' + name)
            require(sha(payloads[name]) == identity['after_sha256'], 'Bundle source checksum differs')
    print('Checking immutable evidence and preparing a root-only rollback backup...', flush=True)
    before_sql, before_files = sql_snapshot(), evidence_files()
    private_credentials = {str(path): sha(path.read_bytes()) for path in (AUTH, Path('/etc/llmregression/runtime.env'))}
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup = Path('/var/cache/llmregression') / ('https-prepare-' + stamp)
    backup.mkdir(mode=0o700)
    atomic(backup / 'before_sql.json', json.dumps(before_sql, indent=2).encode(), 0o600)
    atomic(backup / 'before_evidence.json', json.dumps(before_files, indent=2).encode(), 0o600)
    for name, raw in originals.items():
        if raw is not None:
            destination = backup / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            atomic(destination, raw, 0o600)
    prior_config = CONFIG.read_bytes()
    prior_stat = CONFIG.stat()
    atomic(backup / 'package.Caddyfile', prior_config, 0o600)
    changed = False
    try:
        # Stop only our idle systemd service before source/config replacement.
        command(['systemctl', 'stop', SERVICE])
        changed = True
        for name, raw in payloads.items():
            atomic(APP / name, raw)
        DROPIN.parent.mkdir(mode=0o755, exist_ok=True)
        require(not DROPIN.parent.is_symlink() and DROPIN.parent.stat().st_uid == 0
                and not DROPIN.parent.stat().st_mode & 0o022, 'Unsafe service drop-in directory')
        atomic(DROPIN, ('[Service]\nEnvironment=LLMREGRESSION_PUBLIC_ORIGIN=' + ORIGIN + '\n').encode())
        atomic(CONFIG, proxy_text().encode(), 0o640, caddy_gid)
        command(['runuser', '-u', 'caddy', '--', '/usr/bin/caddy', 'validate', '--config', str(CONFIG), '--adapter', 'caddyfile'])
        print('Running real HTTP boundary tests and the existing safe source QA profile (zero inference)...', flush=True)
        report = '/var/lib/llmregression/work/gcp_verify/https_source_' + stamp + '.json'
        qa = subprocess.run(['runuser', '-u', 'llmregression', '--', PYTHON, '-m', 'llmregression.qa', '--out', report],
                            cwd=APP, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=240, check=False, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        atomic(backup / 'source_qa.log', qa.stdout, 0o600)
        require(qa.returncode == 0, 'Safe source QA failed; inspect the private source_qa.log')
        qa_record = json.loads(Path(report).read_text())['record']
        require(qa_record['successful'] and qa_record['model_requests'] == 0, 'Safe QA receipt failed verification')
        command(['systemctl', 'daemon-reload'])
        command(['systemctl', 'reset-failed', SERVICE])
        command(['systemctl', 'start', SERVICE])
        current = wait_ready()
        print('The dashboard restarted. Verify the real private TLS proxy with your web-operator password.', flush=True)
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            password = getpass.getpass('Existing web operator password (hidden): ')
        private = verify_proxy(backup, caddy_gid, password, current)
        del password
        gateway_stopped()
        for name in (SERVICE, 'llmreg-ollama.service', 'postgresql@18-main.service'):
            require(command(['systemctl', 'is-active', name]).strip() == 'active', 'An existing project service is not active')
        require(before_sql == sql_snapshot(), 'Primary SQL changed; do not open ingress or reset evidence')
        require(before_files == evidence_files(), 'Primary response/judge evidence changed; do not open ingress')
        require(all(sha(Path(path).read_bytes()) == identity for path, identity in private_credentials.items()), 'A private credential file changed')
        record = dict(passed=True, access_policy='operator authentication required for every page/API',
                      configured_origin=ORIGIN, source_qa={key: qa_record[key] for key in ('status', 'tests_run', 'counts', 'model_requests', 'source_unchanged_during_run')},
                      private_proxy=private, primary_sql_unchanged=True, saved_evidence_unchanged=True,
                      credentials_unchanged=True, gateway_units='masked/inactive', public_ingress_changes=False,
                      model_requests=0, backup_directory=str(backup), source_qa_report=report,
                      public_https_acceptance='pending: firewall, public certificate and browser verification',
                      completed_at_utc=datetime.now(timezone.utc).isoformat())
        atomic(MARKER, json.dumps(record, indent=2).encode(), 0o600)
        print(json.dumps(record, indent=2))
    except BaseException as error:
        atomic(backup / 'failure.json', json.dumps({
            'error_type': type(error).__name__,
            'reason': str(error) if isinstance(error, PreparationError) else 'Inspect private diagnostics; raw exception values omitted',
            'model_requests': 0, 'public_ingress_changes': False,
        }, indent=2).encode(), 0o600)
        if changed:
            # Preserve every SQL row/capture. Only revert this operation's code
            # and config after stopping its known service; never kill listeners.
            command(['systemctl', 'stop', SERVICE])
            for name, raw in originals.items():
                if raw is None:
                    (APP / name).unlink(missing_ok=True)
                else:
                    atomic(APP / name, raw)
            DROPIN.unlink(missing_ok=True)
            atomic(CONFIG, prior_config, stat.S_IMODE(prior_stat.st_mode), prior_stat.st_gid)
            command(['systemctl', 'daemon-reload'])
            command(['systemctl', 'reset-failed', SERVICE])
            command(['systemctl', 'start', SERVICE])
            wait_ready()
        print('Preparation did not pass. Original code/config restored; evidence and credentials retained. '
              'Private diagnostics: ' + str(backup), file=sys.stderr)
        raise


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        print('Private HTTPS preparation stopped (' + type(error).__name__ + '). '
              + (str(error) + '. ' if isinstance(error, PreparationError) else '') +
              'No public ingress or model request was requested. Inspect the private diagnostic directory before retrying.', file=sys.stderr)
        raise SystemExit(1)
