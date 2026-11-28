"""Bounded grading drafts and evaluations. Outputs are advisory proposals."""
from decimal import Decimal

import httpx

from eduflow.api.model_client import InvalidModelResponseError
from .specialist_runtime import WorkerSession, bounded_integer
from .specialist_schemas import (
    EvaluationResult, GradingDraft, GradingOutcome, GradingRequest,
    GradingResult, RuleViolation,
)


def validate_grading_draft(draft: GradingDraft, request: GradingRequest) -> GradingResult:
    if (draft.submission_id, draft.submission_revision, draft.rubric_id, draft.rubric_version) != (
        request.submission_id, request.submission_revision, request.rubric.rubric_id,
        request.rubric.version,
    ):
        raise RuleViolation("Draft must reference the supplied submission and rubric versions")
    criteria = {criterion.criterion_id: criterion for criterion in request.rubric.criteria}
    ids = [score.criterion_id for score in draft.rubric_assessments]
    if len(ids) != len(set(ids)) or set(ids) != set(criteria):
        raise RuleViolation("Every rubric criterion must appear exactly once")
    for score in draft.rubric_assessments:
        if not 0 <= score.score <= criteria[score.criterion_id].maximum:
            raise RuleViolation("Criterion score is outside the supplied rubric bounds")
        if not set(score.evidence_refs) <= set(request.submission_evidence):
            raise RuleViolation("Evidence references must belong to the supplied submission")
    return GradingResult(
        **{**draft.model_dump(), "needs_teacher_review": True},
        proposed_score=float(sum(Decimal(str(score.score)) for score in draft.rubric_assessments)),
        maximum_score=float(sum(Decimal(str(criterion.maximum)) for criterion in criteria.values())),
    )


def evaluation_issues(evaluation: EvaluationResult, request: GradingRequest) -> list[str]:
    if not set(evaluation.evidence_refs) <= set(request.submission_evidence):
        raise InvalidModelResponseError("Evaluator referenced unavailable submission evidence")
    issues = list(evaluation.issues)
    if evaluation.passed and (evaluation.issues or evaluation.suggested_corrections):
        issues.append("Evaluator approval contradicts its unresolved issues or corrections")
    if not evaluation.passed and not issues:
        issues.append("Evaluator did not approve the draft")
    return issues


async def run_grading(
    request: GradingRequest, *, db_path, max_attempts: int = 3, run_id: str | None = None,
) -> GradingOutcome:
    bounded_integer(max_attempts, "max_attempts", 3)
    request = GradingRequest.model_validate(request)
    latest = None
    corrections = []
    with WorkerSession(db_path, "ASSIGNMENT_GRADING", request, run_id, max_attempts * 2) as run:
        async with httpx.AsyncClient(timeout=run.timeout) as client:
            for attempt in range(1, max_attempts + 1):
                draft = await run.call(client, "grading draft", GradingDraft, {
                    "request": request.model_dump(mode="json"), "attempt": attempt,
                    "corrections": corrections,
                    "previous_valid_draft": latest.model_dump() if latest is not None else None,
                    "instruction": (
                        "Assess every rubric criterion strictly from submission_evidence, cite exact evidence keys, "
                        "set needs_teacher_review=true, and keep uncertainty empty unless genuine scoring ambiguity exists. "
                        "If corrections is non-empty, revise the affected explanations, scores, or feedback_draft to address "
                        "those issues rather than repeating previous_valid_draft unchanged."
                    ),
                })
                run.event("GRADING_DRAFT", {"attempt": attempt, "draft": draft.model_dump()})
                try:
                    candidate = validate_grading_draft(draft, request)
                except RuleViolation as error:
                    corrections = [str(error)]
                    run.event("RULE_FAILURE", {"attempt": attempt, "issues": corrections})
                    continue
                latest = candidate
                evaluation = await run.call(client, "grading evaluation", EvaluationResult, {
                    "request": request.model_dump(mode="json"), "draft": latest.model_dump(),
                    "instruction": (
                        "Verify that each criterion score, explanation, and feedback_draft is factually supported by the "
                        "supplied submission_evidence and aligns with the rubric. Deterministic score rules and schema checks "
                        "have already run. Read the full feedback_draft carefully before claiming an omission. "
                        "Set passed=true with empty issues=[] and suggested_corrections=[] whenever the scores, cited evidence, "
                        "and feedback are accurate and rubric-aligned; reject (passed=false) only for factual errors, "
                        "unsupported or contradicted scores, or rubric misalignment—not minor wording preferences."
                    ),
                })
                run.event("EVALUATION", {"attempt": attempt, "evaluation": evaluation.model_dump()})
                corrections = evaluation_issues(evaluation, request)
                if evaluation.passed and not corrections:
                    outcome = GradingOutcome(
                        run_id=run.run_id, status="proposed", termination_reason="EVALUATION_PASSED",
                        result=latest, usage=run.usage,
                    )
                    run.finish("SUCCEEDED", outcome.termination_reason, outcome)
                    return outcome
                corrections += evaluation.suggested_corrections
                run.event("REFLECTION", {
                    "attempt": attempt, "summary": evaluation.reflection_summary,
                    "issues": corrections,
                })
        outcome = GradingOutcome(
            run_id=run.run_id, status="review_required" if latest is not None else "incomplete",
            termination_reason="MAX_ATTEMPTS_REACHED", result=latest, usage=run.usage,
        )
        run.finish("INCOMPLETE", outcome.termination_reason, outcome)
        return outcome
