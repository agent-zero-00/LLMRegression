"""Fixed local judge jobs, durable progress and verified read-only evidence."""
import json
import os
import subprocess
import sys
import threading
import uuid
from contextvars import copy_context

from .data import ValidationError,strict_json_loads
from .io_utils import atomic_text
from .judge import DIRECTORY,ROOT,read_source,utc,write_state,validate_request,JUDGE_RESPONSE_TIMEOUT_SECONDS,protocol_for_source
from .judge_protocol import protocol,source_view,read_review_bytes,parse_judgment,JudgeOutputError
from .judge_store import preflight,list_reviews,read_review,review_summary
from .ollama_local import freeze,WORKER_WAIT_SECONDS
from .qa import safe_reason
from .run_records import RUN_ID
from .logging_utils import get_logger,set_log_context,worker_environment,worker_log_level
from .worker_logs import relay_worker_log
from .judge_dispatch import lock_file, locked, source_pairs, validate_pair_receipt

logger=get_logger(__name__)


def execution_deadline(case_count):
    if type(case_count) is not int or not 1<=case_count<=4:
        raise ValidationError('Judge deadline requires1–4cases')
    # Each case can queue, execute two orientations, and validate its captures.
    return case_count*(WORKER_WAIT_SECONDS+2*JUDGE_RESPONSE_TIMEOUT_SECONDS+120)+30


def folder_for(identifier):
    if not isinstance(identifier,str) or not identifier.startswith('judge_') or not RUN_ID.fullmatch(identifier):
        raise ValidationError('Invalid judge review ID')
    return DIRECTORY/identifier


def execution_active(folder):
    path=folder/'run_control.execution.lock'
    if not path.exists():return False
    with path.open('r+b') as handle:
        try:
            handle.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
                handle.seek(0);msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                fcntl.flock(handle.fileno(),fcntl.LOCK_UN)
        except (BlockingIOError,PermissionError,OSError):return True
    return False


