"""Secret-safe provider failure facts; errors never stand in for generated output."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError

from .data import ValidationError, strict_json_loads
from .io_utils import atomic_text
from .logging_utils import get_logger

logger = get_logger(__name__)
SAFE_CODE = re.compile(r'^[A-Za-z0-9_.-]{1,80}$')
KNOWN_CODES = {'UNAVAILABLE','RESOURCE_EXHAUSTED','UNAUTHENTICATED','PERMISSION_DENIED',
               'INVALID_ARGUMENT','NOT_FOUND','INTERNAL','DEADLINE_EXCEEDED','CANCELLED',
               'FAILED_PRECONDITION','OUT_OF_RANGE','ABORTED','UNIMPLEMENTED','DATA_LOSS',
               'insufficient_quota','credit_balance_exhausted','invalid_api_key','rate_limit_exceeded'}


def http_category(status: int) -> str:
    if status == 429:
        return 'rate_or_quota_limit'
    if status == 402:
        return 'credit_or_budget_limit'
    if status in (401,403):
        return 'authentication_or_permission'
    if status == 408 or 500 <= status <= 599:
        return 'service_unavailable'
    return 'request_rejected'


class ProviderFailure(ValidationError):
    def __init__(self, provider: str, category: str, *, http_status: int | None = None,
                 provider_code: str | None = None, retry_after_seconds: float | None = None,
                 case_id: str | None = None, finish_reason: str | None = None):
        descriptions = {
            'local_runtime_unavailable':'Local Ollama is unavailable or timed out. Start the local server; completed responses are retained.',
            'local_model_missing':'The selected local model is not installed. Pull it in Ollama before running.',
            'provider_output_cap_violation':'Provider reported more completion tokens than the requested cap; evidence is retained and execution stopped. Already incurred usage cannot be undone.',
            'reasoning_mandatory':'This catalog model requires reasoning; disabling it is unsupported. Choose another model or review the output cap.',
            'quota_headroom_unknown':'Provider allowance could not be established; no generation was started.',
            'quota_reserve_protected':'This run would consume the protected free-request reserve; no generation was started.',
            'run_budget_exhausted':'Run request, prompt-byte or output-reservation allowance is exhausted; no new provider request was sent.',
            'cancelled':'Cancellation requested; no further provider requests will be sent. An in-flight request may finish and consume compute or provider usage.',
            'rate_or_quota_limit':'Rate or project quota limit reached; check the provider quota dashboard before resuming.',
            'insufficient_credits':'Provider rejected the request for insufficient credits; check billing before resuming.',
            'credit_or_budget_limit':'Provider rejected the credit or spending budget; inspect the provider limit before resuming.',
            'in_flight_budget':'Provider in-flight spending budget is temporarily full; wait for the indicated retry time before resuming.',
            'budget_limit':'Provider spending budget is exhausted; check its reset time or configured limit before resuming.',
            'authentication_or_permission':'Provider rejected authentication or permission; check the configured key and access.',
            'service_unavailable':'Provider service is temporarily unavailable; saved responses are retained. Resume later.',
            'network_error':'No complete provider response was received; saved responses are retained. Check connectivity before resuming.',
            'execution_timeout':'Execution exceeded its deadline; saved responses are retained. Review the log before resuming.',
            'request_rejected':'Provider rejected the request; check the model and request parameters.',
            'output_truncated':'Provider output reached its limit; no complete comparison was produced. Start a new run with a reviewed cap or prompt.',
            'abnormal_finish':'Provider response did not finish normally; raw evidence is retained for inspection.',
            'invalid_response':'Provider returned an invalid response; no successful output was substituted.',
        }
        message = descriptions.get(category,'Provider execution failed; inspect retained evidence.')
        if http_status is not None:
            message = f'HTTP {http_status}: {message}'
        self.details = dict(provider=provider,category=category,http_status=http_status,
                            provider_code=provider_code,retry_after_seconds=retry_after_seconds,
                            case_id=case_id,finish_reason=finish_reason if finish_reason and SAFE_CODE.fullmatch(finish_reason) and not finish_reason.startswith(('sk-','AIza','gsk_')) else None,message=message)
        if retry_after_seconds is not None:
            self.details['retry_not_before_utc'] = (datetime.now(timezone.utc)+timedelta(seconds=retry_after_seconds)).isoformat()
        super().__init__(message)


def from_http(provider: str, error: HTTPError) -> ProviderFailure:
    """Extract only allowlisted facts, never a raw provider message/key/header."""
    code = None
    delay = None
    limit_source = None
    limit_reason = None
    try:
        payload = json.loads(error.read(65536))
        body = payload.get('error',{}) if isinstance(payload,dict) else {}
        if isinstance(body,dict):
            value = body.get('status') or body.get('code')
            if isinstance(value,str) and value in KNOWN_CODES:
                code = value
            metadata = body.get('metadata',{})
            if isinstance(metadata,dict):
                if metadata.get('limit_source') in ('openrouter_in_flight_budget','openrouter_credits','openrouter_key_limit','openrouter_guardrail_budget','openrouter_workspace_budget'):
                    limit_source = metadata['limit_source']
                if metadata.get('reason') in ('in_flight_budget_exhausted','weight_exceeds_budget'):
                    limit_reason = metadata['reason']
            for detail in body.get('details',[]) if isinstance(body.get('details',[]),list) else []:
                if isinstance(detail,dict) and detail.get('@type') == 'type.googleapis.com/google.rpc.RetryInfo':
                    value = detail.get('retryDelay')
                    if isinstance(value,str) and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?s',value):
                        seconds = float(value[:-1])
                        if 0 <= seconds <= 86400:
                            delay = seconds
    except (ValueError,OSError,UnicodeError):
        pass
    value = error.headers.get('Retry-After') if error.headers else None
    if isinstance(value,str) and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?',value):
        seconds = float(value)
        if 0 <= seconds <= 86400:
            delay = seconds
    category = http_category(error.code)
    if error.code==402:
        category = 'in_flight_budget' if limit_source=='openrouter_in_flight_budget' else 'credit_or_budget_limit'
    if error.code==403 and limit_source in ('openrouter_key_limit','openrouter_guardrail_budget','openrouter_workspace_budget'):
        category = 'budget_limit'
    if code in ('insufficient_quota','credit_balance_exhausted'):
        category = 'insufficient_credits'
    logger.warning('Provider failure provider=%s status=%s category=%s code=%s',provider,error.code,category,code)
    failure = ProviderFailure(provider,category,http_status=error.code,provider_code=code,retry_after_seconds=delay)
    failure.details.update(limit_source=limit_source,limit_reason=limit_reason)
    return failure


def write_failure(path: Path, error: Exception, provider: str, stage: str) -> dict:
    if isinstance(error,ProviderFailure):
        facts = dict(error.details)
    else:
        from .postgres import DatabaseError
        category = 'storage_error' if isinstance(error,DatabaseError) else 'local_io_error' if isinstance(error,OSError) else 'validation_error'
        facts = dict(provider=provider,category=category,message='Execution stopped during '+stage+'; inspect the local log and saved inputs.')
    facts.update(stage=stage,observed_at_utc=datetime.now(timezone.utc).isoformat())
    text = json.dumps(facts,sort_keys=True,indent=2)+'\n'
    atomic_text(path.parent/'failure_history'/f'{uuid.uuid4().hex}.json',text)
    atomic_text(path,text)
    return facts


def read_failure(path: Path) -> dict | None:
    if not path.exists():
        return None
    value = strict_json_loads(path.read_text(encoding='utf-8'),'execution failure')
    if not isinstance(value,dict):
        raise ValidationError('Execution failure record must be an object')
    allowed = ('provider','category','http_status','provider_code','retry_after_seconds',
               'retry_not_before_utc','case_id','finish_reason','message','stage','observed_at_utc','limit_source','limit_reason')
    return {key:value[key] for key in allowed if key in value}
