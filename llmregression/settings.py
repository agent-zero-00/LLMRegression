"""Validated deployment inputs; immutable protocol/safety bounds remain in code."""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path

from .data import ValidationError, strict_json_loads
from .environment import setting
from .logging_utils import get_logger

logger = get_logger(__name__)
ROOT = Path(__file__).resolve().parents[1]


def _document(root: Path, name: str):
    try:
        return strict_json_loads((root / 'config' / name).read_text(encoding='utf-8'), name)
    except OSError:
        raise ValidationError(f'Required configuration config/{name} is unavailable') from None


@dataclass(frozen=True)
class Operations:
    dashboard_port: int
    http_max_connections: int
    http_timeout_seconds: int
    database_statement_timeout_ms: int
    database_lock_timeout_ms: int


def operations(root: Path = ROOT) -> Operations:
    values = _document(root, 'operations.json')
    bounds = dict(dashboard_port=(1, 65535), http_max_connections=(2, 128),
                  http_timeout_seconds=(1, 60), database_statement_timeout_ms=(100, 120000),
                  database_lock_timeout_ms=(50, 30000))
    if not isinstance(values, dict) or set(values) != set(bounds):
        raise ValidationError('operations.json must declare exactly the supported operational settings')
    for key, (minimum, maximum) in bounds.items():
        variable = 'LLMREGRESSION_' + key.upper()
        override = setting(variable, root)
        if override:
            if not override.isascii() or not override.isdecimal():
                raise ValidationError(f'{variable} must be an integer; value omitted')
            values[key] = int(override)
        value = values[key]
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValidationError(f'{variable} is outside its supported bounds; value omitted')
    if values['database_lock_timeout_ms'] >= values['database_statement_timeout_ms']:
        raise ValidationError('Database lock timeout must be shorter than statement timeout')
    return Operations(**values)


def validate_generation_options(values):
    """Validate frozen evidence independently from today's selected configuration."""
    if (not isinstance(values, dict) or set(values) != {'num_ctx', 'temperature'}
            or type(values['num_ctx']) is not int or not 1024 <= values['num_ctx'] <= 8192
            or type(values['temperature']) not in (int, float)
            or not math.isfinite(values['temperature']) or not 0 <= values['temperature'] <= 1):
        raise ValidationError('Unsupported local generation options: context1024–8192 and finite temperature0–1 required')
    return dict(values)


def generation_options(root: Path = ROOT):
    values = _document(root, 'generation.json')
    if not isinstance(values, dict) or set(values) != {'num_ctx', 'temperature'}:
        raise ValidationError('generation.json must declare exactly num_ctx and temperature')
    for key, convert in (('num_ctx', int), ('temperature', float)):
        variable = 'LLMREGRESSION_' + key.upper()
        value = setting(variable, root)
        if value:
            try:
                values[key] = convert(value)
            except (ValueError, OverflowError):
                raise ValidationError(f'{variable} is invalid; value omitted') from None
    return validate_generation_options(values)


def validate_completion_policy(values):
    """Version and freeze completion safeguards; never accept unlimited generation."""
    keys = {'version', 'default_output_tokens', 'max_output_tokens', 'response_timeout_seconds'}
    if (not isinstance(values, dict) or set(values) != keys
            or any(type(values[key]) is not int for key in keys)
            or values['version'] != 1
            or not 32 <= values['default_output_tokens'] <= values['max_output_tokens'] <= 4096
            or not 180 <= values['response_timeout_seconds'] <= 600):
        raise ValidationError('Completion policy requires version1, bounded output32–4096 and response deadline180–600seconds')
    return dict(values)


def completion_policy(root: Path = ROOT):
    return validate_completion_policy(_document(root, 'completion.json'))
