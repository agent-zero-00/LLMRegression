"""Durable source exposure exclusions, independent of reset evaluation history."""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import os
import time
from .data import ValidationError, load_suite, strict_json_loads
from .io_utils import atomic_text

ROOT = Path(__file__).resolve().parents[1]


def _digest(spec):
    return hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _indices(values, manifest):
    if (not isinstance(values, list) or any(type(v) is not int or not 0 <= v < manifest['row_count'] for v in values)
            or len(set(values)) != len(values)):
        raise ValidationError('Source exposure indices are invalid')
    return set(values)


def known_exposures(manifest, runs_dir, *, history_path=None, protocol_dir=None):
    history_path = Path(history_path) if history_path is not None else ROOT/'data/gsm8k_exposure_history.json'
    protocol_dir = Path(protocol_dir) if protocol_dir is not None else ROOT/'config'
    result = set()
    if history_path.exists():
        saved = strict_json_loads(history_path.read_text(encoding='utf-8'), 'source exposure history')
        if not isinstance(saved, dict) or set(saved) != {'spec', 'sha256'} or not isinstance(saved['spec'], dict):
            raise ValidationError('Source exposure history fields are invalid')
        spec = saved['spec']
        if (set(spec) != {'version', 'source_sha256', 'row_indices'} or type(spec['version']) is not int
                or spec['version'] != 1 or spec['source_sha256'] != manifest['sha256'] or saved['sha256'] != _digest(spec)):
            raise ValidationError('Source exposure history identity/checksum differs')
        result.update(_indices(spec['row_indices'], manifest))
    from .campaign import validate_protocol
    for path in sorted(protocol_dir.glob('campaign_*.json')):
        protocol = strict_json_loads(path.read_text(encoding='utf-8'), 'historical campaign')
        if not isinstance(protocol, dict) or not isinstance(protocol.get('spec'), dict):
            raise ValidationError('Historical campaign metadata is malformed')
        if protocol['spec'].get('source_sha256') != manifest['sha256']:
            continue  # A distinct source revision is not an interchangeable index space.
        spec = validate_protocol(protocol, manifest)
        result.update(_indices(spec['excluded_indices'], manifest))
    for path in sorted(Path(runs_dir).glob('*/suite.json')):
        suite = load_suite(path)
        if suite.source and suite.source.get('sha256') == manifest['sha256']:
            result.update(_indices(suite.source['row_indices'], manifest))
    return result


@contextmanager
def _locked(path):
    with path.with_suffix('.lock').open('a+b') as handle:
        handle.seek(0, 2)
        if not handle.tell():
            handle.write(b'0'); handle.flush()
        deadline = time.monotonic() + 2
        while True:
            handle.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise ValidationError('Another operator owns source exposure history') from None
                time.sleep(.05)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt': msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def preserve_exposures(manifest, runs_dir, *, history_path=None, protocol_dir=None, stored_suites=()):
    path = Path(history_path) if history_path is not None else ROOT/'data/gsm8k_exposure_history.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        indices = known_exposures(manifest, runs_dir, history_path=path, protocol_dir=protocol_dir)
        for content, checksum in stored_suites:
            if hashlib.sha256(content).hexdigest() != checksum:
                raise ValidationError('Stored exposure suite checksum differs; reset must stop')
            suite = strict_json_loads(content.decode('utf-8'), 'stored source exposure suite')
            source = suite.get('source') if isinstance(suite, dict) else None
            if isinstance(source, dict) and source.get('sha256') == manifest['sha256']:
                indices.update(_indices(source.get('row_indices'), manifest))
        spec = dict(version=1, source_sha256=manifest['sha256'], row_indices=sorted(indices))
        atomic_text(path, json.dumps(dict(spec=spec, sha256=_digest(spec)), sort_keys=True, indent=2)+'\n')
    return dict(excluded_questions=len(indices), source_sha256=manifest['sha256'])
