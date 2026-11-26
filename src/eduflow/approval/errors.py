"""Safe approval errors for application adapters."""

_MESSAGES = {
    "FORBIDDEN": "Reviewer authorization is required",
    "INVALID_INPUT": "Invalid approval input",
    "INVALID_PROPOSAL": "Proposal does not match an authorized task and target",
    "NOT_FOUND": "Approval or action was not found",
    "IDEMPOTENCY_CONFLICT": "An existing identity has different content",
    "INVALID_APPROVAL_STATE": "Approval state does not permit this operation",
    "APPROVAL_REQUIRED": "The action requires approval",
    "STALE_TARGET": "The target no longer matches the reviewed proposal",
    "PERSISTENCE_UNAVAILABLE": "Approval storage could not confirm the operation",
    "EXECUTION_OUTCOME_UNKNOWN": "Execution outcome is unknown; resolve by the original action ID",
    "RISK_AUTHORITY_UNAVAILABLE": "Current risk evidence is not available for execution",
    "INVALID_TASK_SPEC": "Task does not match the authorized invocation",
    "INVALID_WORKER_RESULT": "Worker result does not match the accepted task",
    "WORKFLOW_INTERRUPTED": "Worker work is incomplete; review cannot be recovered",
    "INVALID_REVIEW_RESUME": "Resume does not match the pending review",
    "CHECKPOINT_UNAVAILABLE": "Review progress could not be confirmed in the checkpoint store",
}


class ApprovalServiceError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        self.correlation_id: str | None = None
        super().__init__(_MESSAGES[code])
