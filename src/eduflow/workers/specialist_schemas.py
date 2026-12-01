"""Strict D7 specialist inputs, intermediate results, and advisory outputs."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, InstanceOf, StringConstraints, field_validator, model_validator

from eduflow.api.schemas import TokenUsage

Text = Annotated[str, StringConstraints(strict=True, min_length=1, pattern=r"\S")]
Number = Annotated[float, Field(allow_inf_nan=False)]


class StrictRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class RuleViolation(ValueError):
    """A structurally valid draft violates supplied domain rules."""


class RubricCriterion(StrictRecord):
    criterion_id: Text
    description: Text
    maximum: Annotated[Number, Field(gt=0)]


class Rubric(StrictRecord):
    rubric_id: Text
    version: Text
    course_id: Text
    assignment_id: Text
    criteria: list[RubricCriterion] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_criteria(self):
        ids = [criterion.criterion_id for criterion in self.criteria]
        if len(ids) != len(set(ids)):
            raise ValueError("Rubric criterion IDs must be unique")
        return self


class GradingRequest(StrictRecord):
    student_id: Text
    course_id: Text
    assignment_id: Text
    submission_id: Text
    submission_revision: int = Field(ge=1)
    submission_evidence: dict[Text, Text] = Field(min_length=1)
    rubric: Rubric

    @model_validator(mode="after")
    def matching_rubric(self):
        if (self.course_id, self.assignment_id) != (self.rubric.course_id, self.rubric.assignment_id):
            raise ValueError("Rubric must belong to the course and assignment")
        return self


class CriterionScore(StrictRecord):
    criterion_id: Text
    score: Number
    evidence_refs: list[Text] = Field(min_length=1)
    explanation: Text


class GradingDraft(StrictRecord):
    submission_id: Text
    submission_revision: int = Field(ge=1)
    rubric_id: Text
    rubric_version: Text
    rubric_assessments: list[CriterionScore] = Field(min_length=1)
    feedback_draft: Text
    uncertainty: list[Text]
    needs_teacher_review: bool


class GradingResult(GradingDraft):
    proposed_score: Annotated[Number, Field(ge=0)]
    maximum_score: Annotated[Number, Field(gt=0)]


class JudgeEvidence(StrictRecord):
    kind: Literal["observed", "absence"]
    refs: list[Text] = Field(min_length=1)


class JudgeDeduction(StrictRecord):
    rubric_anchor: Text
    points: Annotated[Number, Field(ge=0)]
    evidence: JudgeEvidence


class CriterionJudgment(StrictRecord):
    criterion_id: Text
    score: Annotated[Number, Field(ge=0)]
    evidence: JudgeEvidence
    deductions: list[JudgeDeduction]


class EvaluationResult(StrictRecord):
    passed: bool
    issues: list[Text]
    evidence_refs: list[Text] = Field(min_length=1)
    suggested_corrections: list[Text]
    reflection_summary: Text = Field(max_length=1000)
    criterion_judgments: list[CriterionJudgment] = Field(min_length=1)


class GradingOutcome(StrictRecord):
    run_id: Text
    status: Literal["proposed", "review_required", "incomplete"]
    termination_reason: Text
    result: GradingResult | None
    usage: TokenUsage


# D8.1 interface scaffolding only. Cross-field validators are student-owned.
LessonOperation = Literal["PREPARE", "FICTIONAL_EXAMPLES", "ATTAINMENT_COUNT"]
Revision = Annotated[int, Field(strict=True, ge=1)]


class AssessmentScope(StrictRecord):
    course_id: Text
    assessment_id: Text
    criterion_id: Text
    criterion_version: Text
    cohort_id: Text

    def scope_key(self) -> tuple[str, str, str, str]:
        return self.course_id, self.assessment_id, self.criterion_id, self.cohort_id


class AttainmentQuery(AssessmentScope):
    metric: Literal["COUNT_MET"]
    cohort_revision: Revision
    expected_student_ids: list[Text] = Field(min_length=1, max_length=100)
    snapshot_id: Text
    snapshot_revision: Revision

    @field_validator("expected_student_ids")
    @classmethod
    def unique_members(cls, ids):
        if len(set(ids)) != len(ids):
            raise ValueError("Expected cohort members must be unique")
        return ids


class AssessmentRecord(AssessmentScope):
    record_id: Text
    record_revision: Revision
    student_id: Text
    outcome: Literal["MET", "NOT_MET", "UNASSESSED"]


class EvidenceSnapshot(AssessmentScope):
    snapshot_id: Text
    snapshot_revision: Revision
    cohort_revision: Revision
    records: list[AssessmentRecord] = Field(max_length=100)

    @field_validator("records")
    @classmethod
    def unique_records(cls, records):
        if len({r.record_id for r in records}) != len(records):
            raise ValueError("Record IDs must be unique")
        if len({r.student_id for r in records}) != len(records):
            raise ValueError("Student IDs must be unique within a snapshot")
        return records


class RiskEvidenceRef(StrictRecord):
    kind: Literal["attendance", "grade"]
    record_id: Text
    record_revision: Revision
    source_id: Text


class RiskPreparationContext(StrictRecord):
    case_id: Text
    case_revision: Revision
    student_id: Text
    course_id: Text
    origin_event_id: Text
    enrollment_evidence_revision: Revision
    policy_version: Text
    cutoff_at: AwareDatetime
    reason_codes: list[Literal["REPEATED_UNEXCUSED_ABSENCE", "DECLINING_GRADES"]] = Field(min_length=1, max_length=2)
    evidence_refs: list[RiskEvidenceRef] = Field(min_length=1, max_length=100)
    evidence_summary: Text

    @field_validator("cutoff_at")
    @classmethod
    def require_utc(cls, cutoff):
        if cutoff.utcoffset() != timedelta(0):
            raise ValueError("Risk cutoff must be UTC")
        return cutoff

    @model_validator(mode="after")
    def unique_risk_evidence(self):
        if len(set(self.reason_codes)) != len(self.reason_codes):
            raise ValueError("Risk reasons must be unique")
        keys = {(ref.kind, ref.record_id) for ref in self.evidence_refs}
        sources = {(ref.kind, ref.source_id) for ref in self.evidence_refs}
        if len(keys) != len(self.evidence_refs) or len(sources) != len(self.evidence_refs):
            raise ValueError("Risk evidence records and sources must be unique")
        return self


class AssessmentRecordRef(StrictRecord):
    record_id: Text
    record_revision: Revision
    student_id: Text


class AttainmentCountResult(StrictRecord):
    query: AttainmentQuery
    met_count: int = Field(ge=0, le=100)
    cohort_size: int = Field(ge=1, le=100)
    met_student_ids: list[Text] = Field(max_length=100)
    supporting_records: list[AssessmentRecordRef] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_count_support(self):
        expected = set(self.query.expected_student_ids)
        met = set(self.met_student_ids)
        if self.cohort_size != len(expected) or not met <= expected:
            raise ValueError("Count must use the expected cohort")
        if self.met_count != len(met) or len(met) != len(self.met_student_ids):
            raise ValueError("Count must equal the number of unique MET students")
        refs = self.supporting_records
        if len(refs) != len(expected) or {r.student_id for r in refs} != expected:
            raise ValueError("Supporting records must cover the expected cohort exactly")
        if len({r.record_id for r in refs}) != len(refs):
            raise ValueError("Supporting record IDs must be unique")
        return self


class EvidenceIssue(StrictRecord):
    code: Literal[
        "MISSING_SNAPSHOT", "MISSING_RECORD", "UNASSESSED_RECORD",
        "MISSING_AUTHORITY_RECORD", "SCOPE_MISMATCH", "COHORT_MISMATCH",
        "COHORT_REVISION_MISMATCH", "CRITERION_VERSION_MISMATCH",
        "STALE_SNAPSHOT", "STALE_RECORD", "RECORD_CONTENT_MISMATCH",
    ]
    refs: list[Text] = Field(max_length=100)


class CanonicalAssessment(StrictRecord):
    scope: AssessmentScope
    cohort_revision: Revision
    expected_student_ids: list[Text] = Field(min_length=1, max_length=100)
    snapshot: EvidenceSnapshot

    @model_validator(mode="after")
    def validate_canonical_snapshot(self):
        members = set(self.expected_student_ids)
        if len(members) != len(self.expected_student_ids):
            raise ValueError("Canonical cohort members must be unique")
        snapshot = self.snapshot
        if snapshot.cohort_revision != self.cohort_revision:
            raise ValueError("Canonical cohort and snapshot revisions disagree")
        for item in [snapshot, *snapshot.records]:
            if item.scope_key() != self.scope.scope_key() or item.criterion_version != self.scope.criterion_version:
                raise ValueError("Canonical assessment scope is inconsistent")
        if not {r.student_id for r in snapshot.records} <= members:
            raise ValueError("Canonical assessment contains records outside its cohort")
        return self


@dataclass(frozen=True)
class _VerifiedAssessment:
    """Internal receipt created by the gate, with no shared mutable records."""

    _query_json: str
    _assessment_json: str

    @property
    def snapshot(self) -> EvidenceSnapshot:
        return CanonicalAssessment.model_validate_json(self._assessment_json).snapshot


class EvidenceDecision(StrictRecord):
    verified: InstanceOf[_VerifiedAssessment] | None = None
    issues: list[EvidenceIssue] = Field(default_factory=list, max_length=100)

    @field_validator("verified", mode="before")
    @classmethod
    def require_internal_receipt(cls, value):
        if value is not None and not isinstance(value, _VerifiedAssessment):
            raise ValueError("Verified evidence must come from the in-process gate")
        return value

    @model_validator(mode="after")
    def validate_decision(self):
        if (self.verified is not None) == bool(self.issues):
            raise ValueError("Supply verified evidence or evidence issues exclusively")
        return self


class LessonRequest(StrictRecord):
    operation: LessonOperation
    course_id: Text
    objectives: list[Text] = Field(min_length=1)
    audience: Text
    learning_level: Text
    duration_minutes: int = Field(gt=0)
    context_version: Text
    context: dict[Text, Text]
    attainment_query: AttainmentQuery | None = None
    evidence_snapshot: EvidenceSnapshot | None = None
    risk_context: RiskPreparationContext | None = None

    @model_validator(mode="after")
    def validate_operation(self):
        if self.operation == "ATTAINMENT_COUNT":
            if self.attainment_query is None or self.risk_context is not None:
                raise ValueError("Attainment counting requires a query and excludes risk context")
        elif self.attainment_query is not None or self.evidence_snapshot is not None:
            raise ValueError("Assessment evidence is only allowed for attainment counting")
        if self.risk_context is not None and self.operation != "PREPARE":
            raise ValueError("Risk context requires lesson preparation")
        return self


class PlanStep(StrictRecord):
    step_id: Text
    description: Text
    expected_output: Text
    dependencies: list[Text]


class LessonPlan(StrictRecord):
    plan_id: Text
    revision: int = Field(ge=1)
    steps: list[PlanStep] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def ordered_unique_steps(self):
        seen = set()
        for step in self.steps:
            if step.step_id in seen or len(step.dependencies) != len(set(step.dependencies)):
                raise ValueError("Step identities and dependencies must be unique")
            if not set(step.dependencies) <= seen:
                raise ValueError("Dependencies must identify earlier plan steps")
            seen.add(step.step_id)
        return self


class StepResult(StrictRecord):
    step_id: Text
    plan_revision: int = Field(ge=1)
    status: Literal["succeeded", "recoverable_failure"]
    content: Text
    evidence_refs: list[Text]
    issues: list[Text]
    failure_code: Literal["INSUFFICIENT_EVIDENCE"] | None = None

    @model_validator(mode="after")
    def consistent_failure_code(self):
        if self.status == "succeeded" and self.failure_code is not None:
            raise ValueError("Successful steps cannot have a failure code")
        return self


class LessonResult(StrictRecord):
    run_id: Text
    complete: bool
    needs_teacher_review: bool
    termination_reason: Text
    kind: Literal["preparation", "attainment_count", "evidence_rejected"] = "preparation"
    plan: LessonPlan | None
    completed_steps: list[StepResult]
    step_attempts: int = Field(ge=0)
    replans: int = Field(ge=0)
    usage: TokenUsage
    attainment_result: AttainmentCountResult | None = None
    evidence_issues: list[EvidenceIssue] = Field(default_factory=list, max_length=100)
    intervention_message_draft: Text | None = None

    @model_validator(mode="after")
    def validate_kind(self):
        if self.kind == "preparation":
            if self.plan is None or self.attainment_result is not None or self.evidence_issues:
                raise ValueError("Preparation requires a plan without count or gate issues")
            step_ids = {step.step_id for step in self.plan.steps}
            completed_ids = {step.step_id for step in self.completed_steps}
            if (
                len(completed_ids) != len(self.completed_steps)
                or not completed_ids <= step_ids
                or any(s.status != "succeeded" or s.plan_revision > self.plan.revision for s in self.completed_steps)
                or self.complete != (completed_ids == step_ids)
            ):
                raise ValueError("Preparation completion must match successful plan steps")
            return self

        if (
            self.plan is not None or self.completed_steps or self.step_attempts or self.replans
            or not self.needs_teacher_review
            or self.intervention_message_draft is not None
            or (self.usage.input_tokens, self.usage.output_tokens) != (None, None)
        ):
            raise ValueError("Evidence outcomes require review and have no plan or model work")
        if self.kind == "attainment_count":
            if not self.complete or self.attainment_result is None or self.evidence_issues:
                raise ValueError("Completed counting requires a count and no evidence issues")
        elif (
            self.complete or self.attainment_result is not None or not self.evidence_issues
            or self.termination_reason != "INSUFFICIENT_EVIDENCE"
        ):
            raise ValueError("Evidence rejection requires incomplete status and explicit evidence issues")
        return self
