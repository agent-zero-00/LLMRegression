"""Deterministic assertions and paired regression decisions."""

from __future__ import annotations

import platform
import re
from decimal import Decimal
from typing import Any

from . import __version__
from .data import Assertion, GateConfig, Suite, ValidationError, strict_json_loads
from .logging_utils import get_logger,set_log_context,preserve_log_context


logger = get_logger(__name__)
_NUMERIC_OUTPUT = re.compile(r"\$?[+-]?(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?|\.[0-9]+)")


def evaluate_assertion(assertion: Assertion, output: str) -> tuple[bool, str | None]:
    if assertion.kind == 'json_schema':
        from .schema_rules import evaluate_schema
        return evaluate_schema(assertion.expected, output)
    if assertion.kind == "exact_text":
        passed = output == assertion.expected
        return passed, None if passed else f"expected exact text {assertion.expected!r}"
    if assertion.kind == "contains":
        passed = assertion.expected.casefold() in output.casefold()
        return passed, None if passed else f"missing text {assertion.expected!r} (case-insensitive)"
    if assertion.kind == "numeric_equals":
        text = output.strip()
        if not _NUMERIC_OUTPUT.fullmatch(text):
            return False, "response must contain only a numeric answer"
        actual = Decimal(text.removeprefix("$").replace(",", ""))
        passed = actual == Decimal(assertion.expected)
        return passed, None if passed else f"numeric answer did not equal {assertion.expected}"
    if assertion.kind == "final_numeric_equals_v1":
        from .final_answers import parse_final_numeric_answer
        prediction, reason = parse_final_numeric_answer(output)
        if prediction is None:
            return False, reason
        passed = Decimal(prediction) == Decimal(assertion.expected)
        return passed, None if passed else f"numeric answer did not equal {assertion.expected}"
    if assertion.kind == "json_field_equals":
        try:
            parsed = strict_json_loads(output, "response output")
        except ValidationError as exc:
            return False, str(exc)
        if not isinstance(parsed, dict):
            return False, "response output must be a JSON object"
        if assertion.field not in parsed:
            return False, f"missing JSON field {assertion.field!r}"
        actual = parsed[assertion.field]
        passed = type(actual) is type(assertion.expected) and actual == assertion.expected
        return passed, None if passed else f"JSON field {assertion.field!r} did not equal {assertion.expected!r}"
    raise ValueError(f"unknown assertion kind: {assertion.kind}")


def _evaluate_case(assertions: tuple[Assertion, ...], output: str, version: str) -> tuple[bool, list[dict[str, Any]]]:
    checks = []
    for assertion in assertions:
        passed, reason = evaluate_assertion(assertion, output)
        logger.debug("Evaluated version=%s assertion=%s kind=%s passed=%s",
                     version, assertion.id, assertion.kind, passed)
        checks.append({"id": assertion.id, "kind": assertion.kind, "passed": passed, "reason": reason})
    return all(check["passed"] for check in checks), checks


