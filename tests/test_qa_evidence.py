"""QA contracts using actual measured reports, never authored model answers."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from llmregression.data import ValidationError
from llmregression.qa import read_report, record_digest, safe_reason, source_snapshot, check_concerns

ROOT = Path(__file__).resolve().parents[1]


class QAEvidenceTests(unittest.TestCase):
    def test_every_actual_test_has_a_declared_concern(self):
        suite=unittest.defaultTestLoader.discover(str(ROOT/'tests'))
        def leaves(group):
            for entry in group:
                if isinstance(entry,unittest.TestSuite):yield from leaves(entry)
                else:yield entry
        for check in leaves(suite):
            concerns=check_concerns(check.id())
            self.assertTrue(concerns)
            self.assertTrue(set(concerns)<={'functional','persistence','reliability','security'})

    def test_source_snapshot_is_stable_and_excludes_private_configuration(self):
        actual = source_snapshot()
        self.assertEqual(actual, source_snapshot())
        self.assertIn('llmregression/qa.py', actual['files'])
        self.assertIn('scripts/Start-Workflow.ps1', actual['files'])
        self.assertFalse(any('.env' in name or 'results/' in name for name in actual['files']))

    def test_private_identifiers_are_removed_from_reasons(self):
        # These are source-derived pattern descriptions, not provider credentials.
        text = 'postgresql://user:private@127.0.0.1/db'
        self.assertNotIn(text, safe_reason(text))
        self.assertEqual(safe_reason('first line\nsecond line'), 'first line')

    def test_actual_measured_report_detects_tampering_and_inconsistent_summary(self):
        paths = sorted((ROOT / 'results/software_qa').glob('qa_*.json'))
        if not paths:
            self.skipTest('No genuine measured QA report yet; run source QA once')
        original = read_report(paths[-1])
        self.assertEqual(original['kind'], 'software_qa')
        parent = ROOT / 'work/qa_evidence_checks'
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as temporary:
            target = Path(temporary) / 'measured.json'
            changed = copy.deepcopy(original)
            changed['counts']['passed'] += 1
            target.write_text(json.dumps(dict(record=changed, sha256=record_digest(original))), encoding='utf-8')
            with self.assertRaisesRegex(ValidationError, 'checksum'):
                read_report(target)
            target.write_text(json.dumps(dict(record=changed, sha256=record_digest(changed))), encoding='utf-8')
            with self.assertRaisesRegex(ValidationError, 'summary'):
                read_report(target)
            changed = copy.deepcopy(original)
            changed['source_snapshot']['sha256'] = '0' * 64
            target.write_text(json.dumps(dict(record=changed, sha256=record_digest(changed))), encoding='utf-8')
            with self.assertRaisesRegex(ValidationError, 'source snapshot'):
                read_report(target)


class GenuineClassSkipTimingTests(unittest.TestCase):
    def test_actual_evidence_suite_class_skip_has_nonnegative_individual_duration(self):
        import io
        from llmregression.qa import MeasuredResult
        from tests.test_case_diagnostics import CaseDiagnosticsTests
        # Execute the real evidence suite. After a fresh final-v1-only reset it
        # genuinely skips the legacy class before startTest; no skip is faked.
        suite=unittest.defaultTestLoader.loadTestsFromTestCase(CaseDiagnosticsTests)
        result=MeasuredResult(io.StringIO(),False,0)
        suite.run(result)
        self.assertTrue(result.wasSuccessful())
        self.assertTrue(result.records)
        for record in result.records:
            self.assertGreaterEqual(record['duration_seconds'],0)
            if record['id'].startswith('setUpClass '):
                self.assertEqual(record['duration_seconds'],0)
