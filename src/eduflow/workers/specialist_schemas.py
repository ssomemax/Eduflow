"""Strict D7 specialist inputs, intermediate results, and advisory outputs."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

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


class EvaluationResult(StrictRecord):
    passed: bool
    issues: list[Text]
    evidence_refs: list[Text] = Field(min_length=1)
    suggested_corrections: list[Text]
    reflection_summary: Text = Field(max_length=1000)


class GradingOutcome(StrictRecord):
    run_id: Text
    status: Literal["proposed", "review_required", "incomplete"]
    termination_reason: Text
    result: GradingResult | None
    usage: TokenUsage


class LessonRequest(StrictRecord):
    course_id: Text
    objectives: list[Text] = Field(min_length=1)
    audience: Text
    learning_level: Text
    duration_minutes: int = Field(gt=0)
    context_version: Text
    context: dict[Text, Text]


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
    plan: LessonPlan
    completed_steps: list[StepResult]
    step_attempts: int = Field(ge=0)
    replans: int = Field(ge=0)
    usage: TokenUsage
