"""Real runtime policy objects and source files; no fake model/provider response."""
import os
from pathlib import Path
import tempfile
import unittest

from llmregression.data import ValidationError
from llmregression.local_runtime import LocalRuntime
from llmregression.qa import source_snapshot

ROOT=Path(__file__).resolve().parents[1]


class RuntimeEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.previous=os.environ.get('LLMREGRESSION_RUNTIME_MANAGER')

    def tearDown(self):
        if self.previous is None:
            os.environ.pop('LLMREGRESSION_RUNTIME_MANAGER',None)
        else:
            os.environ['LLMREGRESSION_RUNTIME_MANAGER']=self.previous

    def test_real_external_policy_refuses_process_control_before_launch(self):
        os.environ['LLMREGRESSION_RUNTIME_MANAGER']='external'
        runtime=LocalRuntime(ROOT)
        try:
            for available in (False,True):
                state=runtime.status(available)
                self.assertFalse(state['supported'])
                self.assertFalse(state['can_start'])
                self.assertEqual(state['manager'],'external')
                self.assertIn('host service',state['message'])
            with self.assertRaisesRegex(ValidationError,'host service'):
                runtime.start()
            self.assertIsNone(runtime.thread)
            self.assertIsNone(runtime.process)
        finally:
            runtime.close()

    def test_existing_dashboard_policy_still_exposes_its_owned_recovery(self):
        os.environ['LLMREGRESSION_RUNTIME_MANAGER']='dashboard'
        runtime=LocalRuntime(ROOT)
        try:
            self.assertFalse(runtime.externally_managed)
            self.assertTrue(runtime.status(False)['supported'])
            self.assertTrue(runtime.status(False)['can_start'])
            self.assertFalse(runtime.status(True)['can_start'])
        finally:
            runtime.close()

    def test_invalid_real_environment_setting_is_rejected(self):
        os.environ['LLMREGRESSION_RUNTIME_MANAGER']='unsupported-policy'
        with self.assertRaises(ValidationError):
            LocalRuntime(ROOT)

    def test_deployed_python_json_and_shell_bytes_bind_the_qa_snapshot(self):
        current=source_snapshot(ROOT)
        for name in ('deploy/gcp/cache_models.py','deploy/gcp/runtime_manifest.json','deploy/gcp/install_ollama.sh'):
            self.assertIn(name,current['files'])
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as temporary:
            root=Path(temporary)
            directory=root/'deploy/gcp'
            directory.mkdir(parents=True)
            target=directory/'install_ollama.sh'
            target.write_bytes((ROOT/'deploy/gcp/install_ollama.sh').read_bytes())
            before=source_snapshot(root)
            target.write_bytes(target.read_bytes()+b'\n# Negative copy-only source-integrity probe.\n')
            after=source_snapshot(root)
            self.assertNotEqual(before['sha256'],after['sha256'])
            self.assertNotEqual(before['files'][target.relative_to(root).as_posix()],after['files'][target.relative_to(root).as_posix()])
