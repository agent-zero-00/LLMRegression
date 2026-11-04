"""Explain genuine saved answers through the actual numeric gate and HTTP API.

No model output is authored here. Negative inputs below are explicitly labelled
mutations of saved evaluation metadata, while captured response text stays intact.
"""
from copy import deepcopy
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import threading
import unittest
from urllib.request import urlopen

from llmregression.case_diagnostics import explain_numeric_answer, explain_final_numeric_answer, with_answer_diagnostics
from llmregression.data import Assertion, ValidationError, load_suite
from llmregression.dashboard import DashboardHandler, DashboardState, LocalDashboardServer
from llmregression.engine import evaluate_assertion
from llmregression.final_answers import ANSWER_KIND, parse_final_numeric_answer
from llmregression.run_records import load_run_directory


ROOT = Path(__file__).resolve().parents[1]
FORMAT_REASON = "response must contain only a numeric answer"


def saved_runs_with_protocol(kind):
    """Select genuine completed runs by their original suite assertion kind."""
    runs = []
    for metrics in sorted((ROOT / "results/live_runs").glob("*/comparison/metrics.json")):
        path = metrics.parent.parent
        suite = load_suite(path / "suite.json")
        frozen_kinds = {assertion.kind for case in suite.cases for assertion in case.assertions}
        if frozen_kinds != {kind}:
            continue
        run = load_run_directory(path)
        if run["evaluation"]["answer_kind"] != kind:
            raise ValidationError("Verified run protocol differs from its frozen suite")
        runs.append(run)
    return runs


class CaseDiagnosticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runs = saved_runs_with_protocol("numeric_equals")
        if not cls.runs:
            raise unittest.SkipTest("Genuine completed numeric_equals runs required; no answers are fabricated")
        cls.responses = [
            (run, case, version)
            for run in cls.runs
            for case in run["cases"]
            for version in ("baseline", "candidate")
        ]

    @staticmethod
    def exact_result(case, version):
        return evaluate_assertion(
            Assertion("answer", "numeric_equals", case["expected"]),
            case[version]["output"],
        )

    @classmethod
    def category(cls, case, version):
        passed, reason = cls.exact_result(case, version)
        return "accepted" if passed else "format_failure" if reason == FORMAT_REASON else "wrong_answer"

    def genuine_category(self, category):
        matches = [(run, case, version) for run, case, version in self.responses
                   if self.category(case, version) == category]
        if not matches:
            self.skipTest("No genuine saved " + category + " answer is available; no output is fabricated")
        return matches

    def test_every_genuine_response_agrees_with_existing_exact_rule(self):
        for run, case, version in self.responses:
            with self.subTest(run=run["summary"]["id"], case=case["id"], version=version):
                response = case[version]
                passed, reason = self.exact_result(case, version)
                diagnostic = explain_numeric_answer(case["expected"], response)
                format_passed = reason != FORMAT_REASON
                correctness = ("passed" if passed else "failed") if format_passed else "not_assessed"
                self.assertIs(response["passed"], passed)
                self.assertEqual(diagnostic["status"], "passed" if passed else "failed")
                self.assertEqual(diagnostic["category"], self.category(case, version))
                self.assertEqual(diagnostic["origin"], "model_response")
                self.assertEqual(diagnostic["method"], "numeric_equals")
                self.assertEqual(diagnostic["expected"], case["expected"])
                self.assertIs(diagnostic["format_passed"], format_passed)
                self.assertEqual(diagnostic["correctness"], correctness)
                criteria = diagnostic["criteria"]
                self.assertEqual([item["id"] for item in criteria], ["numeric_format", "answer_equality"])
                self.assertEqual(criteria[0]["status"], "passed" if format_passed else "failed")
                self.assertEqual(criteria[1]["status"], correctness)
                self.assertIsInstance(diagnostic["explanation"], str)
                self.assertTrue(diagnostic["explanation"].strip())

    def test_genuine_accepted_answers_explain_both_passed_criteria(self):
        for _, case, version in self.genuine_category("accepted"):
            diagnostic = explain_numeric_answer(case["expected"], case[version])
            self.assertEqual(diagnostic["status"], "passed")
            self.assertEqual(diagnostic["correctness"], "passed")
            self.assertTrue(all(item["status"] == "passed" for item in diagnostic["criteria"]))
            self.assertEqual(Decimal(diagnostic["predicted_value"]), Decimal(case["expected"]))
            self.assertIn(case["expected"], diagnostic["explanation"])
            self.assertIn(diagnostic["predicted_value"], diagnostic["explanation"])

    def test_genuine_wrong_answers_separate_format_from_equality(self):
        for _, case, version in self.genuine_category("wrong_answer"):
            diagnostic = explain_numeric_answer(case["expected"], case[version])
            self.assertEqual(diagnostic["status"], "failed")
            self.assertIs(diagnostic["format_passed"], True)
            self.assertEqual(diagnostic["correctness"], "failed")
            self.assertNotEqual(Decimal(diagnostic["predicted_value"]), Decimal(case["expected"]))
            self.assertEqual([item["status"] for item in diagnostic["criteria"]], ["passed", "failed"])
            self.assertIn(case["expected"], diagnostic["explanation"])
            self.assertIn(diagnostic["predicted_value"], diagnostic["explanation"])

    def test_genuine_format_failures_leave_correctness_unassessed(self):
        for _, case, version in self.genuine_category("format_failure"):
            diagnostic = explain_numeric_answer(case["expected"], case[version])
            self.assertEqual(diagnostic["status"], "failed")
            self.assertIs(diagnostic["format_passed"], False)
            self.assertIsNone(diagnostic["predicted_value"])
            self.assertEqual(diagnostic["correctness"], "not_assessed")
            self.assertEqual([item["status"] for item in diagnostic["criteria"]], ["failed", "not_assessed"])

    def test_predicted_values_use_decimal_normalization_of_actual_numeric_output(self):
        numeric = [(case, version) for _, case, version in self.responses
                   if self.category(case, version) != "format_failure"]
        if not numeric:
            self.skipTest("No genuine numeric-only response is available")
        for case, version in numeric:
            text = case[version]["output"].strip().removeprefix("$").replace(",", "")
            diagnostic = explain_numeric_answer(case["expected"], case[version])
            self.assertEqual(diagnostic["predicted_value"], str(Decimal(text)))

    def test_numbers_inside_actual_prose_are_never_extracted_as_predictions(self):
        prose = [(case, version) for _, case, version in self.genuine_category("format_failure")
                 if re.search(r"[0-9]", case[version]["output"])]
        if not prose:
            self.skipTest("No genuine format failure containing digits is available")
        for case, version in prose:
            diagnostic = explain_numeric_answer(case["expected"], case[version])
            self.assertIsNone(diagnostic["predicted_value"])
            self.assertEqual(diagnostic["correctness"], "not_assessed")

    def test_case_decoration_preserves_all_original_saved_evidence(self):
        originals = deepcopy(self.runs)
        for run in self.runs:
            for case in run["cases"]:
                decorated = with_answer_diagnostics(case)
                self.assertIsNot(decorated, case)
                self.assertEqual(set(decorated), set(case))
                for key in set(case) - {"baseline", "candidate"}:
                    self.assertEqual(decorated[key], case[key])
                for version in ("baseline", "candidate"):
                    self.assertNotIn("diagnostics", case[version])
                    self.assertIsNot(decorated[version], case[version])
                    self.assertEqual(set(decorated[version]), set(case[version]) | {"diagnostics"})
                    self.assertEqual({key: value for key, value in decorated[version].items()
                                      if key != "diagnostics"}, case[version])
                    self.assertEqual(decorated[version]["diagnostics"],
                                     explain_numeric_answer(case["expected"], case[version]))
        self.assertEqual(self.runs, originals)

    def test_labelled_verdict_and_reason_metadata_mutations_fail_closed(self):
        # Only verifier metadata is mutated. The genuine captured output remains
        # byte-for-byte identical and is never presented as new model evidence.
        for _, case, version in self.responses:
            original = deepcopy(case[version])
            wrong_verdict = {**original, "passed": not original["passed"]}
            with self.assertRaises(ValidationError):
                explain_numeric_answer(case["expected"], wrong_verdict)
            wrong_reason = {**original, "reason": None if original["reason"] else FORMAT_REASON}
            with self.assertRaises(ValidationError):
                explain_numeric_answer(case["expected"], wrong_reason)
            self.assertEqual(wrong_verdict["output"], original["output"])
            self.assertEqual(wrong_reason["output"], original["output"])
            self.assertEqual(case[version], original)

    def test_labelled_verdict_type_mutations_are_not_treated_as_booleans(self):
        _, case, version = self.responses[0]
        original = deepcopy(case[version])
        for invalid in (int(original["passed"]), str(original["passed"]), None):
            # Deliberate type mutation of verdict metadata, not a model answer.
            mutated = {**original, "passed": invalid}
            with self.subTest(metadata_type=type(invalid).__name__):
                with self.assertRaises(ValidationError):
                    explain_numeric_answer(case["expected"], mutated)
                self.assertEqual(mutated["output"], original["output"])
        self.assertEqual(case[version], original)

    def test_real_file_mode_http_adds_diagnostics_without_changing_run_evidence(self):
        # Exercise the actual DashboardState/server path with explicit file mode
        # so private .env configuration cannot select a PostgreSQL store.
        prior = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = ""
        try:
            state = DashboardState()
        finally:
            if prior is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = prior
        self.addCleanup(state.runtime.close)
        self.addCleanup(state.judge.close)
        self.assertIsNone(state.store)
        handler = type("CaseDiagnosticsHTTPHandler", (DashboardHandler,), {"state": state})
        selected = {}
        for run, case, version in self.responses:
            selected.setdefault(self.category(case, version), run)
        with LocalDashboardServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for run in {record["summary"]["id"]: record for record in selected.values()}.values():
                    run_id = run["summary"]["id"]
                    original = deepcopy(run)
                    expected_cases = [with_answer_diagnostics(case) for case in run["cases"]]
                    direct = state.read_run(run_id)
                    self.assertEqual(direct["case_diagnostics_api_version"], 1)
                    self.assertEqual(direct["cases"], expected_cases)
                    with urlopen("http://127.0.0.1:" + str(server.server_port)
                                 + "/api/runs/" + run_id, timeout=30) as response:
                        self.assertEqual(response.status, 200)
                        actual = json.loads(response.read())
                    self.assertEqual(actual["case_diagnostics_api_version"], 1)
                    self.assertEqual(actual["cases"], expected_cases)
                    self.assertEqual(actual["summary"], run["summary"])
                    self.assertEqual(actual["evaluation"], run["evaluation"])
                    self.assertEqual(actual["execution_log"]["run_id"], run_id)
                    self.assertEqual(load_run_directory(ROOT / "results/live_runs" / run_id), original)
                    self.assertEqual(run, original)
            finally:
                server.shutdown()
                thread.join(timeout=5)


class FinalAnswerCaseDiagnosticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runs = saved_runs_with_protocol(ANSWER_KIND)
        if not cls.runs:
            raise unittest.SkipTest("Genuine completed final-answer runs required; no answers are fabricated")
        cls.responses = [(run, case, version) for run in cls.runs
                         for case in run["cases"] for version in ("baseline", "candidate")]

    def test_genuine_final_answer_diagnostics_follow_frozen_evaluator_and_parser(self):
        originals = deepcopy(self.runs)
        for run in self.runs:
            kind = run["evaluation"]["answer_kind"]
            self.assertEqual(kind, ANSWER_KIND)
            native = {}
            for version in ("baseline", "candidate"):
                path = ROOT / "results/live_runs" / run["summary"]["id"] / (version + ".metadata.json")
                metadata = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(metadata["source"], "ollama_native_chat")
                native[version] = {item["case_id"]: item for item in metadata["observations"]}
            for case in run["cases"]:
                for version in ("baseline", "candidate"):
                    with self.subTest(run=run["summary"]["id"], case=case["id"], version=version):
                        response = case[version]
                        output = response["output"]
                        self.assertEqual(output, native[version][case["id"]]["raw_response"]["message"]["content"])
                        passed, reason = evaluate_assertion(Assertion("answer", kind, case["expected"]), output)
                        prediction, parse_reason = parse_final_numeric_answer(output)
                        diagnostic = explain_final_numeric_answer(case["expected"], response)
                        format_passed = prediction is not None
                        correctness = ("passed" if passed else "failed") if format_passed else "not_assessed"
                        category = "accepted" if passed else "wrong_answer" if format_passed else "format_failure"
                        self.assertIs(response["passed"], passed)
                        self.assertEqual(response["reason"], reason)
                        self.assertEqual(diagnostic["method"], kind)
                        self.assertEqual(diagnostic["status"], "passed" if passed else "failed")
                        self.assertEqual(diagnostic["category"], category)
                        self.assertEqual(diagnostic["origin"], "model_response")
                        self.assertEqual(diagnostic["expected"], case["expected"])
                        self.assertEqual(diagnostic["predicted_value"], prediction)
                        self.assertIs(diagnostic["format_passed"], format_passed)
                        self.assertEqual(diagnostic["correctness"], correctness)
                        self.assertEqual([item["id"] for item in diagnostic["criteria"]],
                                         ["final_answer_format", "answer_equality"])
                        self.assertEqual([item["status"] for item in diagnostic["criteria"]],
                                         ["passed" if format_passed else "failed", correctness])
                        self.assertTrue(diagnostic["explanation"].strip())
                        if not format_passed:
                            self.assertEqual(reason, parse_reason)
                            self.assertIn(parse_reason, diagnostic["explanation"])
                        self.assertEqual(response["output"], output)
        self.assertEqual(self.runs, originals)

    def test_genuine_worked_solutions_keep_their_full_text_and_declared_final_value(self):
        worked = [(run, case, version) for run, case, version in self.responses
                  if parse_final_numeric_answer(case[version]["output"])[0] is not None
                  and len(case[version]["output"].strip().splitlines()) > 1]
        if not worked:
            self.skipTest("No genuine valid worked solution is available; no answer is fabricated")
        for run, case, version in worked:
            with self.subTest(run=run["summary"]["id"], case=case["id"], version=version):
                response = case[version]
                original = deepcopy(response)
                prediction, _ = parse_final_numeric_answer(response["output"])
                legacy_passed, legacy_reason = evaluate_assertion(
                    Assertion("answer", "numeric_equals", case["expected"]), response["output"])
                self.assertIs(legacy_passed, False)
                self.assertEqual(legacy_reason, FORMAT_REASON)
                decorated = with_answer_diagnostics(case, run["evaluation"]["answer_kind"])
                self.assertEqual(decorated[version]["output"], original["output"])
                self.assertIs(decorated[version]["diagnostics"]["format_passed"], True)
                self.assertEqual(decorated[version]["diagnostics"]["predicted_value"], prediction)
                self.assertEqual(response, original)

    def test_new_protocol_decoration_preserves_every_original_evidence_field(self):
        originals = deepcopy(self.runs)
        for run in self.runs:
            for case in run["cases"]:
                decorated = with_answer_diagnostics(case, run["evaluation"]["answer_kind"])
                self.assertIsNot(decorated, case)
                self.assertEqual(set(decorated), set(case))
                for key in set(case) - {"baseline", "candidate"}:
                    self.assertEqual(decorated[key], case[key])
                for version in ("baseline", "candidate"):
                    self.assertNotIn("diagnostics", case[version])
                    self.assertIsNot(decorated[version], case[version])
                    self.assertEqual(set(decorated[version]), set(case[version]) | {"diagnostics"})
                    self.assertEqual({key: value for key, value in decorated[version].items()
                                      if key != "diagnostics"}, case[version])
                    self.assertEqual(decorated[version]["diagnostics"],
                                     explain_final_numeric_answer(case["expected"], case[version]))
        self.assertEqual(self.runs, originals)

    def test_new_protocol_labelled_verifier_metadata_mutations_fail_closed(self):
        for _, case, version in self.responses:
            original = deepcopy(case[version])
            # Explicit verifier metadata mutations leave genuine answer text intact.
            changes = ({"passed": not original["passed"]},
                       {"passed": int(original["passed"])},
                       {"reason": "explicit-verifier-metadata-mutation"})
            for fields in changes:
                changed = {**original, **fields}
                with self.assertRaises(ValidationError):
                    explain_final_numeric_answer(case["expected"], changed)
                self.assertEqual(changed["output"], original["output"])
            self.assertEqual(case[version], original)

    def test_real_file_mode_http_uses_frozen_new_protocol_and_preserves_raw_answers(self):
        prior = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = ""
        try:
            state = DashboardState()
        finally:
            if prior is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = prior
        self.addCleanup(state.runtime.close)
        self.addCleanup(state.judge.close)
        self.assertIsNone(state.store)
        handler = type("FinalAnswerDiagnosticsHTTPHandler", (DashboardHandler,), {"state": state})
        with LocalDashboardServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for run in self.runs:
                    run_id = run["summary"]["id"]
                    original = deepcopy(run)
                    kind = run["evaluation"]["answer_kind"]
                    expected = [with_answer_diagnostics(case, kind) for case in run["cases"]]
                    with urlopen("http://127.0.0.1:" + str(server.server_port)
                                 + "/api/runs/" + run_id, timeout=30) as response:
                        self.assertEqual(response.status, 200)
                        actual = json.loads(response.read())
                    self.assertEqual(actual["case_diagnostics_api_version"], 1)
                    self.assertEqual(actual["evaluation"]["answer_kind"], kind)
                    self.assertEqual(actual["cases"], expected)
                    self.assertEqual(actual["summary"], run["summary"])
                    self.assertEqual(actual["evaluation"], run["evaluation"])
                    self.assertEqual(actual["execution_log"]["run_id"], run_id)
                    for saved, projected in zip(run["cases"], actual["cases"]):
                        for version in ("baseline", "candidate"):
                            self.assertEqual(projected[version]["output"], saved[version]["output"])
                            self.assertEqual(projected[version]["diagnostics"]["method"], kind)
                    self.assertEqual(load_run_directory(ROOT / "results/live_runs" / run_id), original)
                    self.assertEqual(run, original)
            finally:
                server.shutdown()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
