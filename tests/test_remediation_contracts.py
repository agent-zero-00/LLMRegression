"""Actual crash persistence, source partitions and request controls; no fake clients."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from llmregression.capture_journal import CaptureJournal
from llmregression.campaign import create_protocol,partition_indices,evidence_status
from llmregression.data import ValidationError,load_suite,sha256_file
from llmregression.gsm8k import build_suite
from llmregression.run_control import RunControl
from llmregression.provider_errors import ProviderFailure
from llmregression.outcomes import classify_outcome

ROOT=Path(__file__).resolve().parents[1]


class RemediationContracts(unittest.TestCase):
    def setUp(self):
        parent=ROOT/'work/remediation_tests'
        parent.mkdir(parents=True,exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=parent)
        self.directory=Path(self.temp.name)

    def tearDown(self): self.temp.cleanup()

    def genuine(self):
        paths=sorted(p for p in (ROOT/'results/live_runs').glob('*') if (p/'baseline.metadata.json').exists())
        if not paths: self.skipTest('Genuine provider captures required for persistence tests')
        path=paths[0]
        suite=load_suite(path/'suite.json')
        metadata=json.loads((path/'baseline.metadata.json').read_text(encoding='utf-8'))
        identity=dict(source=metadata['source'],model=metadata['requested_model'],max_output_tokens=metadata['max_output_tokens_per_case'],suite_sha256=sha256_file(path/'suite.json'),instructions_sha256=metadata['instructions_sha256'])
        if 'reasoning_effort' in metadata: identity['reasoning_effort']=metadata['reasoning_effort']
        if metadata['source']=='ollama_native_chat': identity['ollama']=metadata['ollama']
        return path,suite,metadata,identity

    def test_real_worker_queue_times_out_or_cancels_without_model_calls(self):
        from llmregression.ollama_local import acquire_worker,release_worker
        acquire_worker(self.directory,self.directory/'cancel.requested')
        program = """from pathlib import Path
import sys
from llmregression.ollama_local import acquire_worker,release_worker
from llmregression.provider_errors import ProviderFailure
root=Path(sys.argv[1])
try:
 acquire_worker(root,root/'cancel.requested',timeout_seconds=.2)
except ProviderFailure as error:
 print(error.details['category'])
else:
 release_worker()
 raise SystemExit('Unexpectedly acquired an owned queue lease')