class JudgeJobs:
    def __init__(self,store):
        self.store=store;self.lock=threading.Lock();self.active={};self.processes={};self.closing=False

    def dispatch_path(self, identifier):
        folder_for(identifier)
        return ROOT/'work/judge_dispatch'/(identifier+'.lock')

    def snapshot(self):
        jobs=[]
        receipts={}
        for path in DIRECTORY.glob('judge_*.controller.json'):
            receipt=strict_json_loads(path.read_text(encoding='utf-8'),'judge dispatch receipt')
            folder_for(receipt['id'])
            if path.name!=receipt['id']+'.controller.json':raise ValidationError('Judge dispatch path differs')
            receipts[receipt['id']]=receipt
        states={p.parent.name:p for p in DIRECTORY.glob('judge_*/state.json')}
        ids=sorted(set(states)|set(receipts),key=lambda identifier:max(states[identifier].stat().st_mtime if identifier in states else 0,
            (DIRECTORY/(identifier+'.controller.json')).stat().st_mtime if identifier in receipts else 0),reverse=True)[:100]
        for identifier in ids:
            path=folder_for(identifier)/'state.json'
            state=dict(receipts.get(identifier,{}))
            if path.exists():state.update(strict_json_loads(path.read_text(encoding='utf-8'),'judge job state'))
            if state.get('id')!=identifier:raise ValidationError('Judge job path identity differs')
            plan_path=path.parent/'request.json'
            if plan_path.exists():
                plan=strict_json_loads(plan_path.read_text(encoding='utf-8'),'judge frozen request')
                receipt=receipts.get(identifier)
                if receipt and (receipt['source_run']!=plan['source']['run_id'] or receipt['source_slot']!=plan['source']['slot'] or receipt['judge_model']!=plan['judge']['model'] or receipt['cohort_sha256']!=plan['independence']['cohort_sha256']):
                    raise ValidationError('Judge dispatch receipt differs from frozen source request')
                state={**dict(source_run=plan['source']['run_id'],source_slot=plan['source']['slot'],judge_model=plan['judge']['model'],total=plan['request']['max_requests'],
                              completed=len(list(path.parent.glob('observation_*.json')))),**state}
                if state['status']=='error' and 'error_category' not in state:
                    # Older actual failure files can be classified from their
                    # preserved model output without rewriting the original.
                    for raw_path in sorted(path.parent.glob('raw_*.json')):
                        raw=strict_json_loads(raw_path.read_text(encoding='utf-8'),'actual rejected judge output')
                        try:parse_judgment(raw['raw_response']['message']['content'],plan['protocol']['schema'])
                        except JudgeOutputError:state={**state,'error_category':'judge_invalid_output'}
            with self.lock:owned=state['id'] in self.active
            if state['status'] in ('queued','running','preparing') and not owned and not locked(self.dispatch_path(state['id'])) and not execution_active(path.parent):
                state={**state,'status':'interrupted','verdict':None,'error':'Judge worker is no longer active. Saved requests remain consumed; no automatic replay was sent.'}
            ledger=path.parent/'run_control.json'
            if ledger.exists():state={**state,'requests_reserved':len(strict_json_loads(ledger.read_text(encoding='utf-8'),'judge ledger')['requests'])}
            state['completed']=len(list(path.parent.glob('observation_*.json')))
            state['cancellation_requested']=(path.parent/'cancel.requested').exists() or (DIRECTORY/(identifier+'.cancel.requested')).exists()
            jobs.append(state)
        if self.store:reviews=list_reviews(self.store)
        else:
            reviews=[review_summary(self.read(p.parent.name)) for p in sorted(DIRECTORY.glob('judge_*/review.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:100]]
        batches=[]
        for path in sorted(DIRECTORY.glob('pair_*.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:100]:
            batch=strict_json_loads(path.read_text(encoding='utf-8'),'judge paired receipt')
            if path.name!=batch['id']+'.json':raise ValidationError('Judge pair path differs')
            batches.append(validate_pair_receipt(batch,receipts,reviews))
        runs=self.store.summaries() if self.store else []
        if not self.store:
            runs=[]
            from .run_records import load_run_directory
            for path in DIRECTORY.parent.glob('live_runs/*'):
                try:runs.append(load_run_directory(path)['summary'])
                except (ValidationError,OSError,KeyError,TypeError):continue
        return dict(judge_api_version=3,jobs=jobs,reviews=reviews,batches=batches,source_pairs=source_pairs(runs),protocol=protocol(),release_gate_enabled=False,storage='postgresql' if self.store else 'file',
            note='Optional real local judging; no human/domain calibration or independent judge-model claim. Historical NLI is a different evaluator.')

    def read(self,identifier):
        folder=folder_for(identifier)
        record=read_review(self.store,identifier) if self.store else read_review_bytes((folder/'review.json').read_bytes())
        if not self.store and record['version']==2:
            from .model_roles import validate_independence
            validate_independence(record,read_source(record['source']['run_id'],None))
        return record

    def attempt(self,identifier):
        folder=folder_for(identifier)
        state=strict_json_loads((folder/'state.json').read_text(encoding='utf-8'),'judge execution state')
        result=dict(id=identifier,state=state,captures=[],release_gate_enabled=False)
        for name in ('request','run_control'):
            path=folder/(name+'.json')
            if path.exists():result[name]=strict_json_loads(path.read_text(encoding='utf-8'),'judge execution evidence')
        for path in sorted(folder.glob('raw_*.json')):
            if path.stat().st_size>4*1024*1024:raise ValidationError('Judge raw evidence exceeds size bound')
            result['captures'].append(dict(file=path.name,**strict_json_loads(path.read_text(encoding='utf-8'),'judge raw evidence')))
        return result

    def prepare(self,request):
        if not isinstance(request,dict) or set(request)!={'run_id','model','case_count','max_output_tokens'}:
            raise ValidationError('Judge accepts saved run, installed model, case count and output cap only')
        count=request['case_count']
        if type(count) is not int:raise ValidationError('Judge case count must be an integer')
        validate_request({**request,'max_requests':2*count,'seed':'judge-local-v1'})
        source_record=read_source(request['run_id'],self.store)
        source_view(source_record,request['case_count'])
        if type(request['max_output_tokens']) is not int or request['max_output_tokens'] not in (256,512):
            raise ValidationError('Choose judge output cap256 or512')
        from .model_roles import build_independence
        from .judge_protocol import digest
        preflight(self.store)
        frozen=freeze([request['model']])
        independence=build_independence(source_record,dict(model=request['model'],model_digest=frozen['model_digests'][request['model']]),digest(protocol_for_source(source_record)),request['case_count'],request['max_output_tokens'])
        return dict(request=dict(request),source_slot=source_record['summary']['provider'],cohort_sha256=independence['cohort_sha256'])

    def start(self,request):
        return self.dispatch([self.prepare(request)])[0]

    def start_both(self,request):
        if not isinstance(request,dict) or set(request)!={'run_ids','model','case_count','max_output_tokens'} or not isinstance(request['run_ids'],dict) or set(request['run_ids'])!={'ollama_a','ollama_b'}:
            raise ValidationError('Judge both requires one matched source ID per model slot and shared judge/count/cap')
        plans=[self.prepare({k:v for k,v in request.items() if k!='run_ids'}|{'run_id':request['run_ids'][slot]}) for slot in ('ollama_a','ollama_b')]
        if [p['source_slot'] for p in plans]!=['ollama_a','ollama_b'] or plans[0]['cohort_sha256']!=plans[1]['cohort_sha256']:
            raise ValidationError('Judge both sources must belong to different matching A/B slots with identical questions/settings/caps')
        batch_id='pair_'+uuid.uuid4().hex
        jobs=self.dispatch(plans,batch_id)
        return dict(id=batch_id,jobs=jobs,max_requests=4*request['case_count'])

    def dispatch(self,plans,batch_id=None):
        accepted=[];leases=[];gate=threading.Event();launch={'accepted':False}
        with self.lock:
            if self.closing:raise RuntimeError('Dashboard is shutting down')
            try:
                for plan in plans:
                    slot=plan['source_slot']
                    leases.append(lock_file(ROOT/'work/judge_dispatch'/(slot+'.lock')))
                    # Legacy CLI reviews have no slot dispatch claim.
                    for path in DIRECTORY.glob('judge_*'):
                        if path.is_dir() and execution_active(path):
                            frozen_path=path/'request.json'
                            if not frozen_path.exists() or strict_json_loads(frozen_path.read_text(encoding='utf-8'),'active judge source')['source']['slot']==slot:
                                raise RuntimeError('This source slot already has an active judge execution')
                    identifier='judge_'+uuid.uuid4().hex
                    leases.append(lock_file(self.dispatch_path(identifier)))
                    request=plan['request']
                    receipt=dict(id=identifier,source_run=request['run_id'],source_slot=slot,judge_model=request['model'],
                        status='preparing',total=2*request['case_count'],completed=0,requests_reserved=0,
                        accepted_at_utc=utc(),max_output_tokens=request['max_output_tokens'],cohort_sha256=plan['cohort_sha256'],batch_id=batch_id)
                    accepted.append((receipt,request,leases[-2:]))
                DIRECTORY.mkdir(parents=True,exist_ok=True)
                for receipt,_,_ in accepted:
                    atomic_text(DIRECTORY/(receipt['id']+'.controller.json'),json.dumps(receipt,indent=2)+'\n')
                if batch_id:
                    batch=dict(id=batch_id,accepted_at_utc=utc(),jobs={r['source_slot']:r['id'] for r,_,_ in accepted},
                               run_ids={r['source_slot']:r['source_run'] for r,_,_ in accepted},cohort_sha256=plans[0]['cohort_sha256'])
                    atomic_text(DIRECTORY/(batch_id+'.json'),json.dumps(batch,indent=2)+'\n')
                threads=[]
                for receipt,request,handles in accepted:
                    self.active[receipt['id']]=dict(request=request,leases=handles)
                    threads.append(threading.Thread(target=copy_context().run,args=(self._after_accept,gate,launch,receipt['id'],request),daemon=True))
                for thread in threads:thread.start()
                launch['accepted']=True
            except Exception as exc:
                for handle in leases:handle.close()
                for receipt,_,_ in accepted:
                    self.active.pop(receipt['id'],None)
                    path=DIRECTORY/(receipt['id']+'.controller.json')
                    if path.exists():
                        try:atomic_text(path,json.dumps({**receipt,'status':'error','error_category':'dispatch_error','error':safe_reason(exc),'finished_at_utc':utc()},indent=2)+'\n')
                        except OSError:logger.error('Could not persist rejected dispatch id=%s',receipt['id'])
                # No worker starts until both validations/claims/receipts succeed.
                raise
            finally:gate.set()
        logger.info('Accepted judge dispatch jobs=%s batch=%s; GPU execution remains serial',[r['id'] for r,_,_ in accepted],batch_id)
        return [receipt for receipt,_,_ in accepted]

    def _after_accept(self,gate,launch,identifier,request):
        gate.wait()
        if launch['accepted']:self._execute(identifier,request)

    def _other_active(self):
        return [dict(status='running') for p in DIRECTORY.glob('judge_*') if p.is_dir() and execution_active(p)]

    def _execute(self,identifier,request):
        set_log_context(run_id=identifier,provider='ollama_judge',model=request['model'])
        out=folder_for(identifier);DIRECTORY.mkdir(parents=True,exist_ok=True)
        command=[sys.executable,'-m','llmregression.judge','--run-id',request['run_id'],'--model',request['model'],
            '--case-count',str(request['case_count']),'--max-output-tokens',str(request['max_output_tokens']),
            '--max-requests',str(2*request['case_count']),'--out',str(out),'--log-level',worker_log_level()]
        try:
            log_path=DIRECTORY/(identifier+'.log')
            with log_path.open('w',encoding='utf-8') as log:
                with relay_worker_log(log_path,identifier,'judge'):
                    with self.lock:
                        if self.closing:raise RuntimeError('Dashboard stopped before judge startup')
                        process=subprocess.Popen(command,cwd=ROOT,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,env=worker_environment())
                        self.processes[identifier]=process
                    code=process.wait(timeout=execution_deadline(request['case_count']))
            if code in (0,1,3):
                record=self.read(identifier)
                expected={'ADVISORY_PASS':0,'ADVISORY_FAIL':1,'INCONCLUSIVE':3}[record['summary']['verdict']]
                if code!=expected:raise ValidationError('Judge process exit and verified advisory result differ')
            elif not (out/'state.json').exists():
                raise ValidationError('Judge process ended without a saved execution state')
        except (OSError,ValueError,RuntimeError,subprocess.TimeoutExpired) as exc:
            process=self.processes.get(identifier)
            if process and process.poll() is None:process.terminate();process.wait(timeout=10)
            out.mkdir(parents=True,exist_ok=True)
            write_state(out,status='error',error=safe_reason(exc),error_category='execution_timeout' if isinstance(exc,subprocess.TimeoutExpired) else 'dispatch_error',verdict=None,release_gate_enabled=False,finished_at_utc=utc())
        finally:
            with self.lock:
                owned=self.active.pop(identifier,None);self.processes.pop(identifier,None)
                if owned:
                    for handle in owned['leases']:handle.close()
            logger.info('Judge worker finished id=%s; release gate remains independent',identifier)

    def cancel(self,request):
        if not isinstance(request,dict) or set(request)!={'id'}:raise ValidationError('Judge cancellation requires an ID only')
        folder=folder_for(request['id'])
        if not execution_active(folder) and not locked(self.dispatch_path(request['id'])):raise ValidationError('Judge execution is not active')
        text='User cancelled judge review at '+utc()
        atomic_text(DIRECTORY/(request['id']+'.cancel.requested'),text)
        if folder.exists():atomic_text(folder/'cancel.requested',text)
        logger.info('event=judge.cancel_requested id=%s; peer is unaffected',request['id'])
        return dict(id=request['id'],status='cancellation_requested')

    def close(self):
        with self.lock:
            self.closing=True
            for identifier in self.active:
                folder=folder_for(identifier)
                atomic_text(DIRECTORY/(identifier+'.cancel.requested'),'Dashboard stopped at '+utc())
                if folder.exists():atomic_text(folder/'cancel.requested','Dashboard stopped at '+utc())
            for process in self.processes.values():
                if process.poll() is None:process.terminate()
