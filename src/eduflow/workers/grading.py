"""Bounded grading drafts and evaluations. Outputs are advisory proposals."""
from decimal import Decimal

import httpx

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.orchestration.model_budget import ReviewReason

from .grading_judge import (
    DeductionMismatchError, deduction_mismatches, evaluation_issues, judge_input, judge_schema,
)
from .specialist_runtime import WorkerSession, bounded_integer
from .specialist_schemas import (
    CriterionJudgment, EvaluationResult, GradingDraft, GradingOutcome, GradingRequest,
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


_DRAFT_INSTRUCTION = (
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
)


def _normalize_text(text: str) -> str:
    return " ".join(text.split())


def _draft_signature(draft: GradingResult) -> tuple:
    assessments = sorted(
        (item.criterion_id, item.score, tuple(sorted(set(item.evidence_refs))), _normalize_text(item.explanation))
        for item in draft.rubric_assessments
    )
    return tuple(assessments), _normalize_text(draft.feedback_draft), tuple(sorted(map(_normalize_text, draft.uncertainty)))


def _judgment_signature(item: CriterionJudgment) -> tuple:
    deductions = sorted(
        (deduction.rubric_anchor, deduction.points, deduction.evidence.kind, tuple(sorted(deduction.evidence.refs)))
        for deduction in item.deductions
    )
    return item.criterion_id, item.score, item.evidence.kind, tuple(sorted(item.evidence.refs)), tuple(deductions)


def _rejection_signature(evaluation: EvaluationResult, corrections: list[str]) -> tuple:
    judgments = tuple(sorted(_judgment_signature(item) for item in evaluation.criterion_judgments))
    return evaluation.passed, judgments, tuple(sorted({_normalize_text(issue) for issue in corrections}))


async def _request_draft(run, client, request, attempt, latest, corrections) -> GradingDraft:
    draft = await run.call(client, "grading draft", GradingDraft, {
        "request": request.model_dump(mode="json"), "attempt": attempt,
        "corrections": corrections,
        "previous_valid_draft": latest.model_dump() if latest is not None else None,
        "instruction": _DRAFT_INSTRUCTION,
    })
    run.event("GRADING_DRAFT", {"attempt": attempt, "draft": draft.model_dump()})
    return draft


ARITHMETIC_RETRY_LIMIT = 1


async def _judge_draft(
    run: WorkerSession, client: httpx.AsyncClient, request: GradingRequest,
    draft: GradingResult, attempt: int, response_schema: dict, retry_state: dict[str, int],
) -> tuple[EvaluationResult, list[str]]:
    correction = None
    while True:
        evaluation = await run.call(
            client, "grading evaluation", EvaluationResult, judge_input(request, draft, correction),
            response_schema=response_schema,
        )
        try:
            corrections = evaluation_issues(evaluation, request, draft)
            break
        except InvalidModelResponseError as error:
            run.reject_output("semantic", EvaluationResult, error=error)
            # One bounded self-correction per run, only for deduction arithmetic. The re-answer goes through
            # the same deterministic validation; a second failure (of any kind) fails closed.
            mismatches = deduction_mismatches(evaluation, request) if isinstance(error, DeductionMismatchError) else []
            if not mismatches or retry_state["arithmetic"] >= ARITHMETIC_RETRY_LIMIT:
                raise
            retry_state["arithmetic"] += 1
            correction = mismatches
            run.event("EVALUATION_ARITHMETIC_RETRY", {"attempt": attempt, "criteria": mismatches})
    run.event("EVALUATION", {"attempt": attempt, "evaluation": evaluation.model_dump()})
    return evaluation, corrections + evaluation.suggested_corrections


def _grading_outcome(
    run: WorkerSession, reason: ReviewReason | str, latest: GradingResult | None,
) -> GradingOutcome:
    if reason == "EVALUATION_PASSED":
        status = "proposed"
    else:
        status = "review_required" if latest is not None else "incomplete"
    outcome = GradingOutcome(
        run_id=run.run_id, status=status, termination_reason=reason, result=latest, usage=run.usage,
    )
    run.finish("SUCCEEDED" if status == "proposed" else "INCOMPLETE", outcome.termination_reason, outcome)
    return outcome


async def run_grading(
    request: GradingRequest, *, db_path, max_attempts: int = 3, run_id: str | None = None,
) -> GradingOutcome:
    bounded_integer(max_attempts, "max_attempts", 3)
    request = GradingRequest.model_validate(request)
    latest = None
    corrections: list[str] = []
    rejected: set[tuple] = set()
    response_schema = judge_schema(request)
    retry_state = {"arithmetic": 0}
    call_limit = max_attempts * 2 + ARITHMETIC_RETRY_LIMIT
    with WorkerSession(db_path, "ASSIGNMENT_GRADING", request, run_id, call_limit) as run:
        async with httpx.AsyncClient(timeout=run.timeout) as client:
            for attempt in range(1, max_attempts + 1):
                draft = await _request_draft(run, client, request, attempt, latest, corrections)
                try:
                    latest = validate_grading_draft(draft, request)
                except RuleViolation as error:
                    corrections = [str(error)]
                    run.event("RULE_FAILURE", {"attempt": attempt, "issues": corrections})
                    continue
                evaluation, corrections = await _judge_draft(
                    run, client, request, latest, attempt, response_schema, retry_state,
                )
                if not corrections:
                    return _grading_outcome(run, "EVALUATION_PASSED", latest)
                run.event("REFLECTION", {
                    "attempt": attempt, "summary": evaluation.reflection_summary, "issues": corrections,
                })
                signature = (_draft_signature(latest), _rejection_signature(evaluation, corrections))
                if signature in rejected:
                    return _grading_outcome(run, ReviewReason.NON_PROGRESS, latest)
                rejected.add(signature)
        return _grading_outcome(run, ReviewReason.MAX_ATTEMPTS_REACHED, latest)
