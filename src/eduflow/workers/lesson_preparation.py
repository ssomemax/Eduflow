"""Persisted lesson planning with bounded steps and one explicit replan."""
import httpx

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.storage import sqlite_store as store
from .specialist_runtime import WorkerSession, bounded_integer
from .specialist_schemas import LessonPlan, LessonRequest, LessonResult, StepResult


def validate_plan(plan: LessonPlan, max_steps: int, previous: LessonPlan | None) -> None:
    expected_revision = previous.revision + 1 if previous else 1
    if len(plan.steps) > max_steps or plan.revision != expected_revision:
        raise InvalidModelResponseError("Lesson plan has an invalid size or revision")
    if previous is not None and plan.plan_id != previous.plan_id:
        raise InvalidModelResponseError("Replan must retain the plan identity")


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


def validate_step(result: StepResult, plan: LessonPlan, current, request: LessonRequest) -> None:
    if result.step_id != current.step_id or result.plan_revision != plan.revision:
        raise InvalidModelResponseError("Step result has an invalid identity or revision")
    if not set(result.evidence_refs) <= set(request.context):
        raise InvalidModelResponseError("Step result referenced unavailable teaching evidence")
    if result.status == "succeeded" and result.issues:
        raise InvalidModelResponseError("Successful step contains unresolved issues")
    if result.status == "recoverable_failure" and not result.issues:
        raise InvalidModelResponseError("Recoverable failure needs explicit issues")


async def propose_plan(run, client, request, max_steps, previous, completed, issues):
    plan = await run.call(client, "lesson plan", LessonPlan, {
        "request": request.model_dump(mode="json"),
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
    validate_plan(plan, max_steps, previous)
    store.save_worker_plan(run.db_path, run.run_id, plan.revision, plan.model_dump())
    return plan


async def run_lesson(
    request: LessonRequest, *, db_path, max_plan_steps: int = 4,
    max_replans: int = 1, max_step_attempts: int = 6, run_id: str | None = None,
) -> LessonResult:
    bounded_integer(max_plan_steps, "max_plan_steps", 4)
    bounded_integer(max_replans, "max_replans", 1, minimum=0)
    bounded_integer(max_step_attempts, "max_step_attempts", 6)
    request = LessonRequest.model_validate(request)
    attempts, replans = 0, 0
    completed = {}
    with WorkerSession(
        db_path, "LESSON_PREPARATION", request, run_id, 1 + max_replans + max_step_attempts,
    ) as run:
        async with httpx.AsyncClient(timeout=run.timeout) as client:
            plan = await propose_plan(run, client, request, max_plan_steps, None, completed, [])
            reason = "COMPLETE"
            while len(completed) < len(plan.steps):
                if attempts >= max_step_attempts:
                    reason = "MAX_STEP_ATTEMPTS_REACHED"
                    break
                current = next(step for step in plan.steps if step.step_id not in completed)
                run.event("STEP_RUNNING", {
                    "step_id": current.step_id, "revision": plan.revision, "attempt": attempts + 1,
                })
                attempts += 1
                result = await run.call(client, "lesson step", StepResult, {
                    "request": request.model_dump(mode="json"), "plan": plan.model_dump(),
                    "step": current.model_dump(),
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
                })
                validate_step(result, plan, current, request)
                run.event("STEP_RESULT", {"attempt": attempts, "result": result.model_dump()})
                if result.status == "succeeded":
                    completed[current.step_id] = result
                    continue
                if result.failure_code == "INSUFFICIENT_EVIDENCE":
                    reason = "INSUFFICIENT_EVIDENCE"
                    break
                if attempts >= max_step_attempts:
                    reason = "MAX_STEP_ATTEMPTS_REACHED"
                    break
                if replans >= max_replans:
                    reason = "MAX_REPLANS_REACHED"
                    break
                revised = await propose_plan(
                    run, client, request, max_plan_steps, plan, completed, result.issues,
                )
                completed = preserve_completed(plan, revised, completed)
                run.event("REPLAN_APPLIED", {
                    "from_revision": plan.revision, "to_revision": revised.revision,
                    "preserved_step_ids": list(completed),
                })
                replans += 1
                plan = revised
        complete = len(completed) == len(plan.steps)
        outcome = LessonResult(
            run_id=run.run_id, complete=complete, needs_teacher_review=not complete,
            termination_reason=reason, plan=plan,
            completed_steps=[completed[step.step_id] for step in plan.steps if step.step_id in completed],
            step_attempts=attempts, replans=replans, usage=run.usage,
        )
        run.finish("SUCCEEDED" if complete else "INCOMPLETE", reason, outcome)
        return outcome
