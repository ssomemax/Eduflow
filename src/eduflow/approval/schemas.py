"""P1 approval records and public teacher decision input."""
from datetime import timedelta
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator


Identifier = Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"\S")]
Content = Annotated[str, StringConstraints(min_length=1, max_length=20_000, pattern=r"\S")]
Revision = Annotated[int, Field(ge=1)]
Score = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Maximum = Annotated[float, Field(gt=0, allow_inf_nan=False)]
ActionType = Literal["CHANGE_RECORDED_GRADE", "RELEASE_MESSAGE"]
ApprovalStatus = Literal["PENDING_APPROVAL", "APPROVED", "EXECUTED", "REJECTED"]


def _require_utc(value):
    if value.utcoffset() != timedelta(0):
        raise ValueError("Timestamp must be UTC")
    return value


UtcTimestamp = Annotated[AwareDatetime, AfterValidator(_require_utc)]


class ApprovalRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class GradeTarget(ApprovalRecord):
    student_id: Identifier
    course_id: Identifier
    assignment_id: Identifier


class MessageTarget(ApprovalRecord):
    student_id: Identifier
    course_id: Identifier
    recipient_id: Identifier
    recipient_kind: Literal["STUDENT", "PARENT"]


class GradePayload(ApprovalRecord):
    proposed_score: Score
    maximum_score: Maximum

    @model_validator(mode="after")
    def validate_score(self):
        if self.proposed_score > self.maximum_score:
            raise ValueError("Proposed score exceeds its maximum")
        return self


class MessagePayload(ApprovalRecord):
    body: Content


class SubmissionVersion(ApprovalRecord):
    submission_id: Identifier
    submission_revision: Revision
    rubric_id: Identifier
    rubric_version: Identifier


class GradePreconditions(SubmissionVersion):
    kind: Literal["grade"]
    expected_grade_revision: Revision | None


class FeedbackPreconditions(SubmissionVersion):
    kind: Literal["grading_feedback"]


class RiskMessagePreconditions(ApprovalRecord):
    kind: Literal["risk_intervention"]
    case_id: Identifier
    case_revision: Revision
    evidence_fingerprint: Identifier
    policy_version: Identifier


class LessonMessagePreconditions(ApprovalRecord):
    kind: Literal["lesson_message"]
    draft_id: Identifier
    draft_revision: Revision


Preconditions = Annotated[
    GradePreconditions | FeedbackPreconditions | RiskMessagePreconditions | LessonMessagePreconditions,
    Field(discriminator="kind"),
]


class ProposedAction(ApprovalRecord):
    action_id: Identifier
    correlation_id: Identifier
    origin_type: Literal["TASK"]
    origin_id: Identifier
    proposal_key: Identifier
    action_type: ActionType
    target: GradeTarget | MessageTarget
    payload: GradePayload | MessagePayload
    preconditions: Preconditions
    reason: Content

    @model_validator(mode="after")
    def validate_action_shape(self):
        if self.action_type == "CHANGE_RECORDED_GRADE":
            if not (isinstance(self.target, GradeTarget) and isinstance(self.payload, GradePayload)
                    and isinstance(self.preconditions, GradePreconditions)):
                raise ValueError("Grade action requires grade target, payload and preconditions")
        elif not (isinstance(self.target, MessageTarget) and isinstance(self.payload, MessagePayload)
                  and not isinstance(self.preconditions, GradePreconditions)):
            raise ValueError("Message action requires message target, payload and preconditions")
        return self


class ApprovalRequest(ApprovalRecord):
    approval_id: Identifier
    action_id: Identifier
    correlation_id: Identifier
    thread_id: Identifier
    created_at: UtcTimestamp
    status: ApprovalStatus
    proposal: ProposedAction
    decision_id: Identifier | None = None
    executed_at: UtcTimestamp | None = None

    @model_validator(mode="after")
    def validate_review(self):
        if (self.action_id, self.correlation_id) != (self.proposal.action_id, self.proposal.correlation_id):
            raise ValueError("Approval does not match its immutable proposal")
        if (self.decision_id is None) != (self.status == "PENDING_APPROVAL"):
            raise ValueError("Only pending approval may lack a decision")
        if (self.executed_at is not None) != (self.status == "EXECUTED"):
            raise ValueError("Execution time is required only for executed approvals")
        if self.executed_at is not None and self.executed_at < self.created_at:
            raise ValueError("Execution cannot precede approval creation")
        return self


class DecisionInput(ApprovalRecord):
    approval_id: Identifier
    action_id: Identifier
    idempotency_key: Identifier
    decision: Literal["APPROVE", "REJECT"]
    reason: Content | None = None
    comment: Content | None = None

    @model_validator(mode="after")
    def validate_rejection(self):
        if self.decision == "REJECT" and self.reason is None:
            raise ValueError("Rejection requires a reason")
        return self


class ApprovalDecision(DecisionInput):
    decision_id: Identifier
    correlation_id: Identifier
    reviewer_id: Identifier
    decided_at: UtcTimestamp


class ReplaceFeedbackInput(ApprovalRecord):
    """Body-only edit. Reviewer, recipient and scope come from trusted records."""

    original_approval_id: Identifier
    original_action_id: Identifier
    edited_body: Content
    idempotency_key: Identifier


class GradeEffect(ApprovalRecord):
    action_type: Literal["CHANGE_RECORDED_GRADE"]
    grade_revision: Revision


class MessageEffect(ApprovalRecord):
    action_type: Literal["RELEASE_MESSAGE"]
    delivery_id: Identifier


class ExecutionReceipt(ApprovalRecord):
    action_id: Identifier
    approval_id: Identifier
    decision_id: Identifier
    correlation_id: Identifier
    executed_at: UtcTimestamp
    effect: Annotated[GradeEffect | MessageEffect, Field(discriminator="action_type")]
