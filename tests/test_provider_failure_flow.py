"""Run failure/recovery checks on genuine saved evidence, without provider mocks."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from llmregression.data import ValidationError, load_suite
from llmregression.provider_errors import ProviderFailure, http_category, read_failure, write_failure
from llmregression.recovery import resume_plan

ROOT = Path(__file__).resolve().parents[1]


class ProviderFailureFlowTests(unittest.TestCase):
    def test_observed_http_failure_is_classified_and_preserved(self):
        observations = []
        for path in (ROOT/'work/dashboard_logs').glob('*.log'):
            for provider,status in re.findall(r'(Gemini|OpenRouter) HTTP error status=(\d{3})',path.read_text(encoding='utf-8',errors='replace')):
                observations.append((provider.lower(),int(status)))
        if not observations:
            self.skipTest('No actual HTTP failure observation available')
        parent = ROOT/'work/failure_tests'
        parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as temporary:
            path = Path(temporary)/'failure.json'
            for provider,status in observations:
                failure = ProviderFailure(provider,http_category(status),http_status=status)
                saved = write_failure(path,failure,provider,'baseline_capture')
                self.assertEqual(read_failure(path),saved)
                self.assertEqual(saved['http_status'],status)
                if status==503:
                    self.assertEqual(saved['category'],'service_unavailable')
                    self.assertNotEqual(saved['category'],'rate_or_quota_limit')
            self.assertEqual(len(list((Path(temporary)/'failure_history').glob('*.json'))),len(observations))

    def test_genuine_partial_recovery_counts_and_changed_request_refusal(self):
        partial = []
        for path in (ROOT/'results/live_runs').glob('*'):
            journal = path/'baseline.journal.json'
            if journal.exists() and not (path/'comparison/metrics.json').exists():
                partial.append(path)
        if not partial:
            self.skipTest('No genuine partial capture available')
        path = max(partial,key=lambda p:p.stat().st_mtime)
        suite = load_suite(path/'suite.json')
        data = json.loads((path/'baseline.journal.json').read_text(encoding='utf-8'))
        identity = data['identity']
        provider = identity.get('ollama',{}).get('slot') if identity['source']=='ollama_native_chat' else {'google_gemini_generate_content':'gemini','openrouter_chat_completions':'openrouter'}[identity['source']]
        request = dict(provider=provider,model=identity['model'],case_count=len(suite.cases),selection_seed=suite.source['selection_seed'],max_output_tokens=identity['max_output_tokens'])
        if identity['source']=='ollama_native_chat':request['ollama']=json.loads((path/'run_config/request.json').read_text(encoding='utf-8'))['ollama']
        plan = resume_plan(path,request)
        self.assertEqual(plan['completed']['baseline'],len(data['records']))
        self.assertEqual(plan['remaining_requests'],2*len(suite.cases)-sum(plan['completed'].values()))
        with self.assertRaises(ValidationError):
            resume_plan(path,{**request,'max_output_tokens':request['max_output_tokens']+1})

    def test_completed_candidate_metadata_is_checked_before_resumed_generation(self):
        paths = sorted(path for path in (ROOT/'results/live_runs').glob('*') if (path/'candidate.metadata.json').exists())
        if not paths:
            self.skipTest('No actual complete capture available')
        path = paths[-1]
        metadata = json.loads((path/'candidate.metadata.json').read_text(encoding='utf-8'))
        suite = load_suite(path/'suite.json')
        provider = metadata['provider_slot'] if metadata['source']=='ollama_native_chat' else {'google_gemini_generate_content':'gemini','openrouter_chat_completions':'openrouter','openai_responses_api':'openai'}[metadata['source']]
        request = dict(provider=provider,model=metadata['requested_model'],case_count=len(suite.cases),selection_seed=suite.source['selection_seed'],max_output_tokens=metadata['max_output_tokens_per_case'])
        if provider=='openai':request['reasoning_effort']=metadata['reasoning_effort']
        if provider.startswith('ollama_'):request['ollama']=json.loads((path/'run_config/request.json').read_text(encoding='utf-8'))['ollama']
        from llmregression.postgres import ARTIFACTS, PostgresStore
        bundle = {name:(path/name).read_bytes() for name in ARTIFACTS}
        # Only the cap field is corrupted; all model response bytes stay genuine.
        metadata['max_output_tokens_per_case'] += 1
        bundle['candidate.metadata.json'] = json.dumps(metadata).encode()
        with PostgresStore('', '').materialize(bundle,path.name) as corrupted:
            with self.assertRaises(ValidationError):
                resume_plan(corrupted,request)
