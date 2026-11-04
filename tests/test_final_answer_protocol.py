"""Versioned parsing contracts using genuine evidence and labelled mutations.

Every response fragment below comes from saved, verified model evidence. Wrappers,
duplicate markers and changed labels are adversarial test transformations; none
is claimed to be a newly generated model response. No model or database is used.
"""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from llmregression.case_diagnostics import with_answer_diagnostics
from llmregression.data import Assertion, ValidationError, load_suite
from llmregression.engine import evaluate_assertion
from llmregression.final_answers import ANSWER_KIND, parse_final_numeric_answer
from llmregression.gsm8k import build_suite
from llmregression.run_records import load_run_directory


ROOT = Path(__file__).resolve().parents[1]


class FinalAnswerEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.legacy_runs = []
        cls.numeric_evidence = None
        paths = sorted((ROOT / 'results/live_runs').glob('*/comparison/metrics.json'))
        if not paths:
            raise unittest.SkipTest('Genuine completed source captures required; no model output is authored')
        for path in paths:
            run = load_run_directory(path.parent.parent)
            if run['evaluation']['answer_kind'] != 'numeric_equals':
                continue
            cls.legacy_runs.append(run)
            for case in run['cases']:
                for version in ('baseline', 'candidate'):
                    if case[version]['passed'] and cls.numeric_evidence is None:
                        cls.numeric_evidence = (case, version)
        if not cls.legacy_runs or cls.numeric_evidence is None:
            raise unittest.SkipTest('A genuine accepted numeric-only capture is required')
        cls.case, cls.version = cls.numeric_evidence
        cls.output = cls.case[cls.version]['output']
        cls.prediction = parse_final_numeric_answer(cls.output)[0]

    def test_legacy_results_and_persistent_shapes_are_preserved(self):
        expected_keys = {'output', 'passed', 'reason', 'response_id', 'usage', 'latency_ms'}
        for run in self.legacy_runs:
            self.assertNotIn('answer_protocol', run['summary'])
            self.assertTrue(run['summary']['report_consistent'])
            for case in run['cases']:
                for version in ('baseline', 'candidate'):
                    response = case[version]
                    self.assertEqual(set(response), expected_keys)
                    self.assertEqual(evaluate_assertion(Assertion('answer', 'numeric_equals', case['expected']),
                                                        response['output']),
                                     (response['passed'], response['reason']))

    def test_genuine_numeric_only_output_is_accepted_without_rewriting(self):
        self.assertEqual(evaluate_assertion(Assertion('answer', ANSWER_KIND, self.case['expected']), self.output),
                         (True, None))
        self.assertEqual(Decimal(parse_final_numeric_answer(self.output)[0]), Decimal(self.case['expected']))

    def test_labelled_worked_text_transformation_uses_declared_terminal_number(self):
        # Adversarial wrapper around actual evidence, not new model inference.
        transformed = self.output + '\n\nFinal answer: ' + self.output.strip() + '\n'
        self.assertEqual(parse_final_numeric_answer(transformed), (self.prediction, None))
        self.assertEqual(evaluate_assertion(Assertion('answer', ANSWER_KIND, self.case['expected']), transformed),
                         (True, None))
        self.assertEqual(evaluate_assertion(Assertion('answer', 'numeric_equals', self.case['expected']), transformed),
                         (False, 'response must contain only a numeric answer'))

    def test_labelled_ambiguous_transformations_never_guess_the_last_number(self):
        marker = 'Final answer: ' + self.output.strip()
        mutations = {
            'duplicate markers': marker + '\n' + marker,
            'case-varied duplicate': marker.lower() + '\n' + marker,
            'nonterminal answer': marker + '\n' + self.output,
            'unmarked calculation': self.output + '\n' + self.output,
            'two declared alternatives': marker + ' or ' + self.output.strip(),
            'trailing commentary': marker + ' explanation',
            'inline marker': self.output.strip() + ' ' + marker,
            'quoted earlier marker': '"' + marker + '"\n' + marker,
        }
        for name, transformed in mutations.items():
            with self.subTest(labelled_adversarial_transformation=name):
                prediction, reason = parse_final_numeric_answer(transformed)
                self.assertIsNone(prediction)
                self.assertTrue(reason)
                self.assertFalse(evaluate_assertion(Assertion('answer', ANSWER_KIND, self.case['expected']), transformed)[0])

    def test_changed_label_separates_correctness_from_final_answer_format(self):
        # Deliberately mutated expected label; source evidence is unchanged.
        changed_label = str(Decimal(self.case['expected']) + 1)
        transformed = self.output + '\nFinal answer: ' + self.output.strip()
        passed, reason = evaluate_assertion(Assertion('answer', ANSWER_KIND, changed_label), transformed)
        self.assertFalse(passed)
        projected = deepcopy(self.case)
        projected['expected'] = changed_label
        for version in ('baseline', 'candidate'):
            projected[version].update(output=transformed, passed=passed, reason=reason)
        diagnostics = with_answer_diagnostics(projected, ANSWER_KIND)
        for version in ('baseline', 'candidate'):
            diagnostic = diagnostics[version]['diagnostics']
            self.assertTrue(diagnostic['format_passed'])
            self.assertEqual(diagnostic['correctness'], 'failed')
            self.assertEqual(diagnostic['predicted_value'], self.prediction)
            self.assertEqual(diagnostic['method'], ANSWER_KIND)

    def test_format_rejection_leaves_equality_unassessed_and_preserves_output(self):
        transformed = self.output + '\n' + self.output
        passed, reason = evaluate_assertion(Assertion('answer', ANSWER_KIND, self.case['expected']), transformed)
        projected = deepcopy(self.case)
        for version in ('baseline', 'candidate'):
            projected[version].update(output=transformed, passed=passed, reason=reason)
        diagnostics = with_answer_diagnostics(projected, ANSWER_KIND)
        for version in ('baseline', 'candidate'):
            self.assertEqual(diagnostics[version]['output'], transformed)
            diagnostic = diagnostics[version]['diagnostics']
            self.assertFalse(diagnostic['format_passed'])
            self.assertIsNone(diagnostic['predicted_value'])
            self.assertEqual(diagnostic['correctness'], 'not_assessed')
        with self.assertRaises(ValidationError):
            with_answer_diagnostics(projected, 'unknown_protocol')


