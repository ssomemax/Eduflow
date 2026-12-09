"""Typed safe errors and HTTP status mappings for natural-language routing."""

from eduflow.approval.application import ErrorDetail

_MESSAGES = {
    "INVALID_INPUT": "The submitted request is invalid.",
    "CLI_WAIT_REQUIRED": "Standalone CLI requests require waiting for completion. Omit --no-wait.",
    "FORBIDDEN": "Interactive request credentials are invalid or mismatched.",
    "NOT_FOUND": "The referenced synthetic record could not be found.",
    "IDEMPOTENCY_CONFLICT": "The idempotency key was reused with different request content.",
    "INVALID_TASK_SPEC": "The routed task specification is invalid.",
    "INVALID_MODEL_OUTPUT": "The model returned invalid routing output.",
    "MODEL_SERVICE_FAILED": "The routing model service failed.",
    "MODEL_TIMEOUT": "The routing model request timed out.",
    "COST_BUDGET_EXHAUSTED": "The routing model call would exceed the configured cost ceiling.",
    "QUEUE_FULL": "The task queue is currently full.",
    "SCHEDULER_UNAVAILABLE": "The task scheduler is not accepting new requests.",
    "PERSISTENCE_UNAVAILABLE": "Interactive request storage is currently unavailable.",
}


class RouterError(RuntimeError):
    """Application-boundary error for interactive NL routing and dispatch."""

    def __init__(self, code: str, *, correlation_id: str | None = None) -> None:
        self.code = code
        self.correlation_id = correlation_id
        super().__init__(_MESSAGES.get(code, "Interactive request processing failed."))


def router_error_detail(error: RouterError, *, correlation_id: str | None = None) -> ErrorDetail:
    """Build a secret-free API/CLI ErrorDetail from a RouterError."""
    return ErrorDetail(
        code=error.code,
        message=str(error),
        correlation_id=correlation_id or error.correlation_id,
    )


def router_status_for(code: str) -> int:
    """Map a RouterError or SchedulerError code to an HTTP status code."""
    if code in {"INVALID_INPUT", "INVALID_TASK_SPEC"}:
        return 422
    if code == "FORBIDDEN":
        return 403
    if code == "NOT_FOUND":
        return 404
    if code == "IDEMPOTENCY_CONFLICT":
        return 409
    if code in {"INVALID_MODEL_OUTPUT", "MODEL_SERVICE_FAILED"}:
        return 502
    if code == "MODEL_TIMEOUT":
        return 504
    return 503
