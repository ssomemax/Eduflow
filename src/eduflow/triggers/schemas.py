"""Strict assignment and academic-risk Trigger records and canonical content comparison."""

import json
import re
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, field_serializer, field_validator, model_validator

from eduflow.approval.schemas import Identifier, UtcTimestamp
from eduflow.workers.specialist_schemas import StrictRecord

from .risk_rules import ConditionStatus, RiskReasonCode

TriggerEventType = Literal["ASSIGNMENT_SUBMISSION", "STUDENT_RISK"]
AssignmentEventType = Literal["ASSIGNMENT_SUBMISSION"]
RiskEventType = Literal["STUDENT_RISK"]
SourceRevision = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
_UTC_TEXT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
)


def _require_utc_timestamp(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and _UTC_TEXT.fullmatch(value):
        return datetime.fromisoformat(value)
    raise ValueError("Source time must be a UTC timestamp with at most microsecond precision")


def _serialize_utc_timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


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
        return _require_utc_timestamp(value)

    @field_serializer("event_time", "effective_time", when_used="json")
    def serialize_source_time(self, value: datetime) -> str:
        return _serialize_utc_timestamp(value)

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


class ChangedEvidenceRef(StrictRecord, frozen=True):
    kind: Literal["attendance", "grade"]
    record_id: Identifier
    record_revision: SourceRevision
    source_id: Identifier


class RiskTriggerPayload(StrictRecord, frozen=True):
    student_id: Identifier
    course_id: Identifier
    changed_evidence_refs: list[ChangedEvidenceRef] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_changed_refs(self) -> Self:
        rec_keys = {(ref.kind, ref.record_id, ref.record_revision) for ref in self.changed_evidence_refs}
        src_keys = {(ref.kind, ref.source_id, ref.record_revision) for ref in self.changed_evidence_refs}
        if len(rec_keys) != len(self.changed_evidence_refs) or len(src_keys) != len(self.changed_evidence_refs):
            raise ValueError("Changed evidence references must be unique")
        return self


class RiskTriggerEvent(StrictRecord, frozen=True):
    event_id: Identifier
    event_type: RiskEventType
    entity_id: Identifier
    entity_revision: SourceRevision
    event_time: UtcTimestamp
    effective_time: UtcTimestamp
    payload: RiskTriggerPayload
    correlation_id: Identifier
    idempotency_key: Identifier

    @field_validator("event_time", "effective_time", mode="before")
    @classmethod
    def require_timestamp(cls, value):
        return _require_utc_timestamp(value)

    @field_serializer("event_time", "effective_time", when_used="json")
    def serialize_source_time(self, value: datetime) -> str:
        return _serialize_utc_timestamp(value)

    def canonical_content(self) -> str:
        content = self.model_dump(mode="json", include={
            "event_type", "entity_id", "entity_revision", "event_time", "effective_time", "payload",
        })
        content["payload"]["changed_evidence_refs"] = sorted(
            content["payload"]["changed_evidence_refs"],
            key=lambda item: (item["kind"], item["source_id"], item["record_id"], item["record_revision"]),
        )
        return json.dumps(content, sort_keys=True, separators=(",", ":"))


class RiskCaseSummary(StrictRecord, frozen=True):
    case_id: Identifier
    case_revision: SourceRevision
    enrollment_evidence_revision: SourceRevision
    policy_version: Identifier
    attendance_status: ConditionStatus
    grades_status: ConditionStatus
    qualifies: bool
    reason_codes: list[RiskReasonCode]
    evidence_fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    reused_case_revision: bool
    origin_event_id: Identifier


class CanonicalEventReceipt(StrictRecord, frozen=True):
    event_id: Identifier
    event_type: TriggerEventType
    entity_id: Identifier
    entity_revision: SourceRevision
    correlation_id: Identifier
    received_at: UtcTimestamp
    disposition: Literal["RESERVED", "SUPERSEDED", "NO_DISPATCH"]
    task_id: Identifier | None = None
    thread_id: Identifier | None = None

    @model_validator(mode="after")
    def validate_dispatch_scope(self) -> Self:
        if self.disposition == "RESERVED":
            if self.task_id is None or self.thread_id is None:
                raise ValueError("A reserved receipt requires task and thread IDs")
        elif self.disposition == "SUPERSEDED":
            if self.task_id is not None or self.thread_id is not None:
                raise ValueError("A superseded receipt cannot have task or thread IDs")
        elif (self.task_id is None) != (self.thread_id is None):
            raise ValueError("Task and thread IDs must both be present or both absent")
        return self


class InternalDispatchReservation(StrictRecord, frozen=True):
    event_id: Identifier
    dispatch_id: Identifier
    task_id: Identifier
    thread_id: Identifier
    correlation_id: Identifier
    owner_attempt_id: Identifier
