"""Real dispatch locks and genuine source contracts; no inference or mocks."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from llmregression.judge_dispatch import lock_file, locked, source_pairs, validate_pair_receipt
from llmregression.judge_jobs import JudgeJobs, execution_deadline
from llmregression.judge import execute, DIRECTORY, ROOT
from llmregression.model_roles import policy
from llmregression.run_records import load_run_directory
from llmregression.data import ValidationError
from llmregression.ollama_local import catalog
from llmregression.provider_errors import ProviderFailure


def actual_pair(test):
    runs=[]
    for folder in (ROOT/'results/live_runs').glob('*'):
        try:runs.append(load_run_directory(folder)['summary'])
        except (OSError,ValidationError,KeyError):continue
    pairs=source_pairs(runs)
    if not pairs:test.skipTest('Needs genuine completed matching A/B captures')
    return pairs[0]


def request(pair):
    return dict(run_ids=pair['run_ids'],model=next(m['tag'] for m in policy()['models'] if m['role']=='judge'),case_count=1,max_output_tokens=512)


class JudgeDispatchTests(unittest.TestCase):
    def test_deadline_covers_each_declared_case_queue_and_response_budget(self):
        from llmregression.ollama_local import WORKER_WAIT_SECONDS
        from llmregression.judge import JUDGE_RESPONSE_TIMEOUT_SECONDS
        for count in range(1,5):
            self.assertGreater(execution_deadline(count),count*(WORKER_WAIT_SECONDS+2*JUDGE_RESPONSE_TIMEOUT_SECONDS))
        for count in (0,5,True,None):
            with self.assertRaises(ValidationError):execution_deadline(count)

    def test_genuine_pair_receipt_cannot_substitute_another_source(self):
        paths=list(DIRECTORY.glob('pair_*.json'))
        if not paths:self.skipTest('A genuine accepted paired submission is required')
        batch=json.loads(paths[0].read_text(encoding='utf-8'))
        receipts={identifier:json.loads((DIRECTORY/(identifier+'.controller.json')).read_text(encoding='utf-8')) for identifier in batch['jobs'].values()}
        self.assertEqual(validate_pair_receipt(batch,receipts,[]),batch)
        changed={**batch,'run_ids':{slot:batch['run_ids']['ollama_a'] for slot in ('ollama_a','ollama_b')}}
        with self.assertRaises(ValidationError):validate_pair_receipt(changed,receipts,[])

    def test_real_slot_locks_allow_other_slot_and_block_second_process(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as temporary:
            a=Path(temporary)/'a.lock';b=Path(temporary)/'b.lock'
            first=lock_file(a);second=lock_file(b)
            try:
                self.assertTrue(locked(a));self.assertTrue(locked(b))
                script='from pathlib import Path; from llmregression.judge_dispatch import lock_file; import sys\ntry: lock_file(Path(sys.argv[1]))\nexcept RuntimeError: sys.exit(23)'
                result=subprocess.run([sys.executable,'-c',script,str(a)],cwd=ROOT,capture_output=True,timeout=15)
                self.assertEqual(result.returncode,23)
            finally:first.close();second.close()
            self.assertFalse(locked(a));self.assertFalse(locked(b))

    def test_busy_second_slot_rolls_back_first_without_dispatch_or_requests(self):
        try:
            catalog()
        except ProviderFailure as error:
            if error.details['category'] != 'local_runtime_unavailable':
                raise
            self.skipTest('Actual local Ollama catalog unavailable; busy-slot rollback requires runtime metadata')
        pair=actual_pair(self);controller=JudgeJobs(None)
        before=set(DIRECTORY.glob('*.controller.json'))
        if any(locked(ROOT/'work/judge_dispatch'/(slot+'.lock')) for slot in ('ollama_a','ollama_b')):
            self.skipTest('A genuine judge job currently owns a source slot')
        try:held=lock_file(ROOT/'work/judge_dispatch/ollama_b.lock')
        except RuntimeError:self.skipTest('A genuine judge acquired the source slot')
        try:
            with self.assertRaises(RuntimeError):controller.start_both(request(pair))
            self.assertFalse(controller.active)
            self.assertEqual(before,set(DIRECTORY.glob('*.controller.json')))
            released=lock_file(ROOT/'work/judge_dispatch/ollama_a.lock');released.close()
        finally:held.close()

    def test_pair_slot_identity_rejection_leaves_no_new_receipt(self):
        pair=actual_pair(self);controller=JudgeJobs(None);bad=request(pair)
        bad['run_ids']={slot:pair['run_ids']['ollama_a'] for slot in ('ollama_a','ollama_b')}
        before=set(DIRECTORY.glob('*.controller.json'))
        with self.assertRaises(ValidationError):controller.start_both(bad)
        self.assertFalse(controller.active)
        self.assertEqual(before,set(DIRECTORY.glob('*.controller.json')))

    def test_preparing_cancellation_does_not_create_cli_output_directory(self):
        controller=JudgeJobs(None);identifier='judge_preparing_'+uuid.uuid4().hex
        handle=lock_file(controller.dispatch_path(identifier))
        marker=DIRECTORY/(identifier+'.cancel.requested')
        folder=DIRECTORY/identifier
        try:
            self.assertFalse(folder.exists())
            self.assertEqual(controller.cancel({'id':identifier})['status'],'cancellation_requested')
            self.assertFalse(folder.exists());self.assertTrue(marker.exists())
        finally:handle.close();marker.unlink(missing_ok=True)

    def test_actual_cancelled_runner_reserves_zero_model_requests(self):
        pair=actual_pair(self);config=request(pair)
        req=dict(run_id=pair['run_ids']['ollama_a'],model=config['model'],case_count=1,
                 max_output_tokens=512,max_requests=2,seed='cancel-contract')
        prior=os.environ.get('DATABASE_URL');os.environ['DATABASE_URL']=''
        DIRECTORY.mkdir(parents=True,exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(prefix='judge_cancel_contract_',dir=DIRECTORY) as temporary:
                folder=Path(temporary);folder.rmdir()
                marker=DIRECTORY/(folder.name+'.cancel.requested')
                marker.write_text('Actual test cancellation before dispatch',encoding='utf-8')
                try:
                    self.assertEqual(execute(req,folder),2)
                    state=json.loads((folder/'state.json').read_text(encoding='utf-8'))
                    self.assertEqual(state['status'],'cancelled');self.assertEqual(state['requests_reserved'],0)
                    self.assertFalse(list(folder.glob('raw_*.json')))
                finally:marker.unlink(missing_ok=True)
        finally:
            if prior is None:os.environ.pop('DATABASE_URL',None)
            else:os.environ['DATABASE_URL']=prior
