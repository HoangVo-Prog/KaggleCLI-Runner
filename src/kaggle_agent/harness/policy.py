"""Policy for isolated offline execution; live operation is a hard denial."""
from enum import StrEnum


class Mode(StrEnum):
    READ_ONLY = 'READ_ONLY'
    STAGING = 'PLAN_STAGING'
    EXECUTE = 'EXECUTE_APPROVED'
    REPAIR = 'REPAIR'
    CANCEL = 'CANCEL_STOP'


def authorize(mode, runtime, receipt, now, action, *, offline):
    if not offline:
        return 'Live execution disabled: Windows trust boundary and preflight unverified'
    if mode != Mode.EXECUTE or runtime['paused']:
        return 'Execution mode or pause prohibits mutation'
    if action['kind'] not in {'PREPARE_EXPERIMENT','SUBMIT_ATTEMPT','OBSERVE_ATTEMPT','COLLECT_OUTPUTS','COLLECT_LOGS'}:
        return 'Action not in execution allowlist'
    if not receipt or receipt['revoked'] or receipt['expires'] <= now:
        return 'Missing, revoked, or expired approval'
    if receipt['revision'] != runtime['revision'] or receipt['scope'] != runtime['scope']:
        return 'Approval does not bind current revision/scope'
    if action.get('budget_decision',{}).get('allowed') is False:
        return 'Domain budget denied'
    return None
