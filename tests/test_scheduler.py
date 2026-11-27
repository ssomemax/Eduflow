"""Deterministic D10 scheduler tests: DDL, B12 capacity/saturation, budget, global cap, ownership, and HTTP."""
import asyncio
from contextlib import asynccontextmanager, closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from time import monotonic

import httpx
import pytest
import uvicorn

from eduflow.api import model_client
from eduflow.api.api import app
from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.approval.schemas import MessageTarget
from eduflow.orchestration.budget import (
    MODEL_CALL_TIMEOUT_SECONDS,
    WORKER_DEADLINE_MONOTONIC,
    effective_model_timeout,
)
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.graph import build_graph, invoke_graph
from eduflow.orchestration.scheduler import AsyncOrchestrator, open_orchestrator
from eduflow.orchestration.scheduler_errors import SchedulerError
from eduflow.orchestration.scheduler_schemas import SchedulerConfig, TaskSpec
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.risk_sources import (
    LessonContextTemplate,
    seed_assessment_grade,
    seed_attendance_record,
    seed_course_session,
    seed_risk_enrollment,
)
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import grading, lesson_preparation, qa, specialist_runtime
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.lesson_preparation import _risk_citation_token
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

SOURCE_ID = "synthetic-d10-source"
SOURCE_TOKEN = "synthetic-d10-event-token"
REVIEWER_ID = "teacher-d10"
REVIEWER_TOKEN = "synthetic-d10-reviewer-token"
EVENT_HEADERS = {"X-EduFlow-Event-Token": SOURCE_TOKEN}


