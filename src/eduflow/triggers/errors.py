"""Safe error codes for trigger event intake and dispatch."""

_MESSAGES = {
    "FORBIDDEN": "The event source is not authorized",
    "INVALID_EVENT": "Invalid trigger event or source binding",
    "NOT_FOUND": "A permitted source record was not found",
    "IDEMPOTENCY_CONFLICT": "An existing identity has different content",
    "PERSISTENCE_UNAVAILABLE": "Trigger event storage is unavailable",
    "INVALID_DISPATCH_RESERVATION": "Dispatch reservation does not match a valid persisted reservation",
    "DISPATCH_FAILED": "Trigger task dispatch failed",
    "QUEUE_FULL": "Scheduler queue capacity is full; retry after capacity is available",
    "SCHEDULER_UNAVAILABLE": "Scheduler intake is currently unavailable",
    "INVALID_TASK_SPEC": "Trigger task specification is invalid",
}


class TriggerError(Exception):
    def __init__(self, code: str, *, outcome_unknown: bool = False):
        self.code = code
        self.outcome_unknown = outcome_unknown
        message = "Trigger event commit outcome could not be confirmed" if outcome_unknown else _MESSAGES[code]
        super().__init__(message)
