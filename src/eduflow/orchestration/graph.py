"""An acyclic LangGraph composition of the three existing EduFlow Workers."""
import asyncio
from pathlib import Path
from uuid import uuid4

import httpx
from langgraph.errors import GraphRecursionError, NodeCancelledError
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.api.schemas import ChatResponse
from eduflow.approval.errors import ApprovalServiceError
from eduflow.router.routing import classify_request, dispatch, route_request
from eduflow.storage.sqlite_store import WorkerPersistenceError
from eduflow.workers import grading, lesson_preparation, qa
from eduflow.workers.evidence_gate import EvidenceAuthority, EvidenceAuthorityError
from eduflow.workers.specialist_schemas import GradingOutcome, LessonResult
from .completion import CompletionService
from .review import ReviewLedger, ReviewResumeContext
from .scheduler import AsyncOrchestrator, CompletionContext
from .scheduler_schemas import TaskSpec
from .schemas import (
    GraphRequest, GraphResponse, GraphState, SafeGraphError, TaskSnapshot, WorkerResult,
)


class GraphExecutionLimitError(RuntimeError):
    """Graph execution exhausted its step budget."""


class GraphIntegrityError(RuntimeError):
    """The graph output cannot be matched to its accepted task snapshots."""


EXPECTED_FAILURES = (
    httpx.RequestError, httpx.HTTPStatusError, InvalidModelResponseError,
    WorkerPersistenceError, qa.ToolExecutionError, qa.RetrievalError,
)


def _failure(error, task):
    if isinstance(error, httpx.TimeoutException):
        status, code, message = "TIMED_OUT", "MODEL_TIMEOUT", "The model request timed out"
    elif isinstance(error, WorkerPersistenceError):
        status, code, message = "FAILED", "PERSISTENCE_FAILED", "Worker audit persistence failed"
    elif isinstance(error, InvalidModelResponseError):
        status, code, message = "FAILED", "INVALID_MODEL_OUTPUT", "The model returned invalid output"
    elif isinstance(error, qa.RetrievalError):
        status, code, message = "FAILED", "RETRIEVAL_FAILED", "Document retrieval failed"
    elif isinstance(error, qa.ToolExecutionError):
        status, code, message = "FAILED", "TOOL_EXECUTION_FAILED", "The course tool failed"
    else:
        status, code, message = "FAILED", "MODEL_SERVICE_FAILED", "The model service failed"
    return _result(task, status=status, error=SafeGraphError(code=code, message=message))


def _result(task, **fields):
    identity = {}
    if task.worker_type == "ASSIGNMENT_GRADING":
        identity = {
            "assignment_id": task.input.assignment_id, "submission_id": task.input.submission_id,
            "submission_revision": task.input.submission_revision,
        }
    return WorkerResult(
        request_id=task.request_id, task_id=task.task_id, worker_type=task.worker_type,
        **identity, **fields,
    )


def _validate_identity(result, task):
    if (result.request_id, result.task_id, result.worker_type) != (
        task.request_id, task.task_id, task.worker_type,
    ):
        raise GraphIntegrityError("Result identity differs from its task")
    if task.worker_type == "ASSIGNMENT_GRADING" and (
        result.assignment_id, result.submission_id, result.submission_revision,
    ) != (task.input.assignment_id, task.input.submission_id, task.input.submission_revision):
        raise GraphIntegrityError("Grading result does not match the accepted submission")


def aggregate_results(state):
    results = [WorkerResult.model_validate(value) for value in state.get("results", [])]
    by_id = {result.task_id: result for result in results}
    tasks = state["tasks"]
    if len(by_id) != len(results) or set(by_id) != {task.task_id for task in tasks}:
        raise GraphIntegrityError("Expected exactly one result for each accepted task")
    ordered = []
    for task in sorted(tasks, key=lambda task: task.position):
        result = by_id[task.task_id]
        _validate_identity(result, task)
        ordered.append(result)
    return {"ordered_results": ordered}


