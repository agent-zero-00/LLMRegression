"""Actual durable admission files/concurrency and negative operator inputs; no model stand-ins."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from llmregression.data import ValidationError
from llmregression.public_demo import PublicBudgetUnavailable, PublicDemo, PublicLimitError

ROOT = Path(__file__).resolve().parents[1]
POLICY = json.loads((ROOT / 'config/public_demo.json').read_text(encoding='utf-8'))
MODELS = {'ollama_a':'llama3.2:3b', 'ollama_b':'qwen2.5:3b'}


class PublicDemoTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.demo = PublicDemo(self.root, enabled=True, policy={**POLICY, 'daily_requests':4})

    def tearDown(self):
        self.temporary.cleanup()

    def test_disabled_mode_does_not_create_operational_state(self):
        demo = PublicDemo(self.root, enabled=False, policy=POLICY)
        self.assertEqual(demo.snapshot(operator=False), {'enabled':False, 'operator':True})
        self.assertFalse(demo.path.exists())

    def test_real_concurrent_reservations_never_exceed_shared_quota(self):
        def reserve(index):
            try:
                PublicDemo(self.root, enabled=True, policy=self.demo.policy).reserve('admission_test_'+str(index), 'ollama_a' if index%2 else 'ollama_b')
                return 'admitted'
            except PublicLimitError:
                return 'limited'
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(reserve, range(10)))
        self.assertEqual(results.count('admitted'), 2)
        self.assertEqual(results.count('limited'), 8)
        snapshot = self.demo.snapshot(operator=False)
        self.assertEqual(snapshot['requests_reserved_today'], 4)
        self.assertEqual(snapshot['remaining_requests'], 0)
        before = self.demo.path.read_bytes()
        with self.assertRaises(PublicLimitError):
            self.demo.reserve('denied_admission', 'ollama_b')
        self.assertEqual(before, self.demo.path.read_bytes())

    def test_separate_process_reuses_the_same_durable_budget(self):
        self.demo.reserve('first_admission', 'ollama_a')
        script = '''import json,sys
from pathlib import Path
from llmregression.public_demo import PublicDemo
data=json.load(sys.stdin)
demo=PublicDemo(Path(data['root']),enabled=True,policy=data['policy'])
before=demo.snapshot(operator=False)['requests_reserved_today']
demo.reserve('second_process_admission','ollama_b')
print(json.dumps({'before':before,'after':demo.snapshot(operator=False)['requests_reserved_today']}))
'''
        child = subprocess.run([sys.executable, '-c', script], input=json.dumps({'root':str(self.root), 'policy':self.demo.policy}),
                               cwd=ROOT, capture_output=True, text=True, timeout=20, check=True)
        self.assertEqual(json.loads(child.stdout), {'before':2, 'after':4})
        self.assertEqual(PublicDemo(self.root, enabled=True, policy=self.demo.policy).snapshot(operator=False)['remaining_requests'], 0)

    def test_duplicate_identity_is_not_replayed_or_refunded(self):
        self.demo.reserve('same_admission', 'ollama_a')
        before = self.demo.path.read_bytes()
        with self.assertRaises(ValidationError):
            self.demo.reserve('same_admission', 'ollama_a')
        self.assertEqual(before, self.demo.path.read_bytes())
        self.assertEqual(self.demo.snapshot(operator=False)['remaining_requests'], 2)

    def test_utc_rollover_preserves_old_admission_and_backward_clock_fails_closed(self):
        now = datetime.now(timezone.utc)
        self.demo.reserve('today_admission', 'ollama_a', now=now)
        tomorrow = now + timedelta(days=1)
        self.assertEqual(self.demo.snapshot(operator=False, now=tomorrow)['remaining_requests'], 4)
        self.demo.reserve('tomorrow_admission', 'ollama_b', now=tomorrow)
        self.assertEqual(len(json.loads(self.demo.path.read_text())['days']), 2)
        self.assertFalse(self.demo.snapshot(operator=False, now=now)['ready'])
        with self.assertRaises(PublicBudgetUnavailable):
            self.demo.reserve('clock_rollback_admission', 'ollama_a', now=now)

    def test_corrupt_or_boolean_version_does_not_reset_the_quota(self):
        self.demo.path.parent.mkdir(parents=True, exist_ok=True)
        for content in ('not-json', json.dumps({'version':True,'days':{}})):
            with self.subTest(content=content):
                self.demo.path.write_text(content)
                self.assertFalse(self.demo.snapshot(operator=False)['ready'])
                with self.assertRaises(PublicBudgetUnavailable):
                    self.demo.reserve('corrupt_admission', 'ollama_a')
                self.assertEqual(self.demo.path.read_text(), content)

    def test_midday_policy_change_does_not_silently_expand_allowance(self):
        self.demo.reserve('original_policy_admission', 'ollama_a')
        changed = PublicDemo(self.root, enabled=True, policy={**self.demo.policy, 'daily_requests':8})
        self.assertFalse(changed.snapshot(operator=False)['ready'])
        with self.assertRaises(PublicBudgetUnavailable):
            changed.reserve('changed_policy_admission', 'ollama_b')

    def test_public_request_profile_rejects_escalation_before_dispatch(self):
        request = dict(provider='ollama_a', model=MODELS['ollama_a'], case_count=1,
                       selection_seed='public-admission-contract', max_output_tokens=POLICY['max_output_tokens'])
        accepted = self.demo.public_request(request, MODELS)
        self.assertEqual(accepted['limits'], self.demo.run_limits())
        for changes in ({'case_count':8}, {'case_count':True}, {'max_output_tokens':32},
                        {'model':'llmreg-phi4-mini:3.8b'}, {'provider':'unknown'},
                        {'baseline_model':MODELS['ollama_b']}, {'limits':{**self.demo.run_limits(), 'max_requests':100}}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValidationError):
                    self.demo.public_request({**request, **changes}, MODELS)
        self.assertFalse(self.demo.path.exists())

    def test_invalid_policy_and_naive_clock_rejected(self):
        for policy in ({**POLICY, 'daily_requests':True}, {**POLICY, 'case_count':8}, {**POLICY, 'daily_requests':3}):
            with self.assertRaises(ValidationError):
                PublicDemo(self.root, enabled=True, policy=policy)
        with self.assertRaises(ValidationError):
            self.demo.snapshot(operator=False, now=datetime(2026,11,5))
