"""One terminal logging policy for the Python runtime."""

from __future__ import annotations

import logging
import sys
import json
import os
import re
from pathlib import Path
from logging.handlers import RotatingFileHandler
from contextvars import ContextVar
from functools import wraps
from typing import TextIO


_PACKAGE_LOGGER = logging.getLogger("llmregression")
_PACKAGE_LOGGER.addHandler(logging.NullHandler())
_FORMAT = "%(asctime)s %(levelname)-7s %(filename)s:%(funcName)s:%(lineno)d | request=%(request_id)s run=%(run_id)s provider=%(provider)s model=%(model)s case=%(case_id)s version=%(version)s | %(message)s"
_CONTEXT=ContextVar('llmregression_log_context',default={})
_FIELDS=('request_id','run_id','provider','case_id','version','model')


def safe_log_text(value):
    """Remove credentials and terminal control characters, never log payloads."""
    text=str(value)
    text=re.sub(r'postgres(?:ql)?://[^\s]+','[private database connection]',text,flags=re.I)
    text=re.sub(r'(?:sk-[A-Za-z0-9_-]+|AIza[A-Za-z0-9_-]+|gsk_[A-Za-z0-9_-]+)','[redacted credential]',text)
    text=re.sub(r'(?i)\bauthorization\s*[:=]\s*(?:Bearer|Basic)\s+[^\s,;]+','authorization=[redacted]',text)
    text=re.sub(r'(?i)\b(password|api_key|authorization|attempt_token|claim_token)\s*[:=]\s*(?:"[^"]*"|\'[^\']*\'|[^\s,;]+)',r'\1=[redacted]',text)
    return re.sub(r'[\x00-\x08\x0a-\x1f\x7f]',lambda m:'\\x'+format(ord(m.group()),'02x'),text)


def worker_environment():
    env={**os.environ,'PYTHONUNBUFFERED':'1','PYTHONIOENCODING':'utf-8'}
    request_id=_CONTEXT.get().get('request_id','')
    env['LLMREGRESSION_REQUEST_ID']=request_id if re.fullmatch(r'[0-9a-f]{32}',request_id) else ''
    return env


def worker_log_level():
    return logging.getLevelName(_PACKAGE_LOGGER.getEffectiveLevel())


def set_log_context(**fields):
    _CONTEXT.set({**_CONTEXT.get(),**{k:safe_log_text(v) for k,v in fields.items() if k in _FIELDS}})


def preserve_log_context(function):
    """Keep per-case evaluation context from leaking into the caller's logs."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        token = _CONTEXT.set(dict(_CONTEXT.get()))
        try:
            return function(*args, **kwargs)
        finally:
            _CONTEXT.reset(token)
    return wrapped


class _ContextFilter(logging.Filter):
    def filter(self,record):
        for key in _FIELDS:
            setattr(record,key,_CONTEXT.get().get(key,'-'))
        return True


class _JsonFormatter(logging.Formatter):
    def format(self,record):
        return json.dumps(dict(timestamp=self.formatTime(record,'%Y-%m-%dT%H:%M:%S%z'),level=record.levelname,
            file=record.filename,function=record.funcName,line=record.lineno,message=safe_log_text(record.getMessage()),
            **{k:getattr(record,k,'-') for k in _FIELDS},
            exception=safe_log_text(self.formatException(record.exc_info)) if record.exc_info else None),ensure_ascii=False)


class _SafeFormatter(logging.Formatter):
    def format(self,record):
        return safe_log_text(super().format(record))


class _CurrentStderrHandler(logging.StreamHandler):
    """Follow stderr redirection during repeated in-process CLI calls."""

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def get_logger(module_name: str) -> logging.Logger:
    """Return a module logger without configuring a process-wide root handler."""
    if module_name=='__main__':
        spec=getattr(sys.modules.get('__main__'),'__spec__',None)
        module_name=getattr(spec,'name',None) or 'llmregression.entrypoint'
    return logging.getLogger(module_name)


def clear_logging() -> None:
    """Detach the terminal handler after an in-process CLI invocation."""
    for old in tuple(_PACKAGE_LOGGER.handlers):
        if getattr(old, "_llmregression_console", False):
            _PACKAGE_LOGGER.removeHandler(old)
            old.close()
    _CONTEXT.set({})


def configure_logging(level: str = "INFO", stream: TextIO | None = None, *, json_format: bool = False, log_file: Path | None = None) -> None:
    """Send project logs to the current terminal stderr, once per CLI run."""
    normalized = level.upper()
    if normalized not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise ValueError(f"unsupported log level: {level}")
    clear_logging()
    handler = logging.StreamHandler(stream) if stream is not None else _CurrentStderrHandler()
    handler._llmregression_console = True  # type: ignore[attr-defined]
    formatter=_JsonFormatter() if json_format else _SafeFormatter(_FORMAT,datefmt="%Y-%m-%d %H:%M:%S%z")
    handler.addFilter(_ContextFilter())
    handler.setFormatter(formatter)
    _PACKAGE_LOGGER.addHandler(handler)
    if log_file is not None:
        log_file=Path(log_file);log_file.parent.mkdir(parents=True,exist_ok=True)
        saved=RotatingFileHandler(log_file,maxBytes=10*1024*1024,backupCount=3,encoding='utf-8')
        saved._llmregression_console=True
        saved.addFilter(_ContextFilter());saved.setFormatter(formatter)
        _PACKAGE_LOGGER.addHandler(saved)
    _PACKAGE_LOGGER.setLevel(normalized)
    _PACKAGE_LOGGER.propagate = False
    inherited=os.environ.get('LLMREGRESSION_REQUEST_ID','')
    if re.fullmatch(r'[0-9a-f]{32}',inherited):set_log_context(request_id=inherited)
