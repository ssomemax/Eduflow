"""Criterion-level judge requests and deterministic evidence and arithmetic checks."""

from fractions import Fraction
import re

from eduflow.api.model_client import InvalidModelResponseError

from .specialist_schemas import (
    CriterionJudgment, EvaluationResult, GradingRequest, GradingResult, JudgeEvidence, RubricCriterion,
)


_JUDGE_INSTRUCTION = (
    "Independently score every criterion once using only this submission and rubric. "
    "For each criterion give your score and exact evidence keys. Use an empty deductions list for full credit. "
    "An explicit zero-point annotation is allowed only for full credit. For reduced credit, record every deduction "
    "with positive points, an exact distinct phrase from the criterion description, and supporting evidence. "
    "The maximum minus the sum of deductions must equal your score, including for a zero score. "
    "For missing work use kind=absence with one or more relevant checked keys from evidence_catalog. "
    "Use kind=observed and the relevant keys for present work. "
    "Reject unsupported claims, scoring errors, and mismatched feedback. Read the entire draft "
    "before claiming an omission. Set passed=true only when all scores, evidence, explanations, "
    "and feedback match, and leave issues and suggested_corrections empty when approving."
)


_ARITHMETIC_INSTRUCTION = (
    "Your previous evaluation failed a deterministic arithmetic check: for each listed criterion the "
    "deduction points did not sum to maximum minus score. Re-evaluate the whole draft and return a complete "
    "evaluation in which every criterion's deductions sum exactly to its maximum minus its score."
)


class DeductionMismatchError(InvalidModelResponseError):
    """The evaluator's deductions do not add up to the criterion maximum minus its score."""


def judge_input(
    request: GradingRequest, draft: GradingResult, arithmetic_correction: list[dict] | None = None,
) -> dict:
    payload = {
        "request": request.model_dump(mode="json"),
        "draft": draft.model_dump(),
        "evidence_catalog": sorted(request.submission_evidence),
        "instruction": _JUDGE_INSTRUCTION,
    }
    if arithmetic_correction:
        payload["arithmetic_correction"] = {
            "instruction": _ARITHMETIC_INSTRUCTION, "criteria": arithmetic_correction,
        }
    return payload


def deduction_mismatches(evaluation: EvaluationResult, request: GradingRequest) -> list[dict]:
    """Describe every criterion whose deductions do not sum to maximum minus score (feedback only)."""
    criteria = {criterion.criterion_id: criterion for criterion in request.rubric.criteria}
    found = []
    for judgment in evaluation.criterion_judgments:
        criterion = criteria.get(judgment.criterion_id)
        if criterion is None:
            continue
        expected = Fraction(str(criterion.maximum)) - Fraction(str(judgment.score))
        deducted = sum((Fraction(str(item.points)) for item in judgment.deductions), Fraction(0))
        if deducted != expected:
            found.append({
                "criterion_id": judgment.criterion_id, "maximum": criterion.maximum, "score": judgment.score,
                "deducted_points": float(deducted), "required_deduction": float(expected),
            })
    return found


def judge_schema(request: GradingRequest) -> dict:
    schema = EvaluationResult.model_json_schema()
    evidence_keys = sorted(request.submission_evidence)
    criterion_ids = [criterion.criterion_id for criterion in request.rubric.criteria]
    definitions = schema["$defs"]
    definitions["JudgeEvidence"]["properties"]["refs"]["items"]["enum"] = evidence_keys
    definitions["CriterionJudgment"]["properties"]["criterion_id"]["enum"] = criterion_ids
    properties = schema["properties"]
    properties["evidence_refs"]["items"]["enum"] = evidence_keys
    properties["criterion_judgments"].update(minItems=len(criterion_ids), maxItems=len(criterion_ids))
    return schema


def _validate_evidence(evidence: JudgeEvidence, catalog: set[str]) -> None:
    refs = set(evidence.refs)
    if len(refs) != len(evidence.refs) or not refs <= catalog:
        raise InvalidModelResponseError("Evaluator referenced invalid submission evidence")


def _validate_deductions(judgment: CriterionJudgment, criterion: RubricCriterion, catalog: set[str]) -> None:
    anchors: set[str] = set()
    deducted = Fraction(0)
    expected_deduction = Fraction(str(criterion.maximum)) - Fraction(str(judgment.score))
    for deduction in judgment.deductions:
        anchor = deduction.rubric_anchor
        if anchor in anchors or not re.search(rf"(?<!\w){re.escape(anchor)}(?!\w)", criterion.description):
            raise InvalidModelResponseError("Evaluator deduction had an invalid rubric anchor")
        if deduction.points == 0 and expected_deduction != 0:
            raise InvalidModelResponseError("Evaluator zero-point deduction requires full criterion credit")
        anchors.add(anchor)
        _validate_evidence(deduction.evidence, catalog)
        deducted += Fraction(str(deduction.points))
    if deducted != expected_deduction:
        raise DeductionMismatchError("Evaluator deduction points do not match the criterion score")


def _validate_judgments(evaluation: EvaluationResult, request: GradingRequest) -> None:
    criteria = {criterion.criterion_id: criterion for criterion in request.rubric.criteria}
    ids = [item.criterion_id for item in evaluation.criterion_judgments]
    if len(ids) != len(criteria) or set(ids) != criteria.keys():
        raise InvalidModelResponseError("Evaluator must judge every rubric criterion exactly once")
    catalog = set(request.submission_evidence)
    if not set(evaluation.evidence_refs) <= catalog:
        raise InvalidModelResponseError("Evaluator referenced unavailable submission evidence")
    for judgment in evaluation.criterion_judgments:
        _validate_evidence(judgment.evidence, catalog)
        if judgment.score > 0 and judgment.evidence.kind == "absence":
            raise InvalidModelResponseError("Evaluator awarded credit without observed evidence")
        _validate_deductions(judgment, criteria[judgment.criterion_id], catalog)


def evaluation_issues(
    evaluation: EvaluationResult, request: GradingRequest, draft: GradingResult,
) -> list[str]:
    _validate_judgments(evaluation, request)
    issues = list(evaluation.issues)
    if evaluation.passed and (evaluation.issues or evaluation.suggested_corrections):
        issues.append("Evaluator approval contradicts its unresolved issues or corrections")
    if not evaluation.passed and not issues:
        issues.append("Evaluator did not approve the draft")
    scores = {assessment.criterion_id: assessment.score for assessment in draft.rubric_assessments}
    for judgment in evaluation.criterion_judgments:
        if scores[judgment.criterion_id] != judgment.score:
            issues.append(f"Reconcile the draft score with the evaluator for criterion {judgment.criterion_id}.")
    return issues
