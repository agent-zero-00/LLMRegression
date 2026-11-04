"""Fixed-argv, stdin-only JSON Schema evaluation child. No model/database calls."""
import json
import sys
from .data import ValidationError, strict_json_loads
from .schema_rules import _evaluate_schema_in_worker
from .logging_utils import get_logger

logger = get_logger(__name__)


def main():
    try:
        data = sys.stdin.buffer.read(32 * 1024 * 1024 + 1)
        if len(data) > 32 * 1024 * 1024:
            raise ValidationError('Schema worker input exceeds its size bound')
        request = strict_json_loads(data.decode('utf-8'), 'schema worker input')
        if not isinstance(request, dict) or set(request) != {'schema','output'}:
            raise ValidationError('Schema worker request contract is invalid')
        passed, reason = _evaluate_schema_in_worker(request['schema'], request['output'])
        if reason is not None:
            reason = reason if len(reason) <= 200 else reason[:180] + ' (truncated)'
        sys.stdout.write(json.dumps(dict(passed=passed, reason=reason), ensure_ascii=True))
        return 0
    except Exception:
        # Never emit untrusted response/schema content or a traceback to logs.
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
