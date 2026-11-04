"""Durable request reservations and cooperative cancellation, never fake cost caps."""
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import time
import math
from contextlib import contextmanager
from .data import ValidationError, strict_json_loads
from .io_utils import atomic_text
from .provider_errors import ProviderFailure
from .logging_utils import get_logger

logger = get_logger(__name__)


class RunControl:
    def __init__(self, path: Path, policy: dict, *, resume: bool = False, prior_requests_known: bool = True):
        self.path = path
        self.cancel_path = path.parent / 'cancel.requested'
        self.validate_policy(policy)
        path.parent.mkdir(parents=True,exist_ok=True)
        self._execution_handle=path.with_suffix('.execution.lock').open('a+b')
        handle=self._execution_handle
        handle.seek(0,2)
        if not handle.tell(): handle.write(b'0'); handle.flush()
        handle.seek(0)
        try:
            if __import__('os').name=='nt':
                import msvcrt
                msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise ValidationError('Another process already owns this run execution') from None
        if path.exists():
            if not resume:
                raise ValidationError('Run control already exists; use explicit resume')
            self.data = strict_json_loads(path.read_text(encoding='utf-8'), 'run control')
            if not isinstance(self.data,dict) or not isinstance(self.data.get('usage'),dict):
                raise ValidationError('Request ledger must be an object with observed usage')
            if self.data.get('policy') != policy or not isinstance(self.data.get('requests'), list):
                raise ValidationError('Resume requires the original run limits')
            grants=self.data.get('allowance_extensions',[])
            if not isinstance(grants,list) or any(not isinstance(g,dict) or type(g.get('additional_requests')) is not int or not 1<=g['additional_requests']<=64 or type(g.get('additional_reserved_output_tokens')) is not int or g['additional_reserved_output_tokens']<1 for g in grants):
                raise ValidationError('Invalid explicit allowance-extension history')
            for i, record in enumerate(self.data['requests'], 1):
                if not isinstance(record,dict): raise ValidationError('Invalid request reservation')
                if record.get('ordinal') != i or type(record.get('prompt_bytes')) is not int or record['prompt_bytes'] < 0 or type(record.get('output_reserved')) is not int or record['output_reserved'] < 1:
                    raise ValidationError('Invalid request reservation ledger')
            self._bounds(0, 0, 0)
            if self.cancel_path.exists():
                self.data.setdefault('cancellation_history',[]).append(self.cancel_path.read_text(encoding='utf-8'))
                self._save()
                self.cancel_path.unlink()
        else:
            self.data = dict(policy=policy, requests=[], usage={},prior_requests_known=prior_requests_known)
            self._save()

    @staticmethod
    def validate_policy(policy):
        limits = ('max_requests', 'max_prompt_bytes', 'max_reserved_output_tokens')
        if not isinstance(policy,dict) or not set(limits)<=set(policy) or set(policy)-set(limits)-{'min_interval_seconds'} or any(type(policy[k]) is not int or policy[k] < 1 for k in limits):
            raise ValidationError('Run limits must be positive integer request/prompt-byte/output-reservation bounds')
        interval=policy.get('min_interval_seconds',0)
        if type(interval) not in (int,float) or not math.isfinite(interval) or not 0<=interval<=60:
            raise ValidationError('Request interval must be between 0 and 60 seconds')

    @contextmanager
    def _locked(self):
        """OS releases this lock after a process crash, including on Windows."""
        with self.path.with_suffix('.lock').open('a+b') as handle:
            handle.seek(0,2)
            if not handle.tell(): handle.write(b'0'); handle.flush()
            handle.seek(0)
            try:
                if __import__('os').name=='nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            except OSError:
                raise ValidationError('Another process is reserving a request for this run') from None
            try:
                yield
            finally:
                handle.seek(0)
                if __import__('os').name=='nt': msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
                else: fcntl.flock(handle.fileno(),fcntl.LOCK_UN)

    def _save(self):
        atomic_text(self.path, json.dumps(self.data, sort_keys=True, indent=2)+'\n')

    def _bounds(self, requests: int, prompt_bytes: int, output: int):
        rows, limits = self.data['requests'], self.effective_policy()
        if (len(rows)+requests > limits['max_requests'] or
            sum(r['prompt_bytes'] for r in rows)+prompt_bytes > limits['max_prompt_bytes'] or
            sum(r['output_reserved'] for r in rows)+output > limits['max_reserved_output_tokens']):
            raise ProviderFailure('local', 'run_budget_exhausted')

    def effective_policy(self):
        policy=dict(self.data['policy'])
        for grant in self.data.get('allowance_extensions',[]):
            policy['max_requests']+=grant['additional_requests']
            policy['max_reserved_output_tokens']+=grant['additional_reserved_output_tokens']
        return policy

    def extend_allowance(self, additional_requests: int, cap: int):
        """An explicit operator grant, appended rather than silently changing limits."""
        if type(additional_requests) is not int or not 1<=additional_requests<=64 or type(cap) is not int or cap<1:
            raise ValidationError('Explicit additional request allowance must be 1–64 requests')
        self.data.setdefault('allowance_extensions',[]).append(dict(additional_requests=additional_requests,
            additional_reserved_output_tokens=additional_requests*cap,granted_at_utc=datetime.now(timezone.utc).isoformat()))
        self._save()
        logger.warning('Operator explicitly extended request allowance by=%d; original policy retained',additional_requests)

    def check_cancelled(self):
        if self.cancel_path.exists():
            raise ProviderFailure('local', 'cancelled')

    def reserve(self, version: str, case_id: str, model: str, instructions: str, question: str, cap: int):
        interval=self.data['policy'].get('min_interval_seconds',0)
        if self.data['requests']:
            last=datetime.fromisoformat(self.data['requests'][-1]['reserved_at_utc'])
            elapsed=(datetime.now(timezone.utc)-last).total_seconds()
            deadline=time.monotonic()+max(0,min(interval,interval-elapsed))
            while time.monotonic()<deadline:
                self.check_cancelled()
                time.sleep(max(0,min(.2,deadline-time.monotonic())))
        with self._locked():
            self.data=strict_json_loads(self.path.read_text(encoding='utf-8'),'request ledger')
            return self._reserve(version,case_id,model,instructions,question,cap)

    def _reserve(self, version, case_id, model, instructions, question, cap):
        self.check_cancelled()
        prompt_bytes = len(instructions.encode('utf-8')) + len(question.encode('utf-8'))
        self._bounds(1, prompt_bytes, cap)
        record = dict(ordinal=len(self.data['requests'])+1, version=version, case_id=case_id,
                      model=model, prompt_bytes=prompt_bytes, output_reserved=cap,
                      request_sha256=hashlib.sha256(json.dumps([version, case_id, model, instructions, question, cap], separators=(',',':')).encode()).hexdigest(),
                      reserved_at_utc=datetime.now(timezone.utc).isoformat())
        self.data['requests'].append(record)
        self._save()  # Ambiguous timeouts and crashes still consume a reservation.
        logger.info('Reserved request ordinal=%d version=%s case=%s model=%s', record['ordinal'], version, case_id, model)
        return record['ordinal']

    def observe(self, ordinal: int, usage: dict):
        if not isinstance(usage,dict) or any(type(usage.get(k)) is not int or usage[k]<0 for k in ('prompt_tokens','completion_tokens','total_tokens')):
            raise ValidationError('Reported request usage is invalid')
        self.data['usage'][str(ordinal)] = usage
        self._save()
        if usage['completion_tokens']>self.data['requests'][ordinal-1]['output_reserved']:
            raise ProviderFailure('local','provider_output_cap_violation')

    def snapshot(self):
        return dict(policy=self.effective_policy(),original_policy=self.data['policy'],allowance_extensions=self.data.get('allowance_extensions',[]), requests_reserved=len(self.data['requests']),
                    prompt_bytes_reserved=sum(r['prompt_bytes'] for r in self.data['requests']),
                    output_tokens_reserved=sum(r['output_reserved'] for r in self.data['requests']),
                    reported_tokens=sum(u['total_tokens'] for u in self.data['usage'].values()),
                    prior_requests_known=self.data.get('prior_requests_known',True),
                    usd_cost=None, cost_status='not established; provider billing/reasoning is separate')

    def close(self):
        handle=getattr(self,'_execution_handle',None)
        if handle and not handle.closed: handle.close()

    def __del__(self):
        self.close()
