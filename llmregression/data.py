"""Strict input contracts for evaluation suites and response files."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .logging_utils import get_logger


logger = get_logger(__name__)


class ValidationError(ValueError):
    """A file cannot be evaluated without guessing its intended meaning."""


_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")
_NUMERIC_PATTERN = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")


@dataclass(frozen=True)
class Assertion:
    id: str
    kind: str
    expected: Any
    field: str | None = None


@dataclass(frozen=True)
class Case:
    id: str
    input: str
    assertions: tuple[Assertion, ...]


@dataclass(frozen=True)
class Suite:
    suite_id: str
    version: str
    description: str
    cases: tuple[Case, ...]
    source: dict[str, Any] | None = None


@dataclass(frozen=True)
class GateConfig:
    max_new_failures: int
    max_pass_rate_drop: float
    min_candidate_pass_rate: float = 0.0


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValidationError(f"non-JSON numeric value: {value}")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValidationError(f"non-finite JSON number: {value}")
    return number


def strict_json_loads(text: str, label: str) -> Any:
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except ValueError as exc:
        # Python also rejects oversized integer literals with plain ValueError.
        raise ValidationError(f"{label}: {exc}") from exc
    except RecursionError:
        raise ValidationError(f'{label}: JSON nesting exceeds the safe parser depth') from None


def _read_json(path: Path) -> Any:
    return strict_json_loads(path.read_text(encoding="utf-8"), str(path))


def _object(value: Any, label: str, required: set[str], optional: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{label} must be a JSON object")
    keys = set(value)
    allowed = required | (optional or set())
    if not required.issubset(keys) or not keys.issubset(allowed):
        raise ValidationError(f"{label} needs keys {sorted(required)} and permits only {sorted(allowed)}")
    return value


def _nonempty_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{label} must be a nonempty string")
    return value


def _id(value: Any, label: str) -> str:
    result = _nonempty_string(value, label)
    if not _ID_PATTERN.fullmatch(result):
        raise ValidationError(f"{label} must match {_ID_PATTERN.pattern}")
    return result


def load_suite(path: Path) -> Suite:
    logger.info("Loading suite path=%s", path)
    raw = _object(_read_json(path), "suite", {"suite_id", "version", "cases"}, {"description", "source"})
    suite_id = _id(raw["suite_id"], "suite_id")
    version = _nonempty_string(raw["version"], "version")
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise ValidationError("description must be a string")
    source = raw.get("source")
    if source is not None:
        source = _object(source, "suite source",
                         {"dataset", "split", "revision", "sha256", "row_indices", "selection_seed", "manifest_sha256"}, {"campaign"})
        if any(not isinstance(source[key], str) or not source[key] for key in
               ("dataset", "split", "revision", "sha256", "selection_seed", "manifest_sha256")):
            raise ValidationError("suite source text fields must be nonempty")
        indices = source["row_indices"]
        if not isinstance(indices, list) or any(type(index) is not int or index < 0 for index in indices):
            raise ValidationError("suite source row_indices must be nonnegative integers")
    rows = raw["cases"]
    if not isinstance(rows, list) or not rows:
        raise ValidationError("cases must be a nonempty list")
    cases: list[Case] = []
    case_ids: set[str] = set()
    for index, row in enumerate(rows, start=1):
        item = _object(row, f"case {index}", {"id", "input", "assertions"})
        case_id = _id(item["id"], f"case {index} id")
        if case_id in case_ids:
            raise ValidationError(f"duplicate case id: {case_id}")
        case_ids.add(case_id)
        prompt = _nonempty_string(item["input"], f"case {case_id} input")
        checks = item["assertions"]
        if not isinstance(checks, list) or not checks:
            raise ValidationError(f"case {case_id} assertions must be a nonempty list")
        assertions: list[Assertion] = []
        check_ids: set[str] = set()
        for check in checks:
            base = _object(check, f"assertion in {case_id}", {"id", "kind", "expected"}, {"field"})
            check_id = _id(base["id"], f"assertion id in {case_id}")
            if check_id in check_ids:
                raise ValidationError(f"duplicate assertion id in {case_id}: {check_id}")
            check_ids.add(check_id)
            kind = base["kind"]
            if kind in ("exact_text", "contains", "numeric_equals", "final_numeric_equals_v1"):
                if "field" in base:
                    raise ValidationError(f"{kind} assertion {check_id} cannot have field")
                expected = _nonempty_string(base["expected"], f"{check_id} expected")
                if kind in ("numeric_equals", "final_numeric_equals_v1"):
                    if not _NUMERIC_PATTERN.fullmatch(expected):
                        raise ValidationError(f"{check_id} expected must be a finite numeric string")
                    try:
                        number = Decimal(expected)
                    except InvalidOperation as exc:
                        raise ValidationError(f"{check_id} expected must be numeric") from exc
                    if not number.is_finite():
                        raise ValidationError(f"{check_id} expected must be finite")
                assertions.append(Assertion(check_id, kind, expected))
            elif kind == "json_schema":
                if 'field' in base:
                    raise ValidationError(f'json_schema assertion {check_id} cannot have field')
                from .schema_rules import declared_schema
                declared_schema(base['expected'])
                assertions.append(Assertion(check_id, kind, base['expected']))
            elif kind == "json_field_equals":
                field = _nonempty_string(base.get("field"), f"{check_id} field")
                if not isinstance(base["expected"], (str, int, float, bool)) and base["expected"] is not None:
                    raise ValidationError(f"{check_id} expected must be a JSON scalar")
                assertions.append(Assertion(check_id, kind, base["expected"], field))
            else:
                raise ValidationError(f"unsupported assertion kind in {case_id}: {kind}")
        cases.append(Case(case_id, prompt, tuple(assertions)))
        logger.debug("Validated suite case=%s assertions=%d", case_id, len(assertions))
    suite = Suite(suite_id, version, description, tuple(cases), source)
    if source is not None and (len(source["row_indices"]) != len(cases) or
                               len(set(source["row_indices"])) != len(cases)):
        raise ValidationError("suite source row_indices must match unique cases")
    if source is not None and source["dataset"] == "gsm8k":
        from .gsm8k import validate_suite_source
        validate_suite_source(suite)
    logger.info("Validated suite id=%s version=%s cases=%d", suite_id, version, len(cases))
    return suite


def load_responses(path: Path, suite: Suite) -> dict[str, str]:
    logger.info("Loading response set path=%s", path)
    responses: dict[str, str] = {}
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        row = _object(strict_json_loads(line, f"{path}:{line_number}"), f"{path}:{line_number}", {"case_id", "output"})
        case_id = _id(row["case_id"], f"{path}:{line_number} case_id")
        if case_id in responses:
            raise ValidationError(f"{path}: duplicate response for {case_id}")
        if not isinstance(row["output"], str):
            raise ValidationError(f"{path}:{line_number} output must be a string")
        responses[case_id] = row["output"]
        logger.debug("Loaded response case=%s", case_id)
    expected = {case.id for case in suite.cases}
    actual = set(responses)
    if actual != expected:
        raise ValidationError(f"{path}: response IDs mismatch; missing={sorted(expected - actual)}, extra={sorted(actual - expected)}")
    logger.info("Validated response set path=%s cases=%d", path, len(responses))
    return responses


def load_gate_config(path: Path) -> GateConfig:
    logger.info("Loading gate config path=%s", path)
    raw = _object(_read_json(path), "gate config",
                  {"max_new_failures", "max_pass_rate_drop", "min_candidate_pass_rate"})
    failures = raw["max_new_failures"]
    drop = raw["max_pass_rate_drop"]
    minimum = raw["min_candidate_pass_rate"]
    if type(failures) is not int or failures < 0:
        raise ValidationError("max_new_failures must be a nonnegative integer")
    if isinstance(drop, bool) or not isinstance(drop, (int, float)) or not math.isfinite(drop) or not 0 <= drop <= 1:
        raise ValidationError("max_pass_rate_drop must be a finite number between 0 and 1")
    if isinstance(minimum, bool) or not isinstance(minimum, (int, float)) or not math.isfinite(minimum) or not 0 <= minimum <= 1:
        raise ValidationError("min_candidate_pass_rate must be a finite number between 0 and 1")
    config = GateConfig(failures, float(drop), float(minimum))
    logger.info("Validated gate config max_new_failures=%d max_pass_rate_drop=%.4f min_candidate_pass_rate=%.4f",
                failures, drop, minimum)
    return config


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
