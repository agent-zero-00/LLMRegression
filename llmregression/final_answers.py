"""Versioned final-answer parsing; never infer an answer from arbitrary numbers.

The original numeric-only assertion remains in engine.py. This opt-in protocol
also accepts worked text followed by one explicit terminal answer line.
"""
from decimal import Decimal
import re


ANSWER_KIND = 'final_numeric_equals_v1'
# Identical numeric grammar to the historical numeric_equals assertion.
_NUMBER = r'\$?[+-]?(?:(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?|\.[0-9]+)'
_NUMERIC = re.compile(_NUMBER)
_MARKER = re.compile(r'\bfinal[ \t]+answer[ \t]*:', re.IGNORECASE)
_FINAL_LINE = re.compile(r'Final[ \t]+answer[ \t]*:[ \t]*(' + _NUMBER + r')', re.IGNORECASE)


def parse_final_numeric_answer(output: str) -> tuple[str | None, str | None]:
    """Return a normalized declared number, or a precise format rejection.

Pure numeric answers are valid. With explanatory text, exactly one marker must
appear on the last nonempty line and that line must contain only its number.
Repeated markers, units, alternatives and trailing commentary are ambiguous.
"""
    text = output.strip()
    if _NUMERIC.fullmatch(text):
        number = text
    else:
        count = len(_MARKER.findall(text))
        if count != 1:
            return None, ('response has multiple final-answer markers' if count > 1 else
                          'response needs one explicit terminal Final answer: <number> line')
        final_line = text.splitlines()[-1].strip()
        match = _FINAL_LINE.fullmatch(final_line)
        if match is None:
            return None, 'final-answer marker must be a terminal line containing one numeric value only'
        number = match.group(1)
    return str(Decimal(number.removeprefix('$').replace(',', ''))), None
