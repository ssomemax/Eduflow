"""Safe structured errors owned by the D10 AsyncOrchestrator."""

_MESSAGES = {
    "INVALID_TASK_SPEC": "Invalid task dispatch specification",
    "QUEUE_FULL": "Scheduler queue capacity is full",
    "SCHEDULER_UNAVAILABLE": "Scheduler intake is unavailable",
    "PERSISTENCE_UNAVAILABLE": "Scheduler persistence could not confirm the operation",
    "INVALID_TASK_TRANSITION": "Task state does not permit this transition",
    "TASK_TIMEOUT": "Task execution exceeded its deadline",
    "SHUTDOWN_INTERRUPTED": "Task was interrupted by graceful shutdown",
    "PROCESS_INTERRUPTED": "Task was interrupted by a process restart",
    "WORKER_FAILED": "Worker execution failed",
    "MODEL_SERVICE_FAILED": "The model service failed",
    "RETRIEVAL_FAILED": "Document retrieval failed",
    "INVALID_MODEL_OUTPUT": "The model returned invalid output",
    "INVALID_WORKER_RESULT": "Worker result failed validation",
    "NOT_FOUND": "Task was not found",
    "IDEMPOTENCY_CONFLICT": "An existing task origin has different content",
}


class SchedulerError(RuntimeError):
    """Structured error raised for orchestrator admission, capacity, or persistence faults."""

    def __init__(self, code: str, *, outcome_unknown: bool = False):
        self.code = code
        self.outcome_unknown = outcome_unknown
        message = (
            "Task admission commit outcome could not be confirmed"
            if outcome_unknown
            else _MESSAGES[code]
        )
        super().__init__(message)
