"""Build a live evaluation suite from the original, labeled GSM8K test split."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

from .data import Suite, ValidationError, load_suite, sha256_file, strict_json_loads
from .logging_utils import get_logger


logger = get_logger(__name__)
_FINAL_ANSWER = re.compile(r"(?m)^####\s+(-?[0-9][0-9,]*(?:\.[0-9]+)?)\s*$")
_ANSWER_KINDS = frozenset(('numeric_equals', 'final_numeric_equals_v1'))


@lru_cache(maxsize=4)
def _verified_rows(manifest_path: str, dataset_path: str, signature: tuple) -> tuple[dict, list]:
    manifest = _manifest(Path(manifest_path))
    path = Path(dataset_path)
    if sha256_file(path) != manifest["sha256"]:
        raise ValidationError("GSM8K source SHA-256 differs from trusted manifest")
    rows = [strict_json_loads(line, "pinned GSM8K source") for line in path.read_text(encoding="utf-8").splitlines()]
    if len(rows) != manifest["row_count"]:
        raise ValidationError("GSM8K source row count differs from trusted manifest")
    return manifest, rows


def validate_suite_source(suite: Suite) -> None:
    """Bind every imported question/label/index and selection to pinned source bytes."""
    root = Path(__file__).resolve().parents[1]
    manifest_path, dataset_path = root / "data/gsm8k_manifest.json", root / "data/external/GSM8K/test.jsonl"
    if not dataset_path.exists():
        raise ValidationError("Pinned GSM8K source is needed for lineage verification; run the source checks to download it")
    signature = tuple((p.stat().st_mtime_ns, p.stat().st_size) for p in (manifest_path, dataset_path))
    manifest, rows = _verified_rows(str(manifest_path), str(dataset_path), signature)
    source = suite.source
    if source is None or any(source[key] != value for key, value in (
        ("split", manifest["split"]), ("revision", manifest["revision"]), ("sha256", manifest["sha256"]),
        ("manifest_sha256", sha256_file(manifest_path)))):
        raise ValidationError("Suite source identity differs from pinned GSM8K manifest")
    indices = source["row_indices"]
    if 'campaign' in source:
        from .campaign import partition_indices
        info=source['campaign']
        if not isinstance(info,dict) or set(info)!={'protocol','partition'} or info['protocol']['spec']['seed']!=source['selection_seed']:
            raise ValidationError('Campaign fields or seed differ')
        ranked=partition_indices(info['protocol'],manifest,info['partition'])
    else:
        ranked = sorted(range(len(rows)), key=lambda i: hashlib.sha256(f"{source['selection_seed']}:{i}".encode()).digest())
    if indices != sorted(ranked[:len(suite.cases)]):
        raise ValidationError("Suite source indices differ from the seeded source selection")
    for case, index in zip(suite.cases, indices):
        if not 0 <= index < len(rows) or case.id != f"gsm8k_{index:04d}":
            raise ValidationError("Suite case ID or source index differs from pinned data")
        row = rows[index]
        label = _FINAL_ANSWER.search(row["answer"])
        expected = str(Decimal(label.group(1).replace(",", ""))) if label else None
        if (case.input != row["question"] or len(case.assertions) != 1 or
            case.assertions[0].kind not in _ANSWER_KINDS or case.assertions[0].expected != expected):
            raise ValidationError("Suite question or numeric label differs from pinned source row")


def _manifest(path: Path) -> dict[str, Any]:
    value = strict_json_loads(path.read_text(encoding="utf-8"), str(path))
    required = {"dataset", "split", "revision", "url", "sha256", "row_count", "license"}
    if not isinstance(value, dict) or set(value) != required:
        raise ValidationError("GSM8K manifest fields do not match the pinned contract")
    if value["dataset"] != "gsm8k" or value["split"] != "test" or value["license"] != "MIT":
        raise ValidationError("GSM8K manifest dataset, split, or license is invalid")
    if any(not isinstance(value[key], str) or not value[key] for key in ("revision", "url", "sha256")):
        raise ValidationError("GSM8K manifest revision, URL, and SHA-256 must be nonempty strings")
    if type(value["row_count"]) is not int or value["row_count"] < 1:
        raise ValidationError("GSM8K manifest row_count must be positive")
    return value


def build_suite(manifest_path: Path, dataset_path: Path, case_count: int,
                selection_seed: str, suite_path: Path, *, campaign: dict | None = None,
                assertion_kind: str = 'numeric_equals') -> Suite:
    """Select labeled questions without inventing model outputs or expected answers."""
    logger.info("Building GSM8K suite dataset=%s cases=%d", dataset_path, case_count)
    if type(case_count) is not int or case_count < 1 or not selection_seed.strip():
        raise ValidationError("case_count must be positive and selection_seed must be nonempty")
    if assertion_kind not in _ANSWER_KINDS:
        raise ValidationError('Unsupported GSM8K answer protocol')
    manifest = _manifest(manifest_path)
    if not dataset_path.exists():
        logger.info("Downloading pinned GSM8K test file destination=%s", dataset_path)
        dataset_path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("wb", dir=dataset_path.parent, prefix=".gsm8k.",
                                             suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                with urlopen(manifest["url"], timeout=60) as response:
                    for chunk in iter(lambda: response.read(65536), b""):
                        handle.write(chunk)
            if sha256_file(temporary) != manifest["sha256"]:
                raise ValidationError("downloaded GSM8K test file SHA-256 differs from pinned manifest")
            os.replace(temporary, dataset_path)
        except (OSError, URLError) as exc:
            raise ValidationError("could not download pinned GSM8K test file") from exc
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
    actual_hash = sha256_file(dataset_path)
    if actual_hash != manifest["sha256"]:
        raise ValidationError("GSM8K test file SHA-256 differs from pinned manifest")
    rows = [strict_json_loads(line, f"{dataset_path}:{index}") for index, line in
            enumerate(dataset_path.read_text(encoding="utf-8").splitlines(), start=1)]
    if len(rows) != manifest["row_count"] or case_count > len(rows):
        raise ValidationError("GSM8K row count differs from manifest or requested count is too large")
    seen_questions: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != {"question", "answer"}:
            raise ValidationError(f"GSM8K row {index} must have question and answer")
        question, answer = row["question"], row["answer"]
        if not isinstance(question, str) or not question.strip() or question in seen_questions:
            raise ValidationError(f"GSM8K row {index} has an empty or duplicate question")
        seen_questions.add(question)
        if not isinstance(answer, str) or not _FINAL_ANSWER.search(answer):
            raise ValidationError(f"GSM8K row {index} has no final numeric label")
    ranked = sorted(range(len(rows)), key=lambda index:
                    hashlib.sha256(f"{selection_seed}:{index}".encode("utf-8")).digest())
    if campaign:
        from .campaign import partition_indices
        if campaign['protocol']['spec']['seed']!=selection_seed:
            raise ValidationError('Campaign seed differs from selection seed')
        ranked=partition_indices(campaign['protocol'],manifest,campaign['partition'])
        if case_count>len(ranked): raise ValidationError('Requested cases exceed the campaign partition')
    selected = sorted(ranked[:case_count])
    cases = []
    for index in selected:
        label = _FINAL_ANSWER.search(rows[index]["answer"])
        assert label is not None  # Every row was validated above.
        try:
            number = str(Decimal(label.group(1).replace(",", "")))
        except InvalidOperation as exc:
            raise ValidationError(f"GSM8K row {index} has an invalid numeric label") from exc
        cases.append({
            "id": f"gsm8k_{index:04d}",
            "input": rows[index]["question"],
            "assertions": [{"id": "numeric_answer", "kind": assertion_kind, "expected": number}],
        })
        logger.debug("Selected GSM8K test row=%d case=%s", index, cases[-1]["id"])
    source = {"dataset": "gsm8k", "split": "test", "revision": manifest["revision"],
              "sha256": actual_hash, "row_indices": selected, "selection_seed": selection_seed,
              "manifest_sha256": sha256_file(manifest_path)}
    if campaign: source["campaign"]=campaign
    protocol_suffix = '-final-v1' if assertion_kind == 'final_numeric_equals_v1' else ''
    suite_data = {"suite_id": "gsm8k_test", "version": f"{manifest['revision'][:12]}-{hashlib.sha256(selection_seed.encode()).hexdigest()[:8]}{protocol_suffix}",
                  "description": "Original GSM8K test questions with source-provided numeric labels.",
                  "source": source, "cases": cases}
    suite_path.parent.mkdir(parents=True, exist_ok=True)
    suite_path.write_text(json.dumps(suite_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    logger.info("Saved GSM8K suite cases=%d path=%s source_sha256=%s", len(cases), suite_path, actual_hash)
    return load_suite(suite_path)
