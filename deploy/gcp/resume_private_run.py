"""Recover one original cloud attempt under its unchanged request allowance."""
from __future__ import annotations
import argparse
from datetime import datetime,timezone
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.request import build_opener,ProxyHandler,Request

APP=Path('/opt/llmregression/app')
WORK=Path('/var/lib/llmregression/work/gcp_verify')
BASE='http://127.0.0.1:8766'


def require(condition,message):
    if not condition:raise ValueError(message)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider',choices=('ollama_a','ollama_b'),required=True)
    parser.add_argument('--allow-new-requests',type=int,choices=(0,1),default=0)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    require(sys.platform=='linux','Run only on the prepared Linux host')
    import pwd
    require(os.geteuid()==pwd.getpwnam('llmregression').pw_uid,'Run as the restricted app OS account')
    out=args.out.resolve()
    require(out.is_relative_to(WORK) and not out.exists(),'Choose a new report under private work/gcp_verify; do not repeat a submission')
    sys.path.insert(0,str(APP))
    from llmregression.io_utils import atomic_text
    from llmregression.qa import source_snapshot
    from llmregression.run_records import load_run_directory
    from llmregression.case_diagnostics import with_answer_diagnostics
    from llmregression.dashboard import generation_execution_deadline
    from llmregression.postgres import configured_store
    spec=importlib.util.spec_from_file_location('private_bootstrap',APP/'deploy/gcp/bootstrap_database.py')
    bootstrap=importlib.util.module_from_spec(spec);spec.loader.exec_module(bootstrap)
    bootstrap.verify_runtime()
    store=configured_store()
    require(store is not None,'Restricted PostgreSQL store is required')
    original=json.loads((WORK/'private_smoke_20261105.json').read_text())
    require(original['maximum_generation_requests']==4 and original['automatic_retries']==0,'Original experiment budget differs')
    require(len(original['submitted'])==2,'Expected both original submissions')
    selected=[row for row in original['submitted'] if row['provider']==args.provider]
    require(len(selected)==1,'Original provider submission is missing/ambiguous')
    identifier=selected[0]['id']
    from llmregression.run_records import RUN_ID
    require(RUN_ID.fullmatch(identifier),'Invalid original run identifier')
    folders={row['id']:APP/'results/live_runs'/row['id'] for row in original['submitted']}
    require(all(RUN_ID.fullmatch(key) for key in folders),'Invalid peer run identity')
    ledgers={key:json.loads((folder/'run_control.json').read_text()) for key,folder in folders.items()}
    for ledger in ledgers.values():
        require(ledger['policy']['max_requests']==2 and not ledger.get('allowance_extensions'),'Original request allowance was changed')
        require(len(ledger['requests'])==len(ledger['usage']),'Ambiguous request accounting; inspect without replay')
    before=ledgers[identifier]
    count_before=sum(len(row['requests']) for row in ledgers.values())
    require(count_before+args.allow_new_requests<=4,'Original total request cap would be exceeded')
    opener=build_opener(ProxyHandler({}))
    def http(path,body=None,expected=200):
        raw=json.dumps(body).encode() if body is not None else None
        request=Request(BASE+path,data=raw,headers={'Content-Type':'application/json','Origin':BASE})
        try:
            with opener.open(request,timeout=40) as response:status=response.status;data=response.read(4*1024*1024+1)
        except HTTPError as error:status=error.code;data=error.read(4*1024*1024+1)
        require(status==expected,f'API {path} returned{status}; no retry was sent')
        require(len(data)<=4*1024*1024,'Oversized private API response')
        return json.loads(data)
    state=http('/api/state')
    require(not any(row['status']=='running' for row in state['jobs'].values()),'Wait for active work; recovery must start idle')
    require({row['id'] for row in state['attempts']}==set(folders),'Attempt history differs from the original two-run smoke')
    job=state['jobs'].get(args.provider,{})
    require(job.get('id')==identifier and job.get('resumable'),'Original attempt is not safely resumable')
    require(job.get('remaining_requests')==args.allow_new_requests,'Verified missing responses differ from the explicit new-request permission')
    from hashlib import sha256
    saved={}
    for version in ('baseline','candidate'):
        for suffix in ('.jsonl','.metadata.json'):
            path=folders[identifier]/(version+suffix)
            if path.exists():saved[path.name]=sha256(path.read_bytes()).hexdigest()
    report=dict(kind='original_cloud_attempt_recovery',provider=args.provider,run_id=identifier,
        started_at_utc=datetime.now(timezone.utc).isoformat(),passed=False,
        allowed_new_model_requests=args.allow_new_requests,additional_allowance=0,automatic_retries=0,
        original_total_reservations=count_before,source_snapshot_sha256=source_snapshot(APP)['sha256'],
        saved_capture_artifact_hashes=saved)
    out.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    def save():
        atomic_text(out,json.dumps(report,indent=2,sort_keys=True)+'\n');os.chmod(out,0o600)
    save()
    try:
        resumed=http('/api/resume',{'run_id':identifier,'additional_requests':0},202)
        require(resumed['id']==identifier,'Resume did not retain the original run ID')
        timeout=120 if args.allow_new_requests==0 else generation_execution_deadline(1,6)+30
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            current=http('/api/state')['jobs'].get(args.provider,{})
            require(current.get('id')==identifier,'Provider slot changed during recovery')
            if current['status']!='running':break
            time.sleep(.5 if args.allow_new_requests==0 else 2)
        else:raise TimeoutError('Bounded original-attempt recovery deadline exceeded')
        require(current['status'] in ('passed','gate_failed'),f"Recovery stopped with technical category={(current.get('failure') or {}).get('category','unclassified')}; preserve the log and ledger")
        after=json.loads((folders[identifier]/'run_control.json').read_text())
        require(after['policy']==before['policy'] and not after.get('allowance_extensions'),'Resume changed the original allowance')
        require(len(after['requests'])==2 and len(after['usage'])==2,'Completed comparison must have exactly two original requests')
        actual_new=len(after['requests'])-len(before['requests'])
        require(actual_new==args.allow_new_requests,'Actual new reservations differ from explicit permission')
        require(after['requests'][:len(before['requests'])]==before['requests'],'Original request reservations changed')
        require(all(after['usage'][key]==value for key,value in before['usage'].items()),'Original observed usage changed')
        for name,digest in saved.items():
            require(sha256((folders[identifier]/name).read_bytes()).hexdigest()==digest,'A saved capture artifact changed during resume')
        for key,folder in folders.items():
            if key!=identifier:require(json.loads((folder/'run_control.json').read_text())==ledgers[key],'Peer request ledger changed')
        detail=http('/api/runs/'+identifier)
        disk=load_run_directory(folders[identifier],identifier)
        sql=store.read_run(identifier)
        require(disk==sql,'SQL reconstruction differs from original disk evidence')
        require(detail['summary']==sql['summary'],'HTTP summary differs from canonical SQL evidence')
        require(detail['cases']==[with_answer_diagnostics(case,sql['evaluation']['answer_kind']) for case in sql['cases']],
                'HTTP expected/actual answer diagnostics differ from verified evidence')
        summary=detail['summary']
        require(summary['gate_passed']==(current['status']=='passed') and summary['report_consistent'],'Gate status/report differs')
        require(summary['execution']['resumed'] and summary['execution']['requests_this_execution']==actual_new,'Execution report differs from actual request delta')
        for version in ('baseline','candidate'):
            metadata=json.loads((folders[identifier]/(version+'.metadata.json')).read_text())
            require(all(obs['raw_response']['done_reason']=='stop' for obs in metadata['observations']),'A model did not finish naturally')
        require(detail['execution_log']['available'] and detail['execution_log']['lines'],'Terminal log is missing')
        require(source_snapshot(APP)['sha256']==report['source_snapshot_sha256'],'Source changed during recovery')
        report.update(passed=True,status=current['status'],new_model_requests=actual_new,
            total_original_experiment_reservations=count_before+actual_new,
            baseline_passed=summary['baseline_passed'],candidate_passed=summary['candidate_passed'],
            case_count=summary['case_count'],gate_passed=summary['gate_passed'],gate_reasons=summary['gate_reasons'],
            saved_capture_artifacts_unchanged=True,peer_ledger_unchanged=True,
            database_verification=store.verify_run(identifier),execution=summary['execution'],
            response_categories={version:[case[version]['diagnostics']['category'] for case in detail['cases']] for version in ('baseline','candidate')})
    except BaseException as error:
        report['error_type']=type(error).__name__;report['error']=str(error)
        raise
    finally:
        report['finished_at_utc']=datetime.now(timezone.utc).isoformat();save()
        print(json.dumps(report,indent=2))


if __name__=='__main__':main()