@preserve_log_context
def compare(
    suite: Suite,
    baseline: dict[str, str],
    candidate: dict[str, str],
    config: GateConfig,
    input_hashes: dict[str, str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    logger.info("Evaluating paired suite id=%s cases=%d", suite.suite_id, len(suite.cases))
    rows: list[dict[str, Any]] = []
    for case in suite.cases:
        set_log_context(case_id=case.id,version="evaluation")
        logger.debug("Evaluating paired case=%s", case.id)
        baseline_passed, baseline_checks = _evaluate_case(case.assertions, baseline[case.id], "baseline")
        candidate_passed, candidate_checks = _evaluate_case(case.assertions, candidate[case.id], "candidate")
        change = "regression" if baseline_passed and not candidate_passed else "improvement" if candidate_passed and not baseline_passed else "unchanged"
        rows.append({
            "case_id": case.id,
            "baseline_passed": baseline_passed,
            "candidate_passed": candidate_passed,
            "change": change,
            "baseline_assertions": baseline_checks,
            "candidate_assertions": candidate_checks,
        })
        logger.info("Evaluated case=%s baseline_passed=%s candidate_passed=%s change=%s",
                     case.id, baseline_passed, candidate_passed, change)

    count = len(rows)
    baseline_passed = sum(row["baseline_passed"] for row in rows)
    candidate_passed = sum(row["candidate_passed"] for row in rows)
    new_failures = [row["case_id"] for row in rows if row["change"] == "regression"]
    improvements = [row["case_id"] for row in rows if row["change"] == "improvement"]
    baseline_rate = baseline_passed / count
    candidate_rate = candidate_passed / count
    drop = baseline_rate - candidate_rate
    reasons = []
    if len(new_failures) > config.max_new_failures:
        reasons.append(f"{len(new_failures)} new failures exceed limit {config.max_new_failures}")
    if drop > config.max_pass_rate_drop + 1e-12:
        reasons.append(f"pass-rate drop {drop:.4f} exceeds limit {config.max_pass_rate_drop:.4f}")
    if candidate_rate + 1e-12 < config.min_candidate_pass_rate:
        reasons.append(f"candidate pass rate {candidate_rate:.4f} is below minimum {config.min_candidate_pass_rate:.4f}")

    metrics = {
        "suite": {"id": suite.suite_id, "version": suite.version, "case_count": count,
                  "data_kind": suite.source["dataset"] if suite.source else "user_supplied_cases",
                  "source": suite.source},
        "evaluator": {"name": "deterministic_assertions", "version": __version__, "python": platform.python_version()},
        "input_sha256": input_hashes,
        "baseline": {"passed": baseline_passed, "failed": count - baseline_passed, "pass_rate": baseline_rate},
        "candidate": {"passed": candidate_passed, "failed": count - candidate_passed, "pass_rate": candidate_rate},
        "comparison": {"pass_rate_delta": candidate_rate - baseline_rate, "new_failures": new_failures, "improvements": improvements},
        "gate": {
            "passed": not reasons,
            "reasons": reasons,
            "max_new_failures": config.max_new_failures,
            "max_pass_rate_drop": config.max_pass_rate_drop,
            "min_candidate_pass_rate": config.min_candidate_pass_rate,
        },
    }
    logger.info("Paired evaluation complete baseline=%d/%d candidate=%d/%d new_failures=%d gate=%s",
                baseline_passed, count, candidate_passed, count, len(new_failures),
                "PASS" if metrics["gate"]["passed"] else "FAIL")
    for reason in reasons:logger.info('event=evaluation.rule_rejected reason=%s',reason)
    return metrics, rows


def markdown_summary(metrics: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    logger.debug("Rendering comparison summary cases=%d", len(rows))
    gate = metrics["gate"]
    baseline = metrics["baseline"]
    candidate = metrics["candidate"]
    comparison = metrics["comparison"]
    provenance = ("**Fresh live model responses on a public labeled dataset.** This small, public sample does not establish production reliability."
                  if metrics.get("fresh_live_run") else
                  "**Captured model responses.** Check capture timestamps and source metadata before treating this as a fresh run.")
    if metrics.get('execution',{}).get('resumed'):
        provenance='**Live-origin responses from an explicitly resumed run.** Saved captures were reused; inspect execution counts and both capture timestamps.'
    lines = [
        "# Evaluation summary",
        "",
        provenance,
        "",
        f"- Suite: `{metrics['suite']['id']}` version `{metrics['suite']['version']}` ({metrics['suite']['case_count']} paired cases)",
        f"- Baseline: {baseline['passed']}/{metrics['suite']['case_count']} passed ({baseline['pass_rate']:.1%})",
        f"- Candidate: {candidate['passed']}/{metrics['suite']['case_count']} passed ({candidate['pass_rate']:.1%})",
        f"- Candidate minus baseline: {comparison['pass_rate_delta']:+.1%}",
        f"- New failures: {len(comparison['new_failures'])}; improvements: {len(comparison['improvements'])}",
        f"- Gate: **{'PASS' if gate['passed'] else 'FAIL'}**",
        "",
    ]
    if gate["reasons"]:
        lines.extend(["## Gate reasons", ""])
        lines.extend(f"- {reason}" for reason in gate["reasons"])
        lines.append("")
    if metrics.get('execution'):
        execution=metrics['execution']
        lines.extend(['## Execution and recovery','',f"- Resumed: {execution['resumed']}; new request reservations this execution: {execution['requests_this_execution']}; saved responses reused: {execution['responses_reused']}.",
                      '- Capture provenance is live-origin evidence; a resumed execution is not a claim that every response was freshly generated.', ''])
    if metrics.get("captures"):
        lines.extend(["## Capture provenance", ""])
        for version in ("baseline", "candidate"):
            capture = metrics["captures"][version]
            lines.append(f"- {version.capitalize()}: `{capture['source']}` / `{capture['requested_model']}`; instructions SHA-256 `{capture['instructions_sha256']}`.")
        lines.append("")
    lines.extend(["## Cases", "", "| Case | Baseline | Candidate | Change |", "| --- | --- | --- | --- |"])
    for row in rows:
        lines.append(f"| `{row['case_id']}` | {'pass' if row['baseline_passed'] else 'fail'} | {'pass' if row['candidate_passed'] else 'fail'} | {row['change']} |")
    lines.extend(["", "Input SHA-256 hashes and assertion-level reasons are in `metrics.json` and `case_results.jsonl`.", ""])
    return "\n".join(lines)
