"""Single-host public admission limits; actual model evidence stays in PostgreSQL."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import time

from .data import ValidationError, strict_json_loads
from .io_utils import atomic_text
from .logging_utils import get_logger

logger = get_logger(__name__)


class PublicLimitError(RuntimeError):
    """An admission denial, never a quality verdict or a provider API error."""


class PublicBudgetUnavailable(RuntimeError):
    """Fail closed if the durable admission state cannot be trusted."""


def validate_policy(policy):
    keys = {'daily_requests', 'case_count', 'max_output_tokens', 'max_prompt_bytes', 'min_interval_seconds'}
    if (not isinstance(policy, dict) or set(policy) != keys
            or any(type(policy[k]) is not int for k in keys)
            or policy['case_count'] != 1 or not 4 <= policy['daily_requests'] <= 100
            or policy['daily_requests'] % 2 or not 32 <= policy['max_output_tokens'] <= 16384
            or not 4096 <= policy['max_prompt_bytes'] <= 1048576
            or not 0 <= policy['min_interval_seconds'] <= 60):
        raise ValidationError('Public demo policy must declare one question and bounded shared requests/output/input/pacing')
    return dict(policy)


class PublicDemo:
    def __init__(self, root: Path, *, enabled=None, policy=None):
        value = os.getenv('LLMREGRESSION_PUBLIC_DEMO', '0')
        if value not in ('0', '1'):
            raise ValidationError('LLMREGRESSION_PUBLIC_DEMO must be0or1')
        self.enabled = value == '1' if enabled is None else enabled
        if type(self.enabled) is not bool:
            raise ValidationError('Public demo mode must be a boolean')
        self.path = root / 'work/public_demo_admission.json'
        if policy is None:
            try:
                policy = strict_json_loads((root / 'config/public_demo.json').read_text(encoding='utf-8'), 'public demo policy')
            except OSError:
                raise ValidationError('Required public demo policy is unavailable') from None
        self.policy = validate_policy(policy)
        from .settings import completion_policy
        if self.policy['max_output_tokens'] > completion_policy()['max_output_tokens']:
            raise ValidationError('Public output cap exceeds the active completion policy')

    def run_limits(self):
        return dict(max_requests=2, max_prompt_bytes=self.policy['max_prompt_bytes'],
                    max_reserved_output_tokens=2*self.policy['max_output_tokens'],
                    min_interval_seconds=self.policy['min_interval_seconds'])

    def public_request(self, request, expected_models):
        """Reject privilege escalation before runtime metadata or work dispatch."""
        required = {'provider', 'model', 'case_count', 'selection_seed', 'max_output_tokens'}
        if not isinstance(request, dict) or not required <= set(request) or set(request) - required - {'limits'}:
            raise ValidationError('Public runs accept the displayed one-question generator settings only')
        provider = request['provider']
        if (not isinstance(provider, str) or provider not in expected_models or request['model'] != expected_models[provider]
                or type(request['case_count']) is not int or request['case_count'] != 1
                or type(request['max_output_tokens']) is not int or request['max_output_tokens'] != self.policy['max_output_tokens']
                or ('limits' in request and request['limits'] != self.run_limits())):
            raise ValidationError('Public runs require the fixed generator, one question and the displayed completion/request limits')
        return {**request, 'limits': self.run_limits()}

    @staticmethod
    def _now(now=None):
        value = now or datetime.now(timezone.utc)
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise ValidationError('Public admission time must be timezone-aware')
        return value.astimezone(timezone.utc)

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix('.lock').open('a+b') as handle:
            handle.seek(0, 2)
            if not handle.tell():
                handle.write(b'0'); handle.flush()
            deadline = time.monotonic() + 3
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
                        raise PublicBudgetUnavailable('Public admission is busy; refresh before submitting again') from None
                    time.sleep(.02)
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read(self, now):
        if not self.path.exists():
            return {'version': 1, 'days': {}}
        try:
            if self.path.stat().st_size > 1024*1024:
                raise ValidationError('Admission journal requires archival review')
            value = strict_json_loads(self.path.read_text(encoding='utf-8'), 'public admission journal')
            if (not isinstance(value, dict) or set(value) != {'version', 'days'}
                    or type(value['version']) is not int or value['version'] != 1 or not isinstance(value['days'], dict)):
                raise ValidationError('Admission journal structure differs')
            identifiers = set()
            for day, record in value['days'].items():
                if date.fromisoformat(day).isoformat() != day or day > now.date().isoformat():
                    raise ValidationError('Admission journal date is invalid or the clock moved backward')
                if not isinstance(record, dict) or set(record) != {'policy', 'reservations'} or not isinstance(record['reservations'], list):
                    raise ValidationError('Admission journal window is malformed')
                saved_policy = validate_policy(record['policy'])
                for row in record['reservations']:
                    if (not isinstance(row, dict) or set(row) != {'run_id', 'provider', 'reserved_at_utc', 'requests', 'output_tokens_reserved'}
                            or not isinstance(row['run_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', row['run_id'])
                            or row['run_id'] in identifiers or row['provider'] not in ('ollama_a', 'ollama_b')
                            or type(row['requests']) is not int or row['requests'] != 2
                            or type(row['output_tokens_reserved']) is not int or row['output_tokens_reserved'] != 2*saved_policy['max_output_tokens']):
                        raise ValidationError('Admission reservation is malformed')
                    timestamp = datetime.fromisoformat(row['reserved_at_utc'])
                    if timestamp.tzinfo is None or timestamp.utcoffset() != timedelta(0) or timestamp.date().isoformat() != day:
                        raise ValidationError('Admission reservation timestamp differs')
                    identifiers.add(row['run_id'])
                if 2*len(record['reservations']) > saved_policy['daily_requests']:
                    raise ValidationError('Admission reservations exceed the original policy')
            today = value['days'].get(now.date().isoformat())
            if today and today['policy'] != self.policy:
                raise ValidationError('Current-day admission policy changed; operator review required')
            return value
        except (ValidationError, ValueError, OSError, KeyError, TypeError):
            raise PublicBudgetUnavailable('The public allowance needs operator review; browsing remains available and no work was started') from None

    def snapshot(self, *, operator, now=None):
        if not self.enabled:
            return {'enabled': False, 'operator': True}
        clock = self._now(now)
        try:
            document = self._read(clock)
            today = document['days'].get(clock.date().isoformat(), {'reservations': []})
            used = 2*len(today['reservations'])
            quota = dict(ready=True, requests_reserved_today=used,
                         remaining_requests=self.policy['daily_requests']-used, error=None)
        except PublicBudgetUnavailable as error:
            quota = dict(ready=False, requests_reserved_today=None, remaining_requests=0, error=str(error))
        return dict(enabled=True, operator=operator, operator_url='/operator',
                    policy=dict(self.policy), run_limits=self.run_limits(), **quota,
                    resets_at_utc=datetime.combine(clock.date()+timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).isoformat())

    def reserve(self, run_id, provider, *, now=None):
        clock = self._now(now)
        if not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', run_id) or provider not in ('ollama_a', 'ollama_b'):
            raise ValidationError('Public admission identity is invalid')
        try:
            with self._locked():
                document = self._read(clock)
                today = document['days'].setdefault(clock.date().isoformat(), {'policy': dict(self.policy), 'reservations': []})
                if any(row['run_id'] == run_id for record in document['days'].values() for row in record['reservations']):
                    raise ValidationError('Public admission identity already reserved; never replay it')
                if 2*len(today['reservations']) + 2 > self.policy['daily_requests']:
                    raise PublicLimitError('The shared public demo allowance is exhausted for today (UTC). Browse saved results or return after the displayed reset time')
                today['reservations'].append(dict(run_id=run_id, provider=provider, reserved_at_utc=clock.isoformat(),
                                                  requests=2, output_tokens_reserved=2*self.policy['max_output_tokens']))
                atomic_text(self.path, json.dumps(document, sort_keys=True, indent=2)+'\n')
                if os.name != 'nt':
                    directory = os.open(self.path.parent, os.O_DIRECTORY | os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
        except OSError:
            raise PublicBudgetUnavailable('Public admission could not be saved; no model work was dispatched') from None
        logger.info('event=public.admission_reserved run=%s provider=%s requests=2 output_reserved=%d',
                    run_id, provider, 2*self.policy['max_output_tokens'])
