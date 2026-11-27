"""Strict natural-language dialogue Router contracts and interactive request/response models."""

from datetime import datetime
from typing import Literal, Self

from pydantic import Field, field_serializer, field_validator, model_validator

from eduflow.approval.schemas import Identifier, UtcTimestamp
from eduflow.orchestration.scheduler_schemas import (
    OriginType,
    ScheduledWorkerType,
    TaskAuditEvent,
    TaskStatus,
)
from eduflow.orchestration.schemas import WorkerResult
from eduflow.triggers.schemas import _require_utc_timestamp, _serialize_utc_timestamp
from eduflow.workers.specialist_schemas import GradingRequest, LessonRequest, StrictRecord, Text


class SubmissionReference(StrictRecord, frozen=True):
    """Reference to an already-seeded synthetic assignment submission and optional revision/rubric."""

    submission_id: Identifier
    submission_revision: int | None = Field(default=None, strict=True, ge=1)
    rubric_id: Identifier | None = None
    rubric_version: Identifier | None = None


def _validate_request_inputs(
    text: str,
    submission_refs: list[SubmissionReference],
    grading_requests: list[GradingRequest],
) -> None:
    if not text.strip():
        raise ValueError("Request text must not be blank")
    ref_ids = [item.submission_id for item in submission_refs]
    if len(ref_ids) != len(set(ref_ids)):
        raise ValueError("Duplicate submission_id in submission_refs")
    identities = [
        (item.student_id, item.course_id, item.assignment_id, item.submission_id, item.submission_revision)
        for item in grading_requests
    ]
    if len(identities) != len(set(identities)):
        raise ValueError("Duplicate submission identity in grading_requests")
    if len(submission_refs) + len(grading_requests) > 10:
        raise ValueError("Total submission references and grading requests must not exceed 10")
    overlap = set(ref_ids) & {item.submission_id for item in grading_requests}
    if overlap:
        raise ValueError("Submission IDs cannot appear in both submission_refs and grading_requests")


class TaskRequest(StrictRecord, frozen=True):
    """Canonical validated interactive TaskRequest supplied to the NL dialogue Router."""

    request_id: Identifier
    correlation_id: Identifier
    actor_id: Identifier
    idempotency_key: Identifier
    text: str = Field(min_length=1, max_length=2000)
    received_at: UtcTimestamp
    conversation_id: Identifier | None = None
    submission_refs: list[SubmissionReference] = Field(default_factory=list, max_length=10)
    grading_requests: list[GradingRequest] = Field(default_factory=list, max_length=10)
    lesson_request: LessonRequest | None = None

    @field_validator("received_at", mode="before")
    @classmethod
    def parse_received_at(cls, value):
        return _require_utc_timestamp(value)

    @field_serializer("received_at", when_used="json")
    def format_received_at(self, value: datetime) -> str:
        return _serialize_utc_timestamp(value)

    @model_validator(mode="after")
    def check_payload(self) -> Self:
        _validate_request_inputs(self.text, self.submission_refs, self.grading_requests)
        return self


class InteractiveRequestBody(StrictRecord, frozen=True):
    """Boundary input accepted on POST /requests and CLI `request submit`."""

    request_id: Identifier | None = None
    correlation_id: Identifier | None = None
    actor_id: Identifier | None = None
    idempotency_key: Identifier
    text: str = Field(min_length=1, max_length=2000)
    received_at: UtcTimestamp | None = None
    conversation_id: Identifier | None = None
    submission_refs: list[SubmissionReference] = Field(default_factory=list, max_length=10)
    grading_requests: list[GradingRequest] = Field(default_factory=list, max_length=10)
    lesson_request: LessonRequest | None = None

    @field_validator("received_at", mode="before")
    @classmethod
    def parse_optional_received_at(cls, value):
        if value is None:
            return None
        return _require_utc_timestamp(value)

    @field_serializer("received_at", when_used="json")
    def format_optional_received_at(self, value: datetime | None) -> str | None:
        return _serialize_utc_timestamp(value) if value is not None else None

    @model_validator(mode="after")
    def check_payload(self) -> Self:
        _validate_request_inputs(self.text, self.submission_refs, self.grading_requests)
        return self


