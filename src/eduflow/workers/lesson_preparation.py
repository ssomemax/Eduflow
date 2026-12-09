"""Persisted lesson planning with bounded steps and one explicit replan."""
from contextlib import closing
import re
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
QUALITY_RETRY_LIMIT = 1
_REASON_CODES = ("REPEATED_UNEXCUSED_ABSENCE", "DECLINING_GRADES")
# Visible self-correction left in the material, e.g. "(wait, $3*10=30 ... let us use ...)". Code such as
# cv.wait(m) or "a condition-variable wait" does not match.
_RESIDUE = re.compile(
    r"\(\s*wait\b|(?:^|[.;:!?]\s+)wait\s*[,!]|\blet us (?:use|redo|recompute|instead|fix)\b|\bhmm\b",
    re.IGNORECASE,
)
_SALUTATION = re.compile(r"\bDear (?:parent|guardian|student|family)\b", re.IGNORECASE)
_QUALITY_INSTRUCTION = (
    "Your previous answer for this step was rejected by a deterministic readability check. Rewrite the whole "
    "step as final material and fix every listed problem. Keep the same step_id and plan_revision."
)


class LessonDraftQualityError(SemanticOutputError):
    """Readers would see working notes, raw citation keys or record identifiers in the drafted text."""

    def __init__(self, problems: list[str], *fields: str):
        super().__init__("Lesson draft contains unreviewable text", *fields)
        self.problems = problems
_CITATION_REQUIREMENTS = (
    "Use exact citation_catalog keys in evidence_refs. "
    "Use teaching entries for teaching materials and cite relevant pinned risk entries for risk claims."
)
_RISK_GUIDANCE = (
    "When risk_context is active, use the intervention step or, if none is assigned, the final step. "
    "In that step's content, write a Learning support: section with a concrete classroom action "
    "the teacher can take and explain how it addresses all pinned risk reason codes. "
    "Ground risk claims in cited risk: entries (never recalculate risk rules) and ground teaching "
    "details in cited teaching materials. In the same step, also fill the separate "
    "intervention_message_draft with a concise, teacher-reviewable message without claiming delivery. "
    "Put the family-facing message only in intervention_message_draft, never in content. In that message describe "
    "records in plain words (for example, three missed sessions) and never write record IDs, citation keys or "
    "reason codes. "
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
    "Mention days, times, locations or other scheduling details only if explicitly supported by the supplied "
    "context. Otherwise omit those details and leave scheduling to the reviewer. "
    "If that evidence is unavailable, return recoverable_failure with "
    "failure_code='INSUFFICIENT_EVIDENCE' and explicit missing-evidence issues; "
    "use this code only for requested factual claims requiring evidence unavailable from the supplied inputs. "
    "Use failure_code=null for ordinary prospective drafting, explicitly fictional examples, "
    "and other recoverable planning problems; "
    "never fabricate attainment counts or observed results. "
    "Write only finished material: never leave self-corrections, scratch work or notes to yourself in content. "
    "Cite sources only through evidence_refs; never write citation_catalog keys inside content. "
    "Keep each step concise (under 200 words), match step_id and plan_revision exactly, "
    "set issues=[] and failure_code=null whenever status='succeeded', and cite only exact "
    "keys from citation_catalog in evidence_refs. "
    "Return succeeded only after producing the requested material."
)
_PREPARATION_PLAN_REQUIREMENTS = (
    "Every lesson plan must cover concept explanation with a worked demonstration, "
    "independent student practice, and a separate formative assessment aligned with the lesson objectives. "
    "In each step's expected_output name the specific material that step will deliver. Assign each teaching "
    "section to exactly one step and place practice and assessment after the concepts they use. "
    "For a compact two-step plan, teach and demonstrate first, then deliver distinct practice and assessment "
    "sections in the second step. If only one step is available, include all three sections in that step. "
    "Keep all three parts in any revised plan, including parts already covered by retained steps."
)
_PREPARATION_WRITING_REQUIREMENTS = (
    "Write only the sections assigned to the current step by its description and expected_output. "
    "If practice or assessment belongs to another step, omit it here. Do not repeat sections in completed_results. "
    "Start each section on its own line. Immediately after Practice:, Assessment:, or Exit ticket:, "
    "write the complete learner-facing task or question on the same line as the label and colon. "
    "A standalone marker such as [Illustrative] does not count as a task. If an example is invented, "
    "work the fictional framing into the task sentence. Put supporting data on later lines if needed. "
    "Use Worked example: for a completed demonstration. In a Practice: section, give the student a new "
    "objective-aligned problem or task to attempt independently, with the information needed to start. "
    "Leave the solution for the learner to work out. In an Assessment: or Exit ticket: section, ask a "
    "different question that reveals understanding, and give the teacher brief success criteria on a "
    "separate line. Checking the worked example's answer does not assess what the student can do alone. "
    "Practice and assessment must use only concepts already taught in this lesson and supported by the "
    "supplied materials. Use completed_results to check what learners have already been taught. "
    "Invent new example values when helpful, while keeping the concepts grounded in the supplied materials. "
    "Keep the tasks specific to this lesson and the learners' level and available time."
)


