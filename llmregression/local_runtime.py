"""Own a pinned local Ollama child; never download models or generate on startup."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import uuid

from .data import ValidationError
from .environment import setting
from .logging_utils import get_logger
from .ollama_local import endpoint, native

logger = get_logger(__name__)


class LocalRuntime:
    def __init__(self, root: Path, *, startup_timeout: float = 12):
        self.root = root.resolve()
        self.manager = setting('LLMREGRESSION_RUNTIME_MANAGER', self.root) or 'dashboard'
        if self.manager not in ('dashboard', 'external'):
            raise ValidationError('Runtime manager must be dashboard or external; value omitted')
        self.externally_managed = self.manager == 'external'
        self.startup_timeout = startup_timeout
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.process = None
        self.thread = None
        self.starting = False
        self.error = None
        self.log_path = None

    def configuration(self):
        try:
            config = json.loads((self.root / '.ollama-runtime.json').read_text(encoding='utf-8-sig'))
            executable = Path(config['executable']).resolve()
            cache = Path(config['models_directory']).resolve()
            version = config['version']
            if not executable.is_file() or not cache.is_dir() or not isinstance(version, str) or not version:
                raise ValueError('Missing runtime/cache/version')
            if str(executable).startswith('\\\\') or str(cache).startswith('\\\\'):
                raise ValueError('Remote runtime/cache paths are not supported')
            if hashlib.sha256(executable.read_bytes()).hexdigest() != config['executable_sha256']:
                raise ValueError('Executable checksum differs from its configured pin')
            return executable, cache, version, endpoint()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValidationError('Local runtime configuration is missing or invalid. Review .ollama-runtime.json and the pinned executable/cache; no download was attempted.') from exc

    def start(self):
        if self.externally_managed:
            raise ValidationError('Ollama is managed by the host service. Ask the operator to inspect that service; saved responses are retained.')
        with self.lock:
            if self.stopping.is_set():
                raise ValidationError('Dashboard is shutting down')
            if self.starting:
                return {'starting': True, 'message': 'Ollama startup is already in progress.'}
            self.starting = True
            self.error = None
            self.thread = threading.Thread(target=self._launch, daemon=True, name='local-ollama-start')
            self.thread.start()
        return {'starting': True, 'message': 'Starting the pinned local Ollama runtime. No models are downloaded and no inference is sent.'}

    def _version(self, base):
        try:
            return native('/api/version', base=base, timeout=.5).get('version')
        except ValidationError:
            return None

    def _launch(self):
        child = None
        try:
            executable, cache, expected, base = self.configuration()
            existing = self._version(base)
            if existing:
                if existing != expected:
                    raise ValidationError('The existing Ollama version differs from the configured pin. Review the existing server; it was not replaced.')
                logger.info('Reusing existing Ollama version=%s endpoint=%s', existing, base)
                return
            # Pass only the Windows/runtime environment; private API/DB credentials
            # and proxy variables are unnecessary for local inference.
            allowed = {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'APPDATA',
                       'LOCALAPPDATA', 'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH',
                       'PROGRAMFILES', 'PROGRAMFILES(X86)', 'CUDA_VISIBLE_DEVICES'}
            env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
            from .settings import generation_options
            env.update(OLLAMA_HOST=base.removeprefix('http://'), OLLAMA_MODELS=str(cache),
                       OLLAMA_NO_CLOUD='1', OLLAMA_MAX_LOADED_MODELS='1',
                       OLLAMA_NUM_PARALLEL='1', OLLAMA_CONTEXT_LENGTH=str(generation_options(self.root)['num_ctx']))
            logs = self.root / 'work' / 'ollama_logs'
            logs.mkdir(parents=True, exist_ok=True)
            self.log_path = logs / f'managed_{uuid.uuid4().hex}.log'
            with self.lock:
                if self.stopping.is_set():
                    return
                with self.log_path.open('ab') as log:
                    child = subprocess.Popen([str(executable), 'serve'], cwd=str(executable.parent),
                                             env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                self.process = child
            deadline = time.monotonic() + self.startup_timeout
            while time.monotonic() < deadline and not self.stopping.is_set():
                if child.poll() is not None:
                    raise ValidationError('Ollama exited before becoming ready. Inspect work/ollama_logs; verify the configured port is free.')
                version = self._version(base)
                if version:
                    if version != expected:
                        raise ValidationError('Started Ollama version differs from the configured pin')
                    logger.info('Managed Ollama ready pid=%d version=%s endpoint=%s', child.pid, version, base)
                    return
                self.stopping.wait(.2)
            if not self.stopping.is_set():
                raise ValidationError('Ollama startup exceeded its bounded readiness deadline. Inspect work/ollama_logs.')
        except (OSError, ValidationError) as exc:
            if child is not None and child.poll() is None:
                self._stop_owned(child)
            with self.lock:
                self.error = str(exc)
            logger.error('Local runtime startup failed: %s', exc)
        finally:
            with self.lock:
                self.starting = False

    def status(self, available: bool):
        if self.externally_managed:
            return dict(supported=False, manager='external', starting=False, managed=False,
                        process_id=None, can_start=False, error=None,
                        message='Ollama is managed by the host service. Ask the operator to inspect that service; saved responses are retained.')
        with self.lock:
            child = self.process
            exited = child is not None and child.poll() is not None
            error = self.error
            if exited and not available and not error:
                error = 'The managed Ollama process stopped. Use Start Ollama to recover; saved responses are retained.'
            return dict(supported=True, manager='dashboard', starting=self.starting,
                        managed=child is not None and not exited,
                        process_id=child.pid if child is not None and not exited else None,
                        can_start=not available and not self.starting and not self.stopping.is_set(),
                        error=error if not available else None)

    @staticmethod
    def _stop_owned(child):
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)

    def close(self):
        self.stopping.set()
        with self.lock:
            child = self.process
        if child is not None and child.poll() is None:
            self._stop_owned(child)
            logger.info('Stopped dashboard-owned Ollama pid=%d', child.pid)
