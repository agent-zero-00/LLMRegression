"""Local endpoint contracts and genuine native capture reconciliation; no mocks."""
import copy,json,socket,unittest
from pathlib import Path
from llmregression.ollama_local import endpoint,native,validate_native_observation,journal_identity
from llmregression.data import ValidationError
from llmregression.provider_errors import ProviderFailure

ROOT=Path(__file__).resolve().parents[1]

class LocalOllamaTests(unittest.TestCase):
    def test_unbounded_output_cap_is_rejected_before_runtime_or_inference(self):
        from llmregression.cli import main
        import tempfile
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as directory:
            for cap in ('-1','0','4097'):
                args=['run-live','--provider','ollama_a','--model','llama3.2:3b',
                      '--dataset-manifest',str(ROOT/'data/gsm8k_manifest.json'),
                      '--dataset-file',str(ROOT/'data/external/GSM8K/test.jsonl'),
                      '--case-count','1','--selection-seed','invalid-output-cap',
                      '--max-output-tokens',cap,'--baseline-instructions',str(ROOT/'config/gsm8k_baseline.txt'),
                      '--candidate-instructions',str(ROOT/'config/gsm8k_candidate.txt'),
                      '--config',str(ROOT/'config/gate.json'),'--out',directory]
                self.assertEqual(main(args),2)
                self.assertFalse((Path(directory)/'run_control.json').exists())

    def test_remote_redirect_proxy_credentials_and_paths_cannot_be_configured(self):
        for url in ['https://127.0.0.1:11434','http://example.com','http://127.0.0.1.evil.test','http://user:password@localhost:11434','http://localhost:11434/v1','http://localhost:11434?key=anything','http://localhost:11434/#fragment','http://localhost:99999']:
            with self.subTest(url=url),self.assertRaises(ValidationError):endpoint(url)
        self.assertEqual(endpoint('http://localhost:11434/'),'http://127.0.0.1:11434')

    def test_actual_closed_loopback_port_is_a_runtime_error(self):
        # A real refused connection, not a fake HTTP server or fake response.
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        with self.assertRaises(ProviderFailure) as caught:native('/api/version',base=f'http://127.0.0.1:{port}',timeout=1)
        self.assertEqual(caught.exception.details['category'],'local_runtime_unavailable')

    def test_real_native_payload_is_exactly_bound_to_digest_id_and_usage(self):
        captures=[]
        for path in (ROOT/'results/live_runs').glob('*/baseline.metadata.json'):
            metadata=json.loads(path.read_text(encoding='utf-8'))
            if metadata.get('source')=='ollama_native_chat':captures.append(metadata)
        if not captures:self.skipTest('Awaiting genuine downloaded-model inference; never invent native responses')
        for metadata in captures:
            for obs in metadata['observations']:
                validate_native_observation(obs,metadata['ollama'],metadata['requested_model'])
                for field in ('model_digest','response_id'):
                    changed=copy.deepcopy(obs);changed[field]='mutated-observation'
                    with self.assertRaises(ValidationError):validate_native_observation(changed,metadata['ollama'],metadata['requested_model'])
                changed=copy.deepcopy(obs);changed['usage']['prompt_tokens']+=1
                with self.assertRaises(ValidationError):validate_native_observation(changed,metadata['ollama'],metadata['requested_model'])
                changed=copy.deepcopy(obs);changed['raw_response']['done']=False
                with self.assertRaises(ValidationError):validate_native_observation(changed,metadata['ollama'],metadata['requested_model'])


class NativeReceiveDeadlineTests(unittest.TestCase):
    def test_actual_trickling_socket_cannot_extend_receive_deadline(self):
        import threading
        import time
        from llmregression.deadline_socket import DeadlineSocket
        stopped = threading.Event()
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0)); listener.listen()
            def drip():
                with listener.accept()[0] as peer:
                    while not stopped.wait(.04):
                        try: peer.sendall(b' ')
                        except OSError: break
            writer = threading.Thread(target=drip, daemon=True); writer.start()
            began = time.monotonic()
            original = socket.create_connection(listener.getsockname(), timeout=2)
            try:
                with DeadlineSocket(original, began + .3) as peer:
                    with peer.makefile('rb') as stream:
                        with self.assertRaises(TimeoutError): stream.read(100)
                self.assertLess(time.monotonic() - began, 1.5)
            finally:
                stopped.set(); writer.join(timeout=2); original.close()
        # This tests actual transport bytes, not an HTTP/model response stand-in.