def _risk_recipient_guidance(db_path, task_id: str) -> str:
    # The completion ledger pins the approved target before the scheduler starts the lesson.
    row = None
    if str(db_path) != ":memory:":
        with closing(sqlite3.connect(db_path)) as conn:
            row = conn.execute(
                """SELECT json_extract(recipient_json, '$.recipient_kind')
                   FROM admitted_completion_tasks WHERE task_id = ?""",
                (task_id,),
            ).fetchone()
    kind = row[0] if row else None
    if kind == "PARENT":
        return "Address the parent or guardian (Dear parent or guardian,), and refer to the learner in the third person."
    if kind == "STUDENT":
        return "Address the learner directly (Dear student,) in a supportive tone."
    return "Use a neutral greeting and refer to the learner in the third person; the recipient role is unspecified."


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


def _contains_identifier(text: str, identifier: str) -> bool:
    """Whole-identifier match, so a short record ID such as "a" does not match ordinary words."""
    return re.search(r"(?<![\w-])" + re.escape(identifier) + r"(?![\w-])", text) is not None


def _intervention_draft(result: StepResult) -> str | None:
    return result.intervention_message_draft if isinstance(result, _RiskStepResult) else None


def draft_quality_problems(content: str, draft: str | None, citation_catalog) -> list[str]:
    """Return readability problems a teacher or family would see; an empty list means the text is clean."""
    draft = draft or ""  # None means no family message was drafted, which has nothing to check
    problems = []
    for label, text in (("content", content), ("intervention_message_draft", draft)):
        if _RESIDUE.search(text):
            problems.append(f"{label} contains self-correction or working notes; give only the final material")
        if _RISK_CITATION_PREFIX + "risk-case" in text or any(
                key in text for key in citation_catalog if key.startswith(_RISK_CITATION_PREFIX)):
            problems.append(f"{label} contains raw citation keys; cite them only in evidence_refs")
    if _SALUTATION.search(content):
        problems.append("content contains a family-facing message; put it only in intervention_message_draft")
    record_ids = {entry["record_id"] for key, entry in citation_catalog.items() if key.startswith(_RISK_CITATION_PREFIX)}
    if any(_contains_identifier(draft, value) for value in (*record_ids, *_REASON_CODES)):
        problems.append("intervention_message_draft contains record IDs or reason codes; describe them in plain words")
    return problems


def validate_step(
    result: StepResult, plan: LessonPlan, current, citation_catalog, *, allow_risk_message: bool = False,
) -> None:
    _validate_step_identity(result, plan, current)
    if not set(result.evidence_refs) <= citation_catalog.keys():
        raise SemanticOutputError("Step result referenced unavailable lesson evidence", "evidence_refs")
    _validate_step_status(result)
    if not allow_risk_message and _intervention_draft(result) is not None:
        raise SemanticOutputError("Only risk-triggered lesson preparation may draft an intervention message",
                                  "intervention_message_draft")
    problems = (draft_quality_problems(result.content, _intervention_draft(result), citation_catalog)
                if result.status == "succeeded" else [])
    if problems:
        fields = {"content", "intervention_message_draft"}
        raise LessonDraftQualityError(problems, *sorted(f for f in fields if any(p.startswith(f) for p in problems)))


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
        ) + (" " + _PREPARATION_PLAN_REQUIREMENTS if request.operation == "PREPARE" else ""),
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


def _build_step_payload(request, plan, current, citation_catalog, completed, risk_guidance, quality_problems=None) -> dict:
    step_payload = {
        "request": request.model_dump(mode="json"), "plan": plan.model_dump(),
        "step": current.model_dump(),
        "citation_catalog": citation_catalog,
        "citation_requirements": _CITATION_REQUIREMENTS,
        "execution_requirements": _EXECUTION_REQUIREMENTS + (
            " " + _PREPARATION_WRITING_REQUIREMENTS if request.operation == "PREPARE" else ""
        ),
        "completed_results": [
            result.model_dump() for result, _ in completed.values()
        ],
    }
    if risk_guidance is not None:
        step_payload["risk_guidance"] = risk_guidance
    if quality_problems:
        step_payload["quality_correction"] = {"instruction": _QUALITY_INSTRUCTION, "problems": quality_problems}
    return step_payload


async def _execute_lesson_step(
    run, client, request, plan, current, citation_catalog, completed, risk_guidance, *, allow_risk_message: bool,
    quality_problems=None,
) -> tuple[StepResult, str | None]:
    step_payload = _build_step_payload(
        request, plan, current, citation_catalog, completed, risk_guidance, quality_problems,
    )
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
    draft = _intervention_draft(result)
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
    attempts, replans, quality_retries = 0, 0, 0
    quality_problems: list[str] | None = None
    completed: dict[str, tuple[StepResult, str | None]] = {}
    with WorkerSession(
        db_path, "LESSON_PREPARATION", request, run_id, 1 + max_replans + max_step_attempts,
    ) as run:
        if risk_guidance is not None:
            risk_guidance += " " + _risk_recipient_guidance(db_path, run.run_id)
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
                try:
                    plain_step, draft = await _execute_lesson_step(
                        run, client, request, plan, current, citation_catalog, completed, risk_guidance,
                        allow_risk_message=trusted is not None, quality_problems=quality_problems,
                    )
                except LessonDraftQualityError as error:
                    # One bounded re-answer per run, counted against the step-attempt budget; a second
                    # readability failure fails closed like any other invalid output.
                    if quality_retries >= QUALITY_RETRY_LIMIT or attempts >= max_step_attempts:
                        raise
                    quality_retries += 1
                    quality_problems = error.problems
                    run.event("LESSON_QUALITY_RETRY", {"step_id": current.step_id, "attempt": attempts,
                                                       "problems": len(error.problems)})
                    continue
                quality_problems = None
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
