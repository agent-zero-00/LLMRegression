"""Explicit four-request smoke check of the running private Linux dashboard."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

APP=Path('/opt/llmregression/app')
STATE=Path('/var/lib/llmregression')
BASE='http://127.0.0.1:8766'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute-local',action='store_true',help='Explicitly authorize up to4generator requests, without retries or judge calls')
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    if not args.execute_local:
        parser.error('Explicit --execute-local is required')
    if sys.platform!='linux':
        parser.error('This operator check is only for the prepared Linux host')
    import pwd
    require(os.geteuid()==pwd.getpwnam('llmregression').pw_uid,'Run as the restricted llmregression OS account')
    require(APP.is_dir(),'Prepared application source is missing')
    out=args.out.resolve()
    require(out.is_relative_to(STATE/'work/gcp_verify'),'Report must stay under private work/gcp_verify')
    require(not out.exists(),'Report already exists; do not repeat model requests')
    sys.path.insert(0,str(APP))
    from llmregression.io_utils import atomic_text
    from llmregression.logging_utils import configure_logging,get_logger
    from llmregression.settings import completion_policy
    from llmregression.dashboard import generation_execution_deadline
    from llmregression.qa import source_snapshot
    from llmregression.postgres import configured_store
    from llmregression.run_records import load_run_directory
    from llmregression.case_diagnostics import with_answer_diagnostics
    from llmregression.ollama_local import catalog
    configure_logging('INFO')
    log=get_logger(__name__)
    # Reuse the existing private-config/actual runtime-account/privilege verifier.
    spec=importlib.util.spec_from_file_location('cloud_bootstrap',APP/'deploy/gcp/bootstrap_database.py')
    bootstrap=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bootstrap)
    permissions=bootstrap.verify_runtime()
    store=configured_store()
    require(store is not None,'Configured PostgreSQL is required')
    opener=build_opener(ProxyHandler({}))
    def http(path,body=None,expected=200):
        require(path.startswith('/api/') and not path.startswith('//'),'Unexpected API route')
        raw=json.dumps(body).encode() if body is not None else None
        request=Request(BASE+path,data=raw,headers={'Content-Type':'application/json','Origin':BASE})
        try:
            with opener.open(request,timeout=40) as response:
                code=response.status
                content=response.read(4*1024*1024+1)
        except HTTPError as error:
            code=error.code
            content=error.read(4*1024*1024+1)
        require(code==expected,f'API check failed: {path}, status={code}, expected={expected}; no retry was sent')
        require(len(content)<=4*1024*1024,'API response exceeded verification bound')
        return json.loads(content)
    snap=http('/api/state')
    require(snap['storage']['connected'] and snap['storage']['schema_version']==7,'Private SQL state differs')
    require(snap['storage']['run_count']==0 and not snap['attempts'],'Fresh initial verification requires no saved runs/attempts; no reset was performed')
    require(snap['runtime_control']['manager']=='external','Host runtime ownership differs')
    require(snap['local_runtime']['available'],'Native runtime metadata is unavailable')
    runtime_before=catalog()
    policy=completion_policy()
    cap=policy['default_output_tokens']
    seed='gcp-smoke-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')
    report=dict(kind='gcp_private_workflow_smoke',started_at_utc=datetime.now(timezone.utc).isoformat(),
                passed=False,maximum_generation_requests=4,maximum_judge_requests=0,
                automatic_retries=0,selection_seed=seed,max_output_tokens=cap,
                completion_policy=policy,runtime_before=runtime_before,
                source_snapshot_sha256=source_snapshot(APP)['sha256'],
                runtime_permission_checks=permissions['permission_checks'],submitted=[],completed=[])
    out.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    def save():
        atomic_text(out,json.dumps(report,indent=2,sort_keys=True)+'\n')
        os.chmod(out,0o600)
    save()
    try:
        # Real negative operator inputs: rejected before any job/inference exists.
        for bad in (
            dict(provider='ollama_a',model=snap['providers']['ollama_a']['default_model'],case_count=0,selection_seed=seed,max_output_tokens=cap),
            dict(provider='ollama_a',model=snap['providers']['ollama_a']['default_model'],case_count=1,selection_seed=seed,max_output_tokens=cap,
                 limits=dict(max_requests=1,max_prompt_bytes=65536,max_reserved_output_tokens=2*cap)),
        ):
            http('/api/runs',bad,400)
        require(not http('/api/state')['attempts'],'Invalid operator inputs created an attempt')
        report['invalid_inputs_rejected_without_attempts']=True
        # Both providers are accepted asynchronously; the existing single native
        # inference lease determines execution order. No extra client-side runner.
        for slot in ('ollama_a','ollama_b'):
            item=snap['providers'][slot]
            require(item['available'] and item['model_installed'],f'Generator is unavailable: {slot}')
            body=dict(provider=slot,model=item['default_model'],case_count=1,selection_seed=seed,
                      max_output_tokens=cap,limits=dict(max_requests=2,max_prompt_bytes=65536,
                      max_reserved_output_tokens=2*cap,min_interval_seconds=6))
            job=http('/api/runs',body,202)
            report['submitted'].append(dict(id=job['id'],provider=slot,settings=body))
            save()
            log.info('Accepted genuine comparison run=%s provider=%s model=%s max_requests=2',job['id'],slot,item['default_model'])
        deadline=time.monotonic()+2*generation_execution_deadline(1,6)+30
        prior={}
        while time.monotonic()<deadline:
            current=http('/api/state')
            jobs=current['jobs']
            terminal=True
            for submitted in report['submitted']:
                job=jobs.get(submitted['provider'],{})
                require(job.get('id')==submitted['id'],'Provider slot changed during private verification; inspect attempts without replay')
                progress=(job['status'],job.get('execution_phase'))
                if prior.get(job['id'])!=progress:
                    log.info('Comparison progress run=%s provider=%s status=%s phase=%s',job['id'],submitted['provider'],*progress)
                    prior[job['id']]=progress
                if job['status']=='running':
                    terminal=False
                else:
                    require(job['status'] in ('passed','gate_failed'),f"Technical run error: {job['id']}; category={(job.get('failure') or {}).get('category','unclassified')}. No automatic retry/resume was sent")
            if terminal:
                break
            time.sleep(2)
        else:
            raise TimeoutError('Bounded workflow verification deadline exceeded')
        alignment=None
        reservations=0
        for submitted in report['submitted']:
            identifier=submitted['id']
            detail=http('/api/runs/'+identifier)
            folder=APP/'results/live_runs'/identifier
            control=json.loads((folder/'run_control.json').read_text())
            require(len(control['requests'])==2 and len(control['usage'])==2,'Request reservations/usage differ from the two-call allowance')
            require(not control.get('allowance_extensions'),'Unexpected allowance extension')
            reservations+=len(control['requests'])
            disk=load_run_directory(folder,identifier)
            sql=store.read_run(identifier)
            require(disk==sql,'SQL artifact reconstruction differs from disk capture evidence')
            summary=detail['summary']
            require(summary==sql['summary'] and len(detail['cases'])==1,'HTTP/SQL comparison differs')
            require(detail['cases']==[with_answer_diagnostics(c,sql['evaluation']['answer_kind']) for c in sql['cases']],
                    'HTTP expected/actual answers or diagnostic reasons differ from verified evidence')
            require(summary['report_consistent'] and summary['inputs_snapshotted'],'Saved report/config differs from current evidence')
            require(summary['max_output_tokens']==cap,'Output cap changed')
            if alignment is None:
                alignment=summary['alignment']
            else:
                require(summary['alignment']==alignment,'Provider comparisons use different cases/prompts/gate rules')
            completions=[]
            for version in ('baseline','candidate'):
                metadata=json.loads((folder/(version+'.metadata.json')).read_text())
                require(len(metadata['observations'])==1,'Version does not contain exactly one observed response')
                observation=metadata['observations'][0]
                require(observation['max_output_tokens']==cap,'Captured token cap changed')
                require(observation['raw_response']['done_reason']=='stop','Model did not finish naturally; no extra call was sent')
                require(observation['response_id']==detail['cases'][0][version]['response_id'],'Capture identity differs')
                completions.append(dict(version=version,done_reason=observation['raw_response']['done_reason'],
                                        latency_ms=observation['latency_ms'],usage=observation['usage']))
            diagnostics={version:detail['cases'][0][version]['diagnostics']['category'] for version in ('baseline','candidate')}
            require(detail['execution_log']['available'] and detail['execution_log']['lines'],'Saved terminal log is unavailable')
            report['completed'].append(dict(id=identifier,provider=submitted['provider'],model=summary['model'],
                case_count=summary['case_count'],gate_passed=summary['gate_passed'],gate_reasons=summary['gate_reasons'],
                baseline_passed=summary['baseline_passed'],candidate_passed=summary['candidate_passed'],
                response_categories=diagnostics,completions=completions,database_verification=store.verify_run(identifier),
                request_reservations=2,execution_log_available=True))
            log.info('Verified genuine comparison run=%s provider=%s gate=%s baseline=%s candidate=%s',
                     identifier,submitted['provider'],'PASS' if summary['gate_passed'] else 'FAIL',diagnostics['baseline'],diagnostics['candidate'])
            save()
        require(reservations==4,'Total request allowance differs from4')
        after=http('/api/state')
        require(after['storage']['run_count']==2,'Expected two fresh SQL comparisons')
        runtime_after=catalog()
        require(runtime_before==runtime_after,'Native runtime/catalog changed during the experiment')
        report.update(actual_generation_reservations=reservations,runtime_after=runtime_after,
                      both_providers_completed=True,all_quality_gates_passed=all(c['gate_passed'] for c in report['completed']),
                      source_unchanged_during_run=source_snapshot(APP)['sha256']==report['source_snapshot_sha256'])
        require(report['source_unchanged_during_run'],'Deployment source changed during verification')
        report['passed']=True
    except BaseException as error:
        # Do not replay uncertain submissions, extend allowances or replace a model
        # output. Cancel only this check's positively identified still-running jobs.
        report['error_type']=type(error).__name__
        report['error']=str(error)
        for submitted in report['submitted']:
            try:
                current=http('/api/state')['jobs'].get(submitted['provider'],{})
                if current.get('id')==submitted['id'] and current.get('status')=='running':
                    http('/api/cancel',{'run_id':submitted['id']},202)
            except Exception:
                pass
        raise
    finally:
        report['finished_at_utc']=datetime.now(timezone.utc).isoformat()
        save()
        print(json.dumps(dict(passed=report['passed'],report=str(out),
              actual_generation_reservations=report.get('actual_generation_reservations'),
              completed=report['completed'],error_type=report.get('error_type'),error=report.get('error')),indent=2))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
