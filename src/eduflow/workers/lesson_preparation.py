"""Persisted lesson planning with bounded steps and one explicit replan."""
import sqlite3
from urllib.parse import quote
from uuid import uuid4

import httpx

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.api.schemas import TokenUsage
from eduflow.orchestration.model_budget import ReviewReason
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
_RISK_GUIDANCE = (
    "Required when risk_context is active: address all pinned risk reason codes in the intervention "
    "recommendation using only cited risk: entries (never recalculate risk rules), and populate a "
    "concise, non-empty, teacher-reviewable intervention_message_draft in at least one step "
    "(typically the intervention/final step) without claiming any message has been delivered. "
    "Report student mastery, completed worksheets or activities, external advising, cohort placement, "
    "or skills gaps only when risk_context explicitly documents the claim. Describe future support as proposed."
)
_EXECUTION_REQUIREMENTS = (
    "Draft the prospective teaching material requested by this step using the supplied context. "
    "Complete each worked example through its result and show a final check or verification against the original problem. "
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
    "Keep each step concise (under 200 words), match step_id and plan_revision exactly, "
    "set issues=[] and failure_code=null whenever status='succeeded', and cite only exact "
    "keys from citation_catalog in evidence_refs. "
    "Return succeeded only after producing the requested material."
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


def _validate_step_identity(result: StepResult, plan: LessonPlan, current) -> None:
    if result.step_id != current.step_id or result.plan_revision != plan.revision:
        fields = ("step_id",) if result.step_id != current.step_id else ("plan_revision",)
        raise SemanticOutputError("Step result has an invalid identity or revision", *fields)


def _validate_step_status(result: StepResult) -> None:
    if result.status == "succeeded" and result.issues:
        raise SemanticOutputError("Successful step contains unresolved issues", "issues")
    if result.status == "recoverable_failure" and not result.issues:
        raise SemanticOutputError("Recoverable failure needs explicit issues", "issues")


def validate_step(
    result: StepResult, plan: LessonPlan, current, citation_catalog, *, allow_risk_message: bool = False,
) -> None:
    _validate_step_identity(result, plan, current)
    if not set(result.evidence_refs) <= citation_catalog.keys():
        raise SemanticOutputError("Step result referenced unavailable lesson evidence", "evidence_refs")
    _validate_step_status(result)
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
            "These IDs illustrate structure only; choose steps for the supplied lesson objectives. "
            "Prefer 2 to 3 concise, non-overlapping steps (at most maximum_steps)."
        ),
        "required_plan_id": previous.plan_id if previous else None,
        "required_revision": previous.revision + 1 if previous else 1,
        "maximum_steps": max_steps,
        "previous_plan": previous.model_dump() if previous else None,
        "completed_results": [result.model_dump() for result, _ in completed.values()],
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


def _resolve_attainment_run_id(run_id: str | None) -> str:
    if run_id is None:
        return str(uuid4())
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a nonblank string")
    return run_id


def _init_attainment_db(db_path) -> None:
    try:
        store.initialize_database(db_path)
    except (sqlite3.Error, OSError):
        raise store.WorkerPersistenceError("Cannot initialize the worker ledger") from None


def _build_attainment_result(run_id: str, count, decision, usage: TokenUsage) -> LessonResult:
    reason = "ATTAINMENT_COUNT_COMPLETE" if count is not None else "INSUFFICIENT_EVIDENCE"
    return LessonResult(
        run_id=run_id,
        kind="attainment_count" if count is not None else "evidence_rejected",
        complete=count is not None,
        needs_teacher_review=True,
        termination_reason=reason,
        plan=None,
        completed_steps=[],
        step_attempts=0,
        replans=0,
        usage=usage,
        attainment_result=count,
        evidence_issues=decision.issues,
    )


def _run_attainment(request, db_path, run_id, authority) -> LessonResult:
    run_id = _resolve_attainment_run_id(run_id)
    usage = TokenUsage(input_tokens=None, output_tokens=None)
    _init_attainment_db(db_path)
    store.start_worker_run(db_path, run_id, "LESSON_PREPARATION", request.model_dump(mode="json"))
    try:
        decision = check_evidence(request, _require_authority(authority))
        verified = decision.verified
        count = None
        if verified is not None:
            query = request.attainment_query
            assert query is not None  # Required by the attainment request schema.
            count = count_met(query, verified)
        result = _build_attainment_result(run_id, count, decision, usage)
    except Exception as error:
        reason = "EVIDENCE_AUTHORITY_FAILED" if isinstance(error, EvidenceAuthorityError) else "WORKER_FAILED"
        store.finish_worker_run(db_path, run_id, "FAILED", reason, usage.model_dump(), None)
        raise
    store.finish_worker_run(
        db_path, run_id, "SUCCEEDED" if result.complete else "INCOMPLETE",
        result.termination_reason, usage.model_dump(), result.model_dump(mode="json"),
    )
    return result


def _prepare_lesson_context(
    request: LessonRequest, evidence_authority: EvidenceAuthority | None,
) -> tuple[LessonRequest, RiskPreparationContext | None, dict[str, dict[str, str | int]], str | None]:
    trusted = None
    if request.risk_context is not None:
        trusted = validate_risk_context(request, _require_authority(evidence_authority))
        request = request.model_copy(update={"risk_context": trusted})
    citation_catalog = _build_citation_catalog(request.context, trusted)
    risk_guidance = _RISK_GUIDANCE if trusted is not None else None
    return request, trusted, citation_catalog, risk_guidance


