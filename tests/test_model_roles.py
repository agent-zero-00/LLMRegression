"""Role/lineage boundaries using actual pinned catalog and source captures."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest

from llmregression.data import ValidationError
from llmregression.model_roles import (policy, identity, validate_policy, describe,
                                      build_independence, validate_independence)
from llmregression.judge_protocol import protocol, digest, source_view
from llmregression.run_records import load_run_directory

ROOT = Path(__file__).resolve().parents[1]


def genuine_source(test):
    for folder in sorted((ROOT / 'results/live_runs').glob('dashboard_ollama_*')):
        if (folder / 'comparison/metrics.json').exists():
            return folder, load_run_directory(folder)
    test.skipTest('Actual completed local source captures required')


class ModelRoleTests(unittest.TestCase):
    def test_pinned_roles_reserve_a_distinct_unvalidated_judge(self):
        roles = policy()
        judges = [m for m in roles['models'] if m['role'] == 'judge']
        self.assertEqual(len(judges),1)
        self.assertNotIn(judges[0]['family'], {m['family'] for m in roles['models'] if m['role'] == 'generator'})
        self.assertEqual(roles['calibration_status'], 'unvalidated')
        for entry in roles['models']:
            self.assertEqual(identity(entry['tag'], entry['digest'], entry['role']), entry)
            wrong = 'judge' if entry['role'] == 'generator' else 'generator'
            with self.assertRaises(ValidationError):identity(entry['tag'], entry['digest'], wrong)

    def test_actual_derived_judge_recipe_and_effective_template_identity(self):
        import hashlib
        from llmregression.ollama_local import catalog,native
        build=json.loads((ROOT/'config/judge_build.json').read_text(encoding='utf-8'))
        declared=next(m for m in policy()['models'] if m['role']=='judge')
        self.assertEqual((declared['tag'],declared['digest']),(build['model_tag'],build['model_digest']))
        self.assertEqual(hashlib.sha256((ROOT/'config'/build['modelfile']).read_bytes()).hexdigest(),build['modelfile_sha256'])
        if not (ROOT/'.ollama-runtime.json').exists():self.skipTest('Installed native model metadata required; no template response is fabricated')
        try:actual=catalog()
        except ValidationError:self.skipTest('Native Ollama is unavailable for read-only template validation')
        view=native('/api/show',{'model':declared['tag']})
        self.assertEqual(hashlib.sha256(view['template'].encode()).hexdigest(),build['effective_template_sha256'])
        self.assertEqual(view['details']['parent_model'],build['base_model'])
        self.assertEqual(actual['models'][declared['tag']]['digest'],build['model_digest'])

    def test_alias_unknown_lineage_and_changed_digest_are_rejected(self):
        for entry in policy()['models']:
            # Explicit negative metadata mutations, never fabricated model evidence.
            with self.assertRaises(ValidationError):identity('unapproved-alias:local', entry['digest'], entry['role'])
            changed = ('0' if entry['digest'][0] != '0' else '1') + entry['digest'][1:]
            with self.assertRaises(ValidationError):identity(entry['tag'], changed, entry['role'])

    def test_same_base_family_or_duplicate_digest_cannot_split_roles(self):
        original = policy()
        for mutation in ('family', 'digest'):
            altered = copy.deepcopy(original)
            altered['models'][-1][mutation] = altered['models'][0][mutation]
            with self.assertRaises(ValidationError):validate_policy(altered)

    def test_missing_or_changed_catalog_pin_has_a_blocking_reason(self):
        # Derive the negative catalog from the actual declared identities.
        roles = policy(); descriptions = describe({'models': {}})
        self.assertTrue(all(not m['eligible'] and m['reason'] for m in descriptions['models']))
        actual = roles['models'][0]
        changed = ('0' if actual['digest'][0] != '0' else '1') + actual['digest'][1:]
        view = describe({'models': {actual['tag']: {'digest': changed}}})
        self.assertFalse(view['models'][0]['eligible'])

    def test_independence_binds_both_versions_source_and_common_policy(self):
        _, original = genuine_source(self)
        judge = next(m for m in policy()['models'] if m['role'] == 'judge')
        identity_record = {'model': judge['tag'], 'model_digest': judge['digest']}
        frozen = build_independence(original, identity_record, digest(protocol()))
        review = dict(source=source_view(original, 1), judge=identity_record,
                      independence=frozen, protocol_sha256=digest(protocol()), max_output_tokens=512, self_judging=False)
        self.assertEqual(validate_independence(review, original), frozen)
        other_cap=build_independence(original,identity_record,digest(protocol()),output_cap=256)
        self.assertNotEqual(frozen['cohort_sha256'],other_cap['cohort_sha256'])
        if len(original['cases'])>1:
            other_cases=build_independence(original,identity_record,digest(protocol()),case_count=2)
            self.assertNotEqual(frozen['cohort_sha256'],other_cases['cohort_sha256'])
        for version in ('baseline', 'candidate'):
            altered = copy.deepcopy(original)
            altered['summary'][version + '_model'] = judge['tag']
            altered['summary']['local_runtime'][version]['model_digest'] = judge['digest']
            with self.assertRaises(ValidationError):build_independence(altered, identity_record, digest(protocol()))
        changed = copy.deepcopy(review)
        changed['independence']['source_generators']['candidate']['digest'] = judge['digest']
        with self.assertRaises(ValidationError):validate_independence(changed, original)
        changed = copy.deepcopy(review); changed['independence']['cohort_sha256'] = '0' * 64
        with self.assertRaises(ValidationError):validate_independence(changed, original)

    def test_cli_self_judge_rejection_consumes_zero_model_requests(self):
        folder, actual = genuine_source(self)
        import tempfile
        with tempfile.TemporaryDirectory(prefix='judge_role_', dir=ROOT / 'results/judge_runs') as parent:
            target = Path(parent) / 'judge_rejected'
            # Invalid output parent is a second safety guard if role preflight regresses; no fake client.
            result = subprocess.run([sys.executable, '-m', 'llmregression.judge', '--run-id', folder.name,
                '--model', actual['summary']['model'], '--case-count', '1', '--max-output-tokens', '512',
                '--max-requests', '2', '--out', str(target)], cwd=ROOT, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 2)
            self.assertIn('reserved for generator', result.stdout + result.stderr)
            self.assertFalse(list(Path(parent).rglob('raw_*.json')))


    def test_actual_dedicated_review_eligibility_matches_original_captures(self):
        from llmregression.judge_protocol import read_review_bytes
        from llmregression.judge_store import review_summary
        records=[read_review_bytes(p.read_bytes()) for p in (ROOT/'results/judge_runs').glob('judge_*/review.json')]
        for record in records:
            summary=review_summary(record)
            if record['version']==1:self.assertEqual(summary['independence_status'],'legacy_exploratory')
        current=[r for r in records if r['version']==2]
        if not current:self.skipTest('A genuine dedicated Phi review is required; no scores are fabricated')
        for record in current:
            original=load_run_directory(ROOT/'results/live_runs'/record['source']['run_id'])
            validate_independence(record,original)
            self.assertEqual(record['judge']['model'],next(m['tag'] for m in record['independence']['policy']['models'] if m['role']=='judge'))
            changed=copy.deepcopy(record);changed['independence']['source_generators']['baseline']['family']='unknown'
            with self.assertRaises(ValidationError):validate_independence(changed,original)
