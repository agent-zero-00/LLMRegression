"""Real loopback Ollama inference with pinned model and native response evidence."""
from __future__ import annotations
import hashlib
import json
import math
import statistics
import time
import os
from contextvars import ContextVar
from datetime import datetime, timezone
from urllib.parse import urlsplit
from urllib.error import HTTPError
from http.client import HTTPException
from .deadline_socket import DeadlineHTTPConnection
from .data import ValidationError, strict_json_loads
from .environment import setting
from .capture_journal import CaptureJournal
from .provider_errors import ProviderFailure,from_http
from .logging_utils import get_logger,set_log_context

logger=get_logger(__name__)
SLOTS={'ollama_a':'llama3.2:3b','ollama_b':'qwen2.5:3b'}
SOURCE='ollama_native_chat'
WORKER_WAIT_SECONDS=1800
GENERATION_RESPONSE_TIMEOUT_SECONDS=180
NATIVE_METADATA_TIMEOUT_SECONDS=10
_WORKER=ContextVar('ollama_worker',default=None)

def acquire_worker(root,cancel_path,*,timeout_seconds=WORKER_WAIT_SECONDS):
    if type(timeout_seconds) not in (int,float) or not 0<timeout_seconds<=WORKER_WAIT_SECONDS:
        raise ValidationError('Local worker timeout must be positive and at most1800 seconds')
    path=root/'work/ollama_worker.lock'
    path.parent.mkdir(parents=True,exist_ok=True)
    handle=path.open('a+b');handle.seek(0,2)
    if not handle.tell():handle.write(b'0');handle.flush()
    started=time.monotonic()
    while True:
        if cancel_path.exists():handle.close();raise ProviderFailure('ollama','cancelled')
        if time.monotonic()-started>timeout_seconds:handle.close();raise ProviderFailure('ollama','execution_timeout')
        try:
            handle.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            _WORKER.set(handle)
            logger.info('Acquired local inference execution slot')
            return
        except OSError:time.sleep(.25)

def release_worker():
    handle=_WORKER.get()
    if handle is not None:
        handle.close();_WORKER.set(None)

def endpoint(value=None):
    value=value or setting('OLLAMA_BASE_URL') or 'http://127.0.0.1:11434'
    try:
        parsed=urlsplit(value)
        port=11434 if parsed.port is None else parsed.port
    except ValueError:
        raise ValidationError('Invalid local Ollama endpoint') from None
    if parsed.scheme!='http' or parsed.hostname not in ('127.0.0.1','localhost') or parsed.username or parsed.password or parsed.path not in ('','/') or parsed.query or parsed.fragment or not 1<=port<=65535:
        raise ValidationError('Ollama endpoint must be plain HTTP on IPv4 loopback, with no credentials, path, query or fragment')
    return 'http://127.0.0.1:'+str(port)

def native(path,body=None,*,base=None,timeout=NATIVE_METADATA_TIMEOUT_SECONDS):
    if path not in ('/api/version','/api/tags','/api/chat','/api/ps','/api/show'):
        raise ValidationError('Unsupported native Ollama operation')
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 600:
        raise ValidationError('Native HTTP deadline must be finite, positive and at most600seconds')
    address = endpoint(base)
    parsed = urlsplit(address)
    try:
        encoded = json.dumps(body, allow_nan=False).encode() if body is not None else None
    except (TypeError, ValueError, UnicodeError):
        raise ValidationError('Native request cannot be serialized safely') from None
    deadline = time.monotonic() + timeout
    connection = DeadlineHTTPConnection(parsed.hostname, parsed.port, timeout=timeout, deadline=deadline)
    try:
        # http.client connects directly to the validated numeric loopback host;
        # it neither consults proxy environment settings nor follows redirects.
        connection.request('POST' if body is not None else 'GET', path, body=encoded,
                           headers={'Content-Type': 'application/json'})
        with connection.getresponse() as response:
            if not 200 <= response.status < 300:
                raise from_http('ollama', HTTPError(address + path, response.status, response.reason, response.headers, response))
            data = response.read(4 * 1024 * 1024 + 1)
            if time.monotonic() > deadline:
                raise TimeoutError('Native response deadline exceeded')
            if len(data) > 4 * 1024 * 1024:
                raise ValidationError('Local Ollama response exceeds evidence size limit')
            payload = strict_json_loads(data.decode('utf-8'), 'native Ollama JSON')
    except (TimeoutError, ConnectionError, OSError):
        raise ProviderFailure('ollama', 'local_runtime_unavailable') from None
    except (HTTPException, ValueError, UnicodeError):
        raise ProviderFailure('ollama', 'invalid_response') from None
    finally:
        connection.close()
    if not isinstance(payload,dict):raise ProviderFailure('ollama','invalid_response')
    return payload

