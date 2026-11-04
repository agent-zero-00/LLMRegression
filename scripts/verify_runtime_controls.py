"""Readiness/rejection checks against the real local dashboard; no inference sent."""
import argparse
import json
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, help='Explicit server override; defaults to config/operations.json')
    args = parser.parse_args()
    if args.port is None:
        import sys
        from pathlib import Path
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
        from llmregression.settings import operations
        args.port=operations().dashboard_port
    if not 1 <= args.port <= 65535:
        parser.error('Invalid port')
    base = f'http://127.0.0.1:{args.port}'
    opener = build_opener(ProxyHandler({}))

    def http(path, body=None, *, origin=None):
        request = Request(base + path, data=None if body is None else json.dumps(body).encode(),
                          headers={'Content-Type': 'application/json', 'Origin': origin or base})
        try:
            with opener.open(request, timeout=20) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)

    _, before = http('/api/state')
    assert before['local_runtime']['available']
    assert before['runtime_control']['managed']
    pid = before['runtime_control']['process_id']
    attempt_ids = {a['id'] for a in before['attempts']}
    assert http('/api/runtime/start', {'command': 'not-permitted'})[0] == 400
    assert http('/api/runtime/start', {}, origin='https://example.com')[0] == 403
    assert http('/api/runtime/start', {})[0] == 202
    request = dict(provider='ollama_a', model='llama3.2:3b', case_count=0,
                   selection_seed='ollama-e2e-20261016', max_output_tokens=256)
    assert http('/api/runs', request)[0] == 400
    request.update(case_count=1, limits=dict(max_requests=1, max_prompt_bytes=65536,
                                           max_reserved_output_tokens=256, min_interval_seconds=6))
    assert http('/api/runs', request)[0] == 400
    _, after = http('/api/state')
    assert {a['id'] for a in after['attempts']} == attempt_ids
    assert after['runtime_control']['process_id'] == pid
    assert after['local_runtime']['models'] == before['local_runtime']['models']
    print(json.dumps(dict(runtime_pid=pid, catalog_unchanged=True,
                          foreign_origin_rejected=True, command_body_rejected=True,
                          invalid_case_budget_rejected=True, attempts_unchanged=True,
                          model_requests_sent=0)))


if __name__ == '__main__':
    main()
