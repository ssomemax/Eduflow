"""Safe error codes for assignment event intake."""

_MESSAGES = {
    "FORBIDDEN": "The event source is not authorized",
    "INVALID_EVENT": "Invalid assignment event or source binding",
    "NOT_FOUND": "A permitted source record was not found",
    "IDEMPOTENCY_CONFLICT": "An existing identity has different content",
    "PERSISTENCE_UNAVAILABLE": "Assignment event storage is unavailable",
    "INVALID_DISPATCH_RESERVATION": "Dispatch reservation does not match a valid persisted reservation",
    "DISPATCH_FAILED": "Assignment task dispatch failed",
}


class TriggerError(Exception):
    def __init__(self, code: str, *, outcome_unknown: bool = False):
        self.code = code
        self.outcome_unknown = outcome_unknown
        message = "Assignment event commit outcome could not be confirmed" if outcome_unknown else _MESSAGES[code]
        super().__init__(message)
