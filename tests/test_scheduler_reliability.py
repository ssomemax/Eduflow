"""Deterministic D10 reliability & fault-isolation matrix (>= 10 P1 fault scenarios)."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
from threading import Event

import httpx
import pytest

from eduflow.api import model_client
from eduflow.api.model_client import InvalidModelResponseError
from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.approval.schemas import DecisionInput, MessageTarget
from eduflow.approval.service import ApprovalService
from eduflow.orchestration import scheduler
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.scheduler import AsyncOrchestrator, CompletionContext, open_orchestrator
from eduflow.orchestration.scheduler_errors import SchedulerError
from eduflow.orchestration.scheduler_schemas import SchedulerConfig, TaskSpec
from eduflow.orchestration.schemas import TaskSnapshot
from eduflow.retrieval.index import RetrievalError
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import grading, lesson_preparation, qa, specialist_runtime
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.specialist_schemas import (
    GradingDraft,
    GradingOutcome,
    GradingRequest,
    LessonPlan,
    LessonRequest,
    LessonResult,
    PlanStep,
    StepResult,
)

REVIEWER_ID = "teacher-rel"
REVIEWER_TOKEN = "synthetic-rel-reviewer-token"


def sql(db: Path, statement: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()


def forbid_live_model_calls(monkeypatch) -> None:
    async def no_model(*args, **kwargs):
        pytest.fail("Reliability tests must not call request_model_turn")

    monkeypatch.setattr(model_client, "request_model_turn", no_model)
    monkeypatch.setattr(specialist_runtime, "request_model_turn", no_model)
    monkeypatch.setattr(qa, "request_model_turn", no_model)


def make_grading_request(
    *,
    student_id: str = "stu-rel-1",
    submission_id: str = "sub-rel-1",
    evidence_text: str = "Synthetic evidence",
) -> GradingRequest:
    return GradingRequest(
        student_id=student_id,
        course_id="course-rel-1",
        assignment_id="assign-rel-1",
        submission_id=submission_id,
        submission_revision=1,
        submission_evidence={"line-1": evidence_text},
        rubric={
            "rubric_id": "rubric-rel",
            "version": "v1",
            "course_id": "course-rel-1",
            "assignment_id": "assign-rel-1",
            "criteria": [{"criterion_id": "C1", "description": "Explains the method", "maximum": 10.0}],
        },
    )


def make_grading_outcome(request: GradingRequest, run_id: str, *, feedback: str = "Feedback") -> GradingOutcome:
    draft = GradingDraft(
        submission_id=request.submission_id,
        submission_revision=request.submission_revision,
        rubric_id=request.rubric.rubric_id,
        rubric_version=request.rubric.version,
        rubric_assessments=[
            {
                "criterion_id": "C1",
                "score": 8.0,
                "evidence_refs": ["line-1"],
                "explanation": "Matches rubric.",
            }
        ],
        feedback_draft=feedback,
        uncertainty=[],
        needs_teacher_review=True,
    )
    return GradingOutcome(
        run_id=run_id,
        status="proposed",
        termination_reason="EVALUATION_PASSED",
        result=validate_grading_draft(draft, request),
        usage=TokenUsage(input_tokens=None, output_tokens=None),
    )


def seed_completion_task(
    db: Path,
    completion: CompletionService,
    *,
    task_id: str,
    request_id: str,
    thread_id: str,
    correlation_id: str,
    student_id: str,
    submission_id: str,
) -> GradingRequest:
    req = make_grading_request(student_id=student_id, submission_id=submission_id)
    recipient = MessageTarget(
        student_id=req.student_id,
        course_id=req.course_id,
        recipient_id=f"parent-{student_id}",
        recipient_kind="PARENT",
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)",
            (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind),
        )
    seed_assignment(db, req, content_ref=f"ref-{submission_id}", recipient=recipient)
    completion.admit_fixture(
        TaskSnapshot(
            task_id=task_id,
            request_id=request_id,
            position=0,
            worker_type="ASSIGNMENT_GRADING",
            input=req,
        ),
        thread_id=thread_id,
        correlation_id=correlation_id,
        recipient=recipient,
    )
    return req


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ["submit", "admit_custom", "admit_batch"])
async def test_cancelled_admission_publishes_committed_work(tmp_path, monkeypatch, entry_point):
    forbid_live_model_calls(monkeypatch)
    loop = asyncio.get_running_loop()
    entered, committed = asyncio.Event(), asyncio.Event()
    release_commit = Event()
    calls = []

    async def mock_qa(query, **kwargs):
        calls.append(query)
        return TeachingAnswer(answer="Synthetic answer", key_points=["Point"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    spec = TaskSpec(task_id="cancel-admit", correlation_id="c", origin_type="REQUEST",
                    origin_id="cancel-admit", worker_type="RAG_QA", input="A synthetic question")
    monkeypatch.setattr(qa, "run_qa", mock_qa)
    async with open_orchestrator(tmp_path / "tasks.sqlite") as orch:
        commit = orch._commit_admission

        def hold_commit(conn):
            loop.call_soon_threadsafe(entered.set)
            assert release_commit.wait(5)
            commit(conn)
            loop.call_soon_threadsafe(committed.set)

        monkeypatch.setattr(orch, "_commit_admission", hold_commit)
        calls_by_entry_point = {
            "submit": lambda: orch.submit(spec),
            "admit_custom": lambda: orch.admit_custom(lambda *args, **kwargs: ("receipt", spec, None, None)),
            "admit_batch": lambda: orch.admit_batch(lambda *args, **kwargs: ("receipt", [(spec, None, None)]), max_new_tasks=1),
        }
        admission = asyncio.create_task(calls_by_entry_point[entry_point]())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            admission.cancel()
            # Let the cancellation reach the awaiting coroutine while the commit is held.
            checkpoint = asyncio.Event()
            loop.call_soon(checkpoint.set)
            await checkpoint.wait()
        finally:
            release_commit.set()
        with pytest.raises(asyncio.CancelledError):
            await admission
        await asyncio.wait_for(committed.wait(), 5)

        assert orch.queued_count == 0, f"committed task is {orch.get_task(spec.task_id).status} with leaked capacity"
        record = await asyncio.wait_for(orch.wait_for_task(spec.task_id), 5)
        assert record.status == "SUCCEEDED"
        assert [event.to_status for event in orch.get_audit_events(spec.task_id)] == ["QUEUED", "RUNNING", "SUCCEEDED"]
        assert (await orch.submit(spec)).replayed
        assert calls == [spec.input]


@pytest.mark.asyncio
async def test_qa_timeout_holds_slot_until_retrieval_thread_exits(tmp_path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    loop = asyncio.get_running_loop()
    entered, timed_out = asyncio.Event(), asyncio.Event()
    release, retrieved = Event(), Event()
    worker_returned = asyncio.Event()
    sibling_observations = []
    now = 100.0
    monkeypatch.setattr(scheduler, "monotonic", lambda: now)
    run_qa = qa.run_qa

    def retrieve(query):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        retrieved.set()
        return ()

    async def qa_runner(query, *, retrieve):
        if query == "Blocked retrieval":
            try:
                return await run_qa(query, retrieve=retrieve)
            finally:
                worker_returned.set()
        sibling_observations.append(retrieved.is_set())
        return TeachingAnswer(answer="Synthetic answer", key_points=["Point"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    config = SchedulerConfig(max_active=1, default_worker_timeout_seconds=60.0)
    monkeypatch.setattr(qa, "run_qa", qa_runner)
    async with open_orchestrator(tmp_path / "tasks.sqlite", config=config, retrieve=retrieve) as orch:
        commit = orch._commit_terminal_sync

        def mark_timeout(entry, *, expected_from, worker_result):
            record = commit(entry, expected_from=expected_from, worker_result=worker_result)
            if entry.spec.task_id == "retrieval" and record.status == "TIMED_OUT":
                loop.call_soon_threadsafe(timed_out.set)
            return record

        monkeypatch.setattr(orch, "_commit_terminal_sync", mark_timeout)
        await orch.submit(TaskSpec(task_id="retrieval", correlation_id="c1", origin_type="REQUEST",
                                   origin_id="retrieval", worker_type="RAG_QA", input="Blocked retrieval"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await orch.submit(TaskSpec(task_id="sibling", correlation_id="c2", origin_type="REQUEST",
                                       origin_id="sibling", worker_type="RAG_QA", input="A different question"))
            now += 60.0
            # Wake the scheduler wait at the controlled deadline without a wall-clock race.
            orch._shutdown_grace_expired.set()
            await asyncio.wait_for(timed_out.wait(), 5)
            assert not worker_returned.is_set(), "QA returned from cancellation before retrieval finished"
            assert orch.active_count == 1 and orch.get_task("sibling").status == "QUEUED"
        finally:
            orch._shutdown_grace_expired.clear()
            release.set()
        records = await asyncio.wait_for(orch.collect(["retrieval", "sibling"]), 5)
        assert records["retrieval"].status == "TIMED_OUT"
        assert records["sibling"].status == "SUCCEEDED"
        assert sibling_observations == [True] and orch.peak_active == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed", [1.0, 2.0], ids=["at-deadline", "past-deadline"])
async def test_worker_done_at_deadline_is_timed_out_without_approvals(tmp_path, monkeypatch, elapsed):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "tasks.sqlite"
    initialize_database(db)
    completion = CompletionService(ApprovalService(db))
    req = seed_completion_task(db, completion, task_id="late", request_id="request",
                               thread_id="thread", correlation_id="c", student_id="stu", submission_id="sub")
    now = 100.0
    monkeypatch.setattr(scheduler, "monotonic", lambda: now)

    async def late_grade(request, *, db_path, run_id):
        nonlocal now
        now += elapsed
        return make_grading_outcome(request, run_id)

    monkeypatch.setattr(grading, "run_grading", late_grade)
    async with open_orchestrator(db, completion=completion) as orch:
        await orch.submit(
            TaskSpec(task_id="late", correlation_id="c", origin_type="REQUEST", origin_id="request",
                     request_id="request", worker_type="ASSIGNMENT_GRADING", input=req, timeout_seconds=1.0),
            completion_context=CompletionContext(thread_id="thread", correlation_id="c"),
        )
        record = await asyncio.wait_for(orch.wait_for_task("late"), 5)
        approvals = sql(db, "SELECT COUNT(*) FROM approval_requests")
        assert (record.status, approvals) == ("TIMED_OUT", [(0,)])
        assert record.result.output is None and record.error.code == "TASK_TIMEOUT"
        assert [event.to_status for event in orch.get_audit_events("late")] == ["QUEUED", "RUNNING", "TIMED_OUT"]
        assert sql(db, "SELECT COUNT(*) FROM approval_execution_receipts") == [(0,)]


@pytest.mark.asyncio
async def test_fault_01_b13_worker_exception_isolation_and_secret_redaction(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f01.sqlite"

    async def worker_qa(query: str, **kwargs):
        if "explode" in query:
            raise RuntimeError("PRIVATE_STACK_SECRET_TOKEN")
        return (
            TeachingAnswer(answer=f"Ok:{query}", key_points=["P1"], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(qa, "run_qa", worker_qa)

    async with open_orchestrator(db) as orch:
        specs = [
            TaskSpec(task_id="f01-bad", correlation_id="c-1", origin_type="REQUEST", origin_id="o-1", worker_type="RAG_QA", input="explode"),
            TaskSpec(task_id="f01-ok1", correlation_id="c-2", origin_type="REQUEST", origin_id="o-2", worker_type="RAG_QA", input="sib-1"),
            TaskSpec(task_id="f01-ok2", correlation_id="c-3", origin_type="REQUEST", origin_id="o-3", worker_type="RAG_QA", input="sib-2"),
        ]
        for spec in specs:
            await orch.submit(spec)
        records = await orch.collect(["f01-bad", "f01-ok1", "f01-ok2"])

        assert records["f01-bad"].status == "FAILED"
        assert records["f01-bad"].error is not None and records["f01-bad"].error.code == "WORKER_FAILED"
        assert "PRIVATE_STACK_SECRET_TOKEN" not in records["f01-bad"].model_dump_json()
        assert records["f01-ok1"].status == "SUCCEEDED"
        assert records["f01-ok2"].status == "SUCCEEDED"
        for tid, terminal in (("f01-bad", "FAILED"), ("f01-ok1", "SUCCEEDED"), ("f01-ok2", "SUCCEEDED")):
            assert [e.to_status for e in orch.get_audit_events(tid)] == ["QUEUED", "RUNNING", terminal]


@pytest.mark.asyncio
async def test_fault_02_s2_context_isolation_with_canary_markers_and_mutation_attempt(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f02.sqlite"
    initialize_database(db)

    seen_qa: dict[str, str] = {}
    seen_grade: dict[str, str] = {}
    seen_lesson: dict[str, str] = {}

    async def iso_qa(query: str, **kwargs):
        await asyncio.sleep(0.02)
        seen_qa[query] = query
        return (
            TeachingAnswer(answer=f"Reply[{query}]", key_points=[query], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    async def iso_grade(request: GradingRequest, *, db_path, run_id: str):
        # Attempt in-place mutation of the input snapshot; must never leak across invocations or caller spec.
        original_ev = request.submission_evidence["line-1"]
        request.submission_evidence["line-1"] = "MUTATED_BY_WORKER"
        await asyncio.sleep(0.02)
        seen_grade[run_id] = original_ev
        return make_grading_outcome(request, run_id, feedback=f"FB[{original_ev}]")

    async def iso_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs):
        marker = request.context["note-1"]
        request.context["note-1"] = "MUTATED_LESSON"
        await asyncio.sleep(0.02)
        seen_lesson[run_id] = marker
        return LessonResult(
            run_id=run_id,
            complete=True,
            needs_teacher_review=False,
            termination_reason="COMPLETE",
            kind="preparation",
            plan=LessonPlan(plan_id=f"p-{run_id}", revision=1, steps=[PlanStep(step_id="S1", description="D", expected_output="O", dependencies=[])]),
            completed_steps=[StepResult(step_id="S1", plan_revision=1, status="succeeded", content=f"Content[{marker}]", evidence_refs=["note-1"], issues=[])],
            step_attempts=1,
            replans=0,
            usage=TokenUsage(input_tokens=None, output_tokens=None),
        )

    monkeypatch.setattr(qa, "run_qa", iso_qa)
    monkeypatch.setattr(grading, "run_grading", iso_grade)
    monkeypatch.setattr(lesson_preparation, "run_lesson", iso_lesson)

    async with open_orchestrator(db) as orch:
        g_spec = TaskSpec(
            task_id="iso-g",
            correlation_id="c-g",
            origin_type="REQUEST",
            origin_id="o-g",
            worker_type="ASSIGNMENT_GRADING",
            input=make_grading_request(evidence_text="CANARY_GRADE_ALPHA"),
        )
        l_spec = TaskSpec(
            task_id="iso-l",
            correlation_id="c-l",
            origin_type="REQUEST",
            origin_id="o-l",
            worker_type="LESSON_PREPARATION",
            input=LessonRequest(
                operation="PREPARE",
                course_id="c1",
                objectives=["Obj"],
                audience="Aud",
                learning_level="beginner",
                duration_minutes=15,
                context_version="v1",
                context={"note-1": "CANARY_LESSON_BETA"},
            ),
        )
        q_spec = TaskSpec(
            task_id="iso-q",
            correlation_id="c-q",
            origin_type="REQUEST",
            origin_id="o-q",
            worker_type="RAG_QA",
            input="CANARY_QA_GAMMA",
        )
        for spec in (g_spec, l_spec, q_spec):
            await orch.submit(spec)
        recs = await orch.collect(["iso-g", "iso-l", "iso-q"])

        assert all(r.status == "SUCCEEDED" for r in recs.values())
        assert g_spec.input.submission_evidence["line-1"] == "CANARY_GRADE_ALPHA"
        assert l_spec.input.context["note-1"] == "CANARY_LESSON_BETA"
        assert "CANARY_GRADE_ALPHA" in recs["iso-g"].result.model_dump_json()
        assert "CANARY_LESSON_BETA" not in recs["iso-g"].result.model_dump_json()
        assert "CANARY_QA_GAMMA" not in recs["iso-g"].result.model_dump_json()
        assert "CANARY_LESSON_BETA" in recs["iso-l"].result.model_dump_json()
        assert "CANARY_GRADE_ALPHA" not in recs["iso-l"].result.model_dump_json()
        assert "CANARY_QA_GAMMA" in recs["iso-q"].result.model_dump_json()
        assert "CANARY_GRADE_ALPHA" not in recs["iso-q"].result.model_dump_json()


@pytest.mark.asyncio
async def test_fault_03_b14_execution_timeout_discards_late_output_and_proposals(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f03.sqlite"
    initialize_database(db)
    approvals = ApprovalService(db, reviewer_id=REVIEWER_ID, reviewer_token=REVIEWER_TOKEN)
    completion = CompletionService(approvals)

    late_release = asyncio.Event()
    late_returned = asyncio.Event()

    req1 = seed_completion_task(
        db, completion,
        task_id="b14-slow", request_id="req-slow", thread_id="th-slow",
        correlation_id="corr-slow", student_id="stu-slow", submission_id="sub-slow",
    )
    seed_completion_task(
        db, completion,
        task_id="b14-fast", request_id="req-fast", thread_id="th-fast",
        correlation_id="corr-fast", student_id="stu-fast", submission_id="sub-fast",
    )
    completion.claim("th-slow", "req-slow")
    completion.claim("th-fast", "req-fast")

    async def timed_grading(request: GradingRequest, *, db_path, run_id: str):
        if run_id == "b14-slow":
            try:
                await late_release.wait()
            except asyncio.CancelledError:
                # Even if a badly behaved worker swallows cancellation and tries to return a valid proposal late:
                late_returned.set()
                return make_grading_outcome(req1, run_id, feedback="LATE_PROPOSAL_MUST_BE_DISCARDED")
        return make_grading_outcome(request, run_id, feedback="Fast sibling succeeded")

    monkeypatch.setattr(grading, "run_grading", timed_grading)

    async with open_orchestrator(db, completion=completion) as orch:
        await orch.submit(
            TaskSpec(
                task_id="b14-slow",
                correlation_id="corr-slow",
                origin_type="REQUEST",
                origin_id="req-slow",
                worker_type="ASSIGNMENT_GRADING",
                input=req1,
                timeout_seconds=0.06,
            ),
            completion_context=CompletionContext(thread_id="th-slow", correlation_id="corr-slow"),
        )
        fast_task = orch.get_task if False else None
        _ = fast_task
        req2 = make_grading_request(student_id="stu-fast", submission_id="sub-fast")
        await orch.submit(
            TaskSpec(
                task_id="b14-fast",
                correlation_id="corr-fast",
                origin_type="REQUEST",
                origin_id="req-fast",
                worker_type="ASSIGNMENT_GRADING",
                input=req2,
                timeout_seconds=5.0,
            ),
            completion_context=CompletionContext(thread_id="th-fast", correlation_id="corr-fast"),
        )
        recs = await orch.collect(["b14-slow", "b14-fast"])
        await asyncio.wait_for(late_returned.wait(), timeout=2.0)

        assert recs["b14-slow"].status == "TIMED_OUT"
        assert recs["b14-slow"].error.code == "TASK_TIMEOUT"
        assert recs["b14-slow"].result.output is None
        assert recs["b14-fast"].status == "SUCCEEDED"

        # Late proposal must NEVER create approvals or effects for b14-slow; only b14-fast gets approvals.
        assert sql(db, "SELECT status FROM application_task_results WHERE task_id='b14-slow'") == [("TIMED_OUT",)]
        assert sql(db, "SELECT COUNT(*) FROM approval_requests WHERE thread_id='th-slow'") == [(0,)]
        assert sql(db, "SELECT COUNT(*) FROM approval_requests WHERE thread_id='th-fast'") == [(2,)]
        assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
        assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]


@pytest.mark.asyncio
async def test_fault_04_b15_timeout_holds_slot_until_cleanup_completes(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f04.sqlite"

    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    hold_siblings = asyncio.Event()
    all_three_running = asyncio.Event()
    running_set: set[str] = set()
    waiting_started = asyncio.Event()

    async def cleanup_qa(query: str, **kwargs):
        running_set.add(query)
        if len(running_set) == 3:
            all_three_running.set()
        if query == "timeout-cleanup":
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cleanup_started.set()
                await release_cleanup.wait()
                raise
        elif query.startswith("hold-"):
            await hold_siblings.wait()
        elif query == "waiting-task":
            waiting_started.set()
        return (
            TeachingAnswer(answer=f"Ans:{query}", key_points=["P"], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(qa, "run_qa", cleanup_qa)

    async with open_orchestrator(db) as orch:
        try:
            await orch.submit(TaskSpec(task_id="t-exp", correlation_id="c0", origin_type="REQUEST", origin_id="o0", worker_type="RAG_QA", input="timeout-cleanup", timeout_seconds=0.06))
            await orch.submit(TaskSpec(task_id="t-h1", correlation_id="c1", origin_type="REQUEST", origin_id="o1", worker_type="RAG_QA", input="hold-1", timeout_seconds=5.0))
            await orch.submit(TaskSpec(task_id="t-h2", correlation_id="c2", origin_type="REQUEST", origin_id="o2", worker_type="RAG_QA", input="hold-2", timeout_seconds=5.0))
            await asyncio.wait_for(all_three_running.wait(), timeout=2.0)

            await orch.submit(TaskSpec(task_id="t-wait", correlation_id="c3", origin_type="REQUEST", origin_id="o3", worker_type="RAG_QA", input="waiting-task", timeout_seconds=5.0))

            # Wait for deadline expiry and cancellation cleanup entry.
            await asyncio.wait_for(cleanup_started.wait(), timeout=2.0)
            await asyncio.sleep(0.03)

            # Expired task is already TIMED_OUT in DB, yet slot stays reserved and t-wait stays QUEUED.
            assert orch.get_task("t-exp").status == "TIMED_OUT"
            assert orch.get_task("t-wait").status == "QUEUED"
            assert orch.active_count == 3
            assert not waiting_started.is_set()

            # Release cleanup gate -> slot frees and waiting task runs & succeeds while peak stays 3.
            release_cleanup.set()
            await asyncio.wait_for(waiting_started.wait(), timeout=2.0)
            hold_siblings.set()

            recs = await orch.collect(["t-exp", "t-h1", "t-h2", "t-wait"])
            assert recs["t-exp"].status == "TIMED_OUT"
            assert recs["t-wait"].status == "SUCCEEDED"
            assert orch.peak_active == 3
        finally:
            release_cleanup.set()
            hold_siblings.set()


@pytest.mark.asyncio
async def test_fault_05_model_provider_failure_and_timeout_isolation(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f05.sqlite"

    async def failing_qa(query: str, **kwargs):
        if query == "connect-err":
            raise httpx.ConnectError("PRIVATE_UPSTREAM_HOST")
        if query == "read-timeout":
            raise httpx.ReadTimeout("PRIVATE_READ_TIMEOUT")
        return (
            TeachingAnswer(answer="Healthy", key_points=["P"], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(qa, "run_qa", failing_qa)

    async with open_orchestrator(db) as orch:
        for idx, query in enumerate(("connect-err", "read-timeout", "healthy")):
            await orch.submit(
                TaskSpec(task_id=f"f05-{idx}", correlation_id=f"c-{idx}", origin_type="REQUEST", origin_id=f"o-{idx}", worker_type="RAG_QA", input=query)
            )
        recs = await orch.collect(["f05-0", "f05-1", "f05-2"])
        assert recs["f05-0"].status == "FAILED" and recs["f05-0"].error.code == "MODEL_SERVICE_FAILED"
        assert recs["f05-1"].status == "FAILED" and recs["f05-1"].error.code == "MODEL_SERVICE_FAILED"
        assert "PRIVATE_" not in recs["f05-0"].model_dump_json() + recs["f05-1"].model_dump_json()
        assert recs["f05-2"].status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_fault_06_retrieval_failure_isolation(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f06.sqlite"

    async def failing_qa(query: str, **kwargs):
        if query == "bad-retrieval":
            raise RetrievalError("PRIVATE_CORPUS_INDEX_PATH")
        return (
            TeachingAnswer(answer="Grounded", key_points=["P"], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(qa, "run_qa", failing_qa)

    async with open_orchestrator(db) as orch:
        await orch.submit(TaskSpec(task_id="f06-bad", correlation_id="c1", origin_type="REQUEST", origin_id="o1", worker_type="RAG_QA", input="bad-retrieval"))
        await orch.submit(TaskSpec(task_id="f06-ok", correlation_id="c2", origin_type="REQUEST", origin_id="o2", worker_type="RAG_QA", input="good"))
        recs = await orch.collect(["f06-bad", "f06-ok"])
        assert recs["f06-bad"].status == "FAILED" and recs["f06-bad"].error.code == "RETRIEVAL_FAILED"
        assert "PRIVATE_CORPUS" not in recs["f06-bad"].model_dump_json()
        assert recs["f06-ok"].status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_fault_07_invalid_model_output_and_invalid_worker_result_roll_back_proposals(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f07.sqlite"
    initialize_database(db)
    approvals = ApprovalService(db, reviewer_id=REVIEWER_ID, reviewer_token=REVIEWER_TOKEN)
    completion = CompletionService(approvals)

    req_bad_model = seed_completion_task(
        db, completion,
        task_id="f07-model", request_id="r-m", thread_id="th-m", correlation_id="c-m",
        student_id="stu-m", submission_id="sub-m",
    )
    req_bad_prop = seed_completion_task(
        db, completion,
        task_id="f07-prop", request_id="r-p", thread_id="th-p", correlation_id="c-p",
        student_id="stu-p", submission_id="sub-p",
    )
    completion.claim("th-m", "r-m")
    completion.claim("th-p", "r-p")

    async def bad_grading(request: GradingRequest, *, db_path, run_id: str):
        if run_id == "f07-model":
            raise InvalidModelResponseError("PRIVATE_MODEL_PAYLOAD")
        # Oversized feedback_draft (> 20,000 chars) fails ProposedAction validation in CompletionService.
        return make_grading_outcome(request, run_id, feedback="x" * 20_001)

    monkeypatch.setattr(grading, "run_grading", bad_grading)

    async with open_orchestrator(db, completion=completion) as orch:
        await orch.submit(
            TaskSpec(task_id="f07-model", correlation_id="c-m", origin_type="REQUEST", origin_id="r-m", worker_type="ASSIGNMENT_GRADING", input=req_bad_model),
            completion_context=CompletionContext(thread_id="th-m", correlation_id="c-m"),
        )
        await orch.submit(
            TaskSpec(task_id="f07-prop", correlation_id="c-p", origin_type="REQUEST", origin_id="r-p", worker_type="ASSIGNMENT_GRADING", input=req_bad_prop),
            completion_context=CompletionContext(thread_id="th-p", correlation_id="c-p"),
        )
        recs = await orch.collect(["f07-model", "f07-prop"])

        assert recs["f07-model"].status == "FAILED" and recs["f07-model"].error.code == "INVALID_MODEL_OUTPUT"
        assert recs["f07-prop"].status == "FAILED" and recs["f07-prop"].error.code == "INVALID_WORKER_RESULT"
        for table in ("proposed_actions", "approval_requests", "recorded_grades", "simulated_deliveries"):
            assert sql(db, f"SELECT COUNT(*) FROM {table}") == [(0,)]


@pytest.mark.asyncio
async def test_fault_08_terminal_transaction_persistence_failure_leaves_zero_partial_state_and_releases_slot(
    tmp_path: Path, monkeypatch,
):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f08.sqlite"
    initialize_database(db)
    approvals = ApprovalService(db, reviewer_id=REVIEWER_ID, reviewer_token=REVIEWER_TOKEN)
    completion = CompletionService(approvals)

    req1 = seed_completion_task(
        db, completion,
        task_id="f08-fail", request_id="r-f08", thread_id="th-f08", correlation_id="c-f08",
        student_id="stu-f08", submission_id="sub-f08",
    )
    completion.claim("th-f08", "r-f08")

    async def ok_grade(request: GradingRequest, *, db_path, run_id: str):
        return make_grading_outcome(request, run_id)

    async def ok_qa(query: str, **kwargs):
        return TeachingAnswer(answer="Ok", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    monkeypatch.setattr(grading, "run_grading", ok_grade)
    monkeypatch.setattr(qa, "run_qa", ok_qa)

    async with open_orchestrator(db, config=SchedulerConfig(max_active=1, max_queued=4), completion=completion) as orch:
        # Inject failure on terminal audit write AFTER CompletionService inserts approvals inside same tx.
        sql(
            db,
            "CREATE TRIGGER f08_fail_audit BEFORE INSERT ON task_audit_events "
            "WHEN NEW.to_status IN ('SUCCEEDED', 'FAILED', 'TIMED_OUT') "
            "BEGIN SELECT RAISE(ABORT, 'injected terminal fault'); END",
        )
        await orch.submit(
            TaskSpec(task_id="f08-fail", correlation_id="c-f08", origin_type="REQUEST", origin_id="r-f08", worker_type="ASSIGNMENT_GRADING", input=req1),
            completion_context=CompletionContext(thread_id="th-f08", correlation_id="c-f08"),
        )
        with pytest.raises(SchedulerError) as err:
            await orch.wait_for_task("f08-fail")
        assert err.value.code == "PERSISTENCE_UNAVAILABLE"

        # Entire terminal tx rolled back: task stays RUNNING (not falsely SUCCEEDED), zero approvals, slot released!
        assert sql(db, "SELECT status FROM tasks WHERE task_id='f08-fail'") == [("RUNNING",)]
        for table in ("application_task_results", "proposed_actions", "approval_requests"):
            assert sql(db, f"SELECT COUNT(*) FROM {table}") == [(0,)]
        assert orch.active_count == 0

        # Next task can acquire the released slot once fault is removed.
        sql(db, "DROP TRIGGER f08_fail_audit")
        await orch.submit(
            TaskSpec(task_id="f08-next", correlation_id="c-next", origin_type="REQUEST", origin_id="r-next", worker_type="RAG_QA", input="next")
        )
        assert (await orch.wait_for_task("f08-next")).status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_fault_09_admission_precommit_failure_and_lost_commit_ack_recovery(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f09.sqlite"

    async def ok_qa(query: str, **kwargs):
        return TeachingAnswer(answer=f"Ans:{query}", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    monkeypatch.setattr(qa, "run_qa", ok_qa)

    async with open_orchestrator(db, config=SchedulerConfig(max_active=1, max_queued=2)) as orch:
        # 1. Pre-commit failure releases reservation and leaves zero task rows.
        def fail_before_commit(conn):
            raise sqlite3.OperationalError("pre-commit fault")

        with monkeypatch.context() as m:
            m.setattr(orch, "_commit_admission", fail_before_commit)
            with pytest.raises(SchedulerError) as err:
                await orch.submit(TaskSpec(task_id="f09-pre", correlation_id="c1", origin_type="REQUEST", origin_id="o-pre", worker_type="RAG_QA", input="q1"))
            assert err.value.code == "PERSISTENCE_UNAVAILABLE" and err.value.outcome_unknown is False
        assert orch.queued_count == 0
        assert sql(db, "SELECT COUNT(*) FROM tasks") == [(0,)]

        # 2. Lost ack AFTER commit with readback succeeds and publishes into queue once.
        def lose_ack_committed(conn):
            conn.commit()
            raise sqlite3.OperationalError("lost ack after commit")

        with monkeypatch.context() as m:
            m.setattr(orch, "_commit_admission", lose_ack_committed)
            adm = await orch.submit(TaskSpec(task_id="f09-ack", correlation_id="c2", origin_type="REQUEST", origin_id="o-ack", worker_type="RAG_QA", input="q2"))
            assert adm.task_id == "f09-ack"
        assert (await orch.wait_for_task("f09-ack")).status == "SUCCEEDED"

        # 3. Lost ack where readback also fails -> outcome_unknown=True and intake closes!
        def lose_ack_unresolvable(conn):
            conn.commit()
            raise sqlite3.OperationalError("lost ack")

        with monkeypatch.context() as m:
            m.setattr(orch, "_commit_admission", lose_ack_unresolvable)
            # First lookup succeeds before write; fail the readback lookup inside _admit_standard_sync.
            calls = 0
            real_lookup = AsyncOrchestrator._lookup_origin_sync

            def second_fails(self_arg, origin_type, origin_id):
                nonlocal calls
                calls += 1
                if calls >= 2:
                    raise sqlite3.OperationalError("readback failed")
                return real_lookup(self_arg, origin_type, origin_id)

            m.setattr(AsyncOrchestrator, "_lookup_origin_sync", second_fails)
            with pytest.raises(SchedulerError) as unk:
                await orch.submit(TaskSpec(task_id="f09-unk", correlation_id="c3", origin_type="REQUEST", origin_id="o-unk", worker_type="RAG_QA", input="q3"))
            assert unk.value.code == "PERSISTENCE_UNAVAILABLE" and unk.value.outcome_unknown is True

        assert orch.is_open is False
        with pytest.raises(SchedulerError) as closed_err:
            await orch.submit(TaskSpec(task_id="f09-after", correlation_id="c4", origin_type="REQUEST", origin_id="o-after", worker_type="RAG_QA", input="q4"))
        assert closed_err.value.code == "SCHEDULER_UNAVAILABLE"


@pytest.mark.asyncio
async def test_fault_10_graceful_shutdown_interrupts_queued_and_overgrace_running_tasks(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f10.sqlite"
    all_active = asyncio.Event()
    release_fast = asyncio.Event()
    started = 0

    async def shutdown_qa(query: str, **kwargs):
        nonlocal started
        started += 1
        if started == 3:
            all_active.set()
        if query == "fast-within-grace":
            await release_fast.wait()
            return TeachingAnswer(answer="Finished in grace", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)
        await asyncio.sleep(5.0)
        return TeachingAnswer(answer="Never", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    monkeypatch.setattr(qa, "run_qa", shutdown_qa)

    cfg = SchedulerConfig(max_active=3, max_queued=10, default_worker_timeout_seconds=10.0, shutdown_grace_seconds=0.25)
    orch = AsyncOrchestrator(db, config=cfg)
    await orch.start()
    try:
        # Active 1: finishes cleanly within 0.25s grace
        await orch.submit(TaskSpec(task_id="sd-fast", correlation_id="c1", origin_type="REQUEST", origin_id="o1", worker_type="RAG_QA", input="fast-within-grace", timeout_seconds=10.0))
        # Active 2: Worker deadline expires BEFORE 0.25s grace -> TIMED_OUT
        await orch.submit(TaskSpec(task_id="sd-dl", correlation_id="c2", origin_type="REQUEST", origin_id="o2", worker_type="RAG_QA", input="deadline-first", timeout_seconds=0.12))
        # Active 3: runs past 0.25s grace -> FAILED (SHUTDOWN_INTERRUPTED)
        await orch.submit(TaskSpec(task_id="sd-grace", correlation_id="c3", origin_type="REQUEST", origin_id="o3", worker_type="RAG_QA", input="over-grace", timeout_seconds=10.0))
        await asyncio.wait_for(all_active.wait(), timeout=2.0)

        # Queued 4: waiting in queue -> FAILED (SHUTDOWN_INTERRUPTED) with started_at=None
        await orch.submit(TaskSpec(task_id="sd-queued", correlation_id="c4", origin_type="REQUEST", origin_id="o4", worker_type="RAG_QA", input="queued-job", timeout_seconds=10.0))

        shutdown_task = asyncio.create_task(orch.shutdown())
        await asyncio.sleep(0.01)
        with pytest.raises(SchedulerError) as closed_err:
            await orch.submit(TaskSpec(task_id="sd-new", correlation_id="c5", origin_type="REQUEST", origin_id="o5", worker_type="RAG_QA", input="rejected"))
        assert closed_err.value.code == "SCHEDULER_UNAVAILABLE"

        release_fast.set()
        await asyncio.wait_for(shutdown_task, timeout=5.0)

        assert orch.get_task("sd-fast").status == "SUCCEEDED"
        assert orch.get_task("sd-dl").status == "TIMED_OUT" and orch.get_task("sd-dl").error.code == "TASK_TIMEOUT"
        assert orch.get_task("sd-grace").status == "FAILED" and orch.get_task("sd-grace").error.code == "SHUTDOWN_INTERRUPTED"
        q_rec = orch.get_task("sd-queued")
        assert q_rec.status == "FAILED" and q_rec.started_at is None and q_rec.error.code == "SHUTDOWN_INTERRUPTED"
        assert [e.to_status for e in orch.get_audit_events("sd-queued")] == ["QUEUED", "FAILED"]
    finally:
        await orch.close()


@pytest.mark.asyncio
async def test_fault_11_b20_process_crash_reconciliation_zero_auto_replay_and_approval_safety(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f11_b20.sqlite"
    initialize_database(db)
    approvals = ApprovalService(db, reviewer_id=REVIEWER_ID, reviewer_token=REVIEWER_TOKEN)
    principal = approvals.authenticate_reviewer(REVIEWER_TOKEN)
    completion = CompletionService(approvals)

    # 1. Seed one APPROVED unexecuted action and one EXECUTED action from a prior completed task.
    done_req = seed_completion_task(
        db, completion,
        task_id="task-done", request_id="req-done", thread_id="th-done", correlation_id="corr-done",
        student_id="stu-done", submission_id="sub-done",
    )
    completion.claim("th-done", "req-done")
    done_outcome = make_grading_outcome(done_req, "task-done", feedback="Approved delivery text")
    from eduflow.orchestration.schemas import WorkerResult
    completion.complete(
        WorkerResult(
            request_id="req-done", task_id="task-done", worker_type="ASSIGNMENT_GRADING",
            status="SUCCEEDED", output=done_outcome,
            assignment_id=done_req.assignment_id, submission_id=done_req.submission_id, submission_revision=1,
        ),
        thread_id="th-done", correlation_id="corr-done",
    )
    approval_rows = sql(db, "SELECT approval_id, action_id, action_type FROM approval_requests JOIN proposed_actions USING(action_id) ORDER BY action_type")
    grade_app_id, grade_act_id, _ = approval_rows[0]
    msg_app_id, msg_act_id, _ = approval_rows[1]
    approvals.record_decision(DecisionInput(approval_id=grade_app_id, action_id=grade_act_id, idempotency_key="k-g", decision="APPROVE"), principal=principal)
    approvals.record_decision(DecisionInput(approval_id=msg_app_id, action_id=msg_act_id, idempotency_key="k-m", decision="APPROVE"), principal=principal)
    exec_receipt = approvals.execute_action(msg_act_id, principal=principal)

    # 2. Seed orphaned QUEUED and RUNNING tasks simulating an abrupt process exit.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO tasks (task_id, correlation_id, origin_type, origin_id, worker_type, input_json, timeout_seconds, status, created_at) "
            "VALUES ('orphan-queued', 'corr-oq', 'REQUEST', 'orig-oq', 'RAG_QA', '\"q1\"', 60.0, 'QUEUED', '2026-11-27T01:00:00Z')"
        )
        conn.execute(
            "INSERT INTO task_audit_events (task_id, correlation_id, from_status, to_status, error_code, occurred_at) "
            "VALUES ('orphan-queued', 'corr-oq', NULL, 'QUEUED', NULL, '2026-11-27T01:00:00Z')"
        )
        conn.execute(
            "INSERT INTO tasks (task_id, correlation_id, origin_type, origin_id, worker_type, input_json, timeout_seconds, status, created_at, started_at) "
            "VALUES ('orphan-running', 'corr-or', 'REQUEST', 'orig-or', 'RAG_QA', '\"q2\"', 60.0, 'RUNNING', '2026-11-27T01:00:00Z', '2026-11-27T01:00:01Z')"
        )
        conn.execute(
            "INSERT INTO task_audit_events (task_id, correlation_id, from_status, to_status, error_code, occurred_at) "
            "VALUES ('orphan-running', 'corr-or', NULL, 'QUEUED', NULL, '2026-11-27T01:00:00Z')"
        )
        conn.execute(
            "INSERT INTO task_audit_events (task_id, correlation_id, from_status, to_status, error_code, occurred_at) "
            "VALUES ('orphan-running', 'corr-or', 'QUEUED', 'RUNNING', NULL, '2026-11-27T01:00:01Z')"
        )

    worker_calls: list[str] = []

    async def spy_qa(query: str, **kwargs):
        worker_calls.append(query)
        return TeachingAnswer(answer="Should not auto-run", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    monkeypatch.setattr(qa, "run_qa", spy_qa)

    # 3. Also test real subprocess abrupt crash (SIGKILL) leaving a RUNNING task, then restart reconcile.
    async with open_orchestrator(db, completion=completion) as orch:
        assert worker_calls == []
        oq = orch.get_task("orphan-queued")
        orun = orch.get_task("orphan-running")
        assert oq.status == "FAILED" and oq.error.code == "PROCESS_INTERRUPTED" and oq.started_at is None
        assert orun.status == "FAILED" and orun.error.code == "PROCESS_INTERRUPTED" and orun.started_at is not None
        assert [(e.from_status, e.to_status, e.error_code) for e in orch.get_audit_events("orphan-queued")] == [
            (None, "QUEUED", None),
            ("QUEUED", "FAILED", "PROCESS_INTERRUPTED"),
        ]
        assert [(e.from_status, e.to_status, e.error_code) for e in orch.get_audit_events("orphan-running")] == [
            (None, "QUEUED", None),
            ("QUEUED", "RUNNING", None),
            ("RUNNING", "FAILED", "PROCESS_INTERRUPTED"),
        ]
        # Replay of interrupted origin returns original interrupted task without invoking Worker.
        replay = await orch.submit(
            TaskSpec(task_id="new-id", correlation_id="corr-oq", origin_type="REQUEST", origin_id="orig-oq", worker_type="RAG_QA", input="q1")
        )
        assert replay.replayed is True and replay.task_id == "orphan-queued" and replay.status == "FAILED"
        assert worker_calls == []

        # Approvals remain untouched; replay of executed action returns original receipt with zero extra deliveries.
        assert approvals.get_approval(grade_app_id, principal=principal).status == "APPROVED"
        assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
        assert approvals.execute_action(msg_act_id, principal=principal) == exec_receipt
        assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(1,)]

    # 4. Real subprocess abrupt termination check on separate DB.
    crash_db = tmp_path / "crash_subproc.sqlite"
    child_script = (
        "import asyncio, os, sys\n"
        "from eduflow.orchestration.scheduler import AsyncOrchestrator\n"
        "from eduflow.orchestration.scheduler_schemas import TaskSpec\n"
        "from eduflow.workers import qa\n"
        "async def block_qa(q, **kw):\n"
        "    print(f'RUNNING:{os.getpid()}', flush=True)\n"
        "    await asyncio.sleep(30)\n"
        "qa.run_qa = block_qa\n"
        "async def main():\n"
        "    o = AsyncOrchestrator(sys.argv[1])\n"
        "    await o.start()\n"
        "    await o.submit(TaskSpec(task_id='killed-task', correlation_id='ck', origin_type='REQUEST', origin_id='ok', worker_type='RAG_QA', input='hold'))\n"
        "    await asyncio.sleep(30)\n"
        "asyncio.run(main())\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", child_script, str(crash_db)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    real_pid = None
    try:
        line = await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), timeout=10.0)
        assert line.startswith("RUNNING:")
        real_pid = int(line.strip().split(":", 1)[1])
        os.kill(real_pid, signal.SIGTERM)
        if proc.poll() is None:
            proc.kill()
        await asyncio.to_thread(proc.wait, 10)
    finally:
        if real_pid is not None and real_pid != proc.pid:
            try:
                os.kill(real_pid, signal.SIGTERM)
            except OSError:
                pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()

    async with open_orchestrator(crash_db) as recovered_orch:
        killed_rec = recovered_orch.get_task("killed-task")
        assert killed_rec.status == "FAILED" and killed_rec.error.code == "PROCESS_INTERRUPTED"
        assert worker_calls == []


@pytest.mark.asyncio
async def test_fault_12_startup_reconciliation_failure_keeps_intake_closed(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f12.sqlite"
    initialize_database(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO tasks (task_id, correlation_id, origin_type, origin_id, worker_type, input_json, timeout_seconds, status, created_at) "
            "VALUES ('orphan-f12', 'c12', 'REQUEST', 'o12', 'RAG_QA', '\"q\"', 60.0, 'QUEUED', '2026-11-27T01:00:00Z')"
        )
        conn.execute(
            "CREATE TRIGGER fail_reconcile BEFORE UPDATE ON tasks "
            "BEGIN SELECT RAISE(ABORT, 'reconciliation blocked'); END"
        )

    orch = AsyncOrchestrator(db)
    with pytest.raises(SchedulerError) as err:
        await orch.start()
    assert err.value.code == "PERSISTENCE_UNAVAILABLE"
    assert orch.is_open is False

    with pytest.raises(SchedulerError) as sub_err:
        await orch.submit(TaskSpec(task_id="new-12", correlation_id="c-new", origin_type="REQUEST", origin_id="o-new", worker_type="RAG_QA", input="hi"))
    assert sub_err.value.code == "SCHEDULER_UNAVAILABLE"

    # Once fault clears and a fresh orchestrator starts, reconciliation succeeds cleanly.
    sql(db, "DROP TRIGGER fail_reconcile")
    async with open_orchestrator(db) as recovered:
        assert recovered.is_open is True
        assert recovered.get_task("orphan-f12").status == "FAILED"


@pytest.mark.asyncio
async def test_fault_13_suspended_pending_approval_holds_zero_slots_and_replay_safe(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "f13.sqlite"
    initialize_database(db)
    approvals = ApprovalService(db, reviewer_id=REVIEWER_ID, reviewer_token=REVIEWER_TOKEN)
    principal = approvals.authenticate_reviewer(REVIEWER_TOKEN)
    completion = CompletionService(approvals)

    req_hold = seed_completion_task(
        db, completion,
        task_id="f13-grade", request_id="r-f13", thread_id="th-f13", correlation_id="c-f13",
        student_id="stu-f13", submission_id="sub-f13",
    )
    completion.claim("th-f13", "r-f13")

    calls = 0
    qa_started = 0
    all_three_qa = asyncio.Event()
    release_qa = asyncio.Event()

    async def grade_once(request: GradingRequest, *, db_path, run_id: str):
        nonlocal calls
        calls += 1
        return make_grading_outcome(request, run_id)

    async def overlap_qa(query: str, **kwargs):
        nonlocal qa_started
        qa_started += 1
        if qa_started == 3:
            all_three_qa.set()
        await release_qa.wait()
        return TeachingAnswer(answer=f"Ok:{query}", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    monkeypatch.setattr(grading, "run_grading", grade_once)
    monkeypatch.setattr(qa, "run_qa", overlap_qa)

    async with open_orchestrator(db, completion=completion) as orch:
        await orch.submit(
            TaskSpec(task_id="f13-grade", correlation_id="c-f13", origin_type="REQUEST", origin_id="r-f13", worker_type="ASSIGNMENT_GRADING", input=req_hold),
            completion_context=CompletionContext(thread_id="th-f13", correlation_id="c-f13"),
        )
        grade_rec = await orch.wait_for_task("f13-grade")
        assert grade_rec.status == "SUCCEEDED"
        assert orch.active_count == 0
        assert sql(db, "SELECT COUNT(*) FROM approval_requests WHERE status='PENDING_APPROVAL'") == [(2,)]

        # While both approvals remain PENDING_APPROVAL, 3 new tasks run simultaneously at full concurrency!
        for i in range(3):
            await orch.submit(
                TaskSpec(task_id=f"f13-qa-{i}", correlation_id=f"cq-{i}", origin_type="REQUEST", origin_id=f"oq-{i}", worker_type="RAG_QA", input=f"q-{i}")
            )
        await asyncio.wait_for(all_three_qa.wait(), timeout=2.0)
        assert orch.active_count == 3 and orch.peak_active == 3
        release_qa.set()
        qa_recs = await orch.collect(["f13-qa-0", "f13-qa-1", "f13-qa-2"])
        assert all(r.status == "SUCCEEDED" for r in qa_recs.values())

        # Approve, execute, and replay grade action -> exactly 1 grade effect and 1 Worker call.
        grade_app_id, grade_act_id = sql(
            db,
            "SELECT approval_id, action_id FROM approval_requests JOIN proposed_actions USING(action_id) WHERE action_type='CHANGE_RECORDED_GRADE'",
        )[0]
        approvals.record_decision(DecisionInput(approval_id=grade_app_id, action_id=grade_act_id, idempotency_key="f13-app", decision="APPROVE"), principal=principal)
        r1 = approvals.execute_action(grade_act_id, principal=principal)
        r2 = approvals.execute_action(grade_act_id, principal=principal)
        assert r1 == r2
        assert calls == 1
        assert sql(db, "SELECT grade_revision FROM recorded_grades") == [(1,)]
