"""Recovery contracts exercised with genuine saved responses, never a fake client."""
import json
import tempfile
import unittest
from pathlib import Path
from llmregression.capture_journal import CaptureJournal
from llmregression.data import ValidationError,load_suite,sha256_file

ROOT = Path(__file__).resolve().parents[1]


class CaptureRecoveryTests(unittest.TestCase):
    def test_checkpoint_roundtrip_and_changed_inputs_rejected(self):
        paths = sorted(p for p in (ROOT/'results/live_runs').glob('*') if (p/'baseline.metadata.json').exists())
        if not paths:
            self.skipTest('Genuine capture required; no model response is fabricated')
        path = paths[0]
        suite = load_suite(path/'suite.json')
        metadata = json.loads((path/'baseline.metadata.json').read_text(encoding='utf-8'))
        rows = [json.loads(line) for line in (path/'baseline.jsonl').read_text(encoding='utf-8').splitlines()]
        identity = dict(source=metadata['source'],model=metadata['requested_model'],
                        max_output_tokens=metadata['max_output_tokens_per_case'],
                        suite_sha256=sha256_file(path/'suite.json'),instructions_sha256=metadata['instructions_sha256'])
        if 'reasoning_effort' in metadata:
            identity['reasoning_effort']=metadata['reasoning_effort']
        if metadata['source']=='ollama_native_chat':identity['ollama']=metadata['ollama']
        parent = ROOT/'work'/'recovery_tests'
        parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as temporary:
            out=Path(temporary)/'baseline.jsonl'
            journal=CaptureJournal(out,suite,identity)
            for row,observation in zip(rows,metadata['observations']):
                journal.append(row,observation)
                recovered=CaptureJournal(out,suite,identity)
                self.assertEqual(recovered.records,journal.records)
            with self.assertRaises(ValidationError):
                CaptureJournal(out,suite,{**identity,'max_output_tokens':identity['max_output_tokens']+1})
            # Tamper only the checksum of actual evidence; no invented model output.
            saved=json.loads(journal.path.read_text(encoding='utf-8'))
            saved['records'][0]['sha256']=''
            journal.path.write_text(json.dumps(saved),encoding='utf-8')
            with self.assertRaises(ValidationError):
                CaptureJournal(out,suite,identity)