def build_graph(
    *, db_path: str | Path, retrieve=None, router=classify_request,
    evidence_authority: EvidenceAuthority | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    completion: CompletionService | None = None,
    orchestrator: AsyncOrchestrator | None = None,
):
    """Compile reusable topology. All execution state arrives per invocation."""
    database = Path(db_path)
    if completion is not None and (
        checkpointer is None or Path(completion.approvals.db_path).resolve() != database.resolve()
    ):
        raise ValueError("Review requires a checkpointer and the same Worker business ledger")
    if completion is not None:
        if evidence_authority is not None and evidence_authority is not completion.evidence_authority:
            raise ValueError("Worker execution and completion must share the same EvidenceAuthority")
        evidence_authority = completion.evidence_authority
    if orchestrator is not None:
        if str(orchestrator.db_path) != ":memory:" and Path(orchestrator.db_path).resolve() != database.resolve():
            raise ValueError("Graph execution and AsyncOrchestrator must share the same database")
        if completion is not None and orchestrator.completion is not None and orchestrator.completion is not completion:
            raise ValueError("Graph completion and AsyncOrchestrator must share the same CompletionService")
        if orchestrator.completion is None and completion is not None:
            orchestrator.completion = completion
        if orchestrator.evidence_authority is None and evidence_authority is not None:
            orchestrator.evidence_authority = evidence_authority
        if orchestrator.retrieve is None and retrieve is not None:
            orchestrator.retrieve = retrieve

    def router_node(state):
        routed = route_request(state, router)
        if completion is not None:
            routed["tasks"], routed["review_correlation_id"] = completion.bind(
                state["review_thread_id"], routed["tasks"],
            )
        return routed

    def complete_node(state):
        results = []
        scope = {"thread_id": state["review_thread_id"], "correlation_id": state["review_correlation_id"]}
        for result in state["ordered_results"]:
            try:
                result = completion.complete(result, **scope)
            except ApprovalServiceError as error:
                if error.code not in {"INVALID_WORKER_RESULT", "INVALID_PROPOSAL", "STALE_TARGET"}:
                    raise
                # The rejected candidate transaction already rolled back. The
                # application can persist a separate safe terminal failure.
                result = result.model_copy(update={
                    "status": "FAILED", "output": None,
                    "error": SafeGraphError(code="INVALID_WORKER_RESULT",
                                            message="Worker result or proposal was not accepted"),
                })
                result = completion.complete(result, **scope)
            results.append(result)
        return {"ordered_results": results}

    def _resolve_completion_context(state, task: TaskSnapshot) -> CompletionContext | None:
        if completion is None:
            return None
        thread_id = state.get("review_thread_id")
        correlation_id = state.get("review_correlation_id")
        if thread_id is not None and correlation_id is not None:
            return CompletionContext(thread_id=thread_id, correlation_id=correlation_id)
        with completion._read() as conn:
            row = conn.execute(
                "SELECT thread_id, correlation_id FROM admitted_completion_tasks WHERE task_id = ?",
                (task.task_id,),
            ).fetchone()
        if row is None:
            raise ApprovalServiceError("INVALID_TASK_SPEC")
        return CompletionContext(thread_id=row["thread_id"], correlation_id=row["correlation_id"])

    async def _run_via_orchestrator(state, task: TaskSnapshot) -> WorkerResult:
        assert orchestrator is not None
        completion_ctx = _resolve_completion_context(state, task)
        correlation_id = (
            completion_ctx.correlation_id
            if completion_ctx is not None
            else (state.get("review_correlation_id") or task.request_id)
        )
        spec = TaskSpec(
            task_id=task.task_id,
            correlation_id=correlation_id,
            origin_type="REQUEST",
            origin_id=task.task_id,
            worker_type=task.worker_type,
            input=task.input,
            timeout_seconds=orchestrator.config.default_worker_timeout_seconds,
            request_id=task.request_id,
            position=task.position,
        )
        admission = await orchestrator.submit(spec, completion_context=completion_ctx)
        record = await orchestrator.wait_for_task(admission.task_id)
        if record.result is None:
            raise GraphIntegrityError("Scheduled task returned no WorkerResult")
        return record.result

    async def qa_node(state):
        task = state["tasks"][0]
        if orchestrator is not None:
            return {"results": [await _run_via_orchestrator(state, task)]}
        try:
            answer, usage = await qa.run_qa(task.input, retrieve=retrieve)
            output = ChatResponse(result=answer, usage=usage)
            result = _result(task, status="SUCCEEDED", output=output)
        except EXPECTED_FAILURES as error:
            result = _failure(error, task)
        return {"results": [result]}

    async def grading_node(state):
        task = TaskSnapshot.model_validate(state["task"])
        if orchestrator is not None:
            return {"results": [await _run_via_orchestrator(state, task)]}
        try:
            outcome = GradingOutcome.model_validate(await grading.run_grading(
                task.input.model_copy(deep=True), db_path=database, run_id=task.task_id,
            ))
            if outcome.run_id != task.task_id:
                raise GraphIntegrityError("Worker run ID differs from its task ID")
            if outcome.status == "proposed" and outcome.result is None:
                raise GraphIntegrityError("A grading proposal requires a valid result")
            if outcome.result is not None and not outcome.result.needs_teacher_review:
                raise GraphIntegrityError("Grading proposals require teacher review")
            if outcome.result is not None and (
                outcome.result.submission_id, outcome.result.submission_revision,
                outcome.result.rubric_id, outcome.result.rubric_version,
            ) != (
                task.input.submission_id, task.input.submission_revision,
                task.input.rubric.rubric_id, task.input.rubric.version,
            ):
                raise GraphIntegrityError("Worker output does not match the scoped grading input")
            result = _result(
                task, status="SUCCEEDED" if outcome.status == "proposed" else "INCOMPLETE",
                output=outcome,
            )
        except EXPECTED_FAILURES as error:
            result = _failure(error, task)
        return {"results": [result]}

    async def lesson_node(state):
        task = state["tasks"][0]
        if orchestrator is not None:
            return {"results": [await _run_via_orchestrator(state, task)]}
        try:
            outcome = LessonResult.model_validate(await lesson_preparation.run_lesson(
                task.input.model_copy(deep=True), db_path=database, run_id=task.task_id,
                evidence_authority=evidence_authority,
            ))
            if outcome.run_id != task.task_id:
                raise GraphIntegrityError("Worker run ID differs from its task ID")
            result = _result(
                task, status="SUCCEEDED" if outcome.complete else "INCOMPLETE", output=outcome,
            )
        except EvidenceAuthorityError:
            result = _result(task, status="FAILED", error=SafeGraphError(
                code="EVIDENCE_AUTHORITY_FAILED", message="Lesson evidence authority failed",
            ))
        except EXPECTED_FAILURES as error:
            result = _failure(error, task)
        return {"results": [result]}

    def fallback_node(state):
        return {"results": [_result(
            state["tasks"][0], status="CLARIFICATION_REQUIRED",
            clarification=state["route"].reason,
        )]}

    builder = StateGraph(GraphState, context_schema=ReviewResumeContext if completion is not None else None)
    builder.add_node("router", router_node)
    builder.add_node("qa", qa_node)
    builder.add_node("grading", grading_node)
    builder.add_node("lesson", lesson_node)
    builder.add_node("fallback", fallback_node)
    builder.add_node("aggregate", aggregate_results)
    builder.add_edge(START, "router")
    builder.add_conditional_edges("router", dispatch, ["qa", "grading", "lesson", "fallback"])
    for name in ("qa", "grading", "lesson", "fallback"):
        builder.add_edge(name, "aggregate")
    if completion is None:
        builder.add_edge("aggregate", END)
    else:
        review = ReviewLedger(completion)
        builder.add_node("complete", complete_node)
        builder.add_node("pick_review", review.pick)
        builder.add_node("review", review.pause)
        builder.add_edge("aggregate", "complete")
        builder.add_edge("complete", "pick_review")
        builder.add_conditional_edges(
            "pick_review", lambda state: "review" if state["review_subject"] is not None else END,
            ["review", END],
        )
        builder.add_edge("review", "pick_review")
    return builder.compile(checkpointer=checkpointer)


