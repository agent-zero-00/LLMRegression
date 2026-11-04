"""Separate completed evaluation decisions from evidence-based execution errors."""
from .logging_utils import get_logger

logger = get_logger(__name__)
EXTERNAL = {'local_runtime_unavailable','local_model_missing','provider_output_cap_violation','quota_headroom_unknown','quota_reserve_protected','reasoning_mandatory','rate_or_quota_limit','insufficient_credits','credit_or_budget_limit',
            'in_flight_budget','budget_limit','authentication_or_permission',
            'service_unavailable','network_error','request_rejected','output_truncated',
            'abnormal_finish','invalid_response'}
INTERNAL = {'storage_error','local_io_error','validation_error','execution_timeout','run_budget_exhausted','cancelled'}


def classify_outcome(status: str, failure: dict | None = None) -> dict:
    if status in ('passed','gate_failed'):
        return dict(kind='evaluation_pass' if status=='passed' else 'evaluation_failure',
                    label='Evaluation passed' if status=='passed' else 'Evaluation failed',
                    origin='evaluation_policy',origin_label='Configured evaluation rules',
                    evaluation_completed=True,category=None)
    if status=='running':
        return dict(kind='running',label='Running',origin='execution',origin_label='Execution in progress',
                    evaluation_completed=False,category=None)
    category = (failure or {}).get('category')
    if category=='cancelled':
        return dict(kind='cancelled',label='Cancelled',origin='user_action',origin_label='User cancellation',evaluation_completed=False,category=category)
    origin = 'external' if category in EXTERNAL else 'internal' if category in INTERNAL else 'unclassified'
    if category=='validation_error' and (failure or {}).get('stage','').endswith('_capture'):
        origin = 'unclassified'
    labels = {'external':'External provider / network dependency',
              'internal':'Internal project / execution',
              'unclassified':'Origin not established by recorded evidence'}
    logger.debug('Classified execution outcome status=%s category=%s origin=%s',status,category,origin)
    return dict(kind='technical_error',label='Technical error',origin=origin,origin_label=labels[origin],
                evaluation_completed=False,category=category)