def sql(db: Path, statement: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()


def forbid_live_model_calls(monkeypatch) -> None:
    async def no_model(*args, **kwargs):
        pytest.fail("Deterministic D10 tests must not call request_model_turn")

    monkeypatch.setattr(model_client, "request_model_turn", no_model)
    monkeypatch.setattr(specialist_runtime, "request_model_turn", no_model)
    monkeypatch.setattr(qa, "request_model_turn", no_model)


def make_grading_request(
    *,
    student_id: str = "student-d10-1",
    course_id: str = "course-d10-1",
    assignment_id: str = "assign-d10-1",
    submission_id: str = "sub-d10-1",
    submission_revision: int = 1,
) -> GradingRequest:
    return GradingRequest(
        student_id=student_id,
        course_id=course_id,
        assignment_id=assignment_id,
        submission_id=submission_id,
        submission_revision=submission_revision,
        submission_evidence={"line-1": f"Evidence for {submission_id}"},
        rubric={
            "rubric_id": "rubric-d10",
            "version": "v1",
            "course_id": course_id,
            "assignment_id": assignment_id,
            "criteria": [{"criterion_id": "C1", "description": "Explains the method", "maximum": 10.0}],
        },
    )


def make_grading_outcome(request: GradingRequest, run_id: str) -> GradingOutcome:
    draft = GradingDraft(
        submission_id=request.submission_id,
        submission_revision=request.submission_revision,
        rubric_id=request.rubric.rubric_id,
        rubric_version=request.rubric.version,
        rubric_assessments=[
            {
                "criterion_id": request.rubric.criteria[0].criterion_id,
                "score": 8.0,
                "evidence_refs": ["line-1"],
                "explanation": "Matches rubric.",
            }
        ],
        feedback_draft="Synthetic D10 feedback.",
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


def make_lesson_request(course_id: str = "course-d10-1") -> LessonRequest:
    return LessonRequest(
        operation="PREPARE",
        course_id=course_id,
        objectives=["Explain equivalent fractions"],
        audience="Fictional Grade 5 learners",
        learning_level="beginner",
        duration_minutes=30,
        context_version="v1",
        context={"note-1": "Equivalent fractions represent the same value."},
    )


def make_lesson_outcome(
    request: LessonRequest,
    run_id: str,
    *,
    draft_message: str | None = None,
) -> LessonResult:
    refs = ["note-1"]
    if request.risk_context is not None:
        refs.extend(_risk_citation_token(request.risk_context, ref) for ref in request.risk_context.evidence_refs)
    return LessonResult(
        run_id=run_id,
        complete=True,
        needs_teacher_review=False,
        termination_reason="COMPLETE",
        kind="preparation",
        plan=LessonPlan(
            plan_id=f"plan-{run_id}",
            revision=1,
            steps=[
                PlanStep(
                    step_id="S1",
                    description="Teach equivalent fractions",
                    expected_output="Practice sheet",
                    dependencies=[],
                )
            ],
        ),
        completed_steps=[
            StepResult(
                step_id="S1",
                plan_revision=1,
                status="succeeded",
                content="Lesson draft content.",
                evidence_refs=refs,
                issues=[],
                failure_code=None,
            )
        ],
        step_attempts=1,
        replans=0,
        usage=TokenUsage(input_tokens=None, output_tokens=None),
        intervention_message_draft=draft_message,
    )


def seed_assignment_event(db: Path, idx: int) -> dict:
    submission_id = f"sub-d10-{idx}"
    content_ref = f"content-d10-{idx}"
    req = make_grading_request(
        student_id=f"stu-d10-{idx}",
        course_id="course-d10-http",
        assignment_id="assign-d10-http",
        submission_id=submission_id,
    )
    recipient = MessageTarget(
        student_id=req.student_id,
        course_id=req.course_id,
        recipient_id=f"parent-d10-{idx}",
        recipient_kind="PARENT",
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)",
            (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind),
        )
    seed_assignment(db, req, content_ref=content_ref, recipient=recipient)
    return {
        "event_id": f"evt-assign-{idx}",
        "event_type": "ASSIGNMENT_SUBMISSION",
        "entity_id": submission_id,
        "entity_revision": 1,
        "event_time": "2026-11-27T01:00:00Z",
        "effective_time": "2026-11-27T00:30:00Z",
        "correlation_id": f"corr-assign-{idx}",
        "idempotency_key": f"key-assign-{idx}",
        "payload": {
            "student_id": req.student_id,
            "course_id": req.course_id,
            "assignment_id": req.assignment_id,
            "submission_id": submission_id,
            "submission_revision": 1,
            "submission_content_ref": content_ref,
            "rubric_id": req.rubric.rubric_id,
            "rubric_version": req.rubric.version,
        },
    }


def seed_risk_event(db: Path, idx: int) -> dict:
    enrollment_id = f"enr-risk-{idx}"
    student_id = f"stu-risk-{idx}"
    course_id = "course-risk-http"
    recipient = MessageTarget(
        student_id=student_id,
        course_id=course_id,
        recipient_id=f"parent-risk-{idx}",
        recipient_kind="PARENT",
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)",
            (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind),
        )
    seed_risk_enrollment(
        db,
        enrollment_id=enrollment_id,
        student_id=student_id,
        course_id=course_id,
        evidence_revision=1,
        cutoff_at="2026-11-27T00:00:00Z",
        lesson_context=LessonContextTemplate(
            objectives=["Prepare fraction intervention"],
            audience="Fictional student",
            learning_level="beginner",
            duration_minutes=20,
            context_version="v1",
            context={"note-1": "Fraction review notes."},
        ),
        recipient=recipient,
    )
    for seq in (1, 2, 3):
        session_id = f"sess-{course_id}-{seq}"
        seed_course_session(
            db, course_id=course_id, session_id=session_id, session_sequence=seq,
            held_at=f"2026-11-0{seq}T09:00:00Z",
        )
        seed_attendance_record(
            db, enrollment_id=enrollment_id, session_id=session_id, record_id=f"att-{idx}-{seq}",
            record_revision=1, status="UNEXCUSED_ABSENCE", finalized=True, evidence_revision=1,
        )
    return {
        "event_id": f"evt-risk-{idx}",
        "event_type": "STUDENT_RISK",
        "entity_id": enrollment_id,
        "entity_revision": 1,
        "event_time": "2026-11-27T01:00:00Z",
        "effective_time": "2026-11-27T00:00:00Z",
        "correlation_id": f"corr-risk-{idx}",
        "idempotency_key": f"key-risk-{idx}",
        "payload": {
            "student_id": student_id,
            "course_id": course_id,
            "changed_evidence_refs": [
                {"kind": "attendance", "record_id": f"att-{idx}-3", "record_revision": 1, "source_id": f"sess-{course_id}-3"}
            ],
        },
    }


@asynccontextmanager
async def loopback_client():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    sock.setblocking(False)
    port = sock.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    server_task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(200):
            if server.started:
                break
            if server_task.done():
                server_task.result()
            await asyncio.sleep(0.01)
        assert server.started
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10.0) as client:
            yield client
    finally:
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=10.0)
        sock.close()