def _next_pending_step(plan: LessonPlan, completed: dict):
    return next(step for step in plan.steps if step.step_id not in completed)


def _plan_signature(plan: LessonPlan) -> tuple:
    positions = {step.step_id: index for index, step in enumerate(plan.steps)}
    return tuple(
        (" ".join(step.description.split()), " ".join(step.expected_output.split()),
         tuple(sorted(positions[dependency] for dependency in step.dependencies)))
        for step in plan.steps
    )


def _build_step_payload(request, plan, current, citation_catalog, completed, risk_guidance) -> dict:
    step_payload = {
        "request": request.model_dump(mode="json"), "plan": plan.model_dump(),
        "step": current.model_dump(),
        "citation_catalog": citation_catalog,
        "citation_requirements": _CITATION_REQUIREMENTS,
        "execution_requirements": _EXECUTION_REQUIREMENTS,
        "completed_results": [
            result.model_dump() for result, _ in completed.values()
        ],
    }
    if risk_guidance is not None:
        step_payload["risk_guidance"] = risk_guidance
    return step_payload


async def _execute_lesson_step(
    run, client, request, plan, current, citation_catalog, completed, risk_guidance, *, allow_risk_message: bool,
) -> tuple[StepResult, str | None]:
    step_payload = _build_step_payload(request, plan, current, citation_catalog, completed, risk_guidance)
    step_schema = _RiskStepResult if allow_risk_message else StepResult
    result = await run.call(client, "lesson step", step_schema, step_payload)
    try:
        validate_step(
            result, plan, current, citation_catalog, allow_risk_message=allow_risk_message,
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
    return plain_step, draft


def _next_failure_reason(
    plain_step: StepResult, attempts: int, max_step_attempts: int, replans: int, max_replans: int,
) -> str | None:
    if plain_step.failure_code == "INSUFFICIENT_EVIDENCE":
        return "INSUFFICIENT_EVIDENCE"
    if attempts >= max_step_attempts:
        return "MAX_STEP_ATTEMPTS_REACHED"
    if replans >= max_replans:
        return "MAX_REPLANS_REACHED"
    return None


def _select_intervention_draft(
    ordered_steps: list[tuple[StepResult, str | None]], *, complete: bool, has_risk: bool,
) -> str | None:
    if not complete or not has_risk:
        return None
    return next((draft for _, draft in reversed(ordered_steps) if draft is not None), None)


def _finalize_lesson_outcome(
    run, plan, completed, *, trusted, attempts: int, replans: int, reason: str,
) -> LessonResult:
    complete = len(completed) == len(plan.steps)
    ordered_steps = [completed[step.step_id] for step in plan.steps if step.step_id in completed]
    intervention_draft = _select_intervention_draft(
        ordered_steps, complete=complete, has_risk=trusted is not None,
    )
    outcome = LessonResult(
        run_id=run.run_id, complete=complete, needs_teacher_review=not complete,
        termination_reason=reason, plan=plan,
        completed_steps=[result for result, _ in ordered_steps],
        step_attempts=attempts, replans=replans, usage=run.usage,
        intervention_message_draft=intervention_draft,
    )
    run.finish("SUCCEEDED" if complete else "INCOMPLETE", reason, outcome)
    return outcome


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
    request, trusted, citation_catalog, risk_guidance = _prepare_lesson_context(request, evidence_authority)
    attempts, replans = 0, 0
    completed: dict[str, tuple[StepResult, str | None]] = {}
    with WorkerSession(
        db_path, "LESSON_PREPARATION", request, run_id, 1 + max_replans + max_step_attempts,
    ) as run:
        async with httpx.AsyncClient(timeout=run.timeout) as client:
            plan = await propose_plan(run, client, request, max_plan_steps, None, completed, [], citation_catalog)
            reason = "COMPLETE"
            while len(completed) < len(plan.steps):
                if attempts >= max_step_attempts:
                    reason = "MAX_STEP_ATTEMPTS_REACHED"
                    break
                current = _next_pending_step(plan, completed)
                run.event("STEP_RUNNING", {
                    "step_id": current.step_id, "revision": plan.revision, "attempt": attempts + 1,
                })
                attempts += 1
                plain_step, draft = await _execute_lesson_step(
                    run, client, request, plan, current, citation_catalog, completed, risk_guidance,
                    allow_risk_message=trusted is not None,
                )
                run.event("STEP_RESULT", {"attempt": attempts, "result": plain_step.model_dump()})
                if plain_step.status == "succeeded":
                    completed[current.step_id] = (plain_step, draft)
                    continue
                failure_reason = _next_failure_reason(plain_step, attempts, max_step_attempts, replans, max_replans)
                if failure_reason is not None:
                    reason = failure_reason
                    break
                revised = await propose_plan(
                    run, client, request, max_plan_steps, plan, completed, plain_step.issues, citation_catalog,
                )
                replans += 1
                if _plan_signature(plan) == _plan_signature(revised):
                    reason = ReviewReason.NON_PROGRESS.value
                    run.event("REPLAN_REJECTED", {
                        "from_revision": plan.revision, "to_revision": revised.revision, "reason": reason,
                    })
                    break
                completed = preserve_completed(plan, revised, completed)
                run.event("REPLAN_APPLIED", {
                    "from_revision": plan.revision, "to_revision": revised.revision,
                    "preserved_step_ids": list(completed),
                })
                plan = revised
        return _finalize_lesson_outcome(
            run, plan, completed, trusted=trusted, attempts=attempts, replans=replans, reason=reason,
        )
