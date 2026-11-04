"""Declared, digest-pinned model roles; never infer ancestry from tag spelling."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from .data import ValidationError, strict_json_loads
from .logging_utils import get_logger

logger = get_logger(__name__)
ROOT = Path(__file__).resolve().parents[1]


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def validate_policy(value):
    if (not isinstance(value, dict) or set(value) != {'version', 'calibration_status', 'models'}
            or type(value['version']) is not int or value['version'] != 1
            or value['calibration_status'] != 'unvalidated' or not isinstance(value['models'], list)):
        raise ValidationError('Model role policy is invalid; judge calibration is not established')
    tags, digests = set(), set()
    for item in value['models']:
        if (not isinstance(item, dict) or set(item) != {'tag', 'role', 'family', 'digest', 'source'}
                or not isinstance(item['tag'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,99}', item['tag'])
                or item['role'] not in ('generator', 'judge')
                or not isinstance(item['family'], str) or not item['family'].strip()
                or not isinstance(item['digest'], str) or not re.fullmatch(r'[0-9a-f]{64}', item['digest'])
                or not isinstance(item['source'], str) or not item['source'].startswith('https://')):
            raise ValidationError('A model role needs a pinned digest and documented base family')
        if item['tag'] in tags or item['digest'] in digests:
            raise ValidationError('Model role tags and digests must be unique; aliases cannot split roles')
        tags.add(item['tag']); digests.add(item['digest'])
    generators = [m for m in value['models'] if m['role'] == 'generator']
    judges = [m for m in value['models'] if m['role'] == 'judge']
    if len(generators) < 2 or len(judges) != 1:
        raise ValidationError('Declare at least two generators and exactly one dedicated judge')
    if judges[0]['family'] in {m['family'] for m in generators}:
        raise ValidationError('Dedicated judge must have a distinct documented base family')
    return value


def policy():
    return validate_policy(strict_json_loads((ROOT / 'config/model_roles.json').read_text(encoding='utf-8'), 'model roles'))


def declared_model(tag, role):
    entry = next((m for m in policy()['models'] if m['tag'] == tag), None)
    if entry is None:
        raise ValidationError(f'Model {tag} has no approved {role} identity/base lineage')
    if entry['role'] != role:
        raise ValidationError(f'Model {tag} is reserved for {entry["role"]}; {role} execution is blocked')
    return dict(entry)


def identity(tag, digest, role, declared=None):
    declared = validate_policy(declared) if declared is not None else policy()
    matching = next((m for m in declared['models'] if m['tag'] == tag), None)
    digest_match = next((m for m in declared['models'] if m['digest'] == digest), None)
    if digest_match and digest_match['role'] != role:
        raise ValidationError(f'Model {tag} is reserved for {digest_match["role"]}; {role} execution is blocked')
    if matching is None:
        raise ValidationError(f'Model {tag} has no approved {role} identity/base lineage; aliases are not auto-approved')
    if matching['role'] != role:
        raise ValidationError(f'Model {tag} is reserved for {matching["role"]}; {role} execution is blocked')
    if matching['digest'] != digest:
        raise ValidationError(f'Model {tag} digest changed; review and version the role policy before execution')
    return dict(matching)


def validate_generators(models, frozen, declared=None):
    declared = declared or policy()
    return [identity(tag, frozen['model_digests'][tag], 'generator', declared) for tag in models]


def describe(catalog):
    declared = policy()
    result = []
    for entry in declared['models']:
        actual = catalog.get('models', {}).get(entry['tag'])
        reason = ('Model is not cached locally' if actual is None else
                  'Cached model digest differs from the approved pin' if actual['digest'] != entry['digest'] else None)
        result.append({**entry, 'eligible': reason is None, 'reason': reason})
    return dict(policy_sha256=fingerprint(declared), calibration_status='unvalidated', models=result,
                judge_model=next(m['tag'] for m in declared['models'] if m['role'] == 'judge'))


def source_identities(record, declared):
    summary = record['summary']
    runtime = summary.get('local_runtime') or {}
    if not all(runtime.get(version, {}).get('model_digest') for version in ('baseline', 'candidate')):
        raise ValidationError('Source comparison lacks verified baseline/candidate native model digests')
    return {version: identity(summary[version + '_model'], runtime[version]['model_digest'], 'generator', declared)
            for version in ('baseline', 'candidate')}


def cohort(record, case_count, output_cap):
    summary = record['summary']
    value = dict(alignment=summary['alignment'], max_output_tokens=summary['max_output_tokens'],
                 comparison_kind=summary.get('comparison_kind', 'prompt_change'),
                 judged_case_ids=[r['id'] for r in record['cases'][:case_count]], judge_output_cap=output_cap)
    # Preserve the original five-key cohort and its hash for historical sources.
    # New sources bind the frozen generation contract without backfilling history.
    if 'generation_contract_sha256' in summary:
        contract = summary['generation_contract_sha256']
        if not isinstance(contract, str) or not re.fullmatch(r'[0-9a-f]{64}', contract):
            raise ValidationError('Source generation contract hash is invalid')
        value['generation_contract_sha256'] = contract
    return value


def build_independence(record, judge, protocol_sha256, case_count=1, output_cap=512):
    declared = policy()
    judge_role = identity(judge['model'], judge['model_digest'], 'judge', declared)
    source = source_identities(record, declared)
    # The policy excludes both declared generators, even for a single-slot review.
    if any(m['digest'] == judge_role['digest'] or m['family'] == judge_role['family']
           for m in declared['models'] if m['role'] == 'generator'):
        raise ValidationError('Judge overlaps the generator cohort')
    binding = dict(policy_sha256=fingerprint(declared), judge_digest=judge_role['digest'],
                   protocol_sha256=protocol_sha256, source_cohort=cohort(record, case_count, output_cap))
    logger.info('Judge identity eligible model=%s family=%s; calibration pending', judge_role['tag'], judge_role['family'])
    return dict(version=1, policy=declared, **binding, source_generators=source,
                cohort_sha256=fingerprint(binding), calibration_status='unvalidated')


def validate_independence(review, source_record=None):
    value = review['independence']
    if (set(value) != {'version', 'policy', 'policy_sha256', 'judge_digest', 'protocol_sha256',
                      'source_cohort', 'source_generators', 'cohort_sha256', 'calibration_status'}
            or type(value['version']) is not int or value['version'] != 1
            or value['calibration_status'] != 'unvalidated'):
        raise ValidationError('Judge eligibility record is invalid')
    declared = validate_policy(value['policy'])
    if fingerprint(declared) != value['policy_sha256'] or value['protocol_sha256'] != review['protocol_sha256']:
        raise ValidationError('Judge eligibility policy/protocol hash differs')
    judge_role = identity(review['judge']['model'], review['judge']['model_digest'], 'judge', declared)
    if value['judge_digest'] != judge_role['digest']:
        raise ValidationError('Judge eligibility digest differs')
    sources = value['source_generators']
    if set(sources) != {'baseline', 'candidate'}:
        raise ValidationError('Judge eligibility must bind both generator versions')
    for index, version in enumerate(('baseline', 'candidate')):
        item = sources[version]
        if identity(item['tag'], item['digest'], 'generator', declared) != item or item['tag'] != review['source']['generator_models'][index]:
            raise ValidationError('Judge generator role projection differs')
    binding = {k: value[k] for k in ('policy_sha256', 'judge_digest', 'protocol_sha256', 'source_cohort')}
    if fingerprint(binding) != value['cohort_sha256']:
        raise ValidationError('Judge comparison cohort differs')
    source_cohort=value['source_cohort']
    required_cohort = {'alignment','max_output_tokens','comparison_kind','judged_case_ids','judge_output_cap'}
    if (not isinstance(source_cohort,dict)
            or set(source_cohort) not in (required_cohort, required_cohort | {'generation_contract_sha256'})
            or source_cohort['alignment'] != review['source']['alignment']
            or source_cohort['judged_case_ids']!=[c['id'] for c in review['source']['cases']]
            or source_cohort['judge_output_cap']!=review['max_output_tokens']):
        raise ValidationError('Judge cohort case selection or output cap differs')
    if 'generation_contract_sha256' in source_cohort:
        contract = source_cohort['generation_contract_sha256']
        if not isinstance(contract, str) or not re.fullmatch(r'[0-9a-f]{64}', contract):
            raise ValidationError('Judge source generation contract hash is invalid')
    if review.get('self_judging') is not False:
        raise ValidationError('A dedicated judge review cannot claim self judging')
    if source_record is not None and (source_identities(source_record, declared) != sources or cohort(source_record,len(review['source']['cases']),review['max_output_tokens']) != value['source_cohort']):
        raise ValidationError('Judge eligibility differs from the original source model/cohort evidence')
    return value
