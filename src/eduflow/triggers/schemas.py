"""Strict assignment Trigger records and the canonical content comparison."""

import json
import re
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, field_serializer, field_validator, model_validator

from eduflow.approval.schemas import Identifier, UtcTimestamp
from eduflow.workers.specialist_schemas import StrictRecord

AssignmentEventType = Literal["ASSIGNMENT_SUBMISSION"]
SourceRevision = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
_UTC_TEXT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
)


class AssignmentSubmissionPayload(StrictRecord, frozen=True):
    student_id: Identifier
    course_id: Identifier
    assignment_id: Identifier
    submission_id: Identifier
    submission_revision: SourceRevision
    submission_content_ref: Identifier
    rubric_id: Identifier
    rubric_version: Identifier


class TriggerEvent(StrictRecord, frozen=True):
    event_id: Identifier
    event_type: AssignmentEventType
    entity_id: Identifier
    entity_revision: SourceRevision
    event_time: UtcTimestamp
    effective_time: UtcTimestamp
    payload: AssignmentSubmissionPayload
    correlation_id: Identifier
    idempotency_key: Identifier

    @field_validator("event_time", "effective_time", mode="before")
    @classmethod
    def require_timestamp(cls, value):
        if isinstance(value, datetime):
            return value
        if isinstance(value, str) and _UTC_TEXT.fullmatch(value):
            return datetime.fromisoformat(value)
        raise ValueError("Source time must be a UTC timestamp with at most microsecond precision")

    @field_serializer("event_time", "effective_time", when_used="json")
    def serialize_source_time(self, value: datetime) -> str:
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z")

    @model_validator(mode="after")
    def match_submission(self) -> Self:
        if (self.entity_id, self.entity_revision) != (self.payload.submission_id, self.payload.submission_revision):
            raise ValueError("Event entity must match the submission ID and revision")
        return self

    def canonical_content(self) -> str:
        content = self.model_dump(mode="json", include={
            "event_type", "entity_id", "entity_revision", "event_time", "effective_time", "payload",
        })
        return json.dumps(content, sort_keys=True, separators=(",", ":"))


class CanonicalEventReceipt(StrictRecord, frozen=True):
    event_id: Identifier
    event_type: AssignmentEventType
    entity_id: Identifier
    entity_revision: SourceRevision
    correlation_id: Identifier
    received_at: UtcTimestamp
    disposition: Literal["RESERVED", "SUPERSEDED"]
    task_id: Identifier | None = None
    thread_id: Identifier | None = None

    @model_validator(mode="after")
    def validate_dispatch_scope(self) -> Self:
        has_dispatch = self.disposition == "RESERVED"
        if (self.task_id is not None) != has_dispatch or (self.thread_id is not None) != has_dispatch:
            raise ValueError("Only a reserved receipt has task and thread IDs")
        return self


class InternalDispatchReservation(StrictRecord, frozen=True):
    event_id: Identifier
    dispatch_id: Identifier
    task_id: Identifier
    thread_id: Identifier
    correlation_id: Identifier
    owner_attempt_id: Identifier
