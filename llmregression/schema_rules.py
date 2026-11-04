"""Declared JSON Schema assertions with strict JSON and no remote retrieval."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from functools import lru_cache

from .data import ValidationError, strict_json_loads
from .logging_utils import get_logger

logger = get_logger(__name__)
DRAFT = 'https://json-schema.org/draft/2020-12/schema'


def _dependencies():
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError
        from referencing import Registry
        from referencing.exceptions import NoSuchResource
    except ImportError:
        raise ValidationError('Install requirements-validation.txt for json_schema assertions') from None
    return Draft202012Validator, SchemaError, Registry, NoSuchResource


@lru_cache(maxsize=64)
def _validator(encoded):
    validator_type, schema_error, registry_type, no_resource = _dependencies()
    schema = strict_json_loads(encoded, 'declared JSON Schema')
    nodes = [schema]
    count = 0
    while nodes:
        value = nodes.pop()
        count += 1
        if count > 1024:
            raise ValidationError('Declared JSON Schema exceeds the bounded node limit')
        if isinstance(value, dict):
            if '$schema' in value and value['$schema'] != DRAFT:
                raise ValidationError('Only JSON Schema Draft 2020-12 is supported')
            for key in ('$ref', '$dynamicRef'):
                if key in value and (not isinstance(value[key], str) or not value[key].startswith('#')):
                    raise ValidationError('JSON Schema references must be local fragments; remote retrieval is forbidden')
            for key in ('additionalProperties', 'contains', 'contentSchema', 'else', 'if', 'items', 'not',
                        'propertyNames', 'then', 'unevaluatedItems', 'unevaluatedProperties'):
                if key in value:
                    nodes.append(value[key])
            for key in ('allOf', 'anyOf', 'oneOf', 'prefixItems'):
                if isinstance(value.get(key), list):
                    nodes.extend(value[key])
            for key in ('$defs', 'definitions', 'properties', 'patternProperties', 'dependentSchemas'):
                if isinstance(value.get(key), dict):
                    nodes.extend(value[key].values())
        elif isinstance(value, list):
            nodes.extend(value)
    try:
        validator_type.check_schema(schema)
    except schema_error:
        raise ValidationError('Declared JSON Schema is invalid under Draft 2020-12') from None

    def refuse_retrieval(uri):
        raise no_resource(ref=uri)

    return validator_type(schema, registry=registry_type(retrieve=refuse_retrieval))


def declared_schema(schema):
    if not isinstance(schema, (dict, bool)):
        raise ValidationError('json_schema expected must be a schema object or boolean schema')
    try:
        encoded = json.dumps(schema, sort_keys=True, separators=(',', ':'), allow_nan=False)
        if len(encoded.encode()) > 65536:
            raise ValidationError('Declared JSON Schema exceeds64KiB')
        return _validator(encoded)
    except (TypeError, ValueError, RecursionError) as exc:
        if isinstance(exc, ValidationError):
            raise
        raise ValidationError('Declared JSON Schema cannot be safely serialized') from None


def _evaluate_schema_in_worker(schema, output):
    from referencing.exceptions import Unresolvable
    validator = declared_schema(schema)  # Invalid operator schema is technical, not a model failure.
    try:
        value = strict_json_loads(output, 'response JSON')
    except ValidationError as exc:
        return False, str(exc)
    try:
        error = next(validator.iter_errors(value), None)
    except (RecursionError, Unresolvable):
        # Reference resolution/configuration failures must never produce PASS.
        # Preserve only an operator-safe classification, not untrusted content.
        raise ValidationError('Declared JSON Schema could not be evaluated safely') from None
    if error is None:
        return True, None
    path = '/' + '/'.join(str(item) for item in error.absolute_path)
    logger.debug('JSON Schema rejection path=%s keyword=%s', path, error.validator)
    return False, f'JSON Schema violation at {path}: {error.validator}'


SCHEMA_EVALUATION_TIMEOUT_SECONDS = 3


def evaluate_schema(schema, output):
    """Bound regex/reference/combinator work without replacing real model text."""
    if not isinstance(output, str) or len(output.encode('utf-8')) > 4 * 1024 * 1024:
        raise ValidationError('Schema response must be text within the4MiB evaluation input bound')
    declared_schema(schema)
    payload = json.dumps(dict(schema=schema, output=output), ensure_ascii=True, allow_nan=False).encode()
    # This is a fixed validation child, not a provider client or model call.
    env = {key: os.environ[key] for key in ('SYSTEMROOT','WINDIR','PATH','TEMP','TMP','LANG','LC_ALL') if key in os.environ}
    env.update(PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1')
    logger.debug('Schema validation started deadline_seconds=%d', SCHEMA_EVALUATION_TIMEOUT_SECONDS)
    try:
        result = subprocess.run([sys.executable, '-B', '-m', 'llmregression.schema_worker'],
            input=payload, capture_output=True, cwd=Path(__file__).resolve().parents[1],
            env=env, timeout=SCHEMA_EVALUATION_TIMEOUT_SECONDS, shell=False)
    except subprocess.TimeoutExpired:
        logger.warning('Schema evaluation exceeded its bounded process deadline; child terminated')
        raise ValidationError('Declared JSON Schema exceeded the bounded evaluation deadline') from None
    except OSError:
        raise ValidationError('Schema evaluation worker could not start') from None
    if result.returncode or len(result.stdout) > 4096:
        raise ValidationError('Declared JSON Schema worker could not complete safely')
    value = strict_json_loads(result.stdout.decode('utf-8'), 'schema evaluation result')
    if (not isinstance(value, dict) or set(value) != {'passed','reason'} or type(value['passed']) is not bool
            or (value['passed'] and value['reason'] is not None)
            or (not value['passed'] and not isinstance(value['reason'], str))):
        raise ValidationError('Schema worker result contract is invalid')
    logger.debug('Schema validation completed passed=%s', value['passed'])
    return value['passed'], value['reason']
