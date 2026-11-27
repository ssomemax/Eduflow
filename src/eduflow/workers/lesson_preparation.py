"""Persisted lesson planning with bounded steps and one explicit replan."""
import sqlite3
from urllib.parse import quote
from uuid import uuid4

import httpx

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.api.schemas import TokenUsage
from eduflow.storage import sqlite_store as store
from .evidence_gate import EvidenceAuthority, EvidenceAuthorityError, check_evidence, count_met, validate_risk_context
from .rejection_metadata import SemanticOutputError
from .specialist_runtime import WorkerSession, bounded_integer
from .specialist_schemas import (
    LessonPlan, LessonRequest, LessonResult, RiskEvidenceRef, RiskPreparationContext, StepResult, Text,
)


class _RiskStepResult(StepResult):
    intervention_message_draft: Text | None = None


_RISK_CITATION_PREFIX = "risk:"
_CITATION_REQUIREMENTS = (
    "Use exact citation_catalog keys in evidence_refs. "
    "Use teaching entries for teaching materials and cite relevant pinned risk entries for risk claims."
)


def _risk_citation_token(context: RiskPreparationContext, ref: RiskEvidenceRef) -> str:
    parts = (context.case_id, context.case_revision, ref.kind, ref.record_id, ref.record_revision)
    return _RISK_CITATION_PREFIX + ":".join(quote(str(part), safe="") for part in parts)


def _build_citation_catalog(
    teaching_context: dict[str, str], verified_risk: RiskPreparationContext | None,
) -> dict[str, dict[str, str | int]]:
    if any(key.startswith(_RISK_CITATION_PREFIX) for key in teaching_context):
        raise ValueError("Teaching context uses the reserved risk citation namespace")
    catalog = {key: {"kind": "teaching", "source_id": key} for key in sorted(teaching_context)}
    if verified_risk is not None:
        for ref in verified_risk.evidence_refs:
            token = _risk_citation_token(verified_risk, ref)
            catalog[token] = {
                **ref.model_dump(),
                "case_id": verified_risk.case_id,
                "case_revision": verified_risk.case_revision,
            }
    return catalog


def validate_plan(plan: LessonPlan, max_steps: int, previous: LessonPlan | None) -> None:
    expected_revision = previous.revision + 1 if previous else 1
    if len(plan.steps) > max_steps or plan.revision != expected_revision:
        fields = ("steps",) if len(plan.steps) > max_steps else ("revision",)
        raise SemanticOutputError("Lesson plan has an invalid size or revision", *fields)
    if previous is not None and plan.plan_id != previous.plan_id:
        raise SemanticOutputError("Replan must retain the plan identity", "plan_id")


def preserve_completed(previous: LessonPlan, revised: LessonPlan, completed: dict) -> dict:
    old = {step.step_id: step for step in previous.steps}
    retained = {}
    for step in revised.steps:
        if (
            step.step_id in completed
            and old.get(step.step_id) == step
            and set(step.dependencies) <= set(retained)
        ):
            retained[step.step_id] = completed[step.step_id]
    return retained


def validate_step(
    result: StepResult, plan: LessonPlan, current, citation_catalog, *, allow_risk_message: bool = False,
) -> None:
    if result.step_id != current.step_id or result.plan_revision != plan.revision:
        fields = ("step_id",) if result.step_id != current.step_id else ("plan_revision",)
        raise SemanticOutputError("Step result has an invalid identity or revision", *fields)
    if not set(result.evidence_refs) <= citation_catalog.keys():
        raise SemanticOutputError("Step result referenced unavailable lesson evidence", "evidence_refs")
    if result.status == "succeeded" and result.issues:
        raise SemanticOutputError("Successful step contains unresolved issues", "issues")
    if result.status == "recoverable_failure" and not result.issues:
        raise SemanticOutputError("Recoverable failure needs explicit issues", "issues")
    if not allow_risk_message and getattr(result, "intervention_message_draft", None) is not None:
        raise SemanticOutputError("Only risk-triggered lesson preparation may draft an intervention message",
                                  "intervention_message_draft")


