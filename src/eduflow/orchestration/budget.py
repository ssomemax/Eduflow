"""Invocation-local execution deadline and model-call budget propagation."""
from contextvars import ContextVar
from time import monotonic

import httpx

WORKER_DEADLINE_MONOTONIC: ContextVar[float | None] = ContextVar(
    "eduflow_worker_deadline_monotonic", default=None,
)
MODEL_CALL_TIMEOUT_SECONDS: ContextVar[float | None] = ContextVar(
    "eduflow_model_call_timeout_seconds", default=None,
)


def remaining_worker_budget() -> float | None:
    """Return seconds remaining before the current Worker deadline, if active."""
    deadline = WORKER_DEADLINE_MONOTONIC.get()
    if deadline is None:
        return None
    return deadline - monotonic()


def effective_model_timeout(configured_timeout: float) -> float:
    """Cap a model call by both the configured per-call cap and remaining Worker budget."""
    capped = configured_timeout
    call_cap = MODEL_CALL_TIMEOUT_SECONDS.get()
    if call_cap is not None:
        capped = min(capped, call_cap)
    remaining = remaining_worker_budget()
    if remaining is None:
        return capped
    if remaining <= 0:
        raise httpx.ReadTimeout("Worker execution budget exhausted")
    return min(capped, remaining)