class WorkerDispatchItem(StrictRecord, frozen=True):
    """Structured per-Worker dispatch directive emitted by the NL dialogue Router."""

    worker_type: ScheduledWorkerType
    query: Text | None = None
    submission_id: Identifier | None = None
    lesson_course_id: Identifier | None = None
    lesson_topic: Text | None = None
    lesson_objectives: list[Text] | None = Field(default=None, min_length=1, max_length=10)
    lesson_audience: Text | None = None
    lesson_level: Text | None = None
    lesson_duration_minutes: int | None = Field(default=None, strict=True, ge=5, le=240)

    @model_validator(mode="after")
    def validate_worker_fields(self) -> Self:
        lesson_fields = (
            self.lesson_course_id,
            self.lesson_topic,
            self.lesson_objectives,
            self.lesson_audience,
            self.lesson_level,
            self.lesson_duration_minutes,
        )
        if self.worker_type == "RAG_QA":
            if self.query is None:
                raise ValueError("RAG_QA dispatch requires a nonblank query")
            if self.submission_id is not None or any(field is not None for field in lesson_fields):
                raise ValueError("RAG_QA dispatch forbids grading or lesson fields")
        elif self.worker_type == "ASSIGNMENT_GRADING":
            if self.query is not None or any(field is not None for field in lesson_fields):
                raise ValueError("ASSIGNMENT_GRADING dispatch forbids Q&A or lesson fields")
        elif self.worker_type == "LESSON_PREPARATION":
            if self.query is not None or self.submission_id is not None:
                raise ValueError("LESSON_PREPARATION dispatch forbids Q&A or submission_id fields")
        return self


class RouterDecision(StrictRecord, frozen=True):
    """Validated NL Router outcome: either Worker dispatches or a CLARIFICATION without tasks."""

    disposition: Literal["DISPATCH", "CLARIFICATION"]
    workers: list[WorkerDispatchItem] = Field(default_factory=list, max_length=10)
    clarification: Text | None = None
    reason: Text

    @model_validator(mode="after")
    def validate_disposition(self) -> Self:
        if self.disposition == "CLARIFICATION":
            if self.workers:
                raise ValueError("CLARIFICATION disposition requires an empty workers list")
            if self.clarification is None:
                raise ValueError("CLARIFICATION disposition requires a clarification message")
        else:
            if not self.workers:
                raise ValueError("DISPATCH disposition requires at least one Worker")
            if self.clarification is not None:
                raise ValueError("DISPATCH disposition forbids clarification text")
        return self


class InteractiveTaskSummary(StrictRecord, frozen=True):
    """Per-task summary included in InteractiveRequestResponse."""

    task_id: Identifier
    position: int = Field(ge=0)
    worker_type: ScheduledWorkerType
    status: TaskStatus
    error_code: str | None = None
    error_message: str | None = None
    result: WorkerResult | None = None
    approval_ids: list[Identifier] = Field(default_factory=list)


class InteractiveRequestResponse(StrictRecord, frozen=True):
    """Unified FastAPI and CLI response returned for an interactive TaskRequest."""

    request_id: Identifier
    correlation_id: Identifier
    actor_id: Identifier
    idempotency_key: Identifier
    disposition: Literal["DISPATCH", "CLARIFICATION"]
    replayed: bool
    workers: list[ScheduledWorkerType]
    clarification: str | None = None
    reason: str
    task_ids: list[Identifier]
    tasks: list[InteractiveTaskSummary]
    received_at: UtcTimestamp


class TaskInspectionResponse(StrictRecord, frozen=True):
    """Durable task status, terminal result, linked approvals, and audit timeline."""

    task_id: Identifier
    correlation_id: Identifier
    origin_type: OriginType
    origin_id: Identifier
    worker_type: ScheduledWorkerType
    status: TaskStatus
    created_at: UtcTimestamp
    started_at: UtcTimestamp | None = None
    completed_at: UtcTimestamp | None = None
    error_code: str | None = None
    error_message: str | None = None
    result: WorkerResult | None = None
    approval_ids: list[Identifier]
    audit_events: list[TaskAuditEvent]
