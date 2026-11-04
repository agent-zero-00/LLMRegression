"""Read real appended worker lines without changing subprocess lifecycle."""
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path
import threading
from .logging_utils import get_logger,set_log_context

logger=get_logger(__name__)


@contextmanager
def relay_worker_log(path: Path, identifier: str, kind: str, *, offset: int = 0):
    """Files remain authoritative; only new bytes are relayed to parent handlers."""
    stopped=threading.Event()
    def follow():
        set_log_context(run_id=identifier)
        try:
            with path.open('r',encoding='utf-8',errors='replace') as source:
                source.seek(offset)
                while True:
                    line=source.readline(8192)
                    if line:
                        text=line.rstrip('\r\n')
                        level='ERROR' if ' ERROR ' in text or text.startswith(('ERROR:','FAILED')) else 'WARNING' if ' WARNING ' in text else 'INFO'
                        logger.log({'ERROR':40,'WARNING':30,'INFO':20}[level],
                            'event=worker.output worker_kind=%s worker_id=%s | %s',kind,identifier,text)
                    elif stopped.is_set():break
                    else:stopped.wait(.1)
        except OSError as exc:
            logger.warning('event=worker.relay_unavailable worker_kind=%s worker_id=%s error_type=%s; original file remains the evidence source',kind,identifier,type(exc).__name__)
    thread=threading.Thread(target=copy_context().run,args=(follow,),daemon=True)
    thread.start()
    try:yield
    finally:
        stopped.set();thread.join(timeout=3)
        if thread.is_alive():logger.warning('event=worker.relay_drain_pending worker_id=%s; inspect original worker file',identifier)