"""
        try:
            result=subprocess.run([sys.executable,'-c',program,str(self.directory)],cwd=ROOT,capture_output=True,text=True,timeout=10)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(result.stdout.strip(),'execution_timeout')
            (self.directory/'cancel.requested').write_text('Explicit cancellation of the temporary queue check',encoding='utf-8')
            result=subprocess.run([sys.executable,'-c',program,str(self.directory)],cwd=ROOT,capture_output=True,text=True,timeout=10)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(result.stdout.strip(),'cancelled')
            self.assertFalse(list(self.directory.glob('**/raw_*.json')))
        finally:
            release_worker()

    def test_real_process_kill_at_commit_and_projection_boundaries(self):
        path,suite,metadata,identity=self.genuine()
        child='''import json,sys
from pathlib import Path
from llmregression.capture_journal import CaptureJournal
from llmregression.data import load_suite
from llmregression.io_utils import atomic_text
source,out,stage=Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3]
suite=load_suite(source/'suite.json')
metadata=json.loads((source/'baseline.metadata.json').read_text(encoding='utf-8'))
identity=dict(source=metadata['source'],model=metadata['requested_model'],max_output_tokens=metadata['max_output_tokens_per_case'],suite_sha256=metadata['suite_sha256'],instructions_sha256=metadata['instructions_sha256'])
if 'reasoning_effort' in metadata: identity['reasoning_effort']=metadata['reasoning_effort']
if metadata['source']=='ollama_native_chat': identity['ollama']=metadata['ollama']
journal=CaptureJournal(out,suite,identity)
rows=[json.loads(line) for line in (source/'baseline.jsonl').read_text(encoding='utf-8').splitlines()]
for row,obs in zip(rows,metadata['observations']): journal.append(row,obs)
journal.prepare_finalization(metadata)
if stage=='response': atomic_text(out,(source/'baseline.jsonl').read_text(encoding='utf-8'))
print('boundary committed',flush=True)
sys.stdin.read()
'''
        for stage in ('commit','response'):
            target=self.directory/stage/'baseline.jsonl'
            target.parent.mkdir()
            process=subprocess.Popen([sys.executable,'-c',child,str(path),str(target),stage],cwd=ROOT,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            try:
                self.assertEqual(process.stdout.readline().strip(),'boundary committed')
                process.kill(); process.wait(timeout=10)
            finally:
                if process.poll() is None: process.kill(); process.wait(timeout=10)
                process.stdin.close(); process.stdout.close(); process.stderr.close()
            journal=CaptureJournal(target,suite,identity)
            restored=journal.restore_finalization(target,target.with_suffix('.metadata.json'))
            self.assertEqual(restored,metadata)
            self.assertEqual(target.read_bytes(),(path/'baseline.jsonl').read_bytes())
            self.assertEqual([r['observation']['response_id'] for r in journal.records],[o['response_id'] for o in metadata['observations']])
            # One corrupted projection must never be replaced by guessed evidence.
            target.write_bytes(target.read_bytes()+b'\n')
            with self.assertRaises(ValidationError): journal.restore_finalization(target,target.with_suffix('.metadata.json'))

    def test_request_allowance_survives_resume_and_prevents_duplicate_execution(self):
        path,suite,metadata,_=self.genuine()
        policy=dict(max_requests=1,max_prompt_bytes=65536,max_reserved_output_tokens=metadata['max_output_tokens_per_case'])
        target=self.directory/'run_control.json'
        control=RunControl(target,policy)
        case=suite.cases[0]
        control.reserve('baseline',case.id,metadata['requested_model'],'source instruction',case.input,metadata['max_output_tokens_per_case'])
        with self.assertRaises(ValidationError): RunControl(target,policy,resume=True)
        control.close()
        resumed=RunControl(target,policy,resume=True)
        with self.assertRaises(ProviderFailure) as rejected:
            resumed.reserve('candidate',case.id,metadata['requested_model'],'source instruction',case.input,metadata['max_output_tokens_per_case'])
        self.assertEqual(rejected.exception.details['category'],'run_budget_exhausted')
        self.assertEqual(resumed.snapshot()['requests_reserved'],1)
        resumed.close()

    def test_cancellation_prevents_next_reservation_and_is_not_a_quality_failure(self):
        policy=dict(max_requests=2,max_prompt_bytes=65536,max_reserved_output_tokens=256)
        control=RunControl(self.directory/'run_control.json',policy)
        control.cancel_path.write_text('user cancellation',encoding='utf-8')
        with self.assertRaises(ProviderFailure) as rejected: control.check_cancelled()
        self.assertEqual(classify_outcome('error',rejected.exception.details)['kind'],'cancelled')
        self.assertEqual(control.snapshot()['requests_reserved'],0)
        control.close()

    def test_frozen_partitions_are_source_disjoint_and_exclude_examined_cases(self):
        manifest=ROOT/'data/gsm8k_manifest.json'
        protocol=create_protocol(manifest,self.directory/'protocol.json','remediation-holdout-2026',200,200,.05,ROOT/'results/live_runs')
        source=json.loads(manifest.read_text(encoding='utf-8'))
        groups={name:set(partition_indices(protocol,source,name)) for name in ('development','calibration','holdout')}
        self.assertFalse(groups['development']&groups['calibration'])
        self.assertFalse(groups['development']&groups['holdout'])
        self.assertFalse(groups['calibration']&groups['holdout'])
        for rows in groups.values(): self.assertFalse(rows&set(protocol['spec']['excluded_indices']))
        self.assertEqual(len(groups['holdout']),385)
        suite=build_suite(manifest,ROOT/'data/external/GSM8K/test.jsonl',385,protocol['spec']['seed'],self.directory/'holdout.json',campaign=dict(protocol=protocol,partition='holdout'))
        self.assertTrue(evidence_status(suite)['precision_sample_sufficient'])
        self.assertFalse(evidence_status(suite)['ranking_established'])
        raw=json.loads((self.directory/'holdout.json').read_text(encoding='utf-8'))
        raw['source']['campaign']['partition']='calibration'
        (self.directory/'holdout.json').write_text(json.dumps(raw),encoding='utf-8')
        with self.assertRaises(ValidationError): load_suite(self.directory/'holdout.json')

    def test_nonpositive_budget_rejected_without_starting_execution(self):
        with self.assertRaises(ValidationError):
            RunControl(self.directory/'invalid.json',dict(max_requests=0,max_prompt_bytes=1,max_reserved_output_tokens=1))
        self.assertFalse((self.directory/'invalid.json').exists())

    def test_explicit_extension_retains_original_allowance(self):
        path,suite,metadata,_=self.genuine()
        policy=dict(max_requests=1,max_prompt_bytes=65536,max_reserved_output_tokens=metadata['max_output_tokens_per_case'])
        control=RunControl(self.directory/'run_control.json',policy)
        case=suite.cases[0]
        control.reserve('baseline',case.id,metadata['requested_model'],'source instruction',case.input,metadata['max_output_tokens_per_case'])
        control.extend_allowance(1,metadata['max_output_tokens_per_case'])
        control.reserve('candidate',case.id,metadata['requested_model'],'source instruction',case.input,metadata['max_output_tokens_per_case'])
        self.assertEqual(control.snapshot()['original_policy']['max_requests'],1)
        self.assertEqual(control.snapshot()['policy']['max_requests'],2)
        self.assertEqual(len(control.snapshot()['allowance_extensions']),1)
        control.close()

    def test_genuine_semantic_evidence_stays_outside_release_gate(self):
        current=ROOT/'results/semantic_readiness.json'
        if current.exists():
            result=json.loads(current.read_text(encoding='utf-8'))
            self.assertTrue(result['human_label_reconciliation_verified'])
            self.assertFalse(result['evidence_criteria_met'])
            self.assertFalse(result['release_gate_enabled'])
            self.assertGreater(result['false_positive_rate'],result['thresholds']['max_false_positive_upper_bound'])
            return
        path=ROOT/'results/ragtruth_nli_metrics.json'
        if not path.exists():self.skipTest('Genuine semantic study needed')
        from llmregression.semantic_readiness import assess
        metrics=json.loads(path.read_text(encoding='utf-8'))
        manifest=json.loads((ROOT/'data/ragtruth_manifest.json').read_text(encoding='utf-8'))
        result=assess(metrics,manifest)
        self.assertFalse(result['evidence_criteria_met'])
        self.assertFalse(result['release_gate_enabled'])
        self.assertGreater(result['false_positive_rate'],result['thresholds']['max_false_positive_upper_bound'])

    def test_experiment_factor_isolation_uses_actual_instruction_files(self):
        from llmregression.experiment import comparison_kind
        baseline=(ROOT/'config/gsm8k_baseline.txt').read_bytes()
        candidate=(ROOT/'config/gsm8k_candidate.txt').read_bytes()
        # These are request configurations, not invented captures or responses.
        self.assertEqual(comparison_kind('baseline_model','candidate_model',baseline,baseline),'model_migration')
        self.assertEqual(comparison_kind('same_model','same_model',baseline,candidate),'prompt_change')
        self.assertEqual(comparison_kind('same_model','same_model',baseline,baseline),'repeatability')
        with self.assertRaises(ValidationError): comparison_kind('baseline_model','candidate_model',baseline,candidate)


class ExposureHistoryContracts(unittest.TestCase):
    def test_known_genuine_exclusions_survive_an_empty_active_run_directory(self):
        from llmregression.exposure_history import known_exposures, preserve_exposures
        manifest = json.loads((ROOT/'data/gsm8k_manifest.json').read_text())
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as temp:
            directory = Path(temp); active = directory/'empty_runs'; active.mkdir()
            registry = directory/'exposure.json'
            expected = known_exposures(manifest, ROOT/'results/live_runs', history_path=registry)
            self.assertTrue(expected)
            preserve_exposures(manifest, ROOT/'results/live_runs', history_path=registry)
            after = known_exposures(manifest, active, history_path=registry)
            self.assertEqual(after, expected)
            raw = json.loads(registry.read_text()); raw['spec']['row_indices'].append(manifest['row_count'])
            registry.write_text(json.dumps(raw))
            with self.assertRaises(ValidationError): known_exposures(manifest, active, history_path=registry)

    def test_unachievable_or_underflowed_precision_is_controlled_without_output(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as temp:
            for width in (1e-200, float('nan'), 0, -1):
                output = Path(temp)/'invalid_protocol.json'
                with self.assertRaises(ValidationError):
                    create_protocol(ROOT/'data/gsm8k_manifest.json', output, 'precision-check',20,20,width,ROOT/'results/live_runs')
                self.assertFalse(output.exists())
