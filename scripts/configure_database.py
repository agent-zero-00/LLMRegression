"""Prompt privately, verify the real app login, then save database settings."""
from __future__ import annotations

import getpass
import os
import re
import sys
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from llmregression.environment import setting
from llmregression.logging_utils import configure_logging, get_logger
from llmregression.postgres import DatabaseError, PostgresStore

logger = get_logger(__name__)


def main() -> int:
    configure_logging("INFO")
    path = ROOT / ".env"
    try:
        if not path.exists():
            raise ValueError("Existing project .env was not found; create it before private setup.")
        if any(name in os.environ for name in ("DATABASE_URL", "DATABASE_PASSWORD")):
            raise ValueError("Process database settings override .env. Remove DATABASE_URL/DATABASE_PASSWORD from this terminal environment before using the .env setup utility.")
        original = path.read_bytes()
        text = original.decode("utf-8")
        for name in ("DATABASE_URL", "DATABASE_PASSWORD"):
            if len(re.findall(r"(?m)^[ \t]*" + name + r"[ \t]*=", text)) > 1:
                raise ValueError("Duplicate database setting names exist in .env. Keep one entry per setting before continuing.")
        dsn = setting("DATABASE_URL")
        if not dsn:
            raise ValueError("Add the application DATABASE_URL to .env before using this utility.")
        if not sys.stdin.isatty():
            raise ValueError("Run this utility in an interactive VS Code PowerShell terminal for hidden password entry.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Application password for llmregression_app (hidden): ")
            confirmation = getpass.getpass("Enter the same application password again (hidden): ")
        if password != confirmation:
            raise ValueError("Passwords did not match. No settings changed; run this command again.")
        if not password or any(character in password for character in ("\r", "\n", "\x00")):
            raise ValueError("Application password must be nonempty and on one line. No settings changed.")
        store = PostgresStore(dsn, password)
        with store.connection() as connection:
            owns = connection.execute("SELECT pg_get_userbyid(datdba)=current_user FROM pg_database WHERE datname=current_database()").fetchone()[0]
            if not owns:
                raise ValueError("Application login connected but does not own its database. Check database ownership before setup.")
        # Preserve every other file byte, including API keys and original newlines.
        line = 'DATABASE_PASSWORD="' + password + '"'
        pattern = r"(?m)^[ \t]*DATABASE_PASSWORD[ \t]*=[^\r\n]*"
        updated = (re.sub(pattern, lambda match: line, text, count=1) if re.search(pattern, text)
                   else text + ("" if text.endswith("\n") else "\r\n") + line + "\r\n")
        if path.read_bytes() != original:
            raise ValueError(".env changed during setup; settings not saved. Retry after saving editor changes.")
        path.write_bytes(updated.encode("utf-8"))
        logger.info("Application login and database ownership verified; private password saved in existing .env")
        print("Setup succeeded. Continue with db init, db import-runs and db verify.")
        return 0
    except (DatabaseError, ValueError, OSError, UnicodeError) as exc:
        message = str(exc) if isinstance(exc, (DatabaseError, ValueError)) and not isinstance(exc, UnicodeError) else "Could not read or save private settings; check file access and encoding."
        logger.error("Private database setup failed: %s", message)
        return 2
    except (KeyboardInterrupt, EOFError):
        logger.warning("Private database setup cancelled; settings unchanged")
        return 2
    except getpass.GetPassWarning:
        logger.error("Hidden password entry is unavailable; settings unchanged. Use an interactive PowerShell terminal.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
