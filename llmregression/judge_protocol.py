"""Blinded pairwise protocol and validated advisory results; no generated scores."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import statistics
import math
from copy import deepcopy
from .data import ValidationError, strict_json_loads
from .schema_rules import declared_schema
from .ollama_local import validate_native_observation
from .logging_utils import get_logger

logger=get_logger(__name__)
ROOT=Path(__file__).resolve().parents[1]


class JudgeOutputError(ValidationError):
    """The model returned invalid or internally inconsistent judging data."""


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()


def protocol():
    policy=strict_json_loads((ROOT/'config/judge_policy.json').read_text(encoding='utf-8'),'judge policy')
    if not isinstance(policy,dict) or policy.get('release_gate_enabled') is not False:
        raise ValidationError('Local judge is uncalibrated: release gating cannot be enabled')
    expected={'version','release_gate_enabled','max_mean_score_drop','max_critical_regressions','min_candidate_mean_score',
              'require_candidate_correct_and_format','max_order_disagreements','num_ctx','temperature'}
    if (set(policy)!=expected or policy['version']!='gsm8k_pairwise_v1'
            or type(policy['num_ctx']) is not int or policy['num_ctx']!=4096
            or type(policy['temperature']) not in (int,float) or policy['temperature']!=0
            or type(policy['require_candidate_correct_and_format']) is not bool
            or any(type(policy[k]) not in (int,float) or not math.isfinite(policy[k]) for k in ('max_mean_score_drop','min_candidate_mean_score'))
            or not 0<=policy['max_mean_score_drop']<=4 or not 1<=policy['min_candidate_mean_score']<=5
            or any(type(policy[k]) is not int or not 0<=policy[k]<=4 for k in ('max_critical_regressions','max_order_disagreements'))):
        raise ValidationError('Judge policy fields or bounds are invalid')
    rubric=(ROOT/'config/judge_rubric.txt').read_text(encoding='utf-8')
    schema=strict_json_loads((ROOT/'config/judge_schema.json').read_text(encoding='utf-8'),'judge schema')
    declared_schema(schema)
    system=rubric+'\nJSON schema: '+json.dumps(schema,separators=(',',':'))
    return dict(policy=policy,schema=schema,rubric=rubric,system_prompt=system)


def source_view(record,case_count):
    if type(case_count) is not int or not 1<=case_count<=4 or case_count>len(record['cases']):
        raise ValidationError('Choose1–4 existing saved cases, no more than the source comparison contains')
    s=record['summary']
    if s['provider'] not in ('ollama_a','ollama_b'):
        raise ValidationError('LLM judging requires a completed genuine local comparison')
    cases=[]
    for row in record['cases'][:case_count]:
        cases.append(dict(id=row['id'],question=row['prompt'],reference=row['expected'],
            responses={v:dict(output=row[v]['output'],response_id=row[v]['response_id'],rule_passed=row[v]['passed']) for v in ('baseline','candidate')}))
    return dict(run_id=s['id'],slot=s['provider'],generator_models=[s['baseline_model'],s['candidate_model']],
                alignment=s['alignment'],cases=cases)


def source_evidence_digest(source):
    """Bind original inputs/captures; frozen rule labels may predate a rescore."""
    evidence=deepcopy(source)
    for case in evidence['cases']:
        for response in case['responses'].values():response.pop('rule_passed',None)
    return digest(evidence)


def order_mapping(seed,case_id,orientation):
    if type(orientation) is not int or orientation not in (0,1):raise ValidationError('Judge orientation must be0 or1')
    swap=(int(hashlib.sha256((seed+':'+case_id).encode()).hexdigest()[:8],16)%2)^orientation
    return dict(A='candidate' if swap else 'baseline',B='baseline' if swap else 'candidate')


def prompt_for(case,mapping):
    # Identity metadata and baseline/candidate labels are intentionally absent.
    # Exact original response strings are preserved, not stripped or rewritten.
    return json.dumps(dict(question=case['question'],reference=case['reference'],
        response_A=case['responses'][mapping['A']]['output'],response_B=case['responses'][mapping['B']]['output']),ensure_ascii=False,separators=(',',':'))


def parse_judgment(text,schema):
    try:result=strict_json_loads(text,'judge JSON')
    except ValidationError:raise JudgeOutputError('Judge returned invalid strict JSON') from None
    error=next(declared_schema(schema).iter_errors(result),None)
    if error is not None:raise JudgeOutputError('Judge output does not satisfy the declared JSON schema')
    for label in ('a','b'):
        score,correct,formatted=result[label+'_score'],result[label+'_correct'],result[label+'_format']
        if not result[label+'_reason'].strip():raise JudgeOutputError('Judge explanation is empty')
        if ((correct=='yes' and score!=(5 if formatted else 4)) or (correct!='yes' and score>3)):
            raise JudgeOutputError('Judge score contradicts its correctness/format assessment')
    a,b=result['a_score'],result['b_score']
    expected='BOTH_FAIL' if max(a,b)<=2 else 'A_BETTER' if a>b else 'B_BETTER' if b>a else 'TIE'
    if result['verdict']!=expected:raise JudgeOutputError('Judge verdict contradicts the returned scores')
    return result


def normalized(result,mapping):
    return {mapping[label.upper()]:dict(score=result[label+'_score'],correct=result[label+'_correct'],
        format_compliant=result[label+'_format'],reason=result[label+'_reason']) for label in ('a','b')}


def summarize(source,observations,policy):
    rows=[];all_agreement=[]
    for case in source['cases']:
        seen=[o for o in observations if o['case_id']==case['id']]
        if len(seen)!=2 or {o['orientation'] for o in seen}!={0,1}:
            raise ValidationError('A complete judge review requires both distinct orientations for every case')
        mapped=[normalized(o['judgment'],o['mapping']) for o in seen]
        disagreement=any(any(mapped[0][v][k]!=mapped[1][v][k] for k in ('score','correct','format_compliant')) for v in ('baseline','candidate'))
        scores={v:statistics.mean(x[v]['score'] for x in mapped) for v in ('baseline','candidate')}
        predictions={v:all(x[v]['correct']=='yes' and x[v]['format_compliant'] for x in mapped) for v in ('baseline','candidate')}
        # This is agreement with exact source rules, never human alignment.
        for x in mapped:
            for v in ('baseline','candidate'):
                all_agreement.append((x[v]['correct']=='yes' and x[v]['format_compliant'])==case['responses'][v]['rule_passed'])
        uncertain=any(x[v]['correct']=='uncertain' for x in mapped for v in ('baseline','candidate'))
        rows.append(dict(case_id=case['id'],baseline_mean_score=scores['baseline'],candidate_mean_score=scores['candidate'],
            candidate_correct_and_format=predictions['candidate'],order_disagreement=disagreement,uncertain=uncertain,
            critical_regression=scores['baseline']>=4 and scores['candidate']<=2,orientations=mapped))
    baseline=statistics.mean(r['baseline_mean_score'] for r in rows)
    candidate=statistics.mean(r['candidate_mean_score'] for r in rows)
    disagreements=sum(r['order_disagreement'] for r in rows);critical=sum(r['critical_regression'] for r in rows)
    reasons=[]
    if baseline-candidate>policy['max_mean_score_drop']:reasons.append('Candidate mean score dropped beyond the declared limit')
    if candidate<policy['min_candidate_mean_score']:reasons.append('Candidate mean score is below the declared minimum')
    if critical>policy['max_critical_regressions']:reasons.append('Critical per-case score regression exceeded the declared limit')
    if policy['require_candidate_correct_and_format'] and not all(r['candidate_correct_and_format'] for r in rows):
        reasons.append('At least one candidate was not judged correct and format compliant in both orientations')
    inconclusive=disagreements>policy['max_order_disagreements'] or any(r['uncertain'] for r in rows)
    if inconclusive:reasons.append('Swapped-order disagreement or judge uncertainty requires review')
    verdict='INCONCLUSIVE' if inconclusive else 'ADVISORY_FAIL' if reasons else 'ADVISORY_PASS'
    return dict(verdict=verdict,reasons=reasons,baseline_mean_score=baseline,candidate_mean_score=candidate,
        critical_regressions=critical,order_disagreements=disagreements,cases=rows,
        rule_agreement=dict(matched=sum(all_agreement),assessments=len(all_agreement),rate=statistics.mean(all_agreement),
                            human_validated=False),release_gate_enabled=False)


def validate_review(record):
    if (not isinstance(record,dict) or record.get('kind')!='local_llm_judge' or type(record.get('version')) is not int or record.get('version') not in (1,2) or record.get('release_gate_enabled') is not False
            or record['protocol']['policy']['release_gate_enabled'] is not False):
        raise ValidationError('Unsupported judge review or unsafe gate claim')
    if record['source_sha256']!=digest(record['source']) or record['protocol_sha256']!=digest(record['protocol']):
        raise ValidationError('Judge source/protocol identity differs')
    if record['version']==2:
        from .model_roles import validate_independence
        validate_independence(record)
    seen=set()
    for observation in record['observations']:
        case=next((c for c in record['source']['cases'] if c['id']==observation['case_id']),None)
        if case is None:raise ValidationError('Judge observation refers to an unknown source case')
        mapping=order_mapping(record['seed'],case['id'],observation['orientation'])
        if mapping!=observation['mapping']:raise ValidationError('Judge blind mapping differs from recorded seed/order')
        identity=record['judge']
        if type(observation['latency_ms']) not in (int,float) or not math.isfinite(observation['latency_ms']) or observation['latency_ms']<0:
            raise ValidationError('Judge measured latency is invalid')
        text=validate_native_observation(observation,identity,identity['model'])
        request=observation['request']
        expected=dict(model=identity['model'],messages=[dict(role='system',content=record['protocol']['system_prompt']),
            dict(role='user',content=prompt_for(case,mapping))],format=record['protocol']['schema'],stream=False,
            keep_alive=0,options={**identity['options'],'num_predict':record['max_output_tokens']})
        if request!=expected or observation['max_output_tokens']!=record['max_output_tokens']:
            raise ValidationError('Judge request differs from frozen prompts/options/schema')
        if observation['response_id'] in seen:raise ValidationError('Judge response identity was reused')
        seen.add(observation['response_id'])
        parsed=parse_judgment(text,record['protocol']['schema'])
        if parsed!=observation['judgment']:raise ValidationError('Judge parsed result differs from original native output')
    if len(record['observations'])!=2*len(record['source']['cases']):raise ValidationError('Judge observation count differs')
    result=summarize(record['source'],record['observations'],record['protocol']['policy'])
    if result!=record['summary']:raise ValidationError('Judge summary differs from verified observations')
    limits=record['request_limits']
    if (limits['requests_reserved']!=len(record['observations']) or limits['policy']['max_requests']!=2*len(record['source']['cases'])
            or limits['requests_reserved']>limits['policy']['max_requests'] or record['max_output_tokens'] not in (256,512)):
        raise ValidationError('Judge request reservations differ from complete evidence')
    logger.debug('Verified genuine judge review id=%s observations=%d',record['id'],len(seen))
    return record


def read_review_bytes(content):
    envelope=strict_json_loads(content.decode('utf-8'),'judge review')
    if not isinstance(envelope,dict) or envelope.get('sha256')!=digest(envelope.get('record')):
        raise ValidationError('Judge review checksum differs')
    try:return validate_review(envelope['record'])
    except (KeyError,TypeError,AttributeError) as exc:
        raise ValidationError('Judge evidence structure is incomplete or malformed') from None
