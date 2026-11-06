#!/usr/bin/env python3
"""Guarded single-VM public-demo cutover. No inference, migrations or evidence edits."""
from __future__ import annotations
import argparse
import base64
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path
import pwd
import grp
import runpy
import signal
import socket
import ssl
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, ProxyHandler, HTTPSHandler, build_opener
import warnings
import zipfile

APP = Path('/opt/llmregression/app')
PYTHON = '/opt/llmregression/venv/bin/python'
SERVICE = 'llmreg-dashboard.service'
ORIGIN = 'https://llmregression.34-29-156-220.sslip.io'
CONFIG = Path('/etc/caddy/Caddyfile')
DROPIN = Path('/etc/systemd/system/llmreg-dashboard.service.d/30-public-demo.conf')
MARKER = Path('/var/cache/llmregression/public-demo-enabled.json')
PREPARE = APP / 'deploy/gcp/prepare_https.py'
PREPARE_SHA = '8f600484a796dffd37ef4ab38d465b03db3353aa3a4a30e549334ab3d718385d'
CONFIG_SHA = '639f261fa8be18d1bb5be28f3a61b87ec3c5f45f4575d9c125024daa5c7646f6'
FILES = {'llmregression/dashboard.py', 'llmregression/public_demo.py', 'config/public_demo.json',
         'tests/test_public_demo.py', 'tests/test_public_http.py',
         'llmregression/dashboard_assets/dashboard.js', 'llmregression/dashboard_assets/assurance.js',
         'llmregression/dashboard_assets/judge.js', 'llmregression/dashboard_assets/history.html',
         'llmregression/dashboard_assets/index.html', 'deploy/gcp/enable_public_demo.py'}


class CutoverError(Exception): pass


def require(value, message):
    if not value: raise CutoverError(message)


def sha(value): return hashlib.sha256(value).hexdigest()


