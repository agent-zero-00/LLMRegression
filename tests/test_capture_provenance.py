"""Original native captures and labelled negative input copies; no inference."""
import argparse
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from llmregression.cli import _compare_capture
from llmregression.data import load_suite,ValidationError
from llmregression.provenance import validate_live_capture
from llmregression.provider_errors import read_failure

ROOT=Path(__file__).resolve().parents[1]


class CaptureProvenanceTests(unittest.TestCase):
    def genuine_versions(self):
        for path in (ROOT/'results/live_runs').glob('*/baseline.metadata.json'):
            for version in ('baseline','candidate'):
                metadata=path.parent/(version+'.metadata.json')
                if not metadata.is_file():continue
                value=json.loads(metadata.read_text(encoding='utf-8'))
                if value.get('source')=='ollama_native_chat':
                    yield path.parent,version,value

    def test_all_saved_native_requests_bind_exact_frozen_instruction_bytes(self):
        rows=list(self.genuine_versions())
        if not rows:self.skipTest('No genuine saved native captures are available')
        for folder,version,metadata in rows:
            with self.subTest(run=folder.name,version=version):
                suite=load_suite(folder/'suite.json')
                instruction=folder/'run_config'/(version+'_instructions.txt')
                original=instruction.read_bytes().decode('utf-8')
                for observation in metadata['observations']:
                    self.assertEqual(observation['request']['messages'][0]['content'],original)
                result=validate_live_capture(suite,folder/'suite.json',folder/(version+'.jsonl'),instruction,folder/(version+'.metadata.json'))
                self.assertEqual(result['response_ids'],sorted(item['response_id'] for item in metadata['observations']))

    def test_fresh_comparison_validation_error_saves_safe_structured_facts(self):
        sources=[folder for folder,version,_ in self.genuine_versions()
                 if version=='baseline' and (folder/'candidate.metadata.json').is_file()]
        if not sources:self.skipTest('No genuine complete paired captures are available')
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as directory:
            copied=Path(directory)/'negative_instruction_copy'
            shutil.copytree(sources[0],copied)
            baseline=copied/'run_config/baseline_instructions.txt'
            # Deliberately corrupted instruction-only copy. Native outputs and
            # provider observations stay untouched; this is not new evidence.
            baseline.write_bytes(baseline.read_bytes()+b'\n# LABELLED NEGATIVE INPUT COPY\n')
            metadata=json.loads((copied/'baseline.metadata.json').read_text())
            args=argparse.Namespace(suite=copied/'suite.json',baseline=copied/'baseline.jsonl',candidate=copied/'candidate.jsonl',
                baseline_metadata=copied/'baseline.metadata.json',candidate_metadata=copied/'candidate.metadata.json',
                baseline_instructions=baseline,candidate_instructions=copied/'run_config/candidate_instructions.txt',
                config=copied/'run_config/gate.json',out=copied/'comparison',provider=metadata['provider_slot'])
            self.assertEqual(_compare_capture(args,fresh_live_run=True),2)
            facts=read_failure(copied/'failure.json')
            self.assertIsNotNone(facts)
            self.assertEqual(facts['category'],'validation_error')
            self.assertEqual(facts['stage'],'comparison_validation')
            self.assertNotIn('LABELLED NEGATIVE',json.dumps(facts))
            self.assertTrue(list((copied/'failure_history').glob('*.json')))
