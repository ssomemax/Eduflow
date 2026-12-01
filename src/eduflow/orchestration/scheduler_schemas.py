"""Typed P1 contracts and configuration defaults for the D10 AsyncOrchestrator."""
import json
import math
from typing import Literal, Self

from pydantic import ConfigDict, Field, model_validator

from eduflow.approval.schemas import Identifier, UtcTimestamp
from eduflow.workers.specialist_schemas import GradingRequest, LessonRequest, StrictRecord

from .schemas import SafeGraphError, WorkerResult

DEFAULT_MAX_ACTIVE = 3
DEFAULT_MAX_QUEUED = 32
DEFAULT_WORKER_TIMEOUT_SECONDS = 60.0
DEFAULT_MODEL_TIMEOUT_SECONDS = 30.0
DEFAULT_SHUTDOWN_GRACE_SECONDS = 15.0

OriginType = Literal["REQUEST", "TRIGGER"]
ScheduledWorkerType = Literal["RAG_QA", "ASSIGNMENT_GRADING", "LESSON_PREPARATION"]
TaskStatus = Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "TIMED_OUT"]
TERMINAL_TASK_STATUSES: frozenset[TaskStatus] = frozenset({"SUCCEEDED", "FAILED", "TIMED_OUT"})


class SchedulerRecord(StrictRecord):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


def _require_finite_positive(value: float, name: str) -> None:
    if type(value) is bool or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")


def _require_finite_nonnegative(value: float, name: str) -> None:
    if type(value) is bool or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite non-negative number")


class SchedulerConfig(SchedulerRecord):
    """Configurable process-wide execution limits and budget defaults."""

    max_active: int = Field(default=DEFAULT_MAX_ACTIVE, ge=1)
    max_queued: int = Field(default=DEFAULT_MAX_QUEUED, ge=1)
    default_worker_timeout_seconds: float = DEFAULT_WORKER_TIMEOUT_SECONDS
    default_model_timeout_seconds: float = DEFAULT_MODEL_TIMEOUT_SECONDS
    shutdown_grace_seconds: float = DEFAULT_SHUTDOWN_GRACE_SECONDS

    @model_validator(mode="after")
    def validate_budgets(self) -> Self:
        _require_finite_positive(self.default_worker_timeout_seconds, "default_worker_timeout_seconds")
        _require_finite_positive(self.default_model_timeout_seconds, "default_model_timeout_seconds")
        _require_finite_nonnegative(self.shutdown_grace_seconds, "shutdown_grace_seconds")
        return self


class TaskSpec(SchedulerRecord):
    """Normalized Worker dispatch specification admitted by AsyncOrchestrator."""

    task_id: Identifier
    correlation_id: Identifier
    origin_type: OriginType
    origin_id: Identifier
    worker_type: ScheduledWorkerType
    input: str | GradingRequest | LessonRequest
    timeout_seconds: float = DEFAULT_WORKER_TIMEOUT_SECONDS
    timeout_unit: Literal["seconds"] = "seconds"
    created_at: UtcTimestamp | None = None
    request_id: Identifier | None = None
    position: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_spec(self) -> Self:
        _require_finite_positive(self.timeout_seconds, "timeout_seconds")
        if self.worker_type == "RAG_QA":
            if not isinstance(self.input, str) or not self.input.strip():
                raise ValueError("RAG_QA task requires a nonblank query string")
        elif self.worker_type == "ASSIGNMENT_GRADING":
            if not isinstance(self.input, GradingRequest):
                raise ValueError("ASSIGNMENT_GRADING task requires a GradingRequest")
        elif self.worker_type == "LESSON_PREPARATION":
            if not isinstance(self.input, LessonRequest):
                raise ValueError("LESSON_PREPARATION task requires a LessonRequest")
        return self

    def canonical_input_json(self) -> str:
        """Return deterministic JSON representation of the Worker input snapshot."""
        raw = self.input if isinstance(self.input, str) else self.input.model_dump(mode="json")
        return json.dumps(raw, sort_keys=True, separators=(",", ":"))


class TaskAdmission(SchedulerRecord):
    """Admission outcome returned immediately after durable QUEUED commit + publication."""

    task_id: Identifier
    correlation_id: Identifier
    origin_type: OriginType
    origin_id: Identifier
    status: TaskStatus
    replayed: bool


class ScheduledTaskRecord(SchedulerRecord):
    """Durable view of an admitted task and its terminal result if completed."""

    task_id: Identifier
    correlation_id: Identifier
    origin_type: OriginType
    origin_id: Identifier
    worker_type: ScheduledWorkerType
    timeout_seconds: float
    timeout_unit: Literal["seconds"]
    status: TaskStatus
    created_at: UtcTimestamp
    started_at: UtcTimestamp | None = None
    completed_at: UtcTimestamp | None = None
    error: SafeGraphError | None = None
    result: WorkerResult | None = None


class TaskAuditEvent(SchedulerRecord):
    """Immutable SQLite audit entry for a task state transition."""

    audit_id: int = Field(ge=1)
    task_id: Identifier
    correlation_id: Identifier
    from_status: Literal["QUEUED", "RUNNING"] | None
    to_status: TaskStatus
    error_code: str | None = None
    occurred_at: UtcTimestamp
    model_tag: str | None = None
    prompt_version: str | None = None
    schema_version: str | None = None
    tool_version: str | None = None
    stop_reason: str | None = None