class FinalAnswerSuiteTests(unittest.TestCase):
    def test_opt_in_protocol_binds_the_same_genuine_source_with_a_new_version(self):
        manifest = ROOT / 'data/gsm8k_manifest.json'
        dataset = ROOT / 'data/external/GSM8K/test.jsonl'
        if not dataset.exists():
            self.skipTest('Pinned local GSM8K source required; this test sends no download request')
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as temporary:
            old_path, new_path = Path(temporary) / 'old.json', Path(temporary) / 'new.json'
            old = build_suite(manifest, dataset, 5, 'gsm8k-easy-v1-9', old_path)
            new = build_suite(manifest, dataset, 5, 'gsm8k-easy-v1-9', new_path, assertion_kind=ANSWER_KIND)
            self.assertEqual(new.version, old.version + '-final-v1')
            self.assertEqual(new.source, old.source)
            self.assertEqual([(case.id, case.input, case.assertions[0].expected) for case in new.cases],
                             [(case.id, case.input, case.assertions[0].expected) for case in old.cases])
            self.assertTrue(all(case.assertions[0].kind == 'numeric_equals' for case in old.cases))
            self.assertTrue(all(case.assertions[0].kind == ANSWER_KIND for case in new.cases))
            self.assertEqual(load_suite(new_path), new)
            # Labelled source-contract mutation; no response data is invented.
            altered = json.loads(new_path.read_text(encoding='utf-8'))
            altered['cases'][0]['assertions'][0]['expected'] = str(Decimal(new.cases[0].assertions[0].expected) + 1)
            new_path.write_text(json.dumps(altered), encoding='utf-8')
            with self.assertRaises(ValidationError):
                load_suite(new_path)
            with self.assertRaises(ValidationError):
                build_suite(manifest, dataset, 1, 'source-contract', new_path, assertion_kind='unknown_protocol')


if __name__ == '__main__':
    unittest.main()
