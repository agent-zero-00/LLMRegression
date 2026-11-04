"""Real cross-process judge dispatch leases; never a second GPU execution path."""
import os
from pathlib import Path
from .logging_utils import get_logger
from .data import ValidationError

logger = get_logger(__name__)


def lock_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open('a+b')
    try:
        handle.seek(0, 2)
        if not handle.tell():
            handle.write(b'0'); handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close()
        raise RuntimeError('This model slot already has an accepted judge review') from None


def locked(path: Path):
    if not path.exists():
        return False
    try:
        handle = lock_file(path)
    except RuntimeError:
        return True
    handle.close()
    return False


def source_pairs(runs):
    """Latest real A/B source per exact source-setting cohort, with stable IDs."""
    import json
    groups = {}
    for run in sorted(runs, key=lambda r: r['captured_at_utc'], reverse=True):
        if run['provider'] not in ('ollama_a', 'ollama_b'):
            continue
        key = json.dumps([run['alignment'], run['max_output_tokens'], run.get('comparison_kind', 'prompt_change'),
                          run.get('generation_contract_sha256')], sort_keys=True)
        groups.setdefault(key, {}).setdefault(run['provider'], run)
    pairs = []
    for group in groups.values():
        if set(group) != {'ollama_a', 'ollama_b'}:
            continue
        a, b = group['ollama_a'], group['ollama_b']
        pairs.append(dict(run_ids={slot: r['id'] for slot, r in group.items()},
                          case_count=min(a['case_count'], b['case_count']), seed=a['seed'],
                          source_output_cap=a['max_output_tokens'],
                          captured_at_utc=max(a['captured_at_utc'], b['captured_at_utc'])))
    return sorted(pairs, key=lambda r: r['captured_at_utc'], reverse=True)


def validate_pair_receipt(batch, receipts, reviews):
    """Operational pairing cannot relabel independently verified source evidence."""
    slots={'ollama_a','ollama_b'}
    if (not isinstance(batch,dict) or set(batch)!={'id','accepted_at_utc','jobs','run_ids','cohort_sha256'}
            or set(batch['jobs'])!=slots or set(batch['run_ids'])!=slots):
        raise ValidationError('Paired judge receipt structure differs')
    for slot in slots:
        identifier=batch['jobs'][slot]
        receipt=receipts.get(identifier)
        if not receipt or (receipt['batch_id'],receipt['source_slot'],receipt['source_run'],receipt['cohort_sha256'])!=(batch['id'],slot,batch['run_ids'][slot],batch['cohort_sha256']):
            raise ValidationError('Paired judge receipt source identity differs')
        review=next((r for r in reviews if r['id']==identifier),None)
        if review and (review['slot'],review['source_run'],review['cohort_sha256'])!=(slot,batch['run_ids'][slot],batch['cohort_sha256']):
            raise ValidationError('Paired judge receipt differs from verified review evidence')
    return batch
