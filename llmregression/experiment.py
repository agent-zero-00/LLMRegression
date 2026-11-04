"""Explicit comparison semantics; model changes use identical instructions."""
from .data import ValidationError
from .logging_utils import get_logger

logger=get_logger(__name__)


def comparison_kind(baseline_model,candidate_model,baseline_instructions,candidate_instructions):
    if baseline_model!=candidate_model:
        if baseline_instructions!=candidate_instructions:
            raise ValidationError('Model migration requires identical instructions; changing both confounds attribution')
        kind='model_migration'
    elif baseline_instructions!=candidate_instructions:
        kind='prompt_change'
    else:
        kind='repeatability'
    logger.debug('Validated experiment kind=%s',kind)
    return kind
