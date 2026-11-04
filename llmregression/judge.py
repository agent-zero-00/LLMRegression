"""Run genuine bounded native Ollama judging over an existing verified comparison."""
from __future__ import annotations
import argparse
from datetime import datetime,timezone
import json
from pathlib import Path
import time
import re
from contextlib import ExitStack

from .data import ValidationError
from .io_utils import atomic_text
from .judge_protocol import protocol,source_view,digest,order_mapping,prompt_for,parse_judgment,summarize,read_review_bytes,JudgeOutputError
from .judge_store import preflight,save_review,judge_lease
from .logging_utils import configure_logging,get_logger,set_log_context
from .ollama_local import freeze,native,payload_id,validate_native_observation,acquire_worker,release_worker
from .postgres import configured_store,DatabaseError
from .provider_errors import ProviderFailure
from .qa import safe_reason
from .run_control import RunControl
from .run_records import load_run_directory,RUN_ID

logger=get_logger('llmregression.judge')
ROOT=Path(__file__).resolve().parents[1]
DIRECTORY=ROOT/'results/judge_runs'
JUDGE_RESPONSE_TIMEOUT_SECONDS=240


def utc():return datetime.now(timezone.utc).isoformat()


def read_source(identifier,store):
    if not isinstance(identifier,str) or not RUN_ID.fullmatch(identifier):raise ValidationError('Invalid saved comparison ID')
    return store.read_run(identifier) if store else load_run_directory(ROOT/'results/live_runs'/identifier)


def protocol_for_source(record):
    """Select a rubric from the verified source's frozen answer protocol.

    Historical sources retain their original protocol bytes and numeric-only
    rubric. Both acceptance receipts and execution must use this same selector.
    Stored reviews continue validating against their own frozen protocol.
    """
    config = protocol()
    kind = record['summary'].get('answer_protocol', 'numeric_equals')
    if kind == 'numeric_equals':
        return config
    if kind != 'final_numeric_equals_v1':
        raise ValidationError('Source answer protocol has no supported judge rubric')
    rubric = (ROOT/'config/judge_final_answer_rubric_v1.txt').read_text(encoding='utf-8')
    if not rubric.strip():
        raise ValidationError('Final-answer judge rubric is empty')
    config['policy'] = {**config['policy'], 'version': 'gsm8k_pairwise_final_v1', 'num_ctx': 8192}
    config['rubric'] = rubric
    config['system_prompt'] = rubric + '\nJSON schema: ' + json.dumps(config['schema'], separators=(',', ':'))
    return config


def write_state(folder,**state):
    atomic_text(folder/'state.json',json.dumps(dict(id=folder.name,**state),indent=2)+'\n')


def validate_request(request):
    if not isinstance(request,dict) or set(request)!={'run_id','model','case_count','max_output_tokens','max_requests','seed'}:
        raise ValidationError('Judge request fields are invalid')
    if not isinstance(request['run_id'],str) or not RUN_ID.fullmatch(request['run_id']):raise ValidationError('Invalid saved comparison ID')
    if not isinstance(request['model'],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,99}',request['model']):
        raise ValidationError('Judge model must be an installed plain local tag')
    if type(request['case_count']) is not int or not 1<=request['case_count']<=4:raise ValidationError('Judge case count must be1–4')
    if type(request['max_output_tokens']) is not int or request['max_output_tokens'] not in (256,512):raise ValidationError('Judge cap must be256 or512')
    if type(request['max_requests']) is not int or request['max_requests']!=2*request['case_count']:
        raise ValidationError('Judge requires an explicit allowance of exactly two requests per case')
    if not isinstance(request['seed'],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}',request['seed']):raise ValidationError('Invalid judge order seed')
    from .model_roles import declared_model
    declared_model(request['model'],'judge')
    return request


