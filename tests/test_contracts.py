"""Source-derived negative contract tests; no provider mocks or invented captures."""
import json
import tempfile
import unittest
from pathlib import Path

from llmregression.data import ValidationError, load_suite
from llmregression.engine import evaluate_assertion
from llmregression.gsm8k import build_suite
from llmregression.provenance import validate_usage

ROOT = Path(__file__).resolve().parents[1]


class SourceContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        parent = ROOT / "work" / "contract_tests"
        parent.mkdir(parents=True, exist_ok=True)
        cls.temp = tempfile.TemporaryDirectory(dir=parent)
        cls.path = Path(cls.temp.name) / "suite.json"
        cls.suite = build_suite(ROOT / "data/gsm8k_manifest.json", ROOT / "data/external/GSM8K/test.jsonl",
                                16, "source-contracts-2026", cls.path)
        cls.raw = json.loads(cls.path.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_numeric_grammar_preserves_source_labels_and_rejects_malformed_groups(self):
        for case in self.suite.cases:
            expected = case.assertions[0].expected
            self.assertTrue(evaluate_assertion(case.assertions[0], expected)[0])
            malformed = expected.replace("-", "-0,,", 1) if expected.startswith("-") else "0,," + expected
            self.assertFalse(evaluate_assertion(case.assertions[0], malformed)[0])

    def _reject_suite_mutation(self, mutate):
        raw = json.loads(json.dumps(self.raw))
        mutate(raw)
        path = Path(self.temp.name) / "mutated.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaises(ValidationError):
            load_suite(path)

    def test_source_index_and_identity_must_match_pinned_row(self):
        self._reject_suite_mutation(lambda raw: raw["source"]["row_indices"].__setitem__(0, 999999))
        self._reject_suite_mutation(lambda raw: raw["cases"][0].__setitem__("id", raw["cases"][0]["id"] + "_wrong"))

    def test_source_question_and_label_must_match(self):
        self._reject_suite_mutation(lambda raw: raw["cases"][0].__setitem__("input", raw["cases"][0]["input"] + " changed"))
        self._reject_suite_mutation(lambda raw: raw["cases"][0]["assertions"][0].__setitem__("expected", raw["cases"][0]["assertions"][0]["expected"] + "0"))

    def test_usage_rejects_impossible_total(self):
        # Protocol fields, not a model response or a recorded observation.
        with self.assertRaises(ValidationError):
            validate_usage({"prompt_tokens": len(self.suite.cases), "completion_tokens": 1, "total_tokens": 0}, "google_gemini_generate_content")
        validate_usage({"prompt_tokens": 16, "completion_tokens": 1, "total_tokens": 20,
                        "additional_tokens": {"thoughts": 3}}, "google_gemini_generate_content")


class StrictJsonBoundaryContracts(unittest.TestCase):
    def test_oversized_integer_uses_controlled_validation(self):
        from llmregression.data import strict_json_loads
        import sys
        limit = sys.get_int_max_str_digits()
        if not limit:
            self.skipTest('Interpreter integer conversion limit is disabled')
        # Deliberate untrusted operator input, not an authored model answer.
        with self.assertRaises(ValidationError):
            strict_json_loads('9' * (limit + 1), 'oversized JSON input')
        value = strict_json_loads('{"integer": 42, "fraction": 1.5}', 'valid JSON')
        self.assertEqual(value, {'integer': 42, 'fraction': 1.5})