def command(args, timeout=60, env=None):
    result = subprocess.run(args, cwd=APP, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    require(result.returncode == 0, f'Operator command failed: {Path(args[0]).name}; exit={result.returncode}')
    return result.stdout


def request(path, *, base='http://127.0.0.1:8766', opener=None, auth=None, payload=None, extra=None):
    headers = {'Origin': ORIGIN, **(extra or {})}
    if auth: headers['Authorization'] = auth
    body = None if payload is None else json.dumps(payload).encode()
    if body is not None: headers['Content-Type'] = 'application/json'
    try:
        with (opener or build_opener(ProxyHandler({}))).open(Request(base+path, data=body, headers=headers), timeout=45) as response:
            return response.status, response.read(8*1024*1024), response.headers
    except HTTPError as error:
        return error.code, error.read(8*1024*1024), error.headers


def idle():
    code, raw, _ = request('/api/state')
    require(code == 200, 'Private dashboard is unavailable')
    value = json.loads(raw)
    require(value['storage']['connected'], 'Primary storage is not connected')
    require(not any(row['status'] == 'running' for row in value['jobs'].values()), 'Wait for generator work to finish')
    for path, active in (('/api/judge', ('preparing', 'queued', 'running')), ('/api/qa', ('running',))):
        status, body, _ = request(path)
        require(status == 200, 'Private evidence API is unavailable')
        data = json.loads(body)
        rows = data.get('jobs', []) if path.endswith('judge') else [data.get('job') or {}]
        require(not any(row.get('status') in active for row in rows), 'Wait for judge/software checks to finish')
    return value


def wait_ready():
    deadline = time.monotonic()+90
    while time.monotonic() < deadline:
        try: return idle()
        except (URLError, ConnectionError, TimeoutError): time.sleep(.5)
    raise CutoverError('Dashboard readiness deadline exceeded')


def proxy_config(global_text, *, port=None):
    text = global_text.replace('__EXTRA__', '    auto_https disable_redirects\n    skip_install_trust\n' if port else '')
    proxy = '''reverse_proxy 127.0.0.1:8766 {
                header_up Host 127.0.0.1:8766
                header_up -Authorization
                header_up X-LLMRegression-Access __ROLE__
                transport http {
                    dial_timeout 5s
                    response_header_timeout 45s
                    read_timeout 60s
                    write_timeout 15s
                    max_conns_per_host 32
                }
            }'''
    auth = '''basic_auth argon2id LLMRegression {
                import /etc/caddy/llmregression.auth
            }'''
    site = f'https://localhost:{port}' if port else ORIGIN
    tls = '    bind 127.0.0.1\n    tls internal\n' if port else ''
    # route preserves this literal order. Every upstream overwrites the role;
    # invalid credentials never fall back to anonymous access.
    return text+f'''{site} {{
{tls}    request_body {{
        max_size 2048
    }}
    header {{
        Cache-Control "no-store"
        X-Content-Type-Options "nosniff"
        Referrer-Policy "no-referrer"
        Strict-Transport-Security "max-age=86400"
        -Server
    }}
    route {{
        handle /operator {{
            {auth}
            redir /compare 303
        }}
        @authenticated header Authorization *
        handle @authenticated {{
            {auth}
            {proxy.replace('__ROLE__', 'operator')}
        }}
        @privileged {{
            method POST
            not path /api/runs /api/ui-events
        }}
        handle @privileged {{
            {auth}
            {proxy.replace('__ROLE__', 'operator')}
        }}
        handle {{
            {proxy.replace('__ROLE__', 'public')}
        }}
    }}
}}
'''


def verify_proxy(checks, backup, password, before):
    atomic = checks['atomic']
    caddy_gid, caddy_uid = grp.getgrnam('caddy').gr_gid, pwd.getpwnam('caddy').pw_uid
    sandbox = Path(tempfile.mkdtemp(prefix='llmreg-public-proxy-', dir='/var/cache/llmregression'))
    os.chown(sandbox, 0, caddy_gid); os.chmod(sandbox, 0o750)
    data, home = sandbox/'data', sandbox/'config'
    for folder in (data, home): folder.mkdir(mode=0o700); os.chown(folder, caddy_uid, caddy_gid)
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1',0)); port = reservation.getsockname()[1]
    configuration = sandbox/'Caddyfile'
    atomic(configuration, proxy_config(checks['GLOBAL'], port=port).encode(), 0o640, caddy_gid)
    command(['runuser','-u','caddy','--','/usr/bin/caddy','validate','--config',str(configuration),'--adapter','caddyfile'])
    environment = {key:value for key,value in os.environ.items() if key in ('PATH','LANG','LC_ALL','TZ')}
    environment.update(XDG_DATA_HOME=str(data),XDG_CONFIG_HOME=str(home),HOME=str(sandbox))
    diagnostic = (backup/'private_proxy.log').open('wb')
    process = subprocess.Popen(['runuser','-u','caddy','--','/usr/bin/caddy','run','--config',str(configuration),'--adapter','caddyfile'],
        cwd='/var/lib/caddy',env=environment,stdin=subprocess.DEVNULL,stdout=diagnostic,stderr=subprocess.STDOUT,start_new_session=True)
    try:
        root = data/'caddy/pki/authorities/local/root.crt'
        base = f'https://localhost:{port}'
        deadline = time.monotonic()+45
        opener = None
        while time.monotonic()<deadline:
            require(process.poll() is None, 'Owned private Caddy process exited; inspect private_proxy.log')
            if root.is_file():
                opener=build_opener(ProxyHandler({}),HTTPSHandler(context=ssl.create_default_context(cafile=str(root))))
                try:
                    if request('/compare',base=base,opener=opener)[0]==200: break
                except (URLError,OSError): pass
            time.sleep(.25)
        else: raise CutoverError('Private public-access proxy did not become ready')
        auth='Basic '+base64.b64encode(('operator:'+password).encode()).decode()
        invalid='Basic '+base64.b64encode(('operator:'+password+'-invalid').encode()).decode()
        for page in ['/',*before['page_routes']]:
            code,raw,headers=request(page,base=base,opener=opener)
            require(code==200 and b'<!doctype html>' in raw.lower(), 'An anonymous concern page failed')
            require("frame-ancestors 'none'" in headers.get('Content-Security-Policy',''), 'Application security headers were lost')
        for path in ('/dashboard.css','/dashboard.js','/assurance.js','/judge.js','/observability.js','/api/evaluations','/api/qa','/api/judge'):
            require(request(path,base=base,opener=opener)[0]==200, 'Public asset/evidence read failed')
        for headers in ({},{'X-LLMRegression-Access':'operator'},{'X-LLMRegression-Access':'operator, public','X-Forwarded-Host':ORIGIN[8:]}):
            code,raw,_=request('/api/state',base=base,opener=opener,extra=headers)
            access=json.loads(raw)['access']
            require(code==200 and access['enabled'] and access['operator'] is False and access['ready'], 'Anonymous or forged-header request gained operator access')
            require(access['remaining_requests']==access['policy']['daily_requests'], 'Zero-call verification unexpectedly reserved admission')
        code,raw,_=request('/api/state',base=base,opener=opener,auth=auth)
        require(code==200 and json.loads(raw)['access']['operator'] is True, 'Existing operator login did not reach privileged role')
        require(request('/compare',base=base,opener=opener,auth=invalid)[0]==401, 'Invalid credentials were not rejected')
        require(request('/operator',base=base,opener=opener)[0]==401, 'Operator sign-in did not require authentication')
        for path in ('/api/qa','/api/runtime/start','/api/judge','/api/judge/both','/api/judge/cancel','/api/cancel','/api/resume'):
            require(request(path,base=base,opener=opener,payload={},extra={'X-LLMRegression-Access':'operator'})[0]==401,
                    'Public privileged request or forged role escaped gateway authentication')
            require(request(path,payload={})[0]==403, 'Backend did not independently restrict public privileged actions')
        code,raw,_=request('/api/qa',base=base,opener=opener,auth=auth,payload={'command':'not-permitted'})
        require(code==400 and 'empty object only' in json.loads(raw)['error'], 'Operator action did not reach existing non-executing validation')
        require(request('/api/runs',base=base,opener=opener,payload={},extra={'Origin':'https://untrusted.example'})[0]==403, 'Foreign Origin escaped rejection')
        payload=dict(provider='ollama_a',model='llama3.2:3b',case_count=8,selection_seed='public-cutover-reject',max_output_tokens=2048)
        code,raw,_=request('/api/runs',base=base,opener=opener,payload=payload,extra={'X-LLMRegression-Access':'operator'})
        require(code==400 and 'Public runs' in json.loads(raw)['error'], 'Forged public role escaped one-question profile before native dispatch')
        for row in before['runs']:
            route='/api/runs/'+row['id']
            direct=request(route); proxied=request(route,base=base,opener=opener)
            require(direct[0]==proxied[0]==200 and json.loads(direct[1])==json.loads(proxied[1]), 'Public proxy changed original saved evidence')
        return dict(anonymous_pages=len(before['page_routes'])+1, forged_header_cases=3,
                    operator_mutation_guards=7, operator_login_verified=True,
                    public_profile_and_origin_rejections=True, original_saved_runs_unchanged=len(before['runs']),
                    private_tls_verified=True, model_requests=0)
    finally:
        if process.poll() is None:
            require(os.getpgid(process.pid)==process.pid,'Unexpected process group; refusing signal')
            os.killpg(process.pid,signal.SIGTERM)
            try: process.wait(timeout=15)
            except subprocess.TimeoutExpired: os.killpg(process.pid,signal.SIGKILL); process.wait(timeout=5)
        diagnostic.close(); os.chmod(sandbox,0o700)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle',type=Path,required=True)
    args=parser.parse_args()
    require(os.geteuid()==0,'Run through the existing private sudo/IAP operator path')
    require(not MARKER.exists() and not DROPIN.exists(),'Public cutover marker/config already exists; inspect before repeating')
    require(sha(PREPARE.read_bytes())==PREPARE_SHA,'Reviewed evidence snapshot helper differs')
    require(sha(CONFIG.read_bytes())==CONFIG_SHA,'Full-site authenticated gateway preimage differs')
    checks=runpy.run_path(str(PREPARE))
    atomic=checks['atomic']
    before=idle()
    require(not before.get('access',{}).get('enabled'),'Public mode is already enabled')
    require(command(['systemctl','is-active','caddy.service']).strip()==b'active','Existing gateway must be active before cutover')
    originals={}; payloads={}
    with zipfile.ZipFile(args.bundle) as bundle:
        manifest=json.loads(bundle.read('manifest.json'))
        require(manifest['kind']=='llmreg_public_demo_v1' and set(manifest['files'])==FILES,'Unexpected public bundle manifest')
        require(set(bundle.namelist())=={'manifest.json','enable_public_demo.py'}|{'payload/'+name for name in FILES},'Unexpected bundle entries')
        require(bundle.read('enable_public_demo.py')==Path(__file__).read_bytes()==bundle.read('payload/deploy/gcp/enable_public_demo.py'),'Installer identities differ')
        for name,identity in manifest['files'].items():
            path=APP/name
            require(path.parent.is_dir() and not path.is_symlink() and path.resolve().is_relative_to(APP),'Unsafe source destination')
            original=path.read_bytes() if path.exists() else None
            require((sha(original) if original is not None else None)==identity['before_sha256'],'Installed source preimage differs: '+name)
            raw=bundle.read('payload/'+name)
            require(sha(raw)==identity['after_sha256'],'Payload hash differs: '+name)
            originals[name]=original;payloads[name]=raw
    with warnings.catch_warnings():
        warnings.simplefilter('error',getpass.GetPassWarning)
        password=getpass.getpass('Existing web operator password (hidden, for private auth verification): ')
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup=Path('/var/cache/llmregression')/('public-demo-'+stamp)
    backup.mkdir(mode=0o700)
    old_config=CONFIG.read_bytes()
    before_sql=checks['sql_snapshot'](); before_files=checks['evidence_files']()
    credentials={str(path):sha(path.read_bytes()) for path in (Path('/etc/caddy/llmregression.auth'),Path('/etc/llmregression/runtime.env'))}
    atomic(backup/'before_sql.json',json.dumps(before_sql,sort_keys=True).encode(),0o600)
    atomic(backup/'before_evidence.json',json.dumps(before_files,sort_keys=True).encode(),0o600)
    atomic(backup/'Caddyfile.before',old_config,0o600)
    for name,raw in originals.items():
        if raw is not None:
            destination=backup/'source'/name;destination.parent.mkdir(parents=True,exist_ok=True)
            atomic(destination,raw,0o600)
    changed=False
    try:
        print('Closing only the existing gateway while source, permissions and real private proxy checks run...',flush=True)
        command(['systemctl','stop','caddy.service'])
        changed=True
        command(['systemctl','stop',SERVICE])
        for name,raw in payloads.items(): atomic(APP/name,raw)
        atomic(DROPIN,b'[Service]\nEnvironment=LLMREGRESSION_PUBLIC_DEMO=1\n')
        command(['systemctl','daemon-reload'])
        command(['systemctl','start',SERVICE])
        current=wait_ready()
        require(current['access']['enabled'] and not current['access']['operator'],'Public backend did not start fail-closed')
        report='/var/lib/llmregression/work/gcp_verify/public_demo_source_'+stamp+'.json'
        environment={**os.environ,'PYTHONDONTWRITEBYTECODE':'1','LLMREGRESSION_PUBLIC_DEMO':'0'}
        qa=subprocess.run(['runuser','-u','llmregression','--',PYTHON,'-m','llmregression.qa','--out',report],cwd=APP,
            env=environment,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=240)
        atomic(backup/'source_qa.log',qa.stdout,0o600)
        require(qa.returncode==0,'Actual source QA failed; inspect private source_qa.log')
        qa_record=json.loads(Path(report).read_text())['record']
        require(qa_record['successful'] and qa_record['model_requests']==0,'Source QA receipt failed verification')
        private=verify_proxy(checks,backup,password,current)
        del password
        require(checks['sql_snapshot']()==before_sql,'Primary SQL changed; preserve evidence and investigate')
        require(checks['evidence_files']()==before_files,'Original saved captures changed')
        require(all(sha(Path(path).read_bytes())==digest for path,digest in credentials.items()),'Credential identity changed')
        caddy_gid=grp.getgrnam('caddy').gr_gid
        atomic(CONFIG,proxy_config(checks['GLOBAL']).encode(),0o640,caddy_gid)
        command(['runuser','-u','caddy','--','/usr/bin/caddy','validate','--config',str(CONFIG),'--adapter','caddyfile'])
        command(['systemctl','start','caddy.service'])
        require(command(['systemctl','is-active','caddy.service']).strip()==b'active','Public gateway did not start')
        record=dict(passed=True,kind='public_demo_cutover',policy=current['access']['policy'],
            private_proxy=private,source_qa={key:qa_record[key] for key in ('tests_run','counts','status','model_requests','source_unchanged_during_run')},
            original_sql_unchanged=True,original_evidence_unchanged=True,credentials_unchanged=True,
            model_requests=0,backup_directory=str(backup),source_qa_report=report,
            public_https_browser_and_fresh_inference='pending external acceptance',
            caddy_config_sha256=sha(CONFIG.read_bytes()),completed_at_utc=datetime.now(timezone.utc).isoformat())
        atomic(MARKER,json.dumps(record,indent=2).encode(),0o600)
        print(json.dumps(record,indent=2))
    except BaseException:
        if changed:
            command(['systemctl','stop','caddy.service'])
            command(['systemctl','stop',SERVICE])
            for name,raw in originals.items():
                if raw is None:
                    require(sha((APP/name).read_bytes())==sha(payloads[name]),'New source changed concurrently; manual recovery required')
                    (APP/name).unlink()
                else: atomic(APP/name,raw)
            atomic(CONFIG,old_config,0o640,grp.getgrnam('caddy').gr_gid)
            DROPIN.unlink(missing_ok=True)
            command(['systemctl','daemon-reload'])
            command(['systemctl','start',SERVICE])
            wait_ready()
            command(['systemctl','start','caddy.service'])
        raise CutoverError('Public cutover failed. Original full-site operator access restored; inspect the protected backup. No inference or evidence reset was requested') from None


if __name__=='__main__':
    try: main()
    except CutoverError as error: raise SystemExit(str(error)) from None