async def propose_plan(run, client, request, max_steps, previous, completed, issues, citation_catalog):
    plan = await run.call(client, "lesson plan", LessonPlan, {
        "request": request.model_dump(mode="json"),
        "citation_catalog": citation_catalog,
        "citation_requirements": _CITATION_REQUIREMENTS,
        "planning_requirements": (
            "Assign every step a non-empty, non-whitespace, unique step_id "
            "(for example S1 and S2). Use an empty dependencies list [] for root steps. "
            "Every dependency reference must be a non-empty, non-whitespace ID "
            "of an existing earlier step in the steps list. "
            "No self-dependencies, forward dependencies, or unknown references are allowed. "
            "For example, S1 can have dependencies [] and S2 can have dependencies [\"S1\"]. "
            "These IDs illustrate structure only; choose steps for the supplied lesson objectives."
        ),
        "required_plan_id": previous.plan_id if previous else None,
        "required_revision": previous.revision + 1 if previous else 1,
        "maximum_steps": max_steps,
        "previous_plan": previous.model_dump() if previous else None,
        "completed_results": [value.model_dump() for value in completed.values()],
        "corrections": issues,
    })
    try:
        validate_plan(plan, max_steps, previous)
    except InvalidModelResponseError as error:
        run.reject_output("semantic", LessonPlan, error=error)
        raise
    store.save_worker_plan(run.db_path, run.run_id, plan.revision, plan.model_dump())
    return plan


def _require_authority(authority: EvidenceAuthority | None) -> EvidenceAuthority:
    if authority is None:
        raise EvidenceAuthorityError("Lesson evidence authority is not configured")
    return authority


def _run_attainment(request, db_path, run_id, authority) -> LessonResult:
    if run_id is None:
        run_id = str(uuid4())
    elif not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a nonblank string")
    usage = TokenUsage(input_tokens=None, output_tokens=None)
    try:
        store.initialize_database(db_path)
    except (sqlite3.Error, OSError):
        raise store.WorkerPersistenceError("Cannot initialize the worker ledger") from None
    store.start_worker_run(db_path, run_id, "LESSON_PREPARATION", request.model_dump(mode="json"))
    try:
        decision = check_evidence(request, _require_authority(authority))
        verified = decision.verified
        count = None
        if verified is not None:
            query = request.attainment_query
            assert query is not None  # Required by the attainment request schema.
            count = count_met(query, verified)
        reason = "ATTAINMENT_COUNT_COMPLETE" if count is not None else "INSUFFICIENT_EVIDENCE"
        result = LessonResult(
            run_id=run_id, kind="attainment_count" if count is not None else "evidence_rejected",
            complete=count is not None, needs_teacher_review=True, termination_reason=reason,
            plan=None, completed_steps=[], step_attempts=0, replans=0, usage=usage,
            attainment_result=count, evidence_issues=decision.issues,
        )
    except Exception as error:
        reason = "EVIDENCE_AUTHORITY_FAILED" if isinstance(error, EvidenceAuthorityError) else "WORKER_FAILED"
        store.finish_worker_run(db_path, run_id, "FAILED", reason, usage.model_dump(), None)
        raise
    store.finish_worker_run(
        db_path, run_id, "SUCCEEDED" if result.complete else "INCOMPLETE",
        result.termination_reason, usage.model_dump(), result.model_dump(mode="json"),
    )
    return result


