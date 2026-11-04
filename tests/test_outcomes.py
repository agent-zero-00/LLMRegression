"""Outcome separation tested against genuine evaluations and recorded errors."""
import json
import unittest
from pathlib import Path
from llmregression.outcomes import classify_outcome
from llmregression.run_records import load_run_directory
from llmregression.dashboard import _failure

ROOT = Path(__file__).resolve().parents[1]


class OutcomeTests(unittest.TestCase):
    def test_genuine_rule_failures_are_completed_evaluations(self):
        paths = [path for path in (ROOT/'results/live_runs').glob('*') if (path/'comparison/metrics.json').exists()]
        if not paths:
            self.skipTest('Genuine captures required; no judge/model output is invented')
        for path in paths:
            summary = load_run_directory(path)['summary']
            outcome = classify_outcome('passed' if summary['gate_passed'] else 'gate_failed')
            self.assertTrue(outcome['evaluation_completed'])
            self.assertEqual(outcome['origin'],'evaluation_policy')
            self.assertEqual(outcome['kind'],'evaluation_pass' if summary['gate_passed'] else 'evaluation_failure')

    def test_recorded_http_503_is_a_separate_external_technical_error(self):
        paths = sorted((ROOT/'work/dashboard_logs').glob('dashboard_gemini_*.log'))
        observed = [path for path in paths if 'HTTP error status=503' in path.read_text(encoding='utf-8',errors='replace')]
        if not observed:
            self.skipTest('Actual provider error evidence required')
        facts = _failure(dict(id=observed[-1].stem,provider='gemini',status='error'))
        self.assertIsNotNone(facts)
        outcome = classify_outcome('error',facts)
        self.assertEqual(outcome['kind'],'technical_error')
        self.assertEqual(outcome['origin'],'external')
        self.assertFalse(outcome['evaluation_completed'])

    def test_unrecorded_cause_stays_unclassified(self):
        # Classification contract only; this is not a generated model response.
        outcome = classify_outcome('error')
        self.assertEqual(outcome['origin'],'unclassified')
        self.assertFalse(outcome['evaluation_completed'])

    def test_real_local_failure_records_use_recorded_origin(self):
        files = list((ROOT/'results/live_runs').glob('*/failure.json'))
        if not files:
            self.skipTest('No structured actual failure file available')
        for path in files:
            facts = json.loads(path.read_text(encoding='utf-8'))
            outcome = classify_outcome('error',facts)
            self.assertEqual(outcome['kind'],'cancelled' if facts['category']=='cancelled' else 'technical_error')
            if facts['category']=='cancelled':self.assertEqual(outcome['origin'],'user_action')
            self.assertFalse(outcome['evaluation_completed'])
            if facts['category']=='storage_error':
                self.assertEqual(outcome['origin'],'internal')
