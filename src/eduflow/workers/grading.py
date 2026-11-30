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
                        "Score every rubric criterion strictly against submission_evidence using the rubric's "
                        "explicit requirements and point deduction conditions. Treat supplied submission_evidence "
                        "lines as the student's actual work product (do not penalize brevity solely for concise "
                        "format when stated requirements are satisfied, and do not award full marks when any "
                        "required element, calculation, edge case, citation, or justification is missing, partial, "
                        "or incorrect). Apply proportional deductions strictly as specified in each criterion, "
                        "cite exact submission_evidence keys, ensure each score is within [0, maximum], include "
                        "every criterion once, set needs_teacher_review=true, and keep uncertainty empty unless "
                        "genuine ambiguity exists. If corrections is non-empty, revise the affected scores, "
                        "explanations, or feedback_draft to address those issues rather than repeating "
                        "previous_valid_draft unchanged."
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
                        "Verify that each criterion score, deduction, explanation, and feedback_draft accurately "
                        "reflects submission_evidence and the rubric's explicit deduction conditions. Deterministic "
                        "score bounds and schema checks have already run. Flag both unwarranted full credit "
                        "(when a rubric requirement or detail is missing or wrong) and unwarranted harsh/zero "
                        "scores (when supplied evidence clearly satisfies part or all of the criterion). Read "
                        "the full feedback_draft carefully before claiming an omission. Set passed=true with "
                        "issues=[] and suggested_corrections=[] whenever criterion deductions, arithmetic, cited "
                        "evidence, and feedback align fairly with the rubric; reject (passed=false) only for "
                        "scoring/rubric misalignment, factual errors, or unsupported claims."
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
