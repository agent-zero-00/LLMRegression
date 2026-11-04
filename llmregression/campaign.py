"""Frozen source-disjoint evaluation protocols; no model ranking from smoke samples."""
import hashlib
import json
import math
from pathlib import Path
from .data import ValidationError, strict_json_loads
from .io_utils import atomic_text
from .logging_utils import get_logger

logger=get_logger(__name__)


def protocol_id(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()



def required_questions(half, available):
    if (type(half) not in (float, int) or not math.isfinite(half) or not 0 < half < .5
            or type(available) is not int or available < 1):
        raise ValidationError('Accuracy precision and available source count must be valid')
    denominator = half ** 2
    if not denominator or 1.959963984540054**2 * .25 / denominator > available:
        raise ValidationError('Requested precision requires more unused questions than the source provides')
    return math.ceil(1.959963984540054**2 * .25 / denominator)


def validate_protocol(protocol, manifest):
    if not isinstance(protocol,dict) or set(protocol)!={'id','spec'} or protocol['id'] != protocol_id(protocol['spec']):
        raise ValidationError('Campaign protocol checksum/fields are invalid')
    spec=protocol['spec']
    required={'source_sha256','seed','counts','excluded_indices','confidence_level','accuracy_half_width','minimum_unique_questions','sampling_unit','limitations'}
    if not isinstance(spec,dict) or set(spec)!=required or spec['source_sha256'] != manifest['sha256'] or not isinstance(spec['seed'],str) or not spec['seed']:
        raise ValidationError('Campaign source or fields are invalid')
    counts=spec['counts']
    excluded=spec['excluded_indices']
    if not isinstance(counts,dict) or set(counts)!={'development','calibration','holdout'} or any(type(v) is not int or v<1 for v in counts.values()):
        raise ValidationError('Campaign partition counts must be positive integers')
    if not isinstance(excluded,list) or len(set(excluded))!=len(excluded) or any(type(i) is not int or not 0<=i<manifest['row_count'] for i in excluded):
        raise ValidationError('Campaign exclusions are invalid')
    if sum(counts.values())>manifest['row_count']-len(excluded):
        raise ValidationError('Campaign partitions exceed the unused source rows')
    half=spec['accuracy_half_width']
    if type(half) not in (float,int) or not 0<half<.5 or spec['confidence_level']!=.95:
        raise ValidationError('Protocol currently supports 95% confidence and a half-width between 0 and .5')
    minimum=required_questions(half, manifest['row_count'])
    if spec['minimum_unique_questions']!=minimum or counts['holdout']<minimum or spec['sampling_unit']!='unique_question':
        raise ValidationError('Holdout must satisfy the declared worst-case accuracy precision calculation')
    return spec


def partition_indices(protocol, manifest, partition):
    spec=validate_protocol(protocol,manifest)
    if partition not in spec['counts']: raise ValidationError('Unknown campaign partition')
    excluded=set(spec['excluded_indices'])
    ranked=sorted((i for i in range(manifest['row_count']) if i not in excluded),key=lambda i:hashlib.sha256(f"{spec['seed']}:{i}".encode()).digest())
    offset=0
    for name in ('development','calibration','holdout'):
        count=spec['counts'][name]
        if name==partition: return ranked[offset:offset+count]
        offset+=count


def create_protocol(manifest_path: Path, out: Path, seed: str, development: int, calibration: int, half_width: float, exclude_runs: Path):
    if out.exists(): raise ValidationError('Campaign protocol already exists; do not overwrite a frozen protocol')
    from .gsm8k import _manifest
    manifest = _manifest(manifest_path)
    from .exposure_history import known_exposures
    excluded = known_exposures(manifest, exclude_runs)
    if any(type(count) is not int or count < 1 for count in (development, calibration)):
        raise ValidationError('Development and calibration counts must be positive integers')
    minimum = required_questions(half_width, manifest['row_count'] - len(excluded) - development - calibration)
    spec=dict(source_sha256=manifest['sha256'],seed=seed,counts=dict(development=development,calibration=calibration,holdout=minimum),
              excluded_indices=sorted(excluded),confidence_level=.95,accuracy_half_width=half_width,
              minimum_unique_questions=minimum,sampling_unit='unique_question',
              limitations=['Public benchmark training contamination is unknown','Accuracy precision is not paired-test power or a production SLA','Repeated answers to one question are clustered observations','Partition discipline depends on freezing prompts before holdout inspection'])
    protocol=dict(id=protocol_id(spec),spec=spec)
    validate_protocol(protocol,manifest)
    atomic_text(out,json.dumps(protocol,sort_keys=True,indent=2)+'\n')
    logger.info('Campaign frozen id=%s partitions=%s excluded=%d',protocol['id'],spec['counts'],len(excluded))
    return protocol


def evidence_status(suite):
    partition=(suite.source or {}).get('campaign')
    if not partition:
        return dict(kind='workflow_smoke',ranking_established=False,reason='No frozen disjoint holdout protocol; descriptive scores only',unique_questions=len(suite.cases))
    spec=partition['protocol']['spec']
    sufficient=partition['partition']=='holdout' and len(suite.cases)>=spec['minimum_unique_questions']
    return dict(kind='declared_holdout' if sufficient else 'development_or_partial_holdout',ranking_established=False,
                precision_sample_sufficient=sufficient,unique_questions=len(suite.cases),minimum_unique_questions=spec['minimum_unique_questions'],
                protocol_id=partition['protocol']['id'],partition=partition['partition'],
                reason='Sample criterion alone does not establish superiority; paired uncertainty, power and domain validity must also be assessed')