def catalog(*,base=None):
    runtime=native('/api/version',base=base).get('version')
    records=native('/api/tags',base=base).get('models')
    if not isinstance(runtime,str) or not runtime or not isinstance(records,list):raise ValidationError('Ollama runtime/model catalog is invalid')
    models={}
    for item in records:
        if not isinstance(item,dict):continue
        name,digest=item.get('name'),item.get('digest')
        if not isinstance(name,str) or not isinstance(digest,str) or len(digest)!=64:continue
        try:int(digest,16)
        except ValueError:continue
        models[name]=dict(digest=digest,size_bytes=item.get('size'),details=item.get('details',{}))
    return dict(runtime_version=runtime,models=models,base_url=endpoint(base))

def freeze(models,*,base=None,existing=None):
    """Pin a new policy, or verify and retain a prior run's exact policy."""
    from .settings import generation_options,completion_policy,validate_generation_options,validate_completion_policy
    frozen=None
    if existing is not None:
        required={'base_url','runtime_version','model_digests','options','keep_alive','stream'}
        if (not isinstance(existing,dict) or not required<=set(existing)
                or set(existing)-required-{'completion_policy'}
                or not isinstance(existing.get('base_url'),str) or not existing['base_url']
                or not isinstance(existing.get('runtime_version'),str) or not existing['runtime_version']
                or type(existing.get('keep_alive')) is not int or existing['keep_alive']!=0
                or existing.get('stream') is not False
                or not isinstance(existing.get('model_digests'),dict) or not existing['model_digests']):
            raise ValidationError('Frozen local runtime configuration is invalid; start a new experiment')
        digests=existing['model_digests']
        for model,digest in digests.items():
            if (not isinstance(model,str) or not isinstance(digest,str) or len(digest)!=64
                    or any(char not in '0123456789abcdef' for char in digest)):
                raise ValidationError('Frozen local model identity is invalid; start a new experiment')
        frozen=dict(base_url=endpoint(existing['base_url']),runtime_version=existing['runtime_version'],
                    model_digests=dict(digests),options=validate_generation_options(existing['options']),keep_alive=0,stream=False)
        if 'completion_policy' in existing:
            frozen['completion_policy']=validate_completion_policy(existing['completion_policy'])
        if endpoint(base)!=frozen['base_url']:
            raise ValidationError('Ollama endpoint differs from the frozen experiment')
    available=catalog(base=base)
    digests={}
    for model in models:
        if not isinstance(model,str) or ':cloud' in model or '-cloud' in model or '/' in model:
            raise ValidationError('Use an installed local model tag, not a cloud model or remote repository')
        if model not in available['models']:raise ProviderFailure('ollama','local_model_missing')
        digests[model]=available['models'][model]['digest']
    if frozen is not None:
        if (not set(digests)<=set(frozen['model_digests'])
                or available['base_url']!=frozen['base_url']
                or available['runtime_version']!=frozen['runtime_version']
                or any(available['models'].get(model,{}).get('digest')!=digest
                       for model,digest in frozen['model_digests'].items())):
            raise ValidationError('Ollama model/runtime differs from the frozen experiment')
        return frozen
    return dict(base_url=available['base_url'],runtime_version=available['runtime_version'],model_digests=digests,
                options=generation_options(),completion_policy=completion_policy(),keep_alive=0,stream=False)

def journal_identity(config,model,slot):
    identity=dict(base_url=endpoint(config['base_url']),runtime_version=config['runtime_version'],
                  model_digest=config['model_digests'][model],options=config['options'],keep_alive=config['keep_alive'],slot=slot)
    if 'completion_policy' in config:
        from .settings import validate_completion_policy
        identity['completion_policy']=validate_completion_policy(config['completion_policy'])
    return identity

