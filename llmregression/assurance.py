"""Separate evaluation facts from measured software QA execution and evidence."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import threading
import uuid
from contextvars import copy_context

from .data import ValidationError, load_gate_config, strict_json_loads
from .evaluation_identity import evaluator_identity
from .io_utils import atomic_text
from .logging_utils import get_logger,set_log_context,worker_environment,worker_log_level
from .worker_logs import relay_worker_log
from .qa import source_snapshot, read_report, record_digest, check_concerns

logger = get_logger(__name__)
ROOT = Path(__file__).resolve().parents[1]


def evaluation_policy():
    gate = load_gate_config(ROOT / 'config/gate.json')
    manifest = strict_json_loads((ROOT / 'data/gsm8k_manifest.json').read_text(encoding='utf-8'), 'source manifest')
    semantic = None
    path = ROOT / 'results/semantic_readiness.json'
    if path.exists():
        semantic = strict_json_loads(path.read_text(encoding='utf-8'), 'semantic metrology')
    return dict(kind='system_evaluation', active_method='Deterministic GSM8K numeric/format assertions',
                live_llm_judge=False,llm_judge_available=True,llm_judge_release_gate_enabled=False, gate=dict(max_new_failures=gate.max_new_failures,
                  max_pass_rate_drop=gate.max_pass_rate_drop, min_candidate_pass_rate=gate.min_candidate_pass_rate),
                dataset=manifest, evaluator=evaluator_identity(), semantic=semantic,
                supported_assertions=['numeric_equals', 'final_numeric_equals_v1', 'exact_text', 'contains', 'json_field_equals', 'json_schema'],
                schema_draft='2020-12', remote_schema_retrieval=False,
                schema_formats='format is an annotation, not an asserted format check',
                evidence_note='Human alignment is historical RAGTruth evidence when supplied, not fresh expert grading of current local runs.')


class SoftwareQA:
    def __init__(self):
        self.lock = threading.Lock()
        self.job = None
        self.directory = ROOT / 'results/software_qa'

    def snapshot(self):
        with self.lock:
            job = dict(self.job) if self.job else None
        pointer = self.directory / 'latest.json'
        report = None
        try:
            if pointer.exists():
                saved = strict_json_loads(pointer.read_text(encoding='utf-8'), 'QA pointer')
                path = (self.directory / saved['file']).resolve()
                if path.parent != self.directory.resolve() or not path.name.startswith('qa_') or path.suffix != '.json':
                    raise ValidationError('Invalid QA report path')
                report = read_report(path)
                if saved['sha256'] != record_digest(report):
                    raise ValidationError('QA pointer checksum differs')
                report = {**report, 'checks':[{**row,'concerns':row.get('concerns',check_concerns(row['id']))} for row in report['checks']],
                          'source_current': report['source_snapshot']['sha256'] == source_snapshot()['sha256']}
        except (OSError, KeyError, ValueError, TypeError):
            return dict(job=job, report=None, error='Saved software QA evidence failed integrity checks; run fresh checks.')
        integration = []
        for path in sorted(self.directory.glob('qa_integration_*.json'), key=lambda p:p.stat().st_mtime, reverse=True)[:3]:
            try:
                measured = read_report(path)
                if measured['profile'] != 'isolated_integration':
                    raise ValidationError('Unexpected integration profile')
                integration.append({**measured, 'file':path.name,
                    'checks':[{**row,'concerns':row.get('concerns',check_concerns(row['id']))} for row in measured['checks']],
                    'source_current':measured['source_snapshot']['sha256'] == source_snapshot()['sha256']})
            except (OSError, KeyError, ValueError, TypeError):
                integration.append(dict(file=path.name, error='Integration report failed integrity checks'))
        return dict(job=job, report=report, integration_reports=integration, error=None)

    def start(self):
        with self.lock:
            if self.job and self.job['status'] == 'running':
                raise RuntimeError('Software checks are already running')
            identifier = 'qa_' + uuid.uuid4().hex
            self.job = dict(id=identifier, status='running', started_at_utc=datetime.now(timezone.utc).isoformat(),
                            profile='source_and_genuine_evidence', model_requests=0)
            logger.info('event=qa.accepted id=%s profile=source_and_genuine_evidence model_requests=0',identifier)
            threading.Thread(target=copy_context().run, args=(self._execute,identifier), daemon=True).start()
            return dict(self.job)

    def _execute(self, identifier):
        set_log_context(run_id=identifier)
        self.directory.mkdir(parents=True, exist_ok=True)
        target = self.directory / (identifier + '.json')
        error = None
        try:
            # No browser-controlled command/path/profile/DB flag is accepted.
            # qa.py clears integration/runtime opt-ins in its child process.
            with target.with_suffix('.log').open('w', encoding='utf-8') as log:
                with relay_worker_log(target.with_suffix('.log'),identifier,'software_qa'):
                    result = subprocess.run([sys.executable, '-m', 'llmregression.qa', '--out', str(target),'--log-level',worker_log_level()],
                        cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        timeout=240, check=False,env=worker_environment())
            report = read_report(target)
            if result.returncode not in (0, 1) or report['successful'] != (result.returncode == 0):
                raise ValidationError('Software test exit and report disagree')
            atomic_text(self.directory / 'latest.json', json.dumps(dict(file=target.name, sha256=record_digest(report)))+'\n')
            status = report['status']
        except (OSError, ValueError, subprocess.TimeoutExpired, KeyError):
            status, error = 'error', 'Software checks could not finish or verify their report. Inspect results/software_qa logs.'
        with self.lock:
            if self.job and self.job['id'] == identifier:
                self.job.update(status=status, error=error, finished_at_utc=datetime.now(timezone.utc).isoformat())
        logger.info('Software QA job=%s status=%s', identifier, status)
