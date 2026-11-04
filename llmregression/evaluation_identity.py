"""Identify the exact local evaluator sources without guessing legacy versions."""
import hashlib
import json
import platform
from importlib.metadata import version, PackageNotFoundError
from functools import lru_cache
from pathlib import Path
from . import __version__
from .logging_utils import get_logger

logger = get_logger(__name__)


@lru_cache(maxsize=1)
def evaluator_identity():
    root = Path(__file__).resolve().parent
    files = ('__init__.py','engine.py','data.py','schema_rules.py','schema_worker.py','gsm8k.py','campaign.py','exposure_history.py','experiment.py','provenance.py','run_records.py','ollama_local.py','deadline_socket.py','evaluation_identity.py','final_answers.py')
    hashes = {name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in files}
    runtime = platform.python_version()
    try:
        schema_version = version('jsonschema')
    except PackageNotFoundError:
        schema_version = 'not_installed'
    digest = hashlib.sha256(json.dumps(dict(sources=hashes,python=runtime,jsonschema=schema_version),sort_keys=True,separators=(',',':')).encode()).hexdigest()
    logger.debug('Identified numeric evaluator version=%s source_sha256=%s',__version__,digest)
    return dict(id=digest,version=__version__,kind='numeric_gsm8k',python=runtime,jsonschema=schema_version,source_sha256=hashes)
