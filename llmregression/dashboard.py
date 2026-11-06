"""Loopback dashboard; optional exact HTTPS origin behind an authenticated proxy."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import threading
import uuid
import time
import os
import socket
import math
import io
from contextvars import copy_context
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .data import ValidationError, strict_json_loads
from .public_demo import PublicDemo, PublicLimitError, PublicBudgetUnavailable
from .logging_utils import configure_logging, get_logger, set_log_context, preserve_log_context, worker_environment,worker_log_level
from .worker_logs import relay_worker_log
from .run_records import load_run_directory
from .postgres import DatabaseError, configured_store
from .provider_errors import ProviderFailure, http_category, read_failure, write_failure
from .recovery import resume_plan
from .outcomes import classify_outcome
from .settings import operations, completion_policy, generation_options


logger = get_logger(__name__)
ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "results" / "live_runs"
ASSETS = Path(__file__).resolve().parent / "dashboard_assets"
PAGES = {'/': 'index.html', '/compare': 'index.html', '/history': 'history.html', '/diagnostics': 'diagnostics.html', '/evaluations': 'evaluations.html', '/qa': 'qa.html', '/evaluations/regression': 'evaluation_regression.html', '/evaluations/comparative': 'evaluation_comparative.html', '/evaluations/rules': 'evaluation_rules.html', '/evaluations/provenance': 'evaluation_provenance.html', '/evaluations/judge-alignment': 'evaluation_judge-alignment.html', '/qa/functional': 'qa_functional.html', '/qa/persistence': 'qa_persistence.html', '/qa/reliability': 'qa_reliability.html', '/qa/security': 'qa_security.html', '/evaluations/llm-judge': 'evaluation_llm_judge.html'}

PROVIDERS = {"ollama_a": ("ollama_native_chat", "llama3.2:3b"),
             "ollama_b": ("ollama_native_chat", "qwen2.5:3b")}
RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:-]{0,99}$")
SEED = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_public_origin(value: str | None) -> str | None:
    """Accept one canonical HTTPS DNS origin; never infer it from proxy headers."""
    if value in (None, ''):
        return None
    hostname = value[8:] if isinstance(value, str) and value.startswith('https://') else ''
    labels = hostname.split('.')
    if (not hostname or len(hostname) > 253 or len(labels) < 2
            or not all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)
            or not re.fullmatch(r'[a-z]{2,63}', labels[-1])):
        raise ValidationError('LLMREGRESSION_PUBLIC_ORIGIN must be one canonical https:// DNS origin with no port, path, credentials, query or fragment')
    return value


def generation_execution_deadline(case_count: int, min_interval_seconds: float = 60, response_timeout_seconds: int | None = None) -> float:
    """Bound declared work, including one native lease wait, without extra calls."""
    from .ollama_local import WORKER_WAIT_SECONDS, NATIVE_METADATA_TIMEOUT_SECONDS
    response_timeout_seconds = response_timeout_seconds if response_timeout_seconds is not None else completion_policy()['response_timeout_seconds']
    if type(response_timeout_seconds) is not int or not 180 <= response_timeout_seconds <= 600:
        raise ValidationError('Generator response deadline must be180–600seconds')
    if type(case_count) is not int or not 1 <= case_count <= 8:
        raise ValidationError('Generator deadline requires1–8cases')
    if (type(min_interval_seconds) not in (int, float) or not math.isfinite(min_interval_seconds)
            or not 0 <= min_interval_seconds <= 60):
        raise ValidationError('Generator pacing must be finite and between0and60seconds')
    # Each response checks the version/catalog before and after inference:4GETs.
    # Startup, input validation, initial freeze and final persistence get120s.
    per_response = response_timeout_seconds + 4 * NATIVE_METADATA_TIMEOUT_SECONDS + min_interval_seconds
    return WORKER_WAIT_SECONDS + 2 * case_count * per_response + 120


# Only one peer generator can occupy the semaphore. It may use any allowed
# case count/pacing; its child deadline includes a bounded external inference wait.
GENERATION_QUEUE_WAIT_SECONDS = generation_execution_deadline(8, 60, 600) + 30


def _run_path(run_id: str) -> Path:
    if not RUN_ID.fullmatch(run_id):
        raise ValidationError("invalid run identifier")
    path = (RUNS / run_id).resolve()
    if path.parent != RUNS.resolve():
        raise ValidationError("run is outside results/live_runs")
    return path


def load_run(run_id: str) -> dict[str, Any]:
    return load_run_directory(_run_path(run_id), run_id)


class DashboardState:
    def __init__(self) -> None:
        self.public_demo = PublicDemo(ROOT)
        self.lock = threading.Lock()
        self.local_worker=threading.Semaphore(1)
        self.jobs: dict[str, dict[str, Any]] = {}
        self._run_cache: dict[str, tuple[tuple[tuple[int, int], ...], dict[str, Any]]] = {}
        from .local_runtime import LocalRuntime
        self.runtime = LocalRuntime(ROOT)
        from .assurance import SoftwareQA
        self.software_qa = SoftwareQA()
        from .dashboard_events import BrowserEvents
        self.browser_events=BrowserEvents(ASSETS,PAGES)
        self.store = configured_store()
        from .judge_jobs import JudgeJobs
        self.judge = JudgeJobs(self.store)
        if self.store:
            self.store.health()
            self.store.refresh_evaluations()

    def read_run(self, run_id: str) -> dict[str, Any]:
        record = self.store.read_run(run_id) if self.store else load_run(run_id)
        # Operational logs are not immutable evaluation evidence. Add the view
        # only after verifying the run, without mutating a cached/SQL record.
        from .case_diagnostics import with_answer_diagnostics
        return {**record, 'cases':[with_answer_diagnostics(case,record['evaluation'].get('answer_kind','numeric_equals')) for case in record['cases']],
                'case_diagnostics_api_version':1,'execution_log': _execution_log(run_id)}

    def _summary(self, path: Path) -> dict[str, Any]:
        watched = [path / "suite.json", path / "baseline.jsonl", path / "candidate.jsonl",
                   path / "baseline.metadata.json", path / "candidate.metadata.json",
                   path / "comparison" / "metrics.json",
                   path / "comparison" / "case_results.jsonl"]
        snapshots = [path / "run_config" / "gate.json",
                     path / "run_config" / "baseline_instructions.txt",
                     path / "run_config" / "candidate_instructions.txt"]
        current_inputs = [ROOT / "config" / "gate.json",
                          ROOT / "config" / "gsm8k_baseline.txt",
                          ROOT / "config" / "gsm8k_candidate.txt"]
        watched.extend(snapshots if all(item.exists() for item in snapshots) else current_inputs)
        signature = tuple((stat.st_mtime_ns, stat.st_size) for item in watched
                          for stat in (item.stat(),))
        cached = self._run_cache.get(path.name)
        if cached and cached[0] == signature:
            return cached[1]
        summary = load_run(path.name)["summary"]
        self._run_cache[path.name] = (signature, summary)
        return summary

    def file_summaries(self) -> list[dict[str, Any]]:
        records=[]
        for path in RUNS.iterdir() if RUNS.exists() else []:
            if path.is_dir() and RUN_ID.fullmatch(path.name):
                try: records.append(self._summary(path))
                except (ValidationError,OSError,KeyError,TypeError):
                    logger.debug('Skipping incomplete archived run=%s',path.name)
        return records

    def snapshot(self) -> dict[str, Any]:
        runs = []
        if self.store:
            storage = self.store.health()
            runs = self.store.summaries()

        elif RUNS.exists():
            for path in RUNS.iterdir():
                if path.is_dir() and RUN_ID.fullmatch(path.name):
                    try:
                        runs.append(self._summary(path))
                    except (ValidationError, OSError, KeyError, TypeError) as exc:
                        logger.debug("Skipping incomplete dashboard run=%s reason=%s", path.name, exc)
        if not self.store:
            storage = {"mode": "files", "connected": True, "run_count": len(runs)}
        legacy_runs=[run for run in runs if run['provider'] not in PROVIDERS]
        runs=[run for run in runs if run['provider'] in PROVIDERS]
        storage={**storage,'local_run_count':len(runs),'legacy_run_count':storage.get('run_count',len(runs))-len(runs)}
        runs.sort(key=lambda item: item["captured_at_utc"], reverse=True)
        if self.store:
            attempts = self.store.attempts()
        else:
            with self.lock:
                attempts = [dict(job) for job in self.jobs.values()]
        attempts=[a for a in attempts if a['provider'] in PROVIDERS]
        for attempt in attempts:
            if attempt['status']=='error':
                attempt['failure'] = _failure(attempt)
            attempt['outcome'] = classify_outcome(attempt['status'],attempt.get('failure'))
            attempt['evaluation_available'] = any(run['id']==attempt['id'] for run in runs)
        with self.lock:
            jobs = {name:dict(job) for name,job in self.jobs.items()}
        if self.store:
            # An explicit administrative reset can remove terminal records while
            # this process remains alive. SQL evidence owns their visibility.
            persisted = {item['id'] for item in attempts} | {item['id'] for item in runs}
            jobs = {name:job for name,job in jobs.items()
                    if job['status']=='running' or job['id'] in persisted}
        seen = set()
        for attempt in attempts:
            provider = attempt['provider']
            if provider in seen:
                continue
            seen.add(provider)
            local = jobs.get(provider)
            if local and local['status']=='running' and attempt['id']==local['id'] and attempt['status']!='running':
                continue  # CLI finishes its SQL row before its parent worker exits.
            if not local or attempt['id']==local['id'] or attempt['status']=='running' or (local['status']!='running' and attempt['started_at_utc']>=local['started_at_utc']):
                jobs[provider] = _merge_attempt(local, attempt)
        for job in jobs.values():
            job['execution_log'] = _execution_log(job['id'])
            job["log_tail"] = job['execution_log']['lines']
            job["progress"] = _progress(job["id"],job["case_count"])
            job['resumable'] = False
            job['recovery_available']=False
            if job['status']=='error':
                job['failure'] = _failure(job)
                if job['failure']:
                    job['error'] = job['failure']['message']
                try:
                    plan = resume_plan(_run_path(job['id']),job)
                    job['remaining_requests'] = plan['remaining_requests']
                    job['resumable'] = not job.get('failure') or job['failure']['category'] not in ('output_truncated','abnormal_finish','request_rejected')
                    control_path=_run_path(job['id'])/'run_control.json'
                    if not control_path.exists():
                        job['resumable']=False
                        job['resume_blocked_reason']='Legacy attempt has no request ledger. Review an explicit allowance with CLI --resume --max-requests; previous attempted requests are unknown.'
                    else:
                        ledger=strict_json_loads(control_path.read_text(encoding='utf-8'),'run limits')
                        remaining_budget=max(0,ledger['policy']['max_requests']+sum(grant['additional_requests'] for grant in ledger.get('allowance_extensions',[]))-len(ledger['requests']))
                        job['remaining_request_allowance']=remaining_budget
                        if remaining_budget<plan['remaining_requests']:
                            job['resumable']=False
                            job['resume_blocked_reason']='The original request allowance cannot complete the missing responses. Review a new run; no allowance is silently expanded.'
                    job['recovery_available']=bool(control_path.exists() and (not job.get('failure') or job['failure']['category'] not in ('output_truncated','abnormal_finish','request_rejected')))
                    not_before = (job.get('failure') or {}).get('retry_not_before_utc')
                    if not_before and datetime.fromisoformat(not_before)>datetime.now(timezone.utc):
                        job['resumable'] = False
                        job['recovery_available']=False
                        job['resume_blocked_reason'] = 'Wait until the provider Retry-After time before resuming.'
                except (ValidationError,OSError,KeyError,TypeError,ValueError):
                    job['resume_blocked_reason'] = 'Saved inputs or partial capture cannot be safely resumed; inspect the run log.'
            job['outcome'] = classify_outcome(job['status'],job.get('failure'))
            job['evaluation_available'] = any(run['id']==job['id'] for run in runs)
        semantic=None
        semantic_path=ROOT/'results/semantic_readiness.json'
        if semantic_path.exists():
            try:
                value=strict_json_loads(semantic_path.read_text(encoding='utf-8'),'semantic readiness')
                semantic={k:value.get(k) for k in ('precision','false_positive_rate','release_gate_enabled','production_domain_validated','heldout_response_count','human_label_reconciliation_verified')}
            except (OSError,ValidationError,TypeError,AttributeError): semantic=None
        from .ollama_local import catalog
        try:
            local=catalog();local.update(available=True,error=None)
        except (ValidationError,OSError):
            local=dict(available=False,models={},error='Start Ollama locally and install the selected models.')
        from .model_roles import describe
        roles=describe(local)
        return {"completion_api_version":1,"generation_profile":dict(**generation_options(),**completion_policy(),answer_protocol='final_numeric_equals_v1'),"case_diagnostics_api_version":1,"observability_api_version":1,"model_roles":roles,"page_routes":[route for route in PAGES if route!='/'],"assurance_api_version":1,"judge_api_version":3,"runtime_control":self.runtime.status(local['available']),"local_runtime":local,"semantic_readiness":semantic,"dashboard_schema": 8, "storage": storage, "runs": runs, "jobs": jobs,
                "attempts": attempts, "job": None,
                "providers": {name: {"default_model": item[1],
                                     "available": local["available"], "model_installed":item[1] in local["models"]}
                              for name, item in PROVIDERS.items()}}

    def start(self, request: Any, *, public: bool = False) -> dict[str, Any]:
        if public:
            request = self.public_demo.public_request(request, {key: value[1] for key, value in PROVIDERS.items()})
        required={"provider","model","case_count","selection_seed","max_output_tokens"}
        if not isinstance(request,dict) or not required<=set(request) or set(request)-required-{'baseline_model','candidate_model','limits'}:
            raise ValidationError("run request fields are invalid")
        provider, model = request["provider"], request["model"]
        count, cap, seed = request["case_count"], request["max_output_tokens"], request["selection_seed"]
        if not isinstance(provider, str) or provider not in PROVIDERS or not isinstance(model, str) or not MODEL_ID.fullmatch(model):
            raise ValidationError("provider or model ID is invalid")
        if type(count) is not int or not 1 <= count <= 8:
            raise ValidationError("case_count must be between 1 and 8")
        max_cap = completion_policy()['max_output_tokens']
        if type(cap) is not int or not 32 <= cap <= max_cap:
            raise ValidationError(f"max_output_tokens must be between32and{max_cap}")
        if not isinstance(seed, str) or not SEED.fullmatch(seed):
            raise ValidationError("selection_seed is invalid")
        baseline_model=request.get('baseline_model',model)
        candidate_model=request.get('candidate_model',model)
        if any(not isinstance(m,str) or not MODEL_ID.fullmatch(m) for m in (baseline_model,candidate_model)):
            raise ValidationError('Baseline/candidate model IDs are invalid')
        if candidate_model!=model: raise ValidationError('model must match candidate_model')
        if 'baseline_model' in request and baseline_model==candidate_model:
            raise ValidationError('For model migration choose different baseline and candidate tags, or turn migration off')
        from .run_control import RunControl
        limits=request.get('limits',dict(max_requests=2*count,max_prompt_bytes=1048576,max_reserved_output_tokens=2*count*cap))
        limits={**limits,'min_interval_seconds':limits.get('min_interval_seconds',6)} if isinstance(limits,dict) else limits
        RunControl.validate_policy(limits)
        if limits['max_requests']<2*count or limits['max_reserved_output_tokens']<2*count*cap:
            raise ValidationError('Limits cannot complete the requested comparison; increase the explicit allowance or reduce cases/cap')
        request={**request,'limits':limits}
        if 'baseline_model' in request or 'candidate_model' in request:
            request.update(baseline_model=baseline_model,candidate_model=candidate_model)
        from .model_roles import declared_model
        for tag in (baseline_model,candidate_model):declared_model(tag,'generator')
        from .ollama_local import freeze
        request['ollama']=freeze([baseline_model,candidate_model])
        from .model_roles import validate_generators
        validate_generators([baseline_model,candidate_model],request['ollama'])
        if self.store:
            self.store.health()
        with self.lock:
            if self.jobs.get(provider,{}).get("status") == "running":
                raise RuntimeError(f"{provider} is already running; the other provider can run independently")
            run_id = f"dashboard_{provider}_{datetime.now(timezone.utc):%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}"
            if public:
                # Commit the shared admission before SQL claims or worker dispatch.
                # Failed/ambiguous admissions are conservative reservations, never refunded.
                self.public_demo.reserve(run_id, provider)
            self.jobs[provider] = {"id": run_id, "provider": provider, "model": model,
                        "case_count": count, "selection_seed": seed,
                        "max_output_tokens": cap,
                        "status": "running", "exit_code": None, "error": None,
                        "started_at_utc": datetime.now(timezone.utc).isoformat()}
            self.jobs[provider].update({k:v for k,v in request.items() if k in ("baseline_model","candidate_model","limits","ollama")})
            job = dict(self.jobs[provider])
            if self.store:
                try:
                    job['claim_token'] = self.store.begin_attempt(run_id,request)
                    self.store.maintain_lease(run_id,job['claim_token'])
                except Exception:
                    del self.jobs[provider]
                    raise
        threading.Thread(target=copy_context().run, args=(self._execute,job,cap), daemon=True).start()
        logger.info("Dashboard started run=%s provider=%s model=%s cases=%d cap=%d",
                    run_id, provider, model, count, cap)
        return {key:value for key,value in job.items() if key != 'claim_token'}

    def resume(self, request: Any) -> dict[str, Any]:
        if not isinstance(request,dict) or 'run_id' not in request or set(request)-{'run_id','additional_requests'} or not isinstance(request['run_id'],str):
            raise ValidationError('Resume requires one saved run identifier')
        run_id = request['run_id']
        additional=request.get('additional_requests',0)
        if type(additional) is not int or not 0<=additional<=64:
            raise ValidationError('Additional request allowance must be 0–64')
        path = _run_path(run_id)
        with self.lock:
            if any(j['id']==run_id and j['status']=='running' for j in self.jobs.values()):
                raise RuntimeError('Previous worker is still finishing; refresh before resuming')
        attempts = self.store.attempts() if self.store else list(self.jobs.values())
        attempt = next((row for row in attempts if row['id']==run_id),None)
        if not attempt or attempt['status']!='error' or attempt['provider'] not in PROVIDERS:
            raise ValidationError('Only a failed supported provider attempt can be resumed')
        facts = _failure(attempt)
        if facts and facts['category'] in ('output_truncated','abnormal_finish','request_rejected'):
            raise ValidationError('This failure needs a reviewed new run; original request settings cannot change during resume')
        if facts and facts.get('retry_not_before_utc') and datetime.fromisoformat(facts['retry_not_before_utc'])>datetime.now(timezone.utc):
            raise ValidationError('Provider Retry-After time has not elapsed')
        plan = resume_plan(path,attempt)
        provider = attempt['provider']
        frozen = {key:attempt[key] for key in ('provider','model','case_count','selection_seed','max_output_tokens')}
        frozen.update({k:attempt[k] for k in ('baseline_model','candidate_model','limits','ollama') if k in attempt})
        if 'limits' not in frozen:
            raise ValidationError('Legacy resume needs an explicitly reviewed CLI request allowance; prior attempted requests were not recorded')
        ledger_path=path/'run_control.json'
        if not ledger_path.exists():
            raise ValidationError('Saved request ledger is missing; dashboard resume cannot establish the remaining allowance')
        if ledger_path.exists():
            ledger=strict_json_loads(ledger_path.read_text(encoding='utf-8'),'request allowance')
            allowance=ledger['policy']['max_requests']+sum(g['additional_requests'] for g in ledger.get('allowance_extensions',[]))
            if allowance+additional<len(ledger['requests'])+plan['remaining_requests']:
                raise ValidationError('Original allowance is insufficient; explicitly approve the missing request allowance')
        from .ollama_local import freeze
        current=freeze([attempt.get('baseline_model',attempt['model']),attempt.get('candidate_model',attempt['model'])],existing=attempt.get('ollama'))
        from .model_roles import validate_generators
        validate_generators(list(current['model_digests']),current)
        if current!=attempt.get('ollama'):raise ValidationError('Local model/runtime changed; start a new experiment')
        with self.lock:
            if not self.store and self.jobs.get(provider,{}).get('status')=='running':
                raise RuntimeError(f'{provider} is already running')
            job = dict(id=run_id,**frozen,additional_requests=additional,status='running',exit_code=None,error=None,resumed=True,
                       started_at_utc=datetime.now(timezone.utc).isoformat(),remaining_requests=plan['remaining_requests'])
            if self.store:
                job['claim_token'] = self.store.begin_attempt(run_id,frozen,resume=True)
                self.store.maintain_lease(run_id,job['claim_token'])
            # Acknowledge the old Stop only after ownership and identity checks.
            # Preserve its timestamp in the durable ledger before queueing again.
            from .run_control import RunControl
            try:
                control=RunControl(path/'run_control.json',frozen['limits'],resume=True)
                control.close()
            except (ValidationError,OSError):
                if self.store:self.store.finish_attempt(run_id,'error','Resume could not acquire the saved request ledger',claim_token=job['claim_token'])
                raise
            self.jobs[provider] = {key:value for key,value in job.items() if key!='claim_token'}
        threading.Thread(target=copy_context().run,args=(self._execute,job,frozen['max_output_tokens']),daemon=True).start()
        logger.info('Dashboard resume run=%s provider=%s remaining_requests=%d',run_id,provider,plan['remaining_requests'])
        return {key:value for key,value in job.items() if key!='claim_token'}

    def cancel(self, request: Any):
        if not isinstance(request,dict) or set(request)!={'run_id'} or not isinstance(request['run_id'],str):
            raise ValidationError('Cancellation requires a run identifier')
        run_id=request['run_id']
        _run_path(run_id)
        attempts=self.store.attempts() if self.store else list(self.jobs.values())
        if not any(j['id']==run_id and j['status']=='running' for j in attempts):
            raise ValidationError('Only an active run can be cancelled')
        from .io_utils import atomic_text
        atomic_text(_run_path(run_id)/'cancel.requested',datetime.now(timezone.utc).isoformat()+'\n')
        logger.info('event=generation.cancel_requested run=%s; current in-flight request may finish',run_id)
        return dict(id=run_id,cancel_requested=True,message='Stop after the current request. An in-flight local request may finish and consume compute.')

    def _execute(self, job: dict[str, Any], cap: int) -> None:
        # Both submissions are accepted, while one comparison executes.
        import time
        set_log_context(run_id=job['id'],provider=job['provider'],model=job['model'])
        logger.info('event=generation.queued run=%s queue_deadline_seconds=%.0f',job['id'],GENERATION_QUEUE_WAIT_SECONDS)
        started=time.monotonic()
        with self.lock:self.jobs[job['provider']]['execution_phase']='queued'
        acquired=False
        try:
            while not acquired:
                if (_run_path(job['id'])/'cancel.requested').exists():raise ProviderFailure(job['provider'],'cancelled')
                if time.monotonic()-started>GENERATION_QUEUE_WAIT_SECONDS:raise ProviderFailure(job['provider'],'execution_timeout')
                acquired=self.local_worker.acquire(timeout=.25)
            with self.lock:self.jobs[job['provider']]['execution_phase']='inference'
            logger.info('event=generation.worker_started; native inference-slot acquisition is separately logged')
            self._execute_owned(job,cap)
        except ProviderFailure as exc:
            logger.warning('event=generation.queue_stopped category=%s',exc.details['category'])
            write_failure(_run_path(job['id'])/'failure.json',exc,job['provider'],'local_queue')
            if self.store:self.store.finish_attempt(job['id'],'error',str(exc),claim_token=job.get('claim_token'))
            with self.lock:self.jobs[job['provider']].update(status='error',error=str(exc))
        finally:
            if acquired:self.local_worker.release()

    def _execute_owned(self, job: dict[str, Any], cap: int) -> None:
        run_id = job["id"]
        command = [sys.executable, "-m", "llmregression", "run-live",
                   "--provider", job["provider"],
                   "--dataset-manifest", str(ROOT / "data" / "gsm8k_manifest.json"),
                   "--dataset-file", str(ROOT / "data" / "external" / "GSM8K" / "test.jsonl"),
                   "--case-count", str(job["case_count"]),
                   "--selection-seed", job["selection_seed"],
                   "--model", job["model"], "--max-output-tokens", str(cap),
                   "--baseline-instructions", str(ROOT / "config" / "gsm8k_baseline.txt"),
                   "--candidate-instructions", str(ROOT / "config" / "gsm8k_candidate.txt"),
                   "--config", str(ROOT / "config" / "gate.json"),
                   "--out", str(RUNS / run_id), "--log-level", worker_log_level()]
        if job.get('baseline_model',job['model'])!=job.get('candidate_model',job['model']):
            command[command.index('--candidate-instructions')+1]=str(ROOT/'config/gsm8k_baseline.txt')
        log_path = _log_path(run_id)
        if self.store:
            command.extend(['--attempt-token',job['claim_token']])
        limits=job.get('limits')
        if limits:
            command.extend(['--min-request-interval',str(limits.get('min_interval_seconds',6)),'--max-requests',str(limits['max_requests']),'--max-prompt-bytes',str(limits['max_prompt_bytes']),'--max-reserved-output-tokens',str(limits['max_reserved_output_tokens'])])
        if job.get('baseline_model'):
            command.extend(['--baseline-model',job['baseline_model'],'--candidate-model',job['candidate_model']])
        if job.get('resumed'):
            command.extend(['--resume'])
            if job.get('additional_requests'): command.extend(['--additional-requests',str(job['additional_requests'])])
            for flag,name in (('--baseline-instructions','baseline_instructions.txt'),('--candidate-instructions','candidate_instructions.txt'),('--config','gate.json')):
                command[command.index(flag)+1] = str(RUNS/run_id/'run_config'/name)
        status, code, error = "error", None, None
        response_timeout = job.get('ollama',{}).get('completion_policy',{}).get('response_timeout_seconds',180)
        deadline = generation_execution_deadline(job['case_count'], (limits or {}).get('min_interval_seconds', 6), response_timeout)
        logger.info('event=generation.execution_budget process_deadline_seconds=%.0f cases=%d; request/token allowances unchanged',deadline,job['case_count'])
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a" if job.get('resumed') else "w", encoding="utf-8") as log:
                log.flush();offset=log.tell()
                log.write(f"[LLMRegression execution started {datetime.now(timezone.utc).isoformat()}]\n")
                log.flush()
                with relay_worker_log(log_path,run_id,'generation',offset=offset):
                    result = subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL,
                                            stdout=log, stderr=subprocess.STDOUT,
                                            timeout=deadline, check=False,env=worker_environment())
            code = result.returncode
            if code in (0, 1):
                summary = self.read_run(run_id)["summary"]
                if (not summary["report_consistent"] or
                    summary["gate_passed"] != (code == 0) or
                    summary["provider"] != job["provider"] or
                    summary["model"] != job["model"] or
                    summary["baseline_model"] != job.get("baseline_model",job["model"]) or
                    summary["case_count"] != job["case_count"] or
                    summary["max_output_tokens"] != cap or
                    summary["seed"] != job["selection_seed"]):
                    raise ValidationError("fresh dashboard run disagrees with its requested settings or gate exit")
                status = "passed" if code == 0 else "gate_failed"
            else:
                facts = _failure(job)
                error = facts['message'] if facts else "Provider or validation error; inspect the run log."
        except subprocess.TimeoutExpired:
            failure = ProviderFailure(job['provider'],'execution_timeout')
            error = str(failure)
            try:
                write_failure(RUNS/run_id/'failure.json',failure,job['provider'],'dashboard_execution')
            except OSError:
                logger.error('Could not save deadline failure run=%s',run_id)
        except (OSError, ValidationError, KeyError, TypeError, DatabaseError) as exc:
            logger.error("Dashboard run=%s failed validation: %s", run_id, exc)
            error = "Run artifacts could not be verified; inspect the terminal log."
            try:
                facts = write_failure(RUNS/run_id/'failure.json',exc,job['provider'],'dashboard_execution')
                error = facts['message']
            except OSError:
                logger.error('Could not save execution failure run=%s',run_id)
        if self.store:
            try:
                self.store.finish_attempt(run_id, status, error,claim_token=job.get('claim_token'))
            except DatabaseError as exc:
                logger.error("Could not record dashboard attempt failure run=%s: %s", run_id, exc)
        with self.lock:
            active = self.jobs.get(job['provider'])
            if active and active["id"] == run_id:
                active.update({"status": status, "exit_code": code, "error": error,
                                 "execution_phase": "finished",
                                 "finished_at_utc": datetime.now(timezone.utc).isoformat()})
        logger.info("Dashboard finished run=%s status=%s exit_code=%s", run_id, status, code)


def _log_path(run_id: str) -> Path:
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValidationError('invalid run identifier')
    return ROOT / "work" / "dashboard_logs" / f"{run_id}.log"


def _merge_attempt(local: dict | None, attempt: dict) -> dict:
    """Only an identical attempt can inherit process-local worker metadata."""
    return {**(local if local and local['id'] == attempt['id'] else {}), **attempt}


def _failure(job: dict) -> dict | None:
    """Use retained facts, or narrowly derive a legacy HTTP status from its actual log."""
    try:
        path = _log_path(job['id'])
        text = path.read_text(encoding='utf-8',errors='replace') if path.exists() else ''
        markers = re.findall(r'\[LLMRegression execution started ([^\]]+)\]',text)
        if markers:
            text = text.rsplit('[LLMRegression execution started ',1)[1]
        facts = read_failure(_run_path(job['id'])/'failure.json')
        if facts and (not markers or datetime.fromisoformat(facts['observed_at_utc'])>=datetime.fromisoformat(markers[-1])):
            return facts
        if text:
            matches = re.findall(r'(?:Gemini|OpenRouter) HTTP error status=(\d{3})',text)
            if matches:
                status = int(matches[-1])
                facts = ProviderFailure(job['provider'],http_category(status),http_status=status).details
                facts['evidence_source'] = 'historical_run_log'
                return facts
    except (ValidationError,OSError,TypeError,KeyError,ValueError):
        return None
    return None


def _progress(run_id: str, count: int) -> dict[str, int]:
    completed = {}
    for version in ('baseline','candidate'):
        journal = _run_path(run_id) / f'{version}.journal.json'
        metadata = _run_path(run_id) / f'{version}.metadata.json'
        try:
            data = strict_json_loads((journal if journal.exists() else metadata).read_text(encoding='utf-8'), 'capture progress')
            completed[version] = len(data.get('records',data.get('observations',[])))
        except (OSError,ValidationError,TypeError,AttributeError):
            completed[version] = 0
    return dict(**completed,total=count*2)


def _log_tail(run_id: str) -> list[str]:
    return _execution_log(run_id)['lines']


def _execution_log(run_id: str) -> dict[str, Any]:
    """Bounded read of a real optional log; absence never erases saved evidence."""
    path = _log_path(run_id)
    record = dict(run_id=run_id, line_limit=12, line_character_limit=400,
                  available=False, lines=[], reason=None)
    try:
        with path.open('rb') as handle:
            handle.seek(0, 2)
            offset = max(0, handle.tell() - 16384)
            handle.seek(offset)
            text = handle.read(16384).decode('utf-8', errors='replace')
        # Do not present a fragment cut from the middle of a UTF-8/log line.
        lines = text.splitlines()
        if offset and lines:
            lines = lines[1:]
        record.update(available=True, lines=[line[:400] for line in lines[-12:]])
    except FileNotFoundError:
        record['reason'] = 'No terminal log is retained for this run. Verified answers remain available.'
    except OSError:
        record['reason'] = 'The terminal log could not be read. Verified answers remain available; check local file access.'
    return record



class _DeadlineSocketReader(io.RawIOBase):
    """Bound all underlying header/body reads by one monotonic input deadline."""
    def __init__(self, connection, timeout):
        super().__init__()
        self.connection, self.timeout = connection, timeout
        self.deadline = None

    def readable(self):
        return True

    def arm(self):
        self.deadline = time.monotonic() + self.timeout

    def disarm(self):
        self.deadline = None
        self.connection.settimeout(self.timeout)

    def readinto(self, buffer):
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('HTTP input deadline exceeded')
            self.connection.settimeout(min(self.timeout, remaining))
        return self.connection.recv_into(buffer)


class DashboardHandler(BaseHTTPRequestHandler):
    state: DashboardState

    def setup(self):
        super().setup()
        timeout = self.server.limits.http_timeout_seconds if hasattr(self.server, 'limits') else operations().http_timeout_seconds
        self.connection.settimeout(timeout)
        original = self.rfile
        self._input_reader = _DeadlineSocketReader(self.connection, timeout)
        self.rfile = io.BufferedReader(self._input_reader)
        original.close()

    def _input_done(self):
        self._input_reader.disarm()

    def handle_one_request(self):
        self._input_reader.arm()
        try:
            super().handle_one_request()
        finally:
            self._input_done()

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            # The peer can also disconnect before request parsing starts.
            self.close_connection = True
            logger.debug('Dashboard client disconnected before request completion')

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self._input_done()
        try:
            self._write_response(status, body, content_type)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            # Navigation can cancel an in-flight poll. A closed client cannot
            # receive an error response; do not retry or classify this as a run error.
            self.close_connection = True
            logger.debug('Dashboard client disconnected status=%s', status)

    def _write_response(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header('X-Request-ID',getattr(self,'request_id','unassigned'))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; connect-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)
        path=self.path.split('?',1)[0]
        safe_path=path if re.fullmatch(r'/[A-Za-z0-9_./-]{0,180}',path) else '/[unrecognized]'
        level=40 if int(status)>=500 else 30 if int(status)>=400 else 10 if self.command=='GET' and path not in PAGES else 20
        elapsed=(time.perf_counter()-getattr(self,'request_started',time.perf_counter()))*1000
        logger.log(level,'event=http.completed method=%s path=%s status=%s duration_ms=%.2f bytes=%d',self.command,safe_path,int(status),max(0,elapsed),len(body))

    def _json(self, status: HTTPStatus, value: Any) -> None:
        self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        port = self.server.server_address[1]
        return len(self.headers.get_all('Host', [])) == 1 and self.headers.get("Host") in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _origin_ok(self) -> bool:
        port = self.server.server_address[1]
        allowed = {None, f'http://127.0.0.1:{port}', f'http://localhost:{port}'}
        public_origin = getattr(self.server, 'public_origin', None)
        if public_origin is not None:
            allowed.add(public_origin)
        return self.headers.get('Origin') in allowed

    def _framing_ok(self):
        lengths = self.headers.get_all('Content-Length', [])
        if (self.headers.get_all('Transfer-Encoding') or len(lengths) > 1
                or (lengths and not re.fullmatch(r'[0-9]{1,10}', lengths[0]))
                or len(self.headers.get_all('Origin', [])) > 1
                or len(self.headers.get_all('Content-Type', [])) > 1
                or (self.command == 'GET' and lengths and int(lengths[0]) != 0)):
            self.close_connection = True
            self._json(HTTPStatus.BAD_REQUEST, {'error': 'Ambiguous or unsupported HTTP request framing'})
            return False
        return True

    def _is_operator(self):
        # Public mode requires a private loopback upstream. Caddy overwrites this
        # header in EVERY route; untrusted forwarded headers never grant access.
        demo = getattr(self.state, 'public_demo', None) if hasattr(self, 'state') else None
        if not demo or not demo.enabled:
            return True
        return self.client_address[0] == '127.0.0.1' and self.headers.get_all('X-LLMRegression-Access') == ['operator']

    def _begin_request(self):
        self.request_id=uuid.uuid4().hex;self.request_started=time.perf_counter()
        set_log_context(request_id=self.request_id)

    @preserve_log_context
    def do_GET(self) -> None:
        self._begin_request()
        if not self._framing_ok(): return
        if not self._host_ok():
            self._json(HTTPStatus.FORBIDDEN, {"error": "invalid Host header"})
            return
        self._input_done()
        path = self.path.split("?", 1)[0]
        try:
            if path == "/api/state":
                snapshot = self.state.snapshot()
                snapshot["access"] = self.state.public_demo.snapshot(operator=self._is_operator())
                self._json(HTTPStatus.OK, snapshot)
            elif path == '/api/evaluations':
                from .assurance import evaluation_policy
                self._json(HTTPStatus.OK, evaluation_policy())
            elif path == '/api/judge':
                self._json(HTTPStatus.OK,self.state.judge.snapshot())
            elif path.startswith('/api/judge/reviews/'):
                self._json(HTTPStatus.OK,self.state.judge.read(path.removeprefix('/api/judge/reviews/')))
            elif path.startswith('/api/judge/attempts/'):
                self._json(HTTPStatus.OK,self.state.judge.attempt(path.removeprefix('/api/judge/attempts/')))
            elif path == '/api/qa':
                self._json(HTTPStatus.OK, self.state.software_qa.snapshot())
            elif path == '/api/archive':
                records=self.state.store.summaries() if self.state.store else self.state.file_summaries()
                self._json(HTTPStatus.OK,{'runs':[r for r in records if r['provider'] not in PROVIDERS], 'read_only':True})
            elif path.startswith("/api/runs/"):
                self._json(HTTPStatus.OK, self.state.read_run(path.removeprefix("/api/runs/")))
            elif path in PAGES or path in {'/dashboard.css','/dashboard.js','/assurance.js','/judge.js','/observability.js'}:
                name = PAGES.get(path, path[1:])
                kind = 'text/html' if name.endswith('.html') else 'text/css' if name.endswith('.css') else 'text/javascript'
                self._send(HTTPStatus.OK, (ASSETS / name).read_bytes(), f"{kind}; charset=utf-8")
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except DatabaseError as exc:
            logger.error("Dashboard database read failed: %s", exc)
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc),"outcome":classify_outcome('error',{'category':'storage_error'})})
        except (ValidationError, OSError, KeyError, TypeError) as exc:
            logger.warning("Dashboard read failed path=%s reason=%s", path, exc)
            self._json(HTTPStatus.NOT_FOUND, {"error": "run is unavailable or failed validation"})

    @preserve_log_context
    def do_POST(self) -> None:
        self._begin_request()
        if not self._framing_ok(): return
        if not self._host_ok() or not self._origin_ok():
            self._discard_rejected_body()
            self._json(HTTPStatus.FORBIDDEN, {"error": "request origin is not allowed"})
            return
        if self.path not in ("/api/ui-events","/api/runs","/api/resume","/api/cancel","/api/runtime/start","/api/qa","/api/judge","/api/judge/both","/api/judge/cancel") or self.headers.get_content_type() != "application/json":
            self._discard_rejected_body()
            self._json(HTTPStatus.NOT_FOUND, {"error": "unsupported endpoint or content type"})
            return
        if not self._is_operator() and self.path not in ('/api/runs', '/api/ui-events'):
            self._discard_rejected_body()
            self._json(HTTPStatus.FORBIDDEN, {"error": "Operator sign-in is required for this action", "category": "access_denied"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 2048:
                raise ValidationError("request body must be between 1 and 2048 bytes")
            body = self.rfile.read(length)
            self._input_done()
            if len(body) != length:
                raise ValidationError('Incomplete HTTP request body; no action dispatched')
            request = strict_json_loads(body.decode("utf-8"), "dashboard request")
            if self.path=='/api/ui-events':
                accepted=self.state.browser_events.record(request)
                self._json(HTTPStatus.ACCEPTED if accepted else HTTPStatus.TOO_MANY_REQUESTS,{'recorded':accepted})
                return
            if self.path in ('/api/judge','/api/judge/both','/api/judge/cancel'):
                self._json(HTTPStatus.ACCEPTED,self.state.judge.cancel(request) if self.path.endswith('/cancel') else self.state.judge.start_both(request) if self.path.endswith('/both') else self.state.judge.start(request))
                return
            if self.path == '/api/qa':
                if request != {}:
                    raise ValidationError('Software QA accepts an empty object only; integration flags/commands are never accepted')
                self._json(HTTPStatus.ACCEPTED, self.state.software_qa.start())
                return
            if self.path == '/api/runtime/start':
                if request != {}:
                    raise ValidationError('Runtime start accepts an empty object only; no command, path, model or generation settings are accepted')
                self._json(HTTPStatus.ACCEPTED, self.state.runtime.start())
                return
            self._json(HTTPStatus.ACCEPTED, self.state.resume(request) if self.path=='/api/resume' else self.state.cancel(request) if self.path=='/api/cancel' else self.state.start(request, public=not self._is_operator()))
        except DatabaseError as exc:
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc),"outcome":classify_outcome('error',{'category':'storage_error'})})
        except PublicLimitError as exc:
            self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": str(exc), "category": "public_allowance_exhausted", "action_started": False})
        except PublicBudgetUnavailable as exc:
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc), "category": "public_admission_unavailable", "action_started": False})
        except RuntimeError as exc:
            self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except TimeoutError:
            self.close_connection = True
            self._json(HTTPStatus.REQUEST_TIMEOUT, {'error': 'HTTP body deadline exceeded; no action dispatched'})
        except (ValueError, UnicodeError, ValidationError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc),"outcome":classify_outcome('error',{'category':'validation_error'})})

    def _discard_rejected_body(self) -> None:
        """Bound unread-body TCP reset races without parsing or dispatching data.

        Called only after the framing guard. Closing HTTP/1.0 with a small body
        still in flight can reset Windows clients before they receive403/404.
        """
        self.close_connection = True
        timeout = self.connection.gettimeout()
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if 1 <= length <= 2048:
                deadline = time.monotonic() + min(timeout if timeout is not None else .25, .25)
                remaining = length
                while remaining:
                    budget = deadline - time.monotonic()
                    if budget <= 0:
                        break
                    self.connection.settimeout(budget)
                    chunk = self.rfile.read1(remaining)
                    if not chunk:
                        break
                    remaining -= len(chunk)
        except (OSError, ValueError):
            pass
        finally:
            self.connection.settimeout(timeout)

    def log_message(self, format: str, *args: Any) -> None:
        # Never log a raw request line/query string or parser-supplied text.
        # Completed app responses have status/duration/request ID above.
        logger.debug('event=http.parser activity received')


class LocalDashboardServer(ThreadingHTTPServer):
    # Windows requires exclusive ownership. POSIX SO_REUSEADDR permits a
    # quick restart after closed HTTP connections; SO_REUSEPORT stays disabled.
    allow_reuse_address=os.name != 'nt'

    def __init__(self, *args, limits=None, **kwargs):
        self.public_origin = validate_public_origin(os.getenv('LLMREGRESSION_PUBLIC_ORIGIN'))
        self.limits = limits or operations()
        self._connections = threading.BoundedSemaphore(self.limits.http_max_connections)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._connections.acquire(blocking=False):
            # Do not create a waiting thread or block the accept loop on a slow peer.
            try:
                request.settimeout(.1)
                body = b'{"error":"Dashboard connection limit reached; retry later"}'
                request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nConnection: close\r\nRetry-After: 1\r\nContent-Type: application/json\r\nContent-Length: '
                                + str(len(body)).encode('ascii') + b'\r\n\r\n' + body)
            except OSError:
                logger.debug('Saturated HTTP peer disconnected')
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def server_bind(self):
        if os.name=='nt':self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        super().server_bind()


def serve(port: int | None = None, *, auto_start_runtime: bool = True) -> None:
    if port is None: port = operations().dashboard_port
    if not 0 <= port <= 65535:
        raise ValueError("port must be between 0 and 65535")
    # Reject a bad hosting boundary before creating runtime/database state.
    validate_public_origin(os.getenv('LLMREGRESSION_PUBLIC_ORIGIN'))
    state = DashboardState()
    handler = type("LocalDashboardHandler", (DashboardHandler,), {"state": state})
    with LocalDashboardServer(("127.0.0.1", port), handler) as server:
        logger.info("Dashboard listening at http://127.0.0.1:%d", server.server_address[1])
        print(f"LLMRegression dashboard: http://127.0.0.1:{server.server_address[1]}", flush=True)
        if auto_start_runtime and not state.runtime.externally_managed:
            state.runtime.start()
        try:
            server.serve_forever(poll_interval=0.25)
        finally:
            state.judge.close()
            state.runtime.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the local two-model Ollama regression dashboard")
    parser.add_argument("--port", type=int, help='Override validated dashboard_port deployment setting')
    parser.add_argument("--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default="INFO")
    parser.add_argument('--no-auto-start-runtime', action='store_true', help='Do not start a dashboard-owned Ollama child on startup')
    parser.add_argument('--log-file',type=Path,help='Optional UTF-8 session log; rotates at10MiB with3backups')
    parser.add_argument('--json-logs',action='store_true',help='Use structured JSON console/session records')
    args = parser.parse_args()
    try:
        configure_logging(args.log_level,json_format=args.json_logs,log_file=args.log_file)
        serve(args.port, auto_start_runtime=not args.no_auto_start_runtime)
    except KeyboardInterrupt:
        logger.info("Dashboard stopped")
    except DatabaseError as exc:
        logger.error("Dashboard cannot start: %s", exc)
        raise SystemExit(2) from None
    except ValidationError as exc:
        logger.error('Dashboard configuration rejected: %s', exc)
        raise SystemExit(2) from None
    except OSError as exc:
        logger.error('Dashboard could not bind/start on port=%s: %s. Stop the existing project server or choose --port with a free local port.', args.port if args.port is not None else 'configured default', exc)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
