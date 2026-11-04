"""Opt-in genuine local workflow verification. Makes four inference requests by default; maximum16 with four cases.

Uses the real HTTP handler, CLI subprocesses, installed models, journals and configured
PostgreSQL. No fake server payload or authored LLM answer. Run only while idle.
"""
from __future__ import annotations
import argparse,json,sys,threading,time,shutil
from datetime import datetime,timezone
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.error import HTTPError

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from llmregression.dashboard import (DashboardState,DashboardHandler,LocalDashboardServer,RUNS,
                                   generation_execution_deadline,GENERATION_QUEUE_WAIT_SECONDS,SEED)
from llmregression.ollama_local import catalog
from llmregression.settings import completion_policy
from llmregression.qa import source_snapshot
from llmregression.logging_utils import configure_logging,get_logger
logger=get_logger(__name__)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute-local',action='store_true',help='Authorize up to16 real local inference requests')
    parser.add_argument('--case-count',type=int,choices=(1,4),default=1)
    parser.add_argument('--selection-seed',default='portfolio-live-2026',help='Declared reproducible question selection seed')
    parser.add_argument('--max-output-tokens',type=int,help='Defaults to config/completion.json; never expanded automatically')
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    if not args.execute_local:parser.error('Explicit --execute-local is required')
    policy=completion_policy()
    cap=policy['default_output_tokens'] if args.max_output_tokens is None else args.max_output_tokens
    if not 32 <= cap <= policy['max_output_tokens']:parser.error('Output cap is outside the declared completion-policy bounds')
    if not SEED.fullmatch(args.selection_seed):parser.error('Selection seed is invalid')
    if args.out.exists():parser.error('Refusing to overwrite an existing verification report; choose a new output path')
    configure_logging('INFO')
    count=args.case_count;per_model=2*count
    state=DashboardState()
    if not state.store:raise RuntimeError('Configured PostgreSQL required for this full workflow verification')
    if any(row['status']=='running' for row in state.store.attempts()):raise RuntimeError('Wait for existing jobs before verification')
    handler=type('VerificationHandler',(DashboardHandler,),{'state':state})
    report={'started_at_utc':datetime.now(timezone.utc).isoformat(),'runtime_before':catalog(),'maximum_generation_requests':4*count,'source_sha256':source_snapshot()['sha256'],'selection_seed':args.selection_seed,'max_output_tokens':cap,'completion_policy':policy,'automatic_retries':0,'checks':[]}
    def save():
        args.out.parent.mkdir(parents=True,exist_ok=True)
        args.out.write_text(json.dumps(report,indent=2,sort_keys=True)+'\n',encoding='utf-8')
    save()
    with LocalDashboardServer(('127.0.0.1',0),handler) as server:
        threading.Thread(target=server.serve_forever,daemon=True).start()
        base='http://127.0.0.1:'+str(server.server_port)
        def http(path,body=None,expected=200):
            req=Request(base+path,data=json.dumps(body).encode() if body is not None else None,headers={'Content-Type':'application/json'})
            try:
                with urlopen(req,timeout=40) as response:code=response.status;data=json.load(response)
            except HTTPError as error:code=error.code;data=json.load(error)
            if code!=expected:raise AssertionError((path,code,data))
            return data
        def terminal(run_id):
            end=time.monotonic()+GENERATION_QUEUE_WAIT_SECONDS+generation_execution_deadline(count,6)+30
            while time.monotonic()<end:
                rows=state.store.attempts()
                row=next(x for x in rows if x['id']==run_id)
                with state.lock:local=next((x for x in state.jobs.values() if x['id']==run_id),None)
                if row['status']!='running' and (not local or local['status']!='running'):return row
                time.sleep(.5)
            raise TimeoutError('Run did not finish within verification deadline')
        try:
            snap=http('/api/state');assert snap['dashboard_schema']==8
            assert all(snap['providers'][slot]['model_installed'] for slot in ('ollama_a','ollama_b'))
            for body in (
                {'provider':'gemini','model':'retired','case_count':1,'selection_seed':'rejected','max_output_tokens':256},
                {'provider':'ollama_a','model':'llama3.2:3b','case_count':0,'selection_seed':'rejected','max_output_tokens':256},
                {'provider':'ollama_a','model':'llama3.2:3b','case_count':1,'selection_seed':'rejected','max_output_tokens':256,'limits':{'max_requests':1,'max_prompt_bytes':65536,'max_reserved_output_tokens':512}},
            ):http('/api/runs',body,400)
            report['checks'].append('API8, installed catalog, retired cloud/invalid-case/insufficient-budget requests rejected without inference')
            def request(slot):return dict(provider=slot,model=snap['providers'][slot]['default_model'],case_count=count,selection_seed=args.selection_seed,max_output_tokens=cap,limits=dict(max_requests=per_model,max_prompt_bytes=65536,max_reserved_output_tokens=per_model*cap,min_interval_seconds=6))
            report['submitted_settings']={slot:request(slot) for slot in ('ollama_a','ollama_b')}
            a=http('/api/runs',request('ollama_a'),202)
            b=http('/api/runs',request('ollama_b'),202)
            report['run_ids']=[a['id'],b['id']];save()
            # Observe the actual first checkpoint; process scheduling need not follow submission order.
            end=time.monotonic()+generation_execution_deadline(count,6)
            checkpoint=None
            while time.monotonic()<end and checkpoint is None:
                for slot,job in (('ollama_a',a),('ollama_b',b)):
                    path=RUNS/job['id']/'baseline.journal.json'
                    if path.exists():
                        records=json.loads(path.read_text(encoding='utf-8')).get('records',[])
                        if records:
                            checkpoint=(slot,job,path,records[0]['observation']['response_id'])
                            break
                if checkpoint is None:time.sleep(.05)
            if checkpoint is None:raise TimeoutError('First genuine checkpoint was not saved')
            active_slot,active,first_path,first_id=checkpoint
            peer_slot='ollama_b' if active_slot=='ollama_a' else 'ollama_a'
            peer=b if active_slot=='ollama_a' else a
            with state.lock:assert state.jobs[peer_slot].get('execution_phase')=='queued'
            report['recovery_checkpoint']={'slot':active_slot,'run_id':active['id'],'response_id':first_id,'queued_peer':peer['id']}
            save()
            http('/api/cancel',{'run_id':active['id']},202)
            cancelled=terminal(active['id']);assert cancelled['status']=='error'
            snap=http('/api/state');job=snap['jobs'][active_slot]
            assert job['outcome']['kind']=='cancelled' and not job['evaluation_available']
            before=json.loads((RUNS/active['id']/'run_control.json').read_text(encoding='utf-8'))
            assert 1<=len(before['requests'])<per_model
            report['checks'].append('Both jobs accepted; actual first checkpoint determines cancelled source; peer queues; cancellation has no quality gate')
            resumed=http('/api/resume',{'run_id':active['id'],'additional_requests':0},202)
            assert resumed['id']==active['id']
            for job in (peer,active):
                outcome=terminal(job['id'])
                if outcome['status'] not in ('passed','gate_failed'):raise AssertionError(outcome)
                detail=http('/api/runs/'+job['id'])
                ledger=json.loads((RUNS/job['id']/'run_control.json').read_text(encoding='utf-8'))
                assert len(ledger['requests'])==per_model and len(ledger['usage'])==per_model
                assert not ledger.get('allowance_extensions')
                assert detail['summary']['gate_passed']==(outcome['status']=='passed')
                assert detail['summary']['case_count']==count
                completion_reasons=[]
                for version in ('baseline','candidate'):
                    metadata=json.loads((RUNS/job['id']/(version+'.metadata.json')).read_text(encoding='utf-8'))
                    for observation in metadata['observations']:
                        assert observation['max_output_tokens']==cap
                        completion_reasons.append(observation['raw_response']['done_reason'])
                report.setdefault('completion_reasons',{})[job['id']]=completion_reasons
                assert all(reason=='stop' for reason in completion_reasons),'A model hit its completion cap; no automatic retry is allowed'
                report.setdefault('completed',[]).append({'id':job['id'],'status':outcome['status'],'summary':detail['summary'],'requests':len(ledger['requests'])})
                logger.info('Verified completed run=%s status=%s',job['id'],outcome['status']);save()
            after=json.loads(first_path.read_text(encoding='utf-8'))
            assert after['records'][0]['observation']['response_id']==first_id
            report['checks'].append('Resume retains original capture ID; exactly the original total reservations per model; no extra grant or repeated saved response')
            history=http('/api/state');assert all(run_id in {x['id'] for x in history['runs']} for run_id in report['run_ids'])
            archive=http('/api/archive');assert archive['read_only'] and all(not x['provider'].startswith('ollama_') for x in archive['runs'])
            report['checks'].append('Both complete runs reload through HTTP/PostgreSQL; read-only cloud archive excluded from local runs')
            report['database_verification']=[state.store.verify_run(run_id) for run_id in report['run_ids']]
            report['runtime_after']=catalog()
            assert report['runtime_before']['models']==report['runtime_after']['models']
            report['actual_generation_reservations']=sum(x['requests'] for x in report['completed'])
            from llmregression.postgres import ARTIFACTS
            evidence_root=args.out.parent/'local_workflow_evidence'
            for run_id in report['run_ids']:
                for name in (*ARTIFACTS,'run_control.json'):
                    target=evidence_root/run_id/name
                    target.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(RUNS/run_id/name,target)
            report['evidence_directory']=str(evidence_root)
            report['all_quality_gates_passed']=all(row['summary']['gate_passed'] for row in report['completed'])
            report['passed']=True
        except BaseException as error:
            report['passed']=False;report['error']=str(error)
            # Stop further requests in any still-owned run on a failed assertion.
            for run_id in report.get('run_ids',[]):
                try:state.cancel({'run_id':run_id})
                except Exception:pass
            raise
        finally:
            report['finished_at_utc']=datetime.now(timezone.utc).isoformat();save();server.shutdown()
    return 0

if __name__=='__main__':raise SystemExit(main())