def execute(request,out):
    validate_request(request)
    out=out.resolve()
    if out.parent!=DIRECTORY.resolve() or not out.name.startswith('judge_') or not RUN_ID.fullmatch(out.name):
        raise ValidationError('Judge output must be a new named directory in results/judge_runs')
    out.mkdir(parents=True,exist_ok=False)
    control=None
    started=utc()
    resources=ExitStack()
    try:
        early_stop=DIRECTORY/(out.name+'.cancel.requested')
        if early_stop.exists():raise ProviderFailure('ollama_judge','cancelled')
        store=configured_store();resources.enter_context(judge_lease(store));preflight(store)
        source_record=read_source(request['run_id'],store)
        source=source_view(source_record,request['case_count'])
        config=protocol_for_source(source_record);model=request['model'];cap=request['max_output_tokens']
        if type(cap) is not int or cap not in (256,512):raise ValidationError('Judge output cap must be256 or512')
        if not isinstance(request['seed'],str) or not 1<=len(request['seed'])<=64:raise ValidationError('Judge seed must contain1–64 characters')
        frozen=freeze([model])
        judge=dict(model=model,base_url=frozen['base_url'],runtime_version=frozen['runtime_version'],
            model_digest=frozen['model_digests'][model],options=dict(num_ctx=config['policy']['num_ctx'],temperature=0))
        from .model_roles import build_independence
        independence=build_independence(source_record,judge,digest(config),request['case_count'],cap)
        plan=dict(request=request,source=source,source_sha256=digest(source),protocol=config,protocol_sha256=digest(config),judge=judge,independence=independence)
        atomic_text(out/'request.json',json.dumps(plan,indent=2)+'\n')
        count=2*len(source['cases'])
        if type(request['max_requests']) is not int or request['max_requests']!=count:
            raise ValidationError('Judge request allowance must exactly equal two orientations per selected case')
        control=RunControl(out/'run_control.json',dict(max_requests=count,max_prompt_bytes=count*8192,max_reserved_output_tokens=count*cap))
        if early_stop.exists():atomic_text(control.cancel_path,early_stop.read_text(encoding='utf-8'))
        control.check_cancelled()
        # Validate every prompt before reserving or sending any request.
        for case in source['cases']:
            for orientation in (0,1):
                text=prompt_for(case,order_mapping(request['seed'],case['id'],orientation))
                if len(config['system_prompt'].encode())+len(text.encode())+cap>judge['options']['num_ctx']-256:
                    raise ValidationError('Judge input exceeds conservative context allowance; original answers are never truncated')
        started=utc();observations=[]
        write_state(out,status='queued',source_run=source['run_id'],judge_model=model,total=count,completed=0,started_at_utc=started)
        for case_index,case in enumerate(source['cases']):
            set_log_context(run_id=out.name,provider='ollama_judge',model=model,case_id=case['id'],version='queue')
            logger.info('event=judge.queued saved_assessments=%d total=%d',len(observations),count)
            write_state(out,status='queued',source_run=source['run_id'],judge_model=model,total=count,completed=len(observations),started_at_utc=started)
            acquire_worker(ROOT,control.cancel_path)
            try:
                for orientation in (0,1):
                    set_log_context(run_id=out.name,provider='ollama_judge',case_id=case['id'],version='judge_'+str(orientation))
                    control.check_cancelled()
                    current=freeze([model],base=judge['base_url'])
                    if current['runtime_version']!=judge['runtime_version'] or current['model_digests'][model]!=judge['model_digest']:
                        raise ValidationError('Judge model/runtime identity changed')
                    mapping=order_mapping(request['seed'],case['id'],orientation);text=prompt_for(case,mapping)
                    body=dict(model=model,messages=[dict(role='system',content=config['system_prompt']),dict(role='user',content=text)],
                        format=config['schema'],stream=False,keep_alive=0,options={**judge['options'],'num_predict':cap})
                    ticket=control.reserve('judge_'+str(orientation),case['id'],model,config['system_prompt'],text,cap)
                    write_state(out,status='running',source_run=source['run_id'],judge_model=model,total=count,completed=len(observations),started_at_utc=started)
                    logger.info('Sending real local judge request case=%s orientation=%d model=%s',case['id'],orientation,model)
                    clock=time.perf_counter()
                    raw=native('/api/chat',body,base=judge['base_url'],timeout=JUDGE_RESPONSE_TIMEOUT_SECONDS)
                    latency=(time.perf_counter()-clock)*1000
                    # Retain the actual response even if truncation/schema/semantic validation fails.
                    atomic_text(out/f'raw_{ticket}.json',json.dumps(dict(request=body,raw_response=raw),indent=2)+'\n')
                    usage=dict(prompt_tokens=raw.get('prompt_eval_count'),completion_tokens=raw.get('eval_count'))
                    if any(type(v) is not int or v<0 for v in usage.values()):raise ValidationError('Judge native token usage is invalid')
                    usage['total_tokens']=sum(usage.values());control.observe(ticket,usage)
                    logger.info('event=judge.response_saved ordinal=%d capture=%s input_tokens=%d output_tokens=%d latency_ms=%.2f',ticket,payload_id(raw),usage['prompt_tokens'],usage['completion_tokens'],latency)
                    observation=dict(case_id=case['id'],orientation=orientation,mapping=mapping,request=body,raw_response=raw,
                        response_id=payload_id(raw),response_id_kind='client_sha256_of_native_response',returned_model=raw.get('model'),
                        model_digest=judge['model_digest'],latency_ms=latency,usage=usage,max_output_tokens=cap)
                    atomic_text(out/f'capture_{ticket}.json',json.dumps(observation,indent=2)+'\n')
                    if raw.get('done_reason')=='length':raise ProviderFailure('ollama_judge','output_truncated')
                    output=validate_native_observation(observation,judge,model)
                    after=freeze([model],base=judge['base_url'])
                    if after['runtime_version']!=judge['runtime_version'] or after['model_digests'][model]!=judge['model_digest']:
                        raise ValidationError('Judge model/runtime identity changed during inference')
                    observation['judgment']=parse_judgment(output,config['schema'])
                    judgment=observation['judgment']
                    logger.info('event=judge.assessment_validated ordinal=%d mapping_A=%s mapping_B=%s a_score=%d b_score=%d a_correct=%s b_correct=%s a_format=%s b_format=%s verdict=%s',ticket,mapping['A'],mapping['B'],judgment['a_score'],judgment['b_score'],judgment['a_correct'],judgment['b_correct'],judgment['a_format'],judgment['b_format'],judgment['verdict'])
                    observations.append(observation)
                    atomic_text(out/f'observation_{ticket}.json',json.dumps(observation,indent=2)+'\n')
                    write_state(out,status='running',source_run=source['run_id'],judge_model=model,total=count,completed=len(observations),started_at_utc=started)
            finally:
                release_worker()
            # Other queued workers poll at250ms. Yield between case pairs;
            # never reserve extra requests or replay an orientation.
            if case_index+1<len(source['cases']):time.sleep(.3)
        record=dict(kind='local_llm_judge',version=2,independence=independence,id=out.name,source=source,source_sha256=digest(source),protocol=config,
            protocol_sha256=digest(config),judge=judge,seed=request['seed'],max_output_tokens=cap,observations=observations,
            summary=summarize(source,observations,config['policy']),release_gate_enabled=False,started_at_utc=started,
            finished_at_utc=utc(),request_limits=control.snapshot(),self_judging=model in source['generator_models'])
        content=(json.dumps(dict(record=record,sha256=digest(record)),indent=2,sort_keys=True)+'\n').encode()
        read_review_bytes(content)
        atomic_text(out/'review.json',content.decode())
        if store:save_review(store,content)
        write_state(out,status='completed',source_run=source['run_id'],judge_model=model,total=count,completed=len(observations),verdict=record['summary']['verdict'],finished_at_utc=utc())
        logger.info('Judge completed advisory=%s release_gate_enabled=False',record['summary']['verdict'])
        summary=record['summary'];agreement=summary['rule_agreement']
        logger.info('event=judge.evaluation_completed baseline_mean=%.2f candidate_mean=%.2f order_disagreements=%d rule_agreement=%d/%d; human_alignment=unvalidated',summary['baseline_mean_score'],summary['candidate_mean_score'],summary['order_disagreements'],agreement['matched'],agreement['assessments'])
        if summary['verdict']=='ADVISORY_PASS' and agreement['rate']<1:
            logger.warning('event=judge.rule_conflict advisory_verdict=ADVISORY_PASS; exact source rules disagree and numeric release gate is unchanged')
        return {'ADVISORY_PASS':0,'ADVISORY_FAIL':1,'INCONCLUSIVE':3}[record['summary']['verdict']]
    except (ValidationError,DatabaseError,ProviderFailure,OSError,KeyError,TypeError) as exc:
        cancelled=isinstance(exc,ProviderFailure) and exc.details['category']=='cancelled'
        reserved=control.snapshot()['requests_reserved'] if control else 0
        category='judge_invalid_output' if isinstance(exc,JudgeOutputError) else exc.details['category'] if isinstance(exc,ProviderFailure) else 'storage_error' if isinstance(exc,DatabaseError) else 'validation_or_io_error'
        write_state(out,status='cancelled' if cancelled else 'error',error=safe_reason(exc),requests_reserved=reserved,
                    error_category=category,
                    source_run=request['run_id'],judge_model=request['model'],total=request['max_requests'],
                    completed=len(list(out.glob('observation_*.json'))),started_at_utc=started,
                    verdict=None,release_gate_enabled=False,finished_at_utc=utc())
        logger.error('Judge execution stopped; no completed advisory verdict: %s',safe_reason(exc))
        return 2
    finally:
        if control:control.close()
        release_worker()
        resources.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--run-id');mode.add_argument('--import-review',type=Path)
    from .model_roles import policy
    parser.add_argument('--model',default=next(m['tag'] for m in policy()['models'] if m['role']=='judge'))
    parser.add_argument('--case-count',type=int,default=1);parser.add_argument('--max-output-tokens',type=int,choices=(256,512),default=512)
    parser.add_argument('--max-requests',type=int);parser.add_argument('--seed',default='judge-local-v1')
    parser.add_argument('--out',type=Path)
    parser.add_argument('--log-level',choices=('DEBUG','INFO','WARNING','ERROR'),default='INFO')
    args=parser.parse_args();configure_logging(args.log_level)
    try:
        if args.import_review:
            store=configured_store()
            if store is None:raise ValidationError('A configured database is required for judge evidence import')
            preflight(store)
            if args.import_review.stat().st_size>4*1024*1024:raise ValidationError('Judge review exceeds evidence size bound')
            save_review(store,args.import_review.read_bytes())
            logger.info('Imported verified judge evidence without any model request')
            return 0
        if args.out is None or args.max_requests is None:raise ValidationError('Fresh judging requires --out and explicit --max-requests')
        return execute(dict(run_id=args.run_id,model=args.model,case_count=args.case_count,max_output_tokens=args.max_output_tokens,max_requests=args.max_requests,seed=args.seed),args.out)
    except (OSError,ValidationError,DatabaseError) as exc:logger.error('Judge could not start: %s',safe_reason(exc));return 2


if __name__=='__main__':raise SystemExit(main())
