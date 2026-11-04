"""Source-specific judge contracts over genuine frozen source evidence only."""
import unittest
from pathlib import Path

from llmregression.data import ValidationError
from llmregression.judge import protocol_for_source
from llmregression.judge_protocol import protocol, source_view, prompt_for, order_mapping
from llmregression.run_records import load_run_directory

ROOT=Path(__file__).resolve().parents[1]


class JudgeSourceProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records=[]
        for path in (ROOT/'results/live_runs').glob('*/comparison/metrics.json'):
            cls.records.append(load_run_directory(path.parent.parent))
        if not cls.records:
            raise unittest.SkipTest('Genuine completed source comparisons required')

    def test_legacy_sources_keep_original_protocol_bytes(self):
        records=[r for r in self.records if not r['summary'].get('answer_protocol')]
        if not records:self.skipTest('No genuine legacy source available')
        original=protocol()
        for record in records:
            self.assertEqual(protocol_for_source(record),original)
            self.assertEqual(protocol_for_source(record)['policy']['num_ctx'],4096)

    def test_final_sources_bind_new_rubric_context_and_unchanged_advisory_rules(self):
        records=[r for r in self.records if r['summary'].get('answer_protocol')=='final_numeric_equals_v1']
        if not records:self.skipTest('No genuine final-answer source available')
        original=protocol()
        for record in records:
            selected=protocol_for_source(record)
            self.assertEqual(selected['policy']['version'],'gsm8k_pairwise_final_v1')
            self.assertEqual(selected['policy']['num_ctx'],8192)
            self.assertFalse(selected['policy']['release_gate_enabled'])
            self.assertEqual(selected['schema'],original['schema'])
            self.assertIn('final_numeric_equals_v1',selected['rubric'])
            self.assertTrue(selected['system_prompt'].startswith(selected['rubric']))
            for key,value in original['policy'].items():
                if key not in ('version','num_ctx'):
                    self.assertEqual(selected['policy'][key],value)

    def test_genuine_final_source_judge_inputs_fit_without_truncating_answers(self):
        records=[r for r in self.records if r['summary'].get('answer_protocol')=='final_numeric_equals_v1']
        if not records:self.skipTest('No genuine final-answer source available')
        for record in records:
            selected=protocol_for_source(record)
            view=source_view(record,min(4,len(record['cases'])))
            for case in view['cases']:
                for orientation in (0,1):
                    mapping=order_mapping('source-protocol-contract',case['id'],orientation)
                    prompt=prompt_for(case,mapping)
                    total=len(selected['system_prompt'].encode())+len(prompt.encode())+512
                    self.assertLessEqual(total,selected['policy']['num_ctx']-256)