async def run_lesson(
    request: LessonRequest, *, db_path, max_plan_steps: int = 4,
    max_replans: int = 1, max_step_attempts: int = 6, run_id: str | None = None,
    evidence_authority: EvidenceAuthority | None = None,
) -> LessonResult:
    bounded_integer(max_plan_steps, "max_plan_steps", 4)
    bounded_integer(max_replans, "max_replans", 1, minimum=0)
    bounded_integer(max_step_attempts, "max_step_attempts", 6)
    request = LessonRequest.model_validate(request)
    if request.operation == "ATTAINMENT_COUNT":
        return _run_attainment(request, db_path, run_id, evidence_authority)
    trusted = None
    if request.risk_context is not None:
        trusted = validate_risk_context(request, _require_authority(evidence_authority))
        request = request.model_copy(update={"risk_context": trusted})
    citation_catalog = _build_citation_catalog(request.context, trusted)
    attempts, replans = 0, 0
    completed = {}
    risk_drafts: dict[str, str] = {}
    with WorkerSession(
        db_path, "LESSON_PREPARATION", request, run_id, 1 + max_replans + max_step_attempts,
    ) as run:
        async with httpx.AsyncClient(timeout=run.timeout) as client:
            plan = await propose_plan(run, client, request, max_plan_steps, None, completed, [], citation_catalog)
            reason = "COMPLETE"
            risk_guidance = (
                "Address all pinned risk reason codes in the intervention recommendation using only cited risk: "
                "entries; do not recalculate risk rules. Optionally populate intervention_message_draft when "
                "proposing an intervention message for teacher review."
                if trusted is not None
                else None
            )
            while len(completed) < len(plan.steps):
                if attempts >= max_step_attempts:
                    reason = "MAX_STEP_ATTEMPTS_REACHED"
                    break
                current = next(step for step in plan.steps if step.step_id not in completed)
                run.event("STEP_RUNNING", {
                    "step_id": current.step_id, "revision": plan.revision, "attempt": attempts + 1,
                })
                attempts += 1
                step_payload = {
                    "request": request.model_dump(mode="json"), "plan": plan.model_dump(),
                    "step": current.model_dump(),
                    "citation_catalog": citation_catalog,
                    "citation_requirements": _CITATION_REQUIREMENTS,
                    "execution_requirements": (
                        "Draft the prospective teaching material requested by this step using the supplied context. "
                        "Treat learning outcomes as intended goals, not proof of completed learning. "
                        "Do not require student responses or activity logs merely to draft instructional material. "
                        "An empty completed_results list is valid for a root step. "
                        "Clearly label invented examples as fictional or illustrative; never present them as actual student data. "
                        "For factual claims about actual student performance or past events, require supplied supporting evidence. "
                        "If that evidence is unavailable, return recoverable_failure with "
                        "failure_code='INSUFFICIENT_EVIDENCE' and explicit missing-evidence issues; "
                        "use this code only for requested factual claims requiring evidence unavailable from the supplied inputs. "
                        "Use failure_code=null for ordinary prospective drafting, explicitly fictional examples, "
                        "and other recoverable planning problems; "
                        "never fabricate attainment counts or observed results. "
                        "Return succeeded only after producing the requested material."
                    ),
                    "completed_results": [
                        value.model_dump() for value in completed.values()
                    ],
                }
                if risk_guidance is not None:
                    step_payload["risk_guidance"] = risk_guidance
                step_schema = _RiskStepResult if trusted is not None else StepResult
                result = await run.call(client, "lesson step", step_schema, step_payload)
                try:
                    validate_step(
                        result, plan, current, citation_catalog, allow_risk_message=trusted is not None,
                    )
                except InvalidModelResponseError as error:
                    run.reject_output("semantic", step_schema, {
                        "status": result.status, "failure_code": result.failure_code,
                    }, error)
                    raise
                draft = getattr(result, "intervention_message_draft", None)
                plain_step = (
                    StepResult.model_validate(result.model_dump(exclude={"intervention_message_draft"}))
                    if isinstance(result, _RiskStepResult)
                    else result
                )
                run.event("STEP_RESULT", {"attempt": attempts, "result": plain_step.model_dump()})
                if plain_step.status == "succeeded":
                    completed[current.step_id] = plain_step
                    if draft is not None:
                        risk_drafts[current.step_id] = draft
                    continue
                if plain_step.failure_code == "INSUFFICIENT_EVIDENCE":
                    reason = "INSUFFICIENT_EVIDENCE"
                    break
                if attempts >= max_step_attempts:
                    reason = "MAX_STEP_ATTEMPTS_REACHED"
                    break
                if replans >= max_replans:
                    reason = "MAX_REPLANS_REACHED"
                    break
                revised = await propose_plan(
                    run, client, request, max_plan_steps, plan, completed, plain_step.issues, citation_catalog,
                )
                completed = preserve_completed(plan, revised, completed)
                run.event("REPLAN_APPLIED", {
                    "from_revision": plan.revision, "to_revision": revised.revision,
                    "preserved_step_ids": list(completed),
                })
                replans += 1
                plan = revised
        complete = len(completed) == len(plan.steps)
        ordered_steps = [completed[step.step_id] for step in plan.steps if step.step_id in completed]
        kept_drafts = [risk_drafts[step.step_id] for step in ordered_steps if step.step_id in risk_drafts]
        intervention_draft = kept_drafts[-1] if complete and trusted is not None and kept_drafts else None
        outcome = LessonResult(
            run_id=run.run_id, complete=complete, needs_teacher_review=not complete,
            termination_reason=reason, plan=plan,
            completed_steps=ordered_steps,
            step_attempts=attempts, replans=replans, usage=run.usage,
            intervention_message_draft=intervention_draft,
        )
        run.finish("SUCCEEDED" if complete else "INCOMPLETE", reason, outcome)
        return outcome