def payload_id(payload):
    return 'ollama-sha256:'+hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()

def validate_native_observation(observation,config,model):
    policy=None
    if 'completion_policy' in config:
        from .settings import validate_completion_policy,validate_generation_options
        policy=validate_completion_policy(config['completion_policy'])
        options=validate_generation_options(config.get('options'))
        cap=observation.get('max_output_tokens')
        request=observation.get('request')
        if type(cap) is not int or not 1<=cap<=policy['max_output_tokens']:
            raise ValidationError('Local output cap differs from the frozen completion policy')
        if (type(config.get('keep_alive')) is not int or config['keep_alive']!=0
                or not isinstance(request,dict) or request.get('model')!=model
                or request.get('options')!={**options,'num_predict':cap}
                or type(request.get('keep_alive')) is not int or request['keep_alive']!=0
                or request.get('stream') is not False):
            raise ValidationError('Native request differs from the frozen local completion policy')
    raw=observation.get('raw_response')
    if not isinstance(raw,dict) or raw.get('done') is not True or raw.get('done_reason')!='stop' or raw.get('model')!=model:
        raise ValidationError('Native Ollama evidence is incomplete or has a different model')
    if observation.get('response_id_kind')!='client_sha256_of_native_response' or observation.get('response_id')!=payload_id(raw):
        raise ValidationError('Local capture ID differs from the original native response hash')
    if observation.get('model_digest')!=config.get('model_digest'):
        raise ValidationError('Local model digest differs from frozen capture identity')
    for key in ('prompt_eval_count','eval_count','total_duration','load_duration','eval_duration','prompt_eval_duration'):
        if type(raw.get(key)) is not int or raw[key]<0:raise ValidationError('Native Ollama usage/timing is missing or invalid')
    message=raw.get('message')
    if not isinstance(message,dict) or not isinstance(message.get('content'),str) or not message['content'].strip() or message.get('tool_calls'):
        raise ValidationError('Native Ollama final answer is missing or requests an unsupported tool')
    if raw['eval_count']>observation['max_output_tokens']:raise ValidationError('Local completion exceeded its requested output cap')
    usage=observation.get('usage',{})
    if usage!={'prompt_tokens':raw['prompt_eval_count'],'completion_tokens':raw['eval_count'],'total_tokens':raw['prompt_eval_count']+raw['eval_count']}:
        raise ValidationError('Normalized local tokens differ from native counts')
    if policy is not None and usage['total_tokens']>options['num_ctx']-512:
        raise ValidationError('Native token usage exceeds the frozen local context allowance')
    return message['content']

