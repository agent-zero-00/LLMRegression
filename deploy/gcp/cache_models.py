"""Linux operator tool: cache declared models/build recipe, never generate answers.

Default mode is metadata-only. --download explicitly permits missing-model pulls
and the existing judge build; changed identities always stop without pin edits.
Run as the SSH operator, not the dashboard's service account.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from llmregression.logging_utils import configure_logging, get_logger

logger = get_logger('llmregression.gcp.cache_models')
HEX = re.compile(r'[0-9a-f]{64}')
TAG = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,99}')


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key; no operation accepted')
        result[key] = value
    return result


def document(path):
    if path.stat().st_size > 131072:
        raise ValueError('Operator configuration is too large')
    value = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError('Operator configuration must be an object')
    return value


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def metadata(path):
    if path not in ('/api/version', '/api/tags'):
        raise ValueError('Only read-only native metadata is supported')
    connection = http.client.HTTPConnection('127.0.0.1', 11434, timeout=10)
    try:
        connection.request('GET', path)
        response = connection.getresponse()
        raw = response.read(4 * 1024 * 1024 + 1)
        if response.status != 200 or len(raw) > 4 * 1024 * 1024:
            raise ValueError('Native metadata unavailable or oversized')
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=unique)
        if not isinstance(value, dict):
            raise ValueError('Native metadata must be an object')
        return value
    finally:
        connection.close()


def catalog():
    rows = metadata('/api/tags')['models']
    if not isinstance(rows, list):
        raise ValueError('Invalid native model catalog')
    result = {}
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('name'), str)
                or not isinstance(row.get('digest'), str) or not HEX.fullmatch(row['digest'])
                or row['name'] in result):
            raise ValueError('Invalid or ambiguous native model identity')
        result[row['name']] = {'digest': row['digest'], 'size_bytes': row.get('size')}
    return result


def configure():
    runtime = document(ROOT/'deploy/gcp/runtime_manifest.json')
    roles = document(ROOT/'config/model_roles.json')
    build = document(ROOT/'config/judge_build.json')
    entries = roles['models']
    if (roles['version'] != 1 or roles['calibration_status'] != 'unvalidated'
            or not isinstance(entries, list) or len(entries) < 3):
        raise ValueError('Invalid declared model role configuration')
    tags, hashes = set(), set()
    for item in entries:
        if (not isinstance(item, dict) or not isinstance(item.get('tag'), str)
                or not TAG.fullmatch(item['tag']) or item.get('role') not in ('generator', 'judge')
                or not isinstance(item.get('digest'), str) or not HEX.fullmatch(item['digest'])
                or not isinstance(item.get('family'), str) or not item['family']
                or item['tag'] in tags or item['digest'] in hashes):
            raise ValueError('Invalid declared model tag/role/digest/family')
        tags.add(item['tag']); hashes.add(item['digest'])
    generators = [item for item in entries if item['role'] == 'generator']
    judges = [item for item in entries if item['role'] == 'judge']
    if (len(generators) < 2 or len(judges) != 1
            or judges[0]['family'] in {item['family'] for item in generators}):
        raise ValueError('Dedicated judge must have a distinct declared family')
    if (build['version'] != 1 or build['model_tag'] != judges[0]['tag']
            or build['model_digest'] != judges[0]['digest']
            or not isinstance(build['base_model'], str) or not TAG.fullmatch(build['base_model'])
            or not isinstance(build['base_digest'], str) or not HEX.fullmatch(build['base_digest'])
            or build['modelfile'] != 'PhiJudge.Modelfile'):
        raise ValueError('Judge build differs from declared roles')
    recipe = ROOT/'config'/build['modelfile']
    if digest(recipe) != build['modelfile_sha256']:
        raise ValueError('Judge recipe bytes changed; no download/build attempted')
    binary = Path(runtime['executable'])
    if (runtime['platform'] != 'linux-amd64' or not binary.is_absolute()
            or runtime['metadata_endpoint'] != 'http://127.0.0.1:11434'
            or digest(binary) != runtime['executable_sha256']):
        raise ValueError('Linux runtime differs from its reviewed executable pin')
    if metadata('/api/version').get('version') != runtime['version']:
        raise ValueError('Running Ollama version differs from its pin')
    expected = {item['tag']: item['digest'] for item in entries}
    expected[build['base_model']] = build['base_digest']
    return runtime, roles, build, recipe, binary, generators, expected


def main():
    configure_logging('INFO')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--download', action='store_true', help='Explicitly cache missing models/build the pinned judge')
    args = parser.parse_args()
    if sys.platform != 'linux' or os.uname().machine != 'x86_64':
        parser.exit(2, 'This operator tool requires Linux amd64; no model operation attempted.\n')
    try:
        runtime, roles, build, recipe, binary, generators, expected = configure()
        before = catalog()
        for tag, pin in expected.items():
            if tag in before and before[tag]['digest'] != pin:
                raise ValueError(f'Cached model {tag} differs from its pin; it was not changed')
        if not args.download:
            result = {'runtime_version': runtime['version'], 'model_requests': 0, 'download_enabled': False,
                      'models': {tag: {'expected_digest': pin, 'actual': before.get(tag)} for tag, pin in expected.items()}}
            print(json.dumps(result, indent=2))
            return 0 if all(tag in before for tag in expected) else 2
        env = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
               'HOME': str(Path.home()), 'OLLAMA_HOST': runtime['metadata_endpoint'], 'OLLAMA_NO_CLOUD': '1'}

        def run(arguments):
            # The existing native daemon writes its own cache. The operator CLI
            # does not need root and receives no DB/API credentials/proxy values.
            subprocess.run([str(binary), *arguments], env=env, stdin=subprocess.DEVNULL,
                           check=True, timeout=1800)

        def verify(tag):
            row = catalog().get(tag)
            if row is None or row['digest'] != expected[tag]:
                raise ValueError(f'Model {tag} identity differs after caching/build; inference remains blocked')

        for tag in [item['tag'] for item in generators] + [build['base_model']]:
            if tag in before:
                logger.info('Reusing verified cached model=%s', tag)
            else:
                logger.info('Caching declared model=%s', tag)
                run(['pull', tag])
            verify(tag)
        if build['model_tag'] not in before:
            if digest(recipe) != build['modelfile_sha256']:
                raise ValueError('Judge recipe changed during caching; build refused')
            logger.info('Building declared judge from pinned existing weights/recipe')
            run(['create', build['model_tag'], '-f', str(recipe)])
        verify(build['model_tag'])
        actual = catalog()
        result = {'runtime_version': runtime['version'], 'executable_sha256': digest(binary),
                  'model_requests': 0, 'judge_calibration': roles['calibration_status'],
                  'models': {tag: actual[tag] for tag in expected},
                  'judge_recipe_sha256': digest(recipe), 'all_declared_pins_match': True}
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException,
            subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        logger.error('Model caching failed: %s; no generation or pin edits performed', detail)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
