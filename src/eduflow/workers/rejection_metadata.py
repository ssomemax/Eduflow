"""Bounded audit metadata for invalid specialist output."""
from itertools import islice
from typing import Literal

from pydantic import BaseModel, ValidationError

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.api.schemas import TokenUsage


class SemanticOutputError(InvalidModelResponseError):
    def __init__(self, message: str, *fields: str):
        super().__init__(message)
        self.fields = fields


_FIELD_PATHS = {
    "LessonPlan": frozenset({
        "plan_id", "revision", "steps", "steps.*", "steps.*.step_id",
        "steps.*.description", "steps.*.expected_output", "steps.*.dependencies",
        "steps.*.dependencies.*",
    }),
    "StepResult": frozenset({
        "step_id", "plan_revision", "status", "content", "evidence_refs",
        "evidence_refs.*", "issues", "issues.*", "failure_code",
    }),
    "_RiskStepResult": frozenset({
        "step_id", "plan_revision", "status", "content", "evidence_refs",
        "evidence_refs.*", "issues", "issues.*", "failure_code",
        "intervention_message_draft",
    }),
    "GradingDraft": frozenset({
        "submission_id", "submission_revision", "rubric_id", "rubric_version",
        "rubric_assessments", "rubric_assessments.*", "rubric_assessments.*.criterion_id",
        "rubric_assessments.*.score", "rubric_assessments.*.evidence_refs",
        "rubric_assessments.*.evidence_refs.*", "rubric_assessments.*.explanation",
        "feedback_draft", "uncertainty", "uncertainty.*", "needs_teacher_review",
    }),
    "EvaluationResult": frozenset({
        "passed", "issues", "issues.*", "evidence_refs", "evidence_refs.*",
        "suggested_corrections", "suggested_corrections.*", "reflection_summary",
    }),
}


def _field_paths(schema: type[BaseModel], error: BaseException | None) -> list[str]:
    allowed = _FIELD_PATHS.get(schema.__name__, frozenset())
    if isinstance(error, ValidationError):
        locations = (item["loc"] for item in error.errors(
            include_url=False, include_context=False, include_input=False,
        ))
    elif isinstance(error, SemanticOutputError):
        locations = ((field,) for field in error.fields)
    else:
        return []

    paths = []
    for loc in islice(locations, 16):
        if len(loc) > 4 or any(type(part) is not int and (
            type(part) is not str or len(part) > 48
        ) for part in loc):
            path = "<unknown>"
        else:
            normalized = ".".join("*" if type(part) is int else part for part in loc)
            path = normalized if normalized in allowed else "<unknown>"
        if path not in paths:
            paths.append(path)
    return paths


def build_rejection_metadata(
    *, run_id: str, call_number: int, schema_version: str,
    stage: Literal["parse", "schema", "semantic"], error_code: str,
    schema: type[BaseModel], payload: object, usage: TokenUsage,
    error: BaseException | None = None,
) -> dict[str, object]:
    """Return only bounded fields that are safe to retain in the Worker ledger."""
    metadata = {
        "run_id": run_id if len(run_id) <= 128 and run_id.isascii() and run_id.isprintable() else "<masked>",
        "call_number": call_number,
        "schema_version": schema_version if schema_version == "d8.1-v1" else "<unknown>",
        "stage": stage if stage in ("parse", "schema", "semantic") else "<unknown>",
        "error_code": "INVALID_MODEL_OUTPUT",
        "field_paths": _field_paths(schema, error),
        "usage": {
            key: value if value is not None and value.bit_length() <= 64 else None
            for key, value in usage.model_dump().items()
        },
    }
    if schema.__name__ in ("StepResult", "_RiskStepResult") and type(payload) is dict:
        for key, allowed in (
            ("status", ("succeeded", "recoverable_failure")),
            ("failure_code", ("INSUFFICIENT_EVIDENCE", None)),
        ):
            if key in payload:
                value = payload[key]
                metadata[key] = value if (value is None or type(value) is str) and value in allowed else "<unknown>"
    return metadata
