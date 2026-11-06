"""Bind a live response set to its capture suite and instruction files."""

from __future__ import annotations

from pathlib import Path
import math
from typing import Any
from datetime import datetime

from .data import Suite, ValidationError, sha256_file, strict_json_loads
from .logging_utils import get_logger


logger = get_logger(__name__)


def validate_live_capture(suite: Suite, suite_path: Path, responses_path: Path,
                          instructions_path: Path, metadata_path: Path) -> dict[str, Any]:
    logger.info("Checking live capture metadata=%s response=%s", metadata_path, responses_path)
    metadata = strict_json_loads(metadata_path.read_text(encoding="utf-8"), str(metadata_path))
    if not isinstance(metadata, dict):
        raise ValidationError(f"{metadata_path}: capture metadata must be an object")
    if metadata.get("suite_id") != suite.suite_id or metadata.get("suite_version") != suite.version:
        raise ValidationError(f"{metadata_path}: suite identity or version does not match")
    for field, path in (("suite_sha256", suite_path), ("instructions_sha256", instructions_path),
                        ("response_sha256", responses_path)):
        if metadata.get(field) != sha256_file(path):
            raise ValidationError(f"{metadata_path}: {field} does not match {path}")
    if type(metadata.get("case_count")) is not int or metadata["case_count"] != len(suite.cases):
        raise ValidationError(f"{metadata_path}: case_count does not match suite")
    if type(metadata.get("max_output_tokens_per_case")) is not int or metadata["max_output_tokens_per_case"] < 1:
        raise ValidationError(f"{metadata_path}: output token cap is missing or invalid")
    observations = metadata.get("observations")
    expected_ids = [case.id for case in suite.cases]
    if not isinstance(observations, list) or len(observations) != len(expected_ids) or any(
        not isinstance(item, dict) or item.get("case_id") != case_id
        for item, case_id in zip(observations, expected_ids)
    ):
        raise ValidationError(f"{metadata_path}: observation IDs do not match suite order")
    source = metadata.get("source")
    model = metadata.get("requested_model")
    if source not in ("openrouter_chat_completions", "google_gemini_generate_content",
                      "openai_responses_api", "ollama_native_chat") or not isinstance(model, str) or not model:
        raise ValidationError(f"{metadata_path}: source or requested_model is missing")
    try:
        captured_at = datetime.fromisoformat(metadata["captured_at_utc"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValidationError(f"{metadata_path}: captured_at_utc is missing or invalid") from exc
    if captured_at.tzinfo is None:
        raise ValidationError(f"{metadata_path}: captured_at_utc must include a timezone")
    local_outputs = None
    if source == 'ollama_native_chat':
        from .data import load_responses
        from .ollama_local import SLOTS,endpoint
        local=metadata.get('ollama')
        if not isinstance(local,dict) or metadata.get('provider_slot') not in SLOTS or local.get('slot')!=metadata['provider_slot']:
            raise ValidationError('Local capture slot/config is missing')
        endpoint(local.get('base_url'))
        if not isinstance(local.get('model_digest'),str) or len(local['model_digest'])!=64 or not local.get('runtime_version'):
            raise ValidationError('Local runtime/model digest is missing')
        local_outputs=load_responses(responses_path,suite)
    response_ids: set[str] = set()
    input_total = 0
    output_total = 0
    for item in observations:
        latency = item.get("latency_ms")
        if type(latency) not in (int, float) or not math.isfinite(latency) or latency < 0:
            raise ValidationError(f"{metadata_path}: latency is missing or invalid")
        response_id = item.get("response_id")
        if not isinstance(response_id, str) or not response_id or response_id in response_ids:
            raise ValidationError(f"{metadata_path}: missing or duplicate provider response ID")
        response_ids.add(response_id)
        if item.get("returned_model") != model:
            raise ValidationError(f"{metadata_path}: provider model differs from requested model")
        usage = item.get("usage")
        if not isinstance(usage, dict):
            raise ValidationError(f"{metadata_path}: provider token usage is missing")
        input_key, output_key = "prompt_tokens", "completion_tokens"
        if any(type(usage.get(key)) is not int or usage[key] < 0 for key in
               (input_key, output_key, "total_tokens")):
            raise ValidationError(f"{metadata_path}: provider token usage is invalid")
        validate_usage(usage, source)
        if local_outputs is not None:
            from .ollama_local import validate_native_observation
            if item.get('max_output_tokens')!=metadata['max_output_tokens_per_case'] or validate_native_observation(item,local,model)!=local_outputs[item['case_id']]:
                raise ValidationError('Local output/cap differs from original native response')
            case=next(c for c in suite.cases if c.id==item['case_id'])
            expected_request=dict(model=model,messages=[dict(role='system',content=instructions_path.read_bytes().decode('utf-8')),dict(role='user',content=case.input)],
                stream=False,keep_alive=0,options={**local['options'],'num_predict':metadata['max_output_tokens_per_case']})
            if item.get('request')!=expected_request:
                raise ValidationError('Saved local request differs from suite, instructions or generation options')
        input_total += usage[input_key]
        output_total += usage[output_key]
    if metadata.get("total_input_tokens") != input_total or metadata.get("total_output_tokens") != output_total:
        raise ValidationError(f"{metadata_path}: token totals do not match observations")
    logger.info("Validated live capture source=%s model=%s cases=%d", source, model, len(expected_ids))
    return {
        "source": source,
        "requested_model": model,
        "captured_at_utc": metadata.get("captured_at_utc"),
        "instructions_sha256": metadata["instructions_sha256"],
        "response_sha256": metadata["response_sha256"],
        "metadata_sha256": sha256_file(metadata_path),
        "total_input_tokens": metadata.get("total_input_tokens"),
        "total_output_tokens": metadata.get("total_output_tokens"),
        "response_ids": sorted(response_ids),
    }


def validate_usage(usage: dict, provider: str) -> None:
    """Validate normalized minimum accounting while preserving provider extras."""
    keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    if any(type(usage.get(key)) is not int or usage[key] < 0 for key in keys):
        raise ValidationError("Provider token usage must have nonnegative integer components")
    minimum = usage["prompt_tokens"] + usage["completion_tokens"]
    if usage["total_tokens"] < minimum:
        raise ValidationError("Provider total tokens are smaller than input/output components")
    if provider != 'google_gemini_generate_content' and usage['total_tokens'] != minimum:
        raise ValidationError('Provider input/output tokens do not reconcile to reported total')
    extras = usage.get("additional_tokens", {})
    if not isinstance(extras, dict) or any(type(v) is not int or v < 0 for v in extras.values()):
        raise ValidationError("Provider additional token components are invalid")
    if extras and usage["total_tokens"] != minimum + sum(extras.values()):
        raise ValidationError("Provider token components do not reconcile to reported total")
    raw = usage.get('raw_provider_usage')
    if raw is not None:
        if not isinstance(raw,dict):
            raise ValidationError('Raw provider usage must be an object')
        fields = {'google_gemini_generate_content':('promptTokenCount','candidatesTokenCount','totalTokenCount'),
                  'openai_responses_api':('input_tokens','output_tokens','total_tokens'),
                  'openrouter_chat_completions':keys}[provider]
        if any(raw.get(field) != usage[key] for key,field in zip(keys,fields)):
            raise ValidationError('Normalized usage differs from original provider components')
        if provider=='google_gemini_generate_content':
            additional = [raw.get(field,0) for field in ('thoughtsTokenCount','toolUsePromptTokenCount')]
            if any(type(value) is not int or value<0 for value in additional) or minimum+sum(additional) != usage['total_tokens']:
                raise ValidationError('Gemini prompt, candidates, thoughts and tool tokens do not reconcile')
