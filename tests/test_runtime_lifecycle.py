"""Real local process tests; no fake provider catalog or authored model output."""
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest

from llmregression.local_runtime import LocalRuntime
from llmregression.ollama_local import catalog
from llmregression.data import ValidationError

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.environ.get('LLMREGRESSION_RUNTIME_TESTS') == '1',
                     'Opt in to real pinned local runtime process tests')
class RuntimeLifecycleTests(unittest.TestCase):
    def test_actual_process_start_reuse_crash_recovery_and_owned_cleanup(self):
        if not (ROOT / '.ollama-runtime.json').is_file():
            self.skipTest('Installed pinned runtime/cache required')
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        prior = os.environ.get('OLLAMA_BASE_URL')
        base = f'http://127.0.0.1:{port}'
        os.environ['OLLAMA_BASE_URL'] = base
        runtime = LocalRuntime(ROOT)
        try:
            # Windows PowerShell5 writes UTF8 with a BOM. Check the actual
            # pinned installation in that encoding, without a fake runtime.
            test_root = (ROOT / 'work' / 'runtime_verification').resolve()
            test_root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='windows_config_', dir=test_root) as temporary:
                path = Path(temporary)
                self.assertEqual(path.resolve().parent, test_root)
                (path / '.ollama-runtime.json').write_text(
                    (ROOT / '.ollama-runtime.json').read_text(encoding='utf-8-sig'), encoding='utf-8-sig')
                self.assertEqual(LocalRuntime(path).configuration(), runtime.configuration())
            runtime.start()
            runtime.thread.join(timeout=20)
            self.assertFalse(runtime.starting)
            self.assertIsNone(runtime.error)
            available = catalog(base=base)
            self.assertTrue(available['models'])
            pid = runtime.process.pid
            runtime.start()
            runtime.thread.join(timeout=20)
            self.assertEqual(runtime.process.pid, pid)
            self.assertEqual(catalog(base=base)['models'], available['models'])
            runtime.process.terminate()
            runtime.process.wait(timeout=10)
            self.assertIn('stopped', runtime.status(False)['error'])
            runtime.start()
            runtime.thread.join(timeout=20)
            self.assertIsNone(runtime.error)
            self.assertNotEqual(runtime.process.pid, pid)
            self.assertEqual(catalog(base=base)['models'], available['models'])
            # An adopter must never terminate the existing external daemon.
            adopter = LocalRuntime(ROOT)
            adopter.start()
            adopter.thread.join(timeout=20)
            self.assertIsNone(adopter.process)
            adopter.close()
            self.assertEqual(catalog(base=base)['models'], available['models'])
        finally:
            runtime.close()
            if prior is None:
                os.environ.pop('OLLAMA_BASE_URL', None)
            else:
                os.environ['OLLAMA_BASE_URL'] = prior
        with self.assertRaises(ValidationError):
            catalog(base=base)

    def test_changed_executable_pin_is_rejected_before_process_start(self):
        config_path = ROOT / '.ollama-runtime.json'
        if not config_path.is_file():
            self.skipTest('Actual installed runtime required')
        config = json.loads(config_path.read_text(encoding='utf-8-sig'))
        config['executable_sha256'] = '0' * 64
        test_root = (ROOT / 'work' / 'runtime_verification').resolve()
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='bad_runtime_pin_', dir=test_root) as temporary:
            path = Path(temporary)
            self.assertEqual(path.resolve().parent, test_root)
            (path / '.ollama-runtime.json').write_text(json.dumps(config), encoding='utf-8')
            runtime = LocalRuntime(path)
            runtime.start()
            runtime.thread.join(timeout=20)
            self.assertIsNotNone(runtime.error)
            self.assertIsNone(runtime.process)
            runtime.close()
