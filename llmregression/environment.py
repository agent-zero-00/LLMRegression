"""Read private configuration without exposing values in logs."""
from __future__ import annotations

import os
from pathlib import Path
from .logging_utils import get_logger

logger = get_logger(__name__)


def setting(name: str, root: Path | None = None) -> str:
    value = os.getenv(name)
    if value is not None:
        logger.debug("Configuration name=%s source=process_environment", name)
        return value.strip()
    root = root or Path(__file__).resolve().parents[1]
    path = root / ".env"
    if not path.exists():
        return ""
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        if key.strip() == name:
            logger.debug("Configuration name=%s source=private_env_file", name)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            return value
    return ""