def capture_ollama(suite,model,max_output_tokens,instructions,out,metadata_out,suite_sha256,instructions_sha256,
                   *,control,version,experiment_models,local_config,slot):
    if slot not in SLOTS:raise ValidationError('Unknown local model slot')
    from .settings import validate_completion_policy
    policy=validate_completion_policy(local_config['completion_policy']) if 'completion_policy' in local_config else None
    maximum=policy['max_output_tokens'] if policy is not None else 512
    if type(max_output_tokens) is not int or not 1<=max_output_tokens<=maximum:
        raise ValidationError('Local output cap must be a positive integer within the frozen completion policy')
    from .model_roles import validate_generators
    validate_generators([model],local_config)
    local=journal_identity(local_config,model,slot)
    identity=dict(source=SOURCE,model=model,max_output_tokens=max_output_tokens,suite_sha256=suite_sha256,
                  instructions_sha256=instructions_sha256,ollama=local)
    journal=CaptureJournal(out,suite,identity)
    for case in suite.cases[len(journal.records):]:
        set_log_context(provider=slot,case_id=case.id,version=version,model=model)
        control.check_cancelled()
        if len(instructions.encode('utf-8'))+len(case.input.encode('utf-8'))+max_output_tokens>local['options']['num_ctx']-512:
            raise ValidationError('Prompt exceeds the conservative local context allowance; reduce prompt/cap or review a larger context configuration')
        current=freeze([model],base=local['base_url'],existing=local_config)
        if journal_identity(current,model,slot)!=local:raise ValidationError('Ollama model/runtime/config changed; a new experiment is required')
        # The tag is rechecked at each request. Concurrent external model mutation
        # is unsupported; the server must be dedicated to this local experiment.
        options={**local['options'],'num_predict':max_output_tokens}
        body=dict(model=model,messages=[dict(role='system',content=instructions),dict(role='user',content=case.input)],
                  stream=False,keep_alive=0,options=options)
        ticket=control.reserve(version,case.id,model,instructions,case.input,max_output_tokens)
        started=time.perf_counter()
        logger.info('Sending real local generation model=%s case=%s version=%s',model,case.id,version)
        timeout=policy['response_timeout_seconds'] if policy is not None else GENERATION_RESPONSE_TIMEOUT_SECONDS
        try:raw=native('/api/chat',body,base=local['base_url'],timeout=timeout)
        except ProviderFailure as exc:exc.details['case_id']=case.id;raise
        latency=(time.perf_counter()-started)*1000
        journal.raw(case.id,raw)
        usage=dict(prompt_tokens=raw.get('prompt_eval_count'),completion_tokens=raw.get('eval_count'))
        if any(type(v) is not int or v<0 for v in usage.values()):raise ProviderFailure(slot,'invalid_response',case_id=case.id)
        usage['total_tokens']=sum(usage.values())
        control.observe(ticket,usage)  # Retain actual usage even when output is truncated.
        logger.info('event=generation.response_saved ordinal=%d capture=%s input_tokens=%d output_tokens=%d latency_ms=%.2f',ticket,payload_id(raw),usage['prompt_tokens'],usage['completion_tokens'],latency)
        if raw.get('done_reason')=='length':raise ProviderFailure(slot,'output_truncated',case_id=case.id,finish_reason='length')
        obs=dict(case_id=case.id,response_id=payload_id(raw),response_id_kind='client_sha256_of_native_response',
                 returned_model=raw.get('model'),model_digest=local['model_digest'],latency_ms=latency,usage=usage,
                 raw_response=raw,max_output_tokens=max_output_tokens,request=body)
        output=validate_native_observation(obs,local,model)
        after=freeze([model],base=local['base_url'],existing=local_config)
        if journal_identity(after,model,slot)!=local:raise ValidationError('Ollama model/runtime changed during generation; raw evidence retained')
        journal.append(dict(case_id=case.id,output=output),obs)
        logger.info('event=generation.capture_committed capture=%s cases_saved=%d finish=stop context_tokens=%d output_tokens=%d output_cap=%d',
                    obs['response_id'],len(journal.records),local['options']['num_ctx'],usage['completion_tokens'],max_output_tokens)
    rows=[r['row'] for r in journal.records]
    observations=[r['observation'] for r in journal.records]
    text=''.join(json.dumps(row,ensure_ascii=False)+'\n' for row in rows)
    latencies=sorted(o['latency_ms'] for o in observations)
    metadata=dict(source=SOURCE,provider_slot=slot,ollama=local,requested_model=model,
        captured_at_utc=datetime.now(timezone.utc).isoformat(),suite_id=suite.suite_id,suite_version=suite.version,
        suite_sha256=suite_sha256,instructions_sha256=instructions_sha256,response_sha256=hashlib.sha256(text.encode()).hexdigest(),
        case_count=len(rows),max_output_tokens_per_case=max_output_tokens,
        latency_ms_median=statistics.median(latencies),latency_ms_p95_nearest_rank=latencies[max(0,math.ceil(.95*len(latencies))-1)],
        total_input_tokens=sum(o['usage']['prompt_tokens'] for o in observations),total_output_tokens=sum(o['usage']['completion_tokens'] for o in observations),
        observations=observations,experiment_models=experiment_models,run_limits=control.snapshot(),
        request_parameters=dict(options={**local['options'],'num_predict':max_output_tokens},keep_alive=0,stream=False),
        response_id_kind='client_sha256_of_native_response',network_scope='local_loopback',cloud_calls=0)
    journal.finalize(out,metadata_out,metadata)
    return metadata
