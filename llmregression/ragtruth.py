"""Reproducible grounded-QA study on the original RAGTruth JSONL corpus."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .data import ValidationError, sha256_file, strict_json_loads
from .logging_utils import get_logger


logger = get_logger(__name__)


PASSAGE_MARKER = re.compile(r"(?i)\bpassage\s+(\d+)\s*:")
WORD = re.compile(r"[a-z0-9]+")
SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])|\n+")
STOPWORDS = frozenset("a an and are as at be by for from has have in is it its of on or that the their there these this to was were which with you your they he she we i but not".split())


@dataclass(frozen=True)
class Source:
    id: str
    question: str
    passages: tuple[str, ...]


@dataclass(frozen=True)
class Response:
    id: str
    source_id: str
    model: str
    split: str
    quality: str
    output: str
    hallucinated: bool
    hallucination_spans: int
    implicit_true_spans: int


@dataclass(frozen=True)
class Corpus:
    sources: dict[str, Source]
    responses: tuple[Response, ...]
    hashes: dict[str, str]
    revision: str


def _jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            raise ValidationError(f"{path}:{line_no}: blank JSONL line")
        row = strict_json_loads(line, f"{path}:{line_no}")
        if not isinstance(row, dict):
            raise ValidationError(f"{path}:{line_no}: expected an object")
        rows.append(row)
    if not rows:
        raise ValidationError(f"{path}: empty JSONL file")
    return rows


def _nonempty(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{label}: expected nonempty string")
    return value


def _passages(raw: str, source_id: str) -> tuple[str, ...]:
    matches = list(PASSAGE_MARKER.finditer(raw))
    if not matches or raw[:matches[0].start()].strip():
        raise ValidationError(f"source {source_id}: missing or malformed passage markers")
    if [int(match.group(1)) for match in matches] != list(range(1, len(matches) + 1)):
        raise ValidationError(f"source {source_id}: passage numbers must be consecutive")
    passages = tuple(raw[match.end():matches[index + 1].start() if index + 1 < len(matches) else len(raw)].strip()
                     for index, match in enumerate(matches))
    if not all(passages):
        raise ValidationError(f"source {source_id}: empty passage")
    return passages


def load_corpus(manifest_path: Path, dataset_dir: Path) -> Corpus:
    logger.info("Loading RAGTruth manifest=%s dataset_dir=%s", manifest_path, dataset_dir)
    manifest = strict_json_loads(manifest_path.read_text(encoding="utf-8"), str(manifest_path))
    if not isinstance(manifest, dict) or set(manifest) != {"repository", "revision", "sha256"}:
        raise ValidationError("manifest must contain repository, revision, and sha256")
    if manifest["repository"] != "https://github.com/ParticleMedia/RAGTruth":
        raise ValidationError("unexpected dataset repository")
    hashes = manifest["sha256"]
    if not isinstance(hashes, dict) or set(hashes) != {"response.jsonl", "source_info.jsonl"}:
        raise ValidationError("manifest needs both source file hashes")
    for name, expected in hashes.items():
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise ValidationError(f"invalid SHA-256 for {name}")
        if sha256_file(dataset_dir / name) != expected:
            raise ValidationError(f"SHA-256 mismatch for {name}")
        logger.debug("Verified RAGTruth file hash name=%s", name)

    sources: dict[str, Source] = {}
    all_source_ids: set[str] = set()
    for raw in _jsonl(dataset_dir / "source_info.jsonl"):
        source_id = _nonempty(raw.get("source_id"), "source_id")
        if source_id in all_source_ids:
            raise ValidationError(f"duplicate source_id: {source_id}")
        all_source_ids.add(source_id)
        if raw.get("task_type") != "QA":
            continue
        info = raw.get("source_info")
        if not isinstance(info, dict):
            raise ValidationError(f"source {source_id}: QA source_info must be an object")
        question = _nonempty(info.get("question"), f"source {source_id} question")
        passage_text = _nonempty(info.get("passages"), f"source {source_id} passages")
        sources[source_id] = Source(source_id, question, _passages(passage_text, source_id))
    if not sources:
        raise ValidationError("no QA sources")

    responses: list[Response] = []
    response_ids: set[str] = set()
    model_by_source: dict[str, set[str]] = defaultdict(set)
    split_by_source: dict[str, str] = {}
    for raw in _jsonl(dataset_dir / "response.jsonl"):
        response_id = _nonempty(raw.get("id"), "response id")
        if response_id in response_ids:
            raise ValidationError(f"duplicate response id: {response_id}")
        response_ids.add(response_id)
        source_id = _nonempty(raw.get("source_id"), f"response {response_id} source_id")
        if source_id not in all_source_ids:
            raise ValidationError(f"response {response_id}: unknown source_id {source_id}")
        if source_id not in sources:
            continue
        model = _nonempty(raw.get("model"), f"response {response_id} model")
        if model in model_by_source[source_id]:
            raise ValidationError(f"duplicate model {model} on source {source_id}")
        model_by_source[source_id].add(model)
        split = raw.get("split")
        if split not in ("train", "test"):
            raise ValidationError(f"response {response_id}: invalid split")
        if source_id in split_by_source and split_by_source[source_id] != split:
            raise ValidationError(f"source {source_id}: split leakage")
        split_by_source[source_id] = split
        quality = _nonempty(raw.get("quality"), f"response {response_id} quality")
        output = _nonempty(raw.get("response"), f"response {response_id} text")
        labels = raw.get("labels")
        if not isinstance(labels, list):
            raise ValidationError(f"response {response_id}: labels must be a list")
        hallucination_count = 0
        implicit_true_count = 0
        for label in labels:
            if not isinstance(label, dict) or type(label.get("implicit_true")) is not bool:
                raise ValidationError(f"response {response_id}: invalid label or implicit_true flag")
            start, end, text = label.get("start"), label.get("end"), label.get("text")
            if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(output) or output[start:end] != text:
                raise ValidationError(f"response {response_id}: invalid span offsets/text")
            if label["implicit_true"]:
                implicit_true_count += 1
            else:
                hallucination_count += 1
        responses.append(Response(response_id, source_id, model, split, quality, output,
                                  hallucination_count > 0, hallucination_count, implicit_true_count))
    if set(model_by_source) != set(sources):
        raise ValidationError("QA sources are missing responses")
    model_sets = {frozenset(models) for models in model_by_source.values()}
    if len(model_sets) != 1 or len(next(iter(model_sets))) != 6:
        raise ValidationError("QA sources do not all have the same six models")
    if {r.split for r in responses} != {"train", "test"}:
        raise ValidationError("both train and test splits are required")
    corpus = Corpus(sources, tuple(responses), hashes, _nonempty(manifest["revision"], "revision"))
    logger.info("Validated RAGTruth QA sources=%d responses=%d revision=%s",
                len(sources), len(responses), corpus.revision)
    return corpus


def content_tokens(text: str) -> set[str]:
    return {word for word in WORD.findall(text.casefold()) if word not in STOPWORDS}


def claims(text: str) -> tuple[str, ...]:
    parts = tuple(part.strip() for part in SENTENCE_BREAK.split(text) if part.strip())
    return tuple(part for part in parts if len(content_tokens(part)) >= 2) or (text.strip(),)


def lexical_support(response: Response, source: Source) -> float:
    passages = tuple(content_tokens(p) for p in source.passages)
    scores = []
    for claim in claims(response.output):
        tokens = content_tokens(claim)
        if tokens:
            scores.append(max(len(tokens & passage) / len(tokens) for passage in passages))
    return min(scores) if scores else 0.0


def classification_metrics(labels: list[bool], predictions: list[bool]) -> dict[str, Any]:
    if not labels or len(labels) != len(predictions):
        raise ValueError("labels and predictions must have equal nonzero length")
    tp = sum(actual and predicted for actual, predicted in zip(labels, predictions))
    fp = sum(not actual and predicted for actual, predicted in zip(labels, predictions))
    fn = sum(actual and not predicted for actual, predicted in zip(labels, predictions))
    tn = len(labels) - tp - fp - fn
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    specificity = tn / (tn + fp) if tn + fp else 0.0
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": precision, "recall": recall,
            "f1": 2 * precision * recall / (precision + recall) if precision + recall else 0.0,
            "balanced_accuracy": (recall + specificity) / 2,
            "positive_rate": sum(labels) / len(labels), "predicted_positive_rate": sum(predictions) / len(labels)}


def paired_exact_pvalue(new_failures: int, improvements: int) -> float:
    """Two-sided exact McNemar/binomial p-value on discordant source pairs."""
    discordant = new_failures + improvements
    if discordant == 0:
        return 1.0
    tail = sum(math.comb(discordant, index) for index in range(min(new_failures, improvements) + 1))
    return min(1.0, 2 * tail / (2 ** discordant))


def select_threshold(train: list[tuple[Response, float]]) -> tuple[float, dict[str, Any]]:
    logger.info("Selecting evaluator threshold train_responses=%d", len(train))
    if not train or any(not math.isfinite(score) or not 0 <= score <= 1 for _, score in train):
        raise ValueError("training scores must be finite values in [0, 1]")
    unique = sorted({score for _, score in train})
    thresholds = [0.0] + [(a + b) / 2 for a, b in zip(unique, unique[1:])] + [1.000001]
    labels = [row.hallucinated for row, _ in train]
    choices = [(threshold, classification_metrics(labels, [score < threshold for _, score in train]))
               for threshold in thresholds]
    # Fix all tie breaks before inspecting test labels. Favor fewer false alarms.
    selected = max(choices, key=lambda item: (item[1]["f1"], item[1]["balanced_accuracy"], -item[1]["fp"], -item[0]))
    logger.info("Selected threshold=%.6f train_f1=%.3f", selected[0], selected[1]["f1"])
    return selected


def run_study(corpus: Corpus, score_fn: Callable[[Response, Source], float], evaluator: dict[str, Any],
              baseline_model: str, candidate_model: str,
              max_train_sources: int | None = None, max_test_sources: int | None = None,
              selection_seed: str = "llmregression-ragtruth-v1") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    logger.info("Starting RAGTruth evaluator=%s baseline=%s candidate=%s",
                evaluator.get("name"), baseline_model, candidate_model)
    if baseline_model == candidate_model:
        raise ValidationError("baseline and candidate models must differ")
    available_models = {response.model for response in corpus.responses}
    if baseline_model not in available_models or candidate_model not in available_models:
        raise ValidationError(f"unknown model; available: {sorted(available_models)}")
    split_ids = {split: {response.source_id for response in corpus.responses if response.split == split}
                 for split in ("train", "test")}
    if split_ids["train"] & split_ids["test"]:
        raise ValidationError("source leakage across train and test")
    selected: dict[str, set[str]] = {}
    for split, limit in (("train", max_train_sources), ("test", max_test_sources)):
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValidationError(f"max_{split}_sources must be a positive integer")
        ranked = sorted(split_ids[split], key=lambda sid: (hashlib.sha256(f"{selection_seed}:{sid}".encode()).hexdigest(), sid))
        selected[split] = set(ranked[:limit])
    logger.info("Selected RAGTruth train_sources=%d test_sources=%d",
                len(selected["train"]), len(selected["test"]))
    rows: list[tuple[Response, float]] = []
    for response in corpus.responses:
        if response.source_id not in selected[response.split]:
            continue
        score = score_fn(response, corpus.sources[response.source_id])
        rows.append((response, score))
        logger.debug("Scored RAGTruth response=%s split=%s model=%s support=%.6f",
                     response.id, response.split, response.model, score)
        if len(rows) % 500 == 0:
            logger.info("RAGTruth scoring progress responses=%d", len(rows))
    if any(not math.isfinite(score) or not 0 <= score <= 1 for _, score in rows):
        raise ValidationError("evaluator returned a score outside [0, 1]")
    train = [(response, score) for response, score in rows if response.split == "train"]
    test = [(response, score) for response, score in rows if response.split == "test"]
    threshold, train_metrics = select_threshold(train)
    test_metrics = classification_metrics([r.hallucinated for r, _ in test], [score < threshold for _, score in test])
    by_model = {model: classification_metrics([r.hallucinated for r, _ in subset],
                                               [score < threshold for _, score in subset])
                for model in sorted({r.model for r, _ in test})
                if (subset := [(r, score) for r, score in test if r.model == model])}
    case_rows = [{"response_id": r.id, "source_id": r.source_id, "model": r.model,
                  "split": r.split, "quality": r.quality, "human_hallucination": r.hallucinated,
                  "human_hallucination_spans": r.hallucination_spans, "implicit_true_spans": r.implicit_true_spans,
                  "support_score": score, "predicted_hallucination": score < threshold}
                 for r, score in test]
    paired: dict[str, dict[str, Response]] = defaultdict(dict)
    for response, _ in test:
        if response.model in (baseline_model, candidate_model):
            paired[response.source_id][response.model] = response
    if any(set(pair) != {baseline_model, candidate_model} for pair in paired.values()):
        raise ValidationError("incomplete paired model responses")
    new_hallucinations = sorted(sid for sid, pair in paired.items()
                                if not pair[baseline_model].hallucinated and pair[candidate_model].hallucinated)
    improvements = sorted(sid for sid, pair in paired.items()
                          if pair[baseline_model].hallucinated and not pair[candidate_model].hallucinated)
    baseline_count = sum(pair[baseline_model].hallucinated for pair in paired.values())
    candidate_count = sum(pair[candidate_model].hallucinated for pair in paired.values())
    summary = {
        "data": {"name": "RAGTruth", "task": "QA", "repository": "https://github.com/ParticleMedia/RAGTruth",
                 "revision": corpus.revision, "sha256": corpus.hashes,
                 "train_responses": len(train), "test_responses": len(test),
                 "train_sources": len({r.source_id for r, _ in train}), "test_sources": len(paired),
                 "selection": {"method": "SHA-256 rank by seed:source_id within upstream split; all six responses kept",
                               "seed": selection_seed, "max_train_sources": max_train_sources,
                               "max_test_sources": max_test_sources,
                               "train_source_ids": sorted(selected["train"]), "test_source_ids": sorted(selected["test"])},
                 "test_quality": dict(sorted(Counter(r.quality for r, _ in test).items()))},
        "label": "at least one annotated span with implicit_true=false; quality tracked separately",
        "evaluator": evaluator | {"threshold": threshold, "positive_if": "support_score < threshold",
                                  "selection": "maximize train F1; tie-break balanced accuracy, fewer FP, lower threshold"},
        "agreement": {"train": train_metrics, "test": test_metrics, "test_by_model": by_model},
        "paired_human_labels": {"baseline_model": baseline_model, "candidate_model": candidate_model,
                                "source_count": len(paired), "baseline_hallucinations": baseline_count,
                                "candidate_hallucinations": candidate_count,
                                "new_hallucinations": new_hallucinations, "improvements": improvements,
                                "candidate_minus_baseline_hallucination_rate": (candidate_count - baseline_count) / len(paired),
                                "paired_exact_pvalue": paired_exact_pvalue(len(new_hallucinations), len(improvements)),
                                "gate": {"max_new_hallucinations": 0, "passed": not new_hallucinations}},
    }
    logger.info("RAGTruth study complete test_responses=%d test_f1=%.3f new_hallucinations=%d oracle_gate=%s",
                len(test), test_metrics["f1"], len(new_hallucinations),
                "PASS" if summary["paired_human_labels"]["gate"]["passed"] else "FAIL")
    return summary, case_rows


def write_study(out: Path, summary: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    logger.info("Writing RAGTruth reports output=%s case_rows=%d", out, len(rows))
    out.mkdir(parents=True, exist_ok=True)
    (out / "metrics.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out / "case_results.jsonl").write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8")
    test = summary["agreement"]["test"]
    pair = summary["paired_human_labels"]
    lines = ["# RAGTruth grounded QA study", "",
             "Recorded model outputs and human span annotations; no live API calls. The evaluator's predictions are **not** used for the paired oracle gate.", "",
             f"- Dataset revision: `{summary['data']['revision']}`; {summary['data']['test_responses']} held-out QA responses from {summary['data']['test_sources']} sources.",
             f"- Evaluator: `{summary['evaluator']['name']}`; threshold {summary['evaluator']['threshold']:.6f} selected on upstream train only.",
             f"- Held-out precision {test['precision']:.3f}, recall {test['recall']:.3f}, F1 {test['f1']:.3f}, balanced accuracy {test['balanced_accuracy']:.3f}.",
             f"- Confusion counts: TP={test['tp']}, FP={test['fp']}, FN={test['fn']}, TN={test['tn']}.",
             f"- Human labels, paired: {pair['baseline_model']} {pair['baseline_hallucinations']}/{pair['source_count']} vs {pair['candidate_model']} {pair['candidate_hallucinations']}/{pair['source_count']} hallucination responses.",
             f"- New candidate hallucinations: {len(pair['new_hallucinations'])}; improvements: {len(pair['improvements'])}; zero-new-hallucination oracle gate: {'PASS' if pair['gate']['passed'] else 'FAIL'}.",
             f"- Paired exact McNemar p={pair['paired_exact_pvalue']:.3f}; this benchmark sample does not establish a production-wide difference.",
             "", "## Evaluator errors", ""]
    false_alarms = [row for row in rows if row["predicted_hallucination"] and not row["human_hallucination"]]
    misses = [row for row in rows if row["human_hallucination"] and not row["predicted_hallucination"]]
    for label, examples in (("False alarms", sorted(false_alarms, key=lambda row: row["support_score"])[:5]),
                            ("Missed annotated hallucinations", sorted(misses, key=lambda row: -row["support_score"])[:5])):
        lines.append(f"### {label}")
        lines.append("")
        lines.extend(f"- Response `{row['response_id']}`; source `{row['source_id']}`; `{row['model']}`; support score {row['support_score']:.4f}." for row in examples)
        if not examples:
            lines.append("- None in this run.")
        lines.append("")
    lines.extend(["The gate uses human annotations retrospectively as an ideal oracle demonstration. It cannot be applied to new unlabeled outputs. Inspect case_results.jsonl for all evaluator errors and metrics.json for provenance.", ""])
    (out / "experiment_summary.md").write_text("\n".join(lines), encoding="utf-8")
    logger.info("Saved RAGTruth reports output=%s", out)