@pytest.mark.asyncio
async def test_scheduler_ddl_transitions_and_immutability(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "scheduler.sqlite"
    initialize_database(db)

    async def ok_qa(query: str, **kwargs):
        return (
            TeachingAnswer(answer=f"Answer for {query}", key_points=["Point 1"], needs_teacher_review=False),
            TokenUsage(input_tokens=5, output_tokens=3),
        )

    monkeypatch.setattr(qa, "run_qa", ok_qa)

    async with open_orchestrator(db) as orch:
        spec = TaskSpec(
            task_id="task-ddl-1",
            correlation_id="corr-ddl-1",
            origin_type="REQUEST",
            origin_id="req-ddl-1",
            worker_type="RAG_QA",
            input="Explain fractions",
        )
        admission = await orch.submit(spec)
        assert admission.status == "QUEUED" and admission.replayed is False
        record = await orch.wait_for_task("task-ddl-1")
        assert record.status == "SUCCEEDED"
        assert record.started_at is not None and record.completed_at is not None
        assert record.error is None and record.result is not None

        audit = orch.get_audit_events("task-ddl-1")
        assert [(e.from_status, e.to_status, e.error_code) for e in audit] == [
            (None, "QUEUED", None),
            ("QUEUED", "RUNNING", None),
            ("RUNNING", "SUCCEEDED", None),
        ]

        for expected_from, to_status in (
            ("SUCCEEDED", "RUNNING"),
            ("SUCCEEDED", "FAILED"),
            ("QUEUED", "SUCCEEDED"),
            ("RUNNING", "QUEUED"),
        ):
            with pytest.raises(SchedulerError) as err:
                orch.transition_task("task-ddl-1", expected_from=expected_from, to_status=to_status)
            assert err.value.code == "INVALID_TASK_TRANSITION"

    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for stmt in (
            "UPDATE tasks SET status = 'RUNNING' WHERE task_id = 'task-ddl-1'",
            "UPDATE tasks SET origin_id = 'tampered' WHERE task_id = 'task-ddl-1'",
            "DELETE FROM tasks WHERE task_id = 'task-ddl-1'",
            "UPDATE task_audit_events SET to_status = 'FAILED'",
            "DELETE FROM task_audit_events",
            "INSERT INTO tasks (task_id, correlation_id, origin_type, origin_id, worker_type, input_json, timeout_seconds, status, created_at) "
            "VALUES ('dup', 'c', 'REQUEST', 'req-ddl-1', 'RAG_QA', '\"hi\"', 60.0, 'QUEUED', '2026-11-27T00:00:00Z')",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(stmt)


@pytest.mark.asyncio
async def test_b12_queue_saturation_no_phantom_row_and_replay_while_full(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "b12.sqlite"
    active_started = asyncio.Event()
    release_active = asyncio.Event()
    active_ids: list[str] = []
    start_order: list[str] = []

    async def gated_qa(query: str, **kwargs):
        start_order.append(query)
        if query.startswith("hold-"):
            active_ids.append(query)
            if len(active_ids) == 3:
                active_started.set()
            await release_active.wait()
        return (
            TeachingAnswer(answer=f"Done {query}", key_points=["P1"], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(qa, "run_qa", gated_qa)

    async with open_orchestrator(db) as orch:
        # 1. Occupy all 3 active slots.
        for i in range(3):
            await orch.submit(
                TaskSpec(
                    task_id=f"active-{i}",
                    correlation_id=f"corr-active-{i}",
                    origin_type="REQUEST",
                    origin_id=f"origin-active-{i}",
                    worker_type="RAG_QA",
                    input=f"hold-{i}",
                )
            )
        await asyncio.wait_for(active_started.wait(), timeout=5.0)
        assert orch.active_count == 3 and orch.peak_active == 3 and orch.queued_count == 0

        # 2. Fill all 32 waiting positions.
        queued_ids = []
        for i in range(32):
            tid = f"queued-{i}"
            queued_ids.append(tid)
            adm = await orch.submit(
                TaskSpec(
                    task_id=tid,
                    correlation_id=f"corr-q-{i}",
                    origin_type="REQUEST",
                    origin_id=f"origin-q-{i}",
                    worker_type="RAG_QA",
                    input=f"wait-{i}",
                )
            )
            assert adm.status == "QUEUED" and adm.replayed is False

        assert orch.queued_count == 32
        assert sql(db, "SELECT COUNT(*) FROM tasks") == [(35,)]
        assert sql(db, "SELECT COUNT(*) FROM task_audit_events") == [(38,)]  # 35 QUEUED + 3 RUNNING

        # 3. 36th submission returns QUEUE_FULL with ZERO phantom task or audit rows.
        extra_spec = TaskSpec(
            task_id="extra-36",
            correlation_id="corr-extra-36",
            origin_type="REQUEST",
            origin_id="origin-extra-36",
            worker_type="RAG_QA",
            input="extra-query",
        )
        with pytest.raises(SchedulerError) as full_err:
            await orch.submit(extra_spec)
        assert full_err.value.code == "QUEUE_FULL"
        assert sql(db, "SELECT COUNT(*) FROM tasks") == [(35,)]
        assert sql(db, "SELECT COUNT(*) FROM task_audit_events") == [(38,)]

        # 4. Replay of an already-accepted origin succeeds even while queue is full.
        replay = await orch.submit(
            TaskSpec(
                task_id="ignored-new-id",
                correlation_id="corr-q-0",
                origin_type="REQUEST",
                origin_id="origin-q-0",
                worker_type="RAG_QA",
                input="wait-0",
            )
        )
        assert replay.replayed is True and replay.task_id == "queued-0" and replay.status == "QUEUED"

        # 5. Conflicting payload on existing origin raises IDEMPOTENCY_CONFLICT.
        with pytest.raises(SchedulerError) as conflict_err:
            await orch.submit(
                TaskSpec(
                    task_id="ignored-conflict",
                    correlation_id="corr-q-0",
                    origin_type="REQUEST",
                    origin_id="origin-q-0",
                    worker_type="RAG_QA",
                    input="different-query",
                )
            )
        assert conflict_err.value.code == "IDEMPOTENCY_CONFLICT"

        # 6. Release active tasks -> queued tasks execute in FIFO order and retry of 36th succeeds.
        release_active.set()
        collected = await orch.collect([*(f"active-{i}" for i in range(3)), *queued_ids])
        assert all(rec.status == "SUCCEEDED" for rec in collected.values())
        assert orch.peak_active == 3

        retried = await orch.submit(extra_spec)
        assert retried.replayed is False and retried.task_id == "extra-36"
        extra_rec = await orch.wait_for_task("extra-36")
        assert extra_rec.status == "SUCCEEDED"
        assert set(start_order[3:35]) == {f"wait-{i}" for i in range(32)}

    # Also verify strict FIFO execution order directly with max_active=1.
    fifo_order: list[str] = []

    async def fifo_qa(query: str, **kwargs):
        fifo_order.append(query)
        return (
            TeachingAnswer(answer=f"FIFO {query}", key_points=["P1"], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(qa, "run_qa", fifo_qa)
    async with open_orchestrator(tmp_path / "fifo.sqlite", config=SchedulerConfig(max_active=1, max_queued=8)) as fifo_orch:
        for i in range(6):
            await fifo_orch.submit(
                TaskSpec(
                    task_id=f"fifo-{i}",
                    correlation_id=f"corr-fifo-{i}",
                    origin_type="REQUEST",
                    origin_id=f"orig-fifo-{i}",
                    worker_type="RAG_QA",
                    input=f"fifo-q-{i}",
                )
            )
        recs = await fifo_orch.collect([f"fifo-{i}" for i in range(6)])
        assert all(r.status == "SUCCEEDED" for r in recs.values())
        assert fifo_order == [f"fifo-q-{i}" for i in range(6)]


@pytest.mark.asyncio
async def test_queue_wait_time_is_excluded_from_worker_execution_budget(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "queue_budget.sqlite"
    first_started = asyncio.Event()

    async def timed_qa(query: str, **kwargs):
        if query == "slow-head":
            first_started.set()
            await asyncio.sleep(0.25)
        else:
            await asyncio.sleep(0.03)
        return (
            TeachingAnswer(answer=f"Answer {query}", key_points=["P1"], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(qa, "run_qa", timed_qa)

    cfg = SchedulerConfig(max_active=1, max_queued=4, default_worker_timeout_seconds=1.0)
    async with open_orchestrator(db, config=cfg) as orch:
        await orch.submit(
            TaskSpec(
                task_id="head-task",
                correlation_id="c-head",
                origin_type="REQUEST",
                origin_id="o-head",
                worker_type="RAG_QA",
                input="slow-head",
                timeout_seconds=1.0,
            )
        )
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        # Wait time in queue (~0.25s) exceeds this task's 0.12s execution timeout.
        await orch.submit(
            TaskSpec(
                task_id="follower-task",
                correlation_id="c-follow",
                origin_type="REQUEST",
                origin_id="o-follow",
                worker_type="RAG_QA",
                input="fast-follow",
                timeout_seconds=0.12,
            )
        )
        records = await orch.collect(["head-task", "follower-task"])
        assert records["head-task"].status == "SUCCEEDED"
        assert records["follower-task"].status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_global_cap_across_concurrent_graph_invocations_and_triggers(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "global_cap.sqlite"
    initialize_database(db)

    active = 0
    observed_peak = 0
    seen_submissions: list[str] = []

    async def mock_qa(message: str, **kwargs):
        nonlocal active, observed_peak
        active += 1
        observed_peak = max(observed_peak, active)
        await asyncio.sleep(0.20)
        active -= 1
        return (
            TeachingAnswer(answer=f"QA:{message}", key_points=["P"], needs_teacher_review=False),
            TokenUsage(input_tokens=2, output_tokens=1),
        )

    async def mock_grading(request: GradingRequest, *, db_path, run_id: str):
        nonlocal active, observed_peak
        active += 1
        observed_peak = max(observed_peak, active)
        seen_submissions.append(request.submission_id)
        await asyncio.sleep(0.20)
        active -= 1
        return make_grading_outcome(request, run_id)

    async def mock_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs):
        nonlocal active, observed_peak
        active += 1
        observed_peak = max(observed_peak, active)
        await asyncio.sleep(0.20)
        active -= 1
        return make_lesson_outcome(request, run_id)

    monkeypatch.setattr(qa, "run_qa", mock_qa)
    monkeypatch.setattr(grading, "run_grading", mock_grading)
    monkeypatch.setattr(lesson_preparation, "run_lesson", mock_lesson)

    async with open_orchestrator(db) as orch:
        graph = build_graph(db_path=db, orchestrator=orch)
        batch1 = [
            make_grading_request(student_id=f"s1-{i}", submission_id=f"sub1-{i}") for i in range(3)
        ]
        batch2 = [
            make_grading_request(student_id=f"s2-{i}", submission_id=f"sub2-{i}") for i in range(3)
        ]

        # Run 2 grading graph fan-outs (with max_concurrency=10), 2 QA graph invocations,
        # and 4 direct orchestrator trigger tasks concurrently.
        tasks = [
            invoke_graph(graph, {"request_id": "g1", "intent": "GRADING", "grading_requests": batch1}, max_concurrency=10),
            invoke_graph(graph, {"request_id": "g2", "intent": "GRADING", "grading_requests": batch2}, max_concurrency=10),
            invoke_graph(graph, {"request_id": "q1", "intent": "QA", "message": "Question 1"}),
            invoke_graph(graph, {"request_id": "q2", "intent": "QA", "message": "Question 2"}),
        ]
        trigger_specs = []
        for idx in range(2):
            trigger_specs.append(
                TaskSpec(
                    task_id=f"trig-grade-{idx}",
                    correlation_id=f"corr-tg-{idx}",
                    origin_type="TRIGGER",
                    origin_id=f"evt-tg-{idx}",
                    worker_type="ASSIGNMENT_GRADING",
                    input=make_grading_request(student_id=f"ts-{idx}", submission_id=f"tsub-{idx}"),
                )
            )
            trigger_specs.append(
                TaskSpec(
                    task_id=f"trig-lesson-{idx}",
                    correlation_id=f"corr-tl-{idx}",
                    origin_type="TRIGGER",
                    origin_id=f"evt-tl-{idx}",
                    worker_type="LESSON_PREPARATION",
                    input=make_lesson_request(),
                )
            )

        async def submit_all_triggers():
            for spec in trigger_specs:
                await orch.submit(spec)
            return await orch.collect([spec.task_id for spec in trigger_specs])

        responses, trigger_records = await asyncio.gather(
            asyncio.gather(*tasks),
            submit_all_triggers(),
        )
        assert all(rec.status == "SUCCEEDED" for rec in trigger_records.values())

        assert observed_peak == 3
        assert orch.peak_active == 3
        assert orch.active_count == 0
        assert [r.submission_id for r in responses[0].results] == ["sub1-0", "sub1-1", "sub1-2"]
        assert [r.submission_id for r in responses[1].results] == ["sub2-0", "sub2-1", "sub2-2"]
        assert all(resp.status == "COMPLETED" for resp in responses)
        assert len(seen_submissions) == 8


@pytest.mark.asyncio
async def test_model_call_timeout_capped_by_30s_default_and_remaining_worker_budget(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    token_deadline = WORKER_DEADLINE_MONOTONIC.set(monotonic() + 50.0)
    token_cap = MODEL_CALL_TIMEOUT_SECONDS.set(30.0)
    try:
        assert effective_model_timeout(45.0) == 30.0
    finally:
        WORKER_DEADLINE_MONOTONIC.reset(token_deadline)
        MODEL_CALL_TIMEOUT_SECONDS.reset(token_cap)

    token_deadline = WORKER_DEADLINE_MONOTONIC.set(monotonic() + 1.5)
    token_cap = MODEL_CALL_TIMEOUT_SECONDS.set(30.0)
    try:
        capped = effective_model_timeout(30.0)
        assert 0.0 < capped <= 1.5
    finally:
        WORKER_DEADLINE_MONOTONIC.reset(token_deadline)
        MODEL_CALL_TIMEOUT_SECONDS.reset(token_cap)

    token_deadline = WORKER_DEADLINE_MONOTONIC.set(monotonic() - 0.1)
    token_cap = MODEL_CALL_TIMEOUT_SECONDS.set(30.0)
    try:
        with pytest.raises(httpx.ReadTimeout):
            effective_model_timeout(30.0)
    finally:
        WORKER_DEADLINE_MONOTONIC.reset(token_deadline)
        MODEL_CALL_TIMEOUT_SECONDS.reset(token_cap)

    # Multi-turn QA via AsyncOrchestrator: second model turn observes remaining budget exhausted -> no 2nd HTTP call.
    db = tmp_path / "budget_qa.sqlite"
    observed_timeouts: list[float] = []

    async def slow_model_turn(client: httpx.AsyncClient, **kwargs):
        observed_timeouts.append(client.timeout.read)
        await asyncio.sleep(0.35)
        return (
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "function": {"name": "get_course_schedule", "arguments": {"course_code": "EP0736"}}}
                    ],
                }
            },
            TokenUsage(input_tokens=5, output_tokens=2),
        )

    monkeypatch.setattr(qa, "request_model_turn", slow_model_turn)

    async with open_orchestrator(db) as orch:
        await orch.submit(
            TaskSpec(
                task_id="qa-budget-1",
                correlation_id="corr-budget-1",
                origin_type="REQUEST",
                origin_id="req-budget-1",
                worker_type="RAG_QA",
                input="When does EP0736 meet?",
                timeout_seconds=0.30,
            )
        )
        rec = await orch.wait_for_task("qa-budget-1")
        assert rec.status in ("TIMED_OUT", "FAILED")
        assert len(observed_timeouts) == 1
        assert observed_timeouts[0] <= 0.30


@pytest.mark.asyncio
async def test_single_owner_enforcement_and_independent_cli_lifecycle(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db1 = tmp_path / "owner1.sqlite"
    db2 = tmp_path / "owner2.sqlite"
    cp2 = tmp_path / "checkpoint2.sqlite"
    initialize_database(db1)
    initialize_database(db2)

    orch1 = AsyncOrchestrator(db1)
    await orch1.start()
    try:
        # In-process second owner rejected cleanly.
        orch_dup = AsyncOrchestrator(db1)
        with pytest.raises(SchedulerError) as err:
            await orch_dup.start()
        assert err.value.code == "SCHEDULER_UNAVAILABLE"

        # Separate OS process second owner against same DB rejected cleanly.
        probe = (
            "import asyncio, sys\n"
            "from eduflow.orchestration.scheduler import AsyncOrchestrator\n"
            "from eduflow.orchestration.scheduler_errors import SchedulerError\n"
            "async def main():\n"
            "    o = AsyncOrchestrator(sys.argv[1])\n"
            "    try:\n"
            "        await o.start()\n"
            "    except SchedulerError as e:\n"
            "        print(e.code)\n"
            "        return 0\n"
            "    await o.close()\n"
            "    return 2\n"
            "raise SystemExit(asyncio.run(main()))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe, str(db1)],
            capture_output=True, text=True, timeout=20,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "SCHEDULER_UNAVAILABLE"

        # CLI running concurrently against separate DB succeeds cleanly.
        evt = seed_assignment_event(db2, 1)
        runner = (
            "import json, sys\n"
            "from eduflow.cli.__main__ import main\n"
            "from eduflow.api.schemas import TokenUsage\n"
            "from eduflow.workers import grading\n"
            "from eduflow.workers.grading import validate_grading_draft\n"
            "from eduflow.workers.specialist_schemas import GradingDraft, GradingOutcome\n"
            "async def fake_grade(request, *, db_path, run_id):\n"
            "    d = GradingDraft(submission_id=request.submission_id, submission_revision=request.submission_revision,\n"
            "        rubric_id=request.rubric.rubric_id, rubric_version=request.rubric.version,\n"
            "        rubric_assessments=[{'criterion_id': 'C1', 'score': 9.0, 'evidence_refs': ['line-1'], 'explanation': 'Ok'}],\n"
            "        feedback_draft='CLI ok', uncertainty=[], needs_teacher_review=True)\n"
            "    return GradingOutcome(run_id=run_id, status='proposed', termination_reason='EVALUATION_PASSED',\n"
            "        result=validate_grading_draft(d, request), usage=TokenUsage(input_tokens=None, output_tokens=None))\n"
            "grading.run_grading = fake_grade\n"
            "raise SystemExit(main(['trigger', 'submit']))\n"
        )
        env = {
            **os.environ,
            "EDUFLOW_BUSINESS_DB": str(db2),
            "EDUFLOW_CHECKPOINT_DB": str(cp2),
            "EDUFLOW_EVENT_SOURCE_ID": SOURCE_ID,
            "EDUFLOW_EVENT_SOURCE_TOKEN": SOURCE_TOKEN,
            "EDUFLOW_CLI_EVENT_SOURCE_TOKEN": SOURCE_TOKEN,
        }
        cli_proc = subprocess.run(
            [sys.executable, "-B", "-c", runner],
            env=env,
            input=json.dumps(evt),
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert cli_proc.returncode == 0, cli_proc.stderr
        cli_out = json.loads(cli_proc.stdout)
        assert cli_out["dispatch"]["status"] == "DISPATCHED"
        assert sql(db2, "SELECT status FROM tasks") == [("SUCCEEDED",)]
    finally:
        await orch1.close()

    # After orch1 closes, a new owner can open db1 cleanly.
    async with open_orchestrator(db1) as orch2:
        assert orch2.is_open


@pytest.mark.asyncio
async def test_real_loopback_http_202_and_queue_full_503_retryability_for_both_triggers(tmp_path: Path, monkeypatch):
    forbid_live_model_calls(monkeypatch)
    db = tmp_path / "loopback_d10.sqlite"
    checkpoint = tmp_path / "loopback_cp_d10.sqlite"
    initialize_database(db)

    assign_events = [seed_assignment_event(db, i) for i in range(35)]
    risk_events = [seed_risk_event(db, i) for i in range(2)]

    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    monkeypatch.delenv("EDUFLOW_RETRIEVAL_INDEX", raising=False)
    monkeypatch.setenv("EDUFLOW_BUSINESS_DB", str(db))
    monkeypatch.setenv("EDUFLOW_CHECKPOINT_DB", str(checkpoint))
    monkeypatch.setenv("EDUFLOW_EVENT_SOURCE_ID", SOURCE_ID)
    monkeypatch.setenv("EDUFLOW_EVENT_SOURCE_TOKEN", SOURCE_TOKEN)
    monkeypatch.setenv("EDUFLOW_REVIEWER_ID", REVIEWER_ID)
    monkeypatch.setenv("EDUFLOW_REVIEWER_TOKEN", REVIEWER_TOKEN)

    workers_started = asyncio.Event()
    release_workers = asyncio.Event()
    started_count = 0

    async def gated_grading(request: GradingRequest, *, db_path, run_id: str) -> GradingOutcome:
        nonlocal started_count
        started_count += 1
        if started_count >= 3:
            workers_started.set()
        await release_workers.wait()
        return make_grading_outcome(request, run_id)

    async def gated_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs) -> LessonResult:
        nonlocal started_count
        started_count += 1
        if started_count >= 3:
            workers_started.set()
        await release_workers.wait()
        return make_lesson_outcome(request, run_id, draft_message="Loopback D10 risk message")

    monkeypatch.setattr(grading, "run_grading", gated_grading)
    monkeypatch.setattr(lesson_preparation, "run_lesson", gated_lesson)

    async with loopback_client() as client:
        try:
            # 1. Submit 1 assignment + 1 risk + 33 more assignments = 35 total (3 active + 32 queued).
            r_assign_0 = await client.post("/triggers/assignment-submissions", json=assign_events[0], headers=EVENT_HEADERS)
            assert r_assign_0.status_code == 202 and release_workers.is_set() is False

            r_risk_0 = await client.post("/triggers/academic-risk", json=risk_events[0], headers=EVENT_HEADERS)
            assert r_risk_0.status_code == 202 and release_workers.is_set() is False

            for evt in assign_events[1:34]:
                res = await client.post("/triggers/assignment-submissions", json=evt, headers=EVENT_HEADERS)
                assert res.status_code == 202 and res.json()["dispatch_scheduled"] is True

            await asyncio.wait_for(workers_started.wait(), timeout=5.0)
            assert app.state.orchestrator.active_count == 3
            assert app.state.orchestrator.queued_count == 32

            # 2. 36th assignment & 36th risk events hit QUEUE_FULL -> 503 with ZERO phantom rows.
            overflow_assign = assign_events[34]
            overflow_risk = risk_events[1]

            rej_a = await client.post("/triggers/assignment-submissions", json=overflow_assign, headers=EVENT_HEADERS)
            assert rej_a.status_code == 503 and rej_a.json()["error"]["code"] == "QUEUE_FULL"
            assert sql(db, "SELECT COUNT(*) FROM tasks") == [(35,)]
            assert sql(db, "SELECT COUNT(*) FROM trigger_events WHERE event_id=?", overflow_assign["event_id"]) == [(0,)]

            rej_r = await client.post("/triggers/academic-risk", json=overflow_risk, headers=EVENT_HEADERS)
            assert rej_r.status_code == 503 and rej_r.json()["error"]["code"] == "QUEUE_FULL"
            assert sql(db, "SELECT COUNT(*) FROM tasks") == [(35,)]
            assert sql(db, "SELECT COUNT(*) FROM trigger_events WHERE event_id=?", overflow_risk["event_id"]) == [(0,)]

            # 3. Replay of an admitted event while saturated still returns HTTP 202 canonical receipt.
            replay = await client.post("/triggers/assignment-submissions", json=assign_events[0], headers=EVENT_HEADERS)
            assert replay.status_code == 202
            assert replay.json()["dispatch_scheduled"] is False
            assert replay.json()["receipt"] == r_assign_0.json()["receipt"]

            # 4. Free capacity and explicitly resubmit exact previously-rejected events -> both succeed!
            release_workers.set()
            await app.state.trigger_application.wait_idle()

            retry_a = await client.post("/triggers/assignment-submissions", json=overflow_assign, headers=EVENT_HEADERS)
            assert retry_a.status_code == 202 and retry_a.json()["dispatch_scheduled"] is True

            retry_r = await client.post("/triggers/academic-risk", json=overflow_risk, headers=EVENT_HEADERS)
            assert retry_r.status_code == 202 and retry_r.json()["dispatch_scheduled"] is True

            await app.state.trigger_application.wait_idle()
            assert app.state.orchestrator.peak_active == 3
            assert sql(db, "SELECT COUNT(*) FROM tasks WHERE status='SUCCEEDED'") == [(37,)]

            st_a = await client.get(f"/triggers/events/{overflow_assign['event_id']}", headers=EVENT_HEADERS)
            st_r = await client.get(f"/triggers/events/{overflow_risk['event_id']}", headers=EVENT_HEADERS)
            assert st_a.json()["dispatch_status"] == "DISPATCHED" and len(st_a.json()["approval_ids"]) == 2
            assert st_r.json()["dispatch_status"] == "DISPATCHED" and len(st_r.json()["approval_ids"]) == 1
        finally:
            release_workers.set()
