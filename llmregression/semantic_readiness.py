"""Assess genuine human-label agreement; weak semantic scores never become a gate."""
import math
import random
import json
from collections import defaultdict
from .data import ValidationError
from .logging_utils import get_logger

logger=get_logger(__name__)


def categorical_agreement(tp, fp, fn, tn):
    """Binary human/evaluator agreement; undefined kappa stays explicit."""
    values=(tp,fp,fn,tn)
    if any(type(value) is not int or value < 0 for value in values):
        raise ValidationError('Agreement counts must be nonnegative integers')
    total=sum(values)
    if not total:
        return dict(count=0,observed_agreement=None,expected_agreement=None,cohen_kappa=None,
                    kappa_status='undefined_empty_sample')
    observed=(tp+tn)/total
    expected=((tp+fn)*(tp+fp)+(fp+tn)*(fn+tn))/(total*total)
    if expected == 1:
        kappa,status=None,'undefined_degenerate_marginals'
    else:
        kappa,status=(observed-expected)/(1-expected),'defined'
    return dict(count=total,observed_agreement=observed,expected_agreement=expected,
                cohen_kappa=kappa,kappa_status=status)


def wilson(successes,count):
    if count<=0: return None
    z=1.959963984540054
    p=successes/count
    denominator=1+z*z/count
    center=(p+z*z/(2*count))/denominator
    radius=z*math.sqrt(p*(1-p)/count+z*z/(4*count*count))/denominator
    return [max(0,center-radius),min(1,center+radius)]


def assess(metrics,manifest,*,min_precision=.9,max_false_positive_rate=.05):
    if metrics.get('data',{}).get('sha256')!=manifest['sha256'] or metrics['data']['revision']!=manifest['revision']:
        raise ValidationError('Semantic metrics source does not match the pinned human-label corpus')
    selection=metrics['data']['selection']
    if set(selection['train_source_ids'])&set(selection['test_source_ids']):
        raise ValidationError('Semantic calibration/test source leakage')
    counts=metrics['agreement']['test']
    if any(type(counts.get(k)) is not int or counts[k]<0 for k in ('tp','fp','fn','tn')):
        raise ValidationError('Semantic confusion counts are invalid')
    tp,fp,fn,tn=(counts[k] for k in ('tp','fp','fn','tn'))
    precision_interval=wilson(tp,tp+fp)
    false_positive_interval=wilson(fp,fp+tn)
    eligible=bool(precision_interval and false_positive_interval and precision_interval[0]>=min_precision and false_positive_interval[1]<=max_false_positive_rate)
    logger.info('Semantic calibration readiness eligible=%s precision_lcb=%s fpr_ucb=%s',eligible,precision_interval[0] if precision_interval else None,false_positive_interval[1] if false_positive_interval else None)
    return dict(evidence_criteria_met=eligible,release_gate_enabled=False,
                agreement=categorical_agreement(tp,fp,fn,tn),
                statistical_screen_validated=False,
                interval_interpretation='Response-level Wilson screening only; responses share source/model clusters. Cluster-aware uncertainty and domain validation are required.',
                production_domain_validated=False,precision=tp/(tp+fp) if tp+fp else None,
                false_positive_rate=fp/(fp+tn) if fp+tn else None,precision_wilson95=precision_interval,
                false_positive_wilson95=false_positive_interval,heldout_response_count=tp+fp+fn+tn,
                thresholds=dict(min_precision_lower_bound=min_precision,max_false_positive_upper_bound=max_false_positive_rate),
                threshold_status='engineering screening criteria; domain-specific approval still required',
                reason='Agreement/domain validation is insufficient; semantic predictions remain non-gating' if not eligible else 'Screening evidence passed; domain and deployment approval are still required')


def source_cluster_intervals(rows,*,seed='semantic-cluster-audit-2026',repetitions=2000):
    """Bootstrap genuine source clusters, keeping all model responses together."""
    clusters=defaultdict(lambda:[0,0,0,0])
    for row in rows:
        if row['split']!='test': continue
        actual,predicted=row['human_hallucination'],row['predicted_hallucination']
        index=0 if actual and predicted else 1 if predicted else 2 if actual else 3
        clusters[row['source_id']][index]+=1
    values=list(clusters.values())
    if len(values)<2: raise ValidationError('At least two source clusters are required')
    generator=random.Random(seed)
    precision,fpr,kappas=[],[],[]
    for _ in range(repetitions):
        counts=[0,0,0,0]
        for _ in values:
            sample=generator.choice(values)
            for i in range(4):counts[i]+=sample[i]
        tp,fp,fn,tn=counts
        if tp+fp: precision.append(tp/(tp+fp))
        if fp+tn: fpr.append(fp/(fp+tn))
        agreement=categorical_agreement(tp,fp,fn,tn)
        if agreement['cohen_kappa'] is not None:kappas.append(agreement['cohen_kappa'])
    def interval(items):
        if not items: return None
        items.sort()
        return [items[math.floor(.025*(len(items)-1))],items[math.ceil(.975*(len(items)-1))]]
    return dict(method='source-cluster percentile bootstrap; all model outputs per source retained',source_clusters=len(values),
                repetitions=repetitions,seed=seed,precision_95=interval(precision),false_positive_rate_95=interval(fpr),cohen_kappa_95=interval(kappas),
                limitations='Conditional on the observed benchmark sources/models; not production representativeness or unseen model calibration')


def audit_files(metrics_path,rows_path,manifest_path,dataset_dir,out):
    from .ragtruth import load_corpus,classification_metrics
    from .data import strict_json_loads,sha256_file
    from .io_utils import atomic_text
    manifest=strict_json_loads(manifest_path.read_text(encoding='utf-8'),'semantic source manifest')
    metrics=strict_json_loads(metrics_path.read_text(encoding='utf-8'),'semantic metrics')
    corpus=load_corpus(manifest_path,dataset_dir)
    originals={r.id:r for r in corpus.responses}
    rows=[strict_json_loads(line,'semantic case evidence') for line in rows_path.read_text(encoding='utf-8').splitlines()]
    seen=set()
    test=[]
    for row in rows:
        original=originals.get(row['response_id'])
        if not original or original.id in seen or (row['source_id'],row['model'],row['split'],row['human_hallucination'])!=(original.source_id,original.model,original.split,original.hallucinated):
            raise ValidationError('Semantic case IDs or human labels do not match the pinned corpus')
        seen.add(original.id)
        if row['predicted_hallucination']!=(row['support_score']<metrics['evaluator']['threshold']):
            raise ValidationError('Stored prediction differs from the declared threshold')
        if row['split']=='test':test.append(row)
    recalculated=classification_metrics([r['human_hallucination'] for r in test],[r['predicted_hallucination'] for r in test])
    if recalculated!=metrics['agreement']['test']: raise ValidationError('Semantic confusion counts differ from genuine case evidence')
    result=assess(metrics,manifest)
    result.update(evidence_scope='historical_RAGTruth_human_label_alignment',
                  evaluator_name=metrics['evaluator']['name'],human_confusion=recalculated,
                  corpus_revision=manifest['revision'])
    result.update(source_cluster_uncertainty=source_cluster_intervals(test),metrics_sha256=sha256_file(metrics_path),
                  case_results_sha256=sha256_file(rows_path),corpus_sha256=manifest['sha256'],human_label_reconciliation_verified=True)
    atomic_text(out,json.dumps(result,sort_keys=True,indent=2)+'\n')
    return result
