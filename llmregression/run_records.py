"""Shared verification of exact real-run artifacts from files or PostgreSQL."""
from __future__ import annotations

import re
import statistics
from pathlib import Path
from typing import Any
from .data import ValidationError, load_gate_config, load_responses, load_suite, sha256_file, strict_json_loads
from .engine import compare
from .logging_utils import get_logger
from .provenance import validate_live_capture

logger = get_logger(__name__)
ROOT = Path(__file__).resolve().parents[1]
RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
CAPTURE_PROVIDERS = {"google_gemini_generate_content": "gemini", "openrouter_chat_completions": "openrouter", "openai_responses_api": "openai"}

def _json_file(path: Path) -> Any:
    return strict_json_loads(path.read_text(encoding="utf-8"), str(path))


def _jsonl(path: Path) -> list[dict[str, Any]]:
    rows = [strict_json_loads(line, f"{path}:{number}") for number, line in
            enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)]
    if any(not isinstance(row, dict) for row in rows):
        raise ValidationError(f"{path}: expected JSON objects")
    return rows


def load_run_directory(path: Path, run_id: str | None = None) -> dict[str, Any]:
    """Read only complete CLI artifacts and recalculate their gate before display."""
    path = path.resolve()
    run_id = run_id or path.name
    if not RUN_ID.fullmatch(run_id):
        raise ValidationError("invalid run identifier")
    metrics_path = path / "comparison" / "metrics.json"
    saved = _json_file(metrics_path)
    if not isinstance(saved, dict) or saved.get("fresh_live_run") is not True or saved.get("response_origin") != "captured":
        raise ValidationError("run is not a completed fresh live comparison")
    suite_path = path / "suite.json"
    suite = load_suite(suite_path)
    if not suite.source or suite.source.get("dataset") != "gsm8k":
        raise ValidationError("dashboard accepts only sourced GSM8K runs")
    answer_kinds = {case.assertions[0].kind for case in suite.cases}
    if len(answer_kinds) != 1:
        raise ValidationError('A GSM8K run must use one frozen answer protocol')
    answer_kind = next(iter(answer_kinds))
    snapshot_dir = path / "run_config"
    snapshot_files = {"config": snapshot_dir / "gate.json",
                      "baseline_instructions": snapshot_dir / "baseline_instructions.txt",
                      "candidate_instructions": snapshot_dir / "candidate_instructions.txt"}
    present = {name: file.exists() for name, file in snapshot_files.items()}
    if any(present.values()) and not all(present.values()):
        raise ValidationError("run input snapshot is incomplete")
    inputs = (snapshot_files if all(present.values()) else
              {"config": ROOT / "config" / "gate.json",
               "baseline_instructions": ROOT / "config" / "gsm8k_baseline.txt",
               "candidate_instructions": ROOT / "config" / "gsm8k_candidate.txt"})
    config_path = inputs["config"]
    files = {"suite": suite_path, "config": config_path,
             "baseline": path / "baseline.jsonl", "candidate": path / "candidate.jsonl",
             "baseline_metadata": path / "baseline.metadata.json",
             "candidate_metadata": path / "candidate.metadata.json",
             "baseline_instructions": inputs["baseline_instructions"],
             "candidate_instructions": inputs["candidate_instructions"]}
    hashes = {name: sha256_file(file) for name, file in files.items()}
    if saved.get("input_sha256") != hashes:
        raise ValidationError("saved comparison hashes differ from the captured files or current config")
    saved_suite = saved.get("suite")
    if not isinstance(saved_suite, dict) or saved_suite.get("source") != suite.source or saved_suite.get("case_count") != len(suite.cases):
        raise ValidationError("saved suite identity differs from suite.json")
    captures = {}
    observations = {}
    responses = {}
    request_caps = {}
    version_metadata = {}
    for version in ("baseline", "candidate"):
        captures[version] = validate_live_capture(
            suite, suite_path, files[version], files[f"{version}_instructions"],
            files[f"{version}_metadata"])
        metadata = _json_file(files[f"{version}_metadata"])
        version_metadata[version]=metadata
        request_caps[version] = metadata["max_output_tokens_per_case"]
        observations[version] = {item["case_id"]: item for item in metadata["observations"]}
        responses[version] = load_responses(files[version], suite)
        saved_captures = saved.get("captures")
        saved_capture = saved_captures.get(version) if isinstance(saved_captures, dict) else None
        if not isinstance(saved_capture, dict) or any(
            captures[version].get(key) != value for key, value in saved_capture.items()
        ):
            raise ValidationError("saved capture summary differs from verified metadata")
    if set(captures["baseline"]["response_ids"]) & set(captures["candidate"]["response_ids"]):
        raise ValidationError("baseline and candidate reuse provider response IDs")
    if request_caps["baseline"] != request_caps["candidate"]:
        raise ValidationError("baseline and candidate output token caps differ")
    source = captures["baseline"]["source"]
    provider = CAPTURE_PROVIDERS.get(source)
    if source=='ollama_native_chat':
        from .ollama_local import SLOTS
        provider=version_metadata['baseline'].get('provider_slot')
        if provider not in SLOTS or version_metadata['candidate'].get('provider_slot')!=provider:
            raise ValidationError('Local capture slots disagree')
    if provider is None or captures["candidate"]["source"] != source:
        raise ValidationError("run provider is not a supported dashboard provider")
    baseline_model=captures['baseline']['requested_model']
    model=captures['candidate']['requested_model']
    if baseline_model != model:
        if hashes['baseline_instructions'] != hashes['candidate_instructions']:
            raise ValidationError('Model migration comparison requires identical instructions to isolate the model change')
        expected_models=dict(baseline=baseline_model,candidate=model)
        if any(version_metadata[v].get('experiment_models') != expected_models for v in ('baseline','candidate')):
            raise ValidationError('Distinct models require matching frozen experiment identities in both captures')
    calculated, rows = compare(suite, responses["baseline"], responses["candidate"],
                               load_gate_config(config_path), hashes)
    saved_rows = _jsonl(path / "comparison" / "case_results.jsonl")
    report_consistent = (saved_rows == rows and all(
        calculated[key] == saved.get(key) for key in ("baseline", "candidate", "comparison", "gate")
    ))
    if not report_consistent:
        logger.warning("Run=%s has an older saved report; displaying a current rescore of verified captures",
                       run_id)
    if source=='ollama_native_chat':
        from .settings import validate_generation_options
        for v in ('baseline','candidate'):
            local=version_metadata[v]['ollama']
            validate_generation_options(local['options'])
            if local['keep_alive']!=0:
                raise ValidationError('Unsupported local generation settings')
        if baseline_model==model and version_metadata['baseline']['ollama']!=version_metadata['candidate']['ollama']:
            raise ValidationError('Same local model changed identity across prompt versions')
    cases = []
    for case, row in zip(suite.cases, rows):
        versions = {}
        for version in ("baseline", "candidate"):
            observation = observations[version][case.id]
            versions[version] = {
                "output": responses[version][case.id],
                "passed": row[f"{version}_passed"],
                "reason": next((item["reason"] for item in row[f"{version}_assertions"]
                                if not item["passed"]), None),
                "response_id": observation["response_id"],
                "usage": observation["usage"],
                "latency_ms": observation["latency_ms"],
            }
        cases.append({"id": case.id, "prompt": case.input,
                      "expected": case.assertions[0].expected,
                      "change": row["change"], **versions})
    from .campaign import evidence_status
    from .experiment import comparison_kind
    kind=comparison_kind(baseline_model,model,hashes["baseline_instructions"],hashes["candidate_instructions"])
    summary = {
        "id": run_id, "provider": provider, "model": model,
        "evidence_status":evidence_status(suite),
        "baseline_model": baseline_model,"candidate_model":model,
        "comparison_kind":kind,
        "run_limits":version_metadata["candidate"].get("run_limits"),
        "case_count": len(suite.cases), "seed": suite.source["selection_seed"],
        "max_output_tokens": request_caps["candidate"],
        "baseline_latency_median_ms": statistics.median(item["latency_ms"] for item in observations["baseline"].values()),
        "candidate_latency_median_ms": statistics.median(item["latency_ms"] for item in observations["candidate"].values()),
        "captured_at_utc": captures["candidate"]["captured_at_utc"],
        "baseline_captured_at_utc":captures["baseline"]["captured_at_utc"],
        "capture_time_basis":version_metadata["candidate"].get("capture_time_basis","provider capture finalization"),
        "execution":saved.get("execution"),
        "baseline_passed": calculated["baseline"]["passed"],
        "candidate_passed": calculated["candidate"]["passed"],
        "gate_passed": calculated["gate"]["passed"],
        "gate_reasons": calculated["gate"]["reasons"],
        "new_failures": calculated["comparison"]["new_failures"],
        "improvements": calculated["comparison"]["improvements"],
        "report_consistent": report_consistent,
        "inputs_snapshotted": all(present.values()),
        "input_tokens": sum(captures[v]["total_input_tokens"] for v in ("baseline", "candidate")),
        "output_tokens": sum(captures[v]["total_output_tokens"] for v in ("baseline", "candidate")),
        "total_tokens": sum(item['usage']['total_tokens'] for version in ('baseline','candidate') for item in observations[version].values()),
        "alignment": [hashes[key] for key in ("suite", "baseline_instructions",
                                                "candidate_instructions", "config")],
    }
    logger.info("Loaded verified dashboard run=%s provider=%s model=%s cases=%d",
                run_id, provider, model, len(cases))
    from .evaluation_identity import evaluator_identity
    if answer_kind == 'final_numeric_equals_v1':
        summary['answer_protocol'] = answer_kind
    if source=='ollama_native_chat':
        summary['local_runtime']={v:version_metadata[v]['ollama'] for v in ('baseline','candidate')}
        summary['response_id_kind']='client_sha256_of_native_response'
        if answer_kind == 'final_numeric_equals_v1':
            from .model_roles import fingerprint
            # Match experimental settings without requiring the two different
            # generator identities to be equal. Old summaries remain unchanged.
            contract = {v:{key:value for key,value in version_metadata[v]['ollama'].items()
                           if key not in ('model_digest','slot')} for v in ('baseline','candidate')}
            summary['generation_contract_sha256'] = fingerprint(contract)
    return {"summary": summary, "cases": cases,
            "evaluation": {"current":evaluator_identity(),"saved":saved.get('evaluator_identity',{'id':'legacy_unknown','version':'unidentified'}),
                           "report_matches_current":report_consistent,"answer_kind":answer_kind}}
