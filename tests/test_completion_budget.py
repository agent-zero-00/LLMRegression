"""Completion budgets over genuine native captures and read-only local metadata.

Negative cases explicitly mutate saved request/usage metadata. Original model
answer text is never authored, replaced or sent to a stand-in provider.
"""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from llmregression.data import ValidationError
from llmregression.ollama_local import (
    capture_ollama, catalog, freeze, journal_identity, payload_id,
    validate_native_observation,
)
from llmregression.provider_errors import ProviderFailure
from llmregression.settings import completion_policy, generation_options


ROOT = Path(__file__).resolve().parents[1]


class CompletionBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        paths = sorted({path for folder in ('live_runs', 'local_workflow_evidence')
                        for path in (ROOT/'results'/folder).glob('*/*.metadata.json')})
        cls.captures = []
        for path in paths:
            metadata = json.loads(path.read_text(encoding='utf-8'))
            if metadata.get('source') == 'ollama_native_chat' and metadata.get('observations'):
                cls.captures.append(metadata)
        if not cls.captures:
            raise unittest.SkipTest('Genuine native captures required; no model answers are fabricated')

    @staticmethod
    def full_config(metadata):
        local = metadata['ollama']
        config = dict(base_url=local['base_url'], runtime_version=local['runtime_version'],
                      model_digests={metadata['requested_model']: local['model_digest']},
                      options=deepcopy(local['options']), keep_alive=local['keep_alive'], stream=False)
        if 'completion_policy' in local:
            config['completion_policy'] = deepcopy(local['completion_policy'])
        return config

    @staticmethod
    def legacy_identity(config, model, slot):
        # The six fields and their order are the original journal identity.
        return dict(base_url=config['base_url'], runtime_version=config['runtime_version'],
                    model_digest=config['model_digests'][model], options=config['options'],
                    keep_alive=config['keep_alive'], slot=slot)

    def test_genuine_legacy_journal_identity_remains_byte_equal(self):
        legacy = [metadata for metadata in self.captures if 'completion_policy' not in metadata['ollama']]
        if not legacy:
            self.skipTest('No genuine legacy native capture is available')
        for metadata in legacy:
            with self.subTest(model=metadata['requested_model'], suite=metadata['suite_sha256']):
                config = self.full_config(metadata)
                identity = journal_identity(config, metadata['requested_model'], metadata['provider_slot'])
                expected = self.legacy_identity(config, metadata['requested_model'], metadata['provider_slot'])
                self.assertEqual(json.dumps(identity).encode(), json.dumps(expected).encode())
                self.assertEqual(identity, metadata['ollama'])
                for observation in metadata['observations']:
                    self.assertEqual(validate_native_observation(observation, identity, metadata['requested_model']),
                                     observation['raw_response']['message']['content'])

    def test_frozen_policy_is_added_without_mutating_genuine_evidence(self):
        for metadata in self.captures:
            original = json.dumps(metadata, sort_keys=True)
            config = self.full_config(metadata)
            config['completion_policy'] = completion_policy()
            identity = journal_identity(config, metadata['requested_model'], metadata['provider_slot'])
            self.assertEqual(identity['completion_policy'], config['completion_policy'])
            # Adding today's policy to a copy is a labelled metadata mutation,
            # never a claim that historical requests used the new policy.
            for observation in metadata['observations']:
                self.assertEqual(validate_native_observation(observation, identity, metadata['requested_model']),
                                 observation['raw_response']['message']['content'])
            self.assertEqual(json.dumps(metadata, sort_keys=True), original)

    def test_invalid_new_and_legacy_caps_are_rejected_before_dispatch(self):
        metadata = self.captures[0]
        for new_policy in (False, True):
            config = self.full_config(metadata)
            config.pop('completion_policy', None)
            maximum = 512
            if new_policy:
                config['completion_policy'] = completion_policy()
                maximum = config['completion_policy']['max_output_tokens']
            for cap in (-1, 0, True, maximum+1):
                with self.subTest(new_policy=new_policy, cap=cap), self.assertRaises(ValidationError):
                    # Invalid-input execution stops before suite/client/control access.
                    capture_ollama(None, metadata['requested_model'], cap, None, None, None,
                                   metadata['suite_sha256'], metadata['instructions_sha256'],
                                   control=None, version='candidate', experiment_models={},
                                   local_config=config, slot=metadata['provider_slot'])

    def test_new_policy_rejects_changed_saved_request_settings(self):
        metadata = self.captures[0]
        identity = deepcopy(metadata['ollama'])
        identity['completion_policy'] = completion_policy()
        mutations = (
            ('cap', lambda observation: observation.update(max_output_tokens=-1)),
            ('cap_type', lambda observation: observation.update(max_output_tokens=True)),
            ('cap_bound', lambda observation: observation.update(max_output_tokens=identity['completion_policy']['max_output_tokens']+1)),
            ('context', lambda observation: observation['request']['options'].update(num_ctx=identity['options']['num_ctx']+1024)),
            ('temperature', lambda observation: observation['request']['options'].update(temperature=.9)),
            ('prediction', lambda observation: observation['request']['options'].update(num_predict=-1)),
            ('stream', lambda observation: observation['request'].update(stream=True)),
            ('keep_alive', lambda observation: observation['request'].update(keep_alive=-1)),
            ('keep_alive_type', lambda observation: observation['request'].update(keep_alive=False)),
        )
        original = metadata['observations'][0]
        for label, mutate in mutations:
            changed = deepcopy(original)
            mutate(changed)
            # Only metadata changes. Every raw native answer remains verbatim.
            self.assertEqual(changed['raw_response'], original['raw_response'])
            with self.subTest(mutation=label), self.assertRaises(ValidationError):
                validate_native_observation(changed, identity, metadata['requested_model'])

    def test_new_context_headroom_rejects_explicit_usage_mutation_only_for_new_policy(self):
        metadata = self.captures[0]
        identity = deepcopy(metadata['ollama'])
        identity.pop('completion_policy', None)
        changed = deepcopy(metadata['observations'][0])
        # An explicit adversarial usage mutation, not generated native evidence.
        changed['raw_response']['prompt_eval_count'] = identity['options']['num_ctx']-512
        changed['response_id'] = payload_id(changed['raw_response'])
        changed['usage'] = dict(prompt_tokens=changed['raw_response']['prompt_eval_count'],
                                completion_tokens=changed['raw_response']['eval_count'],
                                total_tokens=changed['raw_response']['prompt_eval_count']+changed['raw_response']['eval_count'])
        self.assertEqual(validate_native_observation(changed, identity, metadata['requested_model']),
                         metadata['observations'][0]['raw_response']['message']['content'])
        identity['completion_policy'] = completion_policy()
        with self.assertRaisesRegex(ValidationError, 'context allowance'):
            validate_native_observation(changed, identity, metadata['requested_model'])

    def test_length_finish_mutation_cannot_be_accepted_as_complete_answer(self):
        for metadata in self.captures:
            changed = deepcopy(metadata['observations'][0])
            changed['raw_response']['done_reason'] = 'length'
            changed['response_id'] = payload_id(changed['raw_response'])
            with self.assertRaises(ValidationError):
                validate_native_observation(changed, metadata['ollama'], metadata['requested_model'])
            self.assertEqual(changed['usage'], metadata['observations'][0]['usage'])
            self.assertEqual(changed['raw_response']['message'], metadata['observations'][0]['raw_response']['message'])


class CompletionResumeCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            available = catalog()
        except ProviderFailure as error:
            raise unittest.SkipTest('Actual local catalog unavailable: '+error.details['category']) from None
        cls.models = [model for model in ('llama3.2:3b', 'qwen2.5:3b') if model in available['models']]
        if not cls.models:
            raise unittest.SkipTest('No approved installed generator; no model download or inference is performed')
        cls.base = available['base_url']

    def test_real_catalog_freezes_current_policy_and_retains_legacy_resume_options(self):
        frozen = freeze(self.models, base=self.base)
        self.assertEqual(frozen['options'], generation_options())
        self.assertEqual(frozen['completion_policy'], completion_policy())
        self.assertIs(frozen['stream'], False)
        self.assertEqual(frozen['keep_alive'], 0)
        self.assertEqual(freeze(self.models, base=self.base, existing=frozen), frozen)
        # A prior supported configuration is a deliberate settings mutation;
        # this test reads the genuine catalog and never requests generation.
        legacy = deepcopy(frozen)
        legacy.pop('completion_policy')
        legacy['options'] = dict(num_ctx=2048, temperature=.2)
        self.assertEqual(freeze(self.models, base=self.base, existing=legacy), legacy)
        self.assertNotIn('completion_policy', freeze(self.models[:1], base=self.base, existing=legacy))
        self.assertEqual(freeze(self.models[:1], base=self.base, existing=frozen), frozen)

    def test_real_catalog_rejects_explicit_frozen_identity_and_policy_mutations(self):
        frozen = freeze(self.models, base=self.base)
        model = self.models[0]
        mutations = (
            ('runtime', lambda config: config.update(runtime_version='private-invalid-runtime')),
            ('digest', lambda config: config['model_digests'].update({model: '0'*64})),
            ('keep_alive', lambda config: config.update(keep_alive=-1)),
            ('keep_alive_type', lambda config: config.update(keep_alive=False)),
            ('stream', lambda config: config.update(stream=True)),
            ('context', lambda config: config['options'].update(num_ctx=-1)),
            ('cap', lambda config: config['completion_policy'].update(max_output_tokens=-1)),
            ('timeout', lambda config: config['completion_policy'].update(response_timeout_seconds=-1)),
            ('extra', lambda config: config.update(private_invalid_field='private-invalid-value')),
        )
        for label, mutate in mutations:
            changed = deepcopy(frozen)
            mutate(changed)
            with self.subTest(mutation=label), self.assertRaises(ValidationError) as rejected:
                freeze(self.models, base=self.base, existing=changed)
            self.assertNotIn('private-invalid', str(rejected.exception))


if __name__ == '__main__':
    unittest.main()


class WorkflowVerifierGuardTests(unittest.TestCase):
    """Real CLI validation must stop before state/network/model dispatch."""

    def test_invalid_requests_and_existing_proof_are_rejected_before_dispatch(self):
        import subprocess
        import sys
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            target=Path(directory)/'operator-report.json'
            original=b'Operator-owned output path; this is not model evidence.'
            target.write_bytes(original)
            fresh=Path(directory)/'not-created.json'
            scenarios=[
                (['--out',str(fresh)],'Explicit --execute-local is required'),
                (['--execute-local','--max-output-tokens','0','--out',str(fresh)],'Output cap is outside'),
                (['--execute-local','--selection-seed','bad seed!','--out',str(fresh)],'Selection seed is invalid'),
                (['--execute-local','--out',str(target)],'Refusing to overwrite'),
            ]
            for arguments,expected in scenarios:
                with self.subTest(error=expected):
                    result=subprocess.run([sys.executable,'-B',str(ROOT/'scripts/verify_ollama_workflow.py'),*arguments],
                                          cwd=ROOT,capture_output=True,timeout=15)
                    self.assertEqual(result.returncode,2)
                    self.assertIn(expected,result.stderr.decode('utf-8',errors='replace'))
                    self.assertFalse(fresh.exists())
                    self.assertEqual(target.read_bytes(),original)