async def invoke_graph(
    graph, request, *, recursion_limit: int = 16, max_concurrency: int = 3,
    thread_id: str | None = None,
):
    """Validate input and run one isolated graph invocation with tracing disabled."""
    request = GraphRequest.model_validate(request).model_copy(deep=True)
    for value, name in ((recursion_limit, "recursion_limit"), (max_concurrency, "max_concurrency")):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    initial = {
        "request": request, "request_id": request.request_id,
        "invocation_id": str(uuid4()), "results": [],
    }
    config = {"recursion_limit": recursion_limit, "max_concurrency": max_concurrency, "callbacks": []}
    if thread_id is not None:
        if not isinstance(thread_id, str) or not thread_id.strip():
            raise ValueError("thread_id must be a nonblank string")
        config["configurable"] = {"thread_id": thread_id}
    elif getattr(graph, "checkpointer", None) is not None:
        raise ValueError("A checkpointed graph requires a thread_id")
    try:
        with tracing_context(enabled=False):
            final = await graph.ainvoke(initial, config=config)
    except NodeCancelledError as error:
        if isinstance(error.__cause__, asyncio.CancelledError):
            raise error.__cause__ from None
        raise
    except GraphRecursionError:
        raise GraphExecutionLimitError("Graph execution reached its recursion limit") from None
    ordered = final.get("ordered_results", [])
    if not ordered:
        raise GraphIntegrityError("Graph execution returned no task results")
    aggregate_results(final)
    statuses = {result.status for result in ordered}
    if statuses == {"CLARIFICATION_REQUIRED"}:
        status = "CLARIFICATION_REQUIRED"
    elif statuses == {"SUCCEEDED"}:
        status = "COMPLETED"
    elif statuses & {"SUCCEEDED", "INCOMPLETE"}:
        status = "PARTIAL"
    else:
        status = "FAILED"
    return GraphResponse(
        request_id=request.request_id, route=final["route"], status=status, results=ordered,
    )
