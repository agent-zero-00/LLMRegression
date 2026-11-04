"""Display explanations derived from verified answers and the active numeric rule.

This projection is not persisted and never calls a model or changes a verdict.
"""
from decimal import Decimal

from .data import Assertion, ValidationError
from .engine import evaluate_assertion
from .logging_utils import get_logger

logger = get_logger(__name__)


def explain_numeric_answer(expected: str, response: dict) -> dict:
    if not isinstance(expected, str) or not isinstance(response, dict):
        raise ValidationError('Answer explanation requires verified numeric evidence')
    output = response.get('output')
    if not isinstance(output, str) or type(response.get('passed')) is not bool:
        raise ValidationError('Answer explanation requires captured output and a boolean verdict')
    passed, reason = evaluate_assertion(Assertion('numeric_answer', 'numeric_equals', expected), output)
    if passed != response['passed'] or reason != response.get('reason'):
        raise ValidationError('Answer explanation differs from the verified evaluation')
    # The existing evaluator distinguishes its numeric grammar rejection from
    # equality failure. Never extract a guessed final number from rejected prose.
    format_passed = reason != 'response must contain only a numeric answer'
    prediction = str(Decimal(output.strip().removeprefix('$').replace(',', ''))) if format_passed else None
    category = 'accepted' if passed else 'wrong_answer' if format_passed else 'format_failure'
    correctness = 'passed' if passed else 'failed' if format_passed else 'not_assessed'
    explanation = (
        f'The captured numeric prediction {prediction} equals the source answer {expected} and satisfies the numeric-only format.' if passed else
        f'The captured numeric prediction {prediction} differs from the source answer {expected}. The format passed; answer equality failed.' if format_passed else
        'The captured response does not satisfy the numeric-only format. It contains extra text, unsupported notation, or no numeric answer. Equality is not assessed; no final number is guessed from the response.'
    )
    return dict(method='numeric_equals', status='passed' if passed else 'failed', category=category,
                origin='model_response', expected=expected, predicted_value=prediction,
                format_passed=format_passed, correctness=correctness, explanation=explanation,
                criteria=[dict(id='numeric_format',label='Numeric-only format',
                               status='passed' if format_passed else 'failed',
                               detail='One numeric value in the active evaluator grammar; supported currency/grouping is accepted, explanatory prose is not.'),
                          dict(id='answer_equality',label='Matches the source answer',status=correctness,
                               detail=f'Compare the accepted numeric value with the source label {expected}.' if format_passed else
                                      'Not assessed because format validation failed.')])


def explain_final_numeric_answer(expected: str, response: dict) -> dict:
    """Explain the explicitly declared final answer without scoring the working."""
    from .final_answers import ANSWER_KIND, parse_final_numeric_answer
    if not isinstance(expected, str) or not isinstance(response, dict):
        raise ValidationError('Answer explanation requires verified numeric evidence')
    output = response.get('output')
    if not isinstance(output, str) or type(response.get('passed')) is not bool:
        raise ValidationError('Answer explanation requires captured output and a boolean verdict')
    passed, reason = evaluate_assertion(Assertion('numeric_answer', ANSWER_KIND, expected), output)
    if passed != response['passed'] or reason != response.get('reason'):
        raise ValidationError('Answer explanation differs from the verified evaluation')
    prediction, parse_reason = parse_final_numeric_answer(output)
    format_passed = prediction is not None
    correctness = 'passed' if passed else 'failed' if format_passed else 'not_assessed'
    explanation = (
        f'The declared final answer {prediction} equals the source answer {expected}. Explanatory working is allowed; this numeric check does not establish that every reasoning step is correct.' if passed else
        f'The declared final answer {prediction} differs from the source answer {expected}. Final-answer format passed; answer equality failed.' if format_passed else
        f'The response has no unambiguous final numeric answer under this run\'s protocol: {parse_reason}. Equality is not assessed; no number is guessed from calculations or prose.'
    )
    return dict(method=ANSWER_KIND, status='passed' if passed else 'failed',
                category='accepted' if passed else 'wrong_answer' if format_passed else 'format_failure',
                origin='model_response', expected=expected, predicted_value=prediction,
                format_passed=format_passed, correctness=correctness, explanation=explanation,
                criteria=[dict(id='final_answer_format', label='Unambiguous final numeric answer',
                               status='passed' if format_passed else 'failed',
                               detail='A numeric-only response or one terminal Final answer: <number> line, with optional explanatory working before it.'),
                          dict(id='answer_equality', label='Matches the source answer', status=correctness,
                               detail=f'Compare the declared final answer with the source label {expected}.' if format_passed else
                                      'Not assessed because no unambiguous final answer was declared.')])


def with_answer_diagnostics(case: dict, kind: str = 'numeric_equals') -> dict:
    if kind not in ('numeric_equals', 'final_numeric_equals_v1'):
        raise ValidationError('Unsupported answer explanation protocol')
    explain = explain_numeric_answer if kind == 'numeric_equals' else explain_final_numeric_answer
    versions = {version: {**case[version], 'diagnostics': explain(case['expected'], case[version])}
                for version in ('baseline', 'candidate')}
    logger.debug('Prepared answer explanations case=%s baseline=%s candidate=%s',case['id'],
                 versions['baseline']['diagnostics']['category'],versions['candidate']['diagnostics']['category'])
    return {**case, **versions}
