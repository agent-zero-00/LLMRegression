"""Atomic text output for complete provider captures."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from .logging_utils import get_logger


logger = get_logger(__name__)


def atomic_text(path: Path, content: str) -> None:
    logger.debug("Writing complete capture path=%s bytes=%d", path, len(content.encode("utf-8")))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as handle:
            temporary = handle.name
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)
