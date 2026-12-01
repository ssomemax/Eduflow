"""Offline FastAPI, loopback HTTP, and CLI tests for unified interactive requests and task inspection."""

import asyncio
from contextlib import closing
from io import StringIO
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys

import httpx
import pytest
import uvicorn

from eduflow.api import api as api_module, model_client
from eduflow.api.api import app
from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.approval.schemas import MessageTarget
from eduflow.cli import __main__ as cli
from eduflow.orchestration.scheduler import _IN_PROCESS_OWNERS
from eduflow.orchestration.scheduler_schemas import SchedulerConfig, TaskSpec
from eduflow.router import nl_router
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.errors import TriggerError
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

OP_ID = "instructor-op"
OP_TOKEN = "synthetic-operator-token"
REV_ID = "teacher-rev"
REV_TOKEN = "synthetic-reviewer-token"
SRC_ID = "synthetic-event-src"
SRC_TOKEN = "synthetic-event-token"
OP_HEADERS = {"Authorization": f"Bearer {OP_TOKEN}"}
REV_HEADERS = {"Authorization": f"Bearer {REV_TOKEN}"}
SRC_HEADERS = {"X-EduFlow-Event-Token": SRC_TOKEN}


def sql(db: Path, statement: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def configure_env(
    monkeypatch,
    tmp_path: Path,
    *,
    with_trigger: bool = False,
    with_reviewer: bool = True,
) -> tuple[Path, Path]:
    db = tmp_path / "business.sqlite"
    ckpt = tmp_path / "checkpoints.sqlite"
    monkeypatch.setenv("EDUFLOW_MODEL", "qwen3.5:9b")
    monkeypatch.setenv("EDUFLOW_OLLAMA_URL", "http://model.invalid")
    monkeypatch.setenv("EDUFLOW_BUSINESS_DB", str(db))
    monkeypatch.setenv("EDUFLOW_CHECKPOINT_DB", str(ckpt))
    monkeypatch.setenv("EDUFLOW_OPERATOR_ID", OP_ID)
    monkeypatch.setenv("EDUFLOW_OPERATOR_TOKEN", OP_TOKEN)
    if with_reviewer:
        monkeypatch.setenv("EDUFLOW_REVIEWER_ID", REV_ID)
        monkeypatch.setenv("EDUFLOW_REVIEWER_TOKEN", REV_TOKEN)
    else:
        monkeypatch.delenv("EDUFLOW_REVIEWER_ID", raising=False)
        monkeypatch.delenv("EDUFLOW_REVIEWER_TOKEN", raising=False)
    if with_trigger:
        monkeypatch.setenv("EDUFLOW_EVENT_SOURCE_ID", SRC_ID)
        monkeypatch.setenv("EDUFLOW_EVENT_SOURCE_TOKEN", SRC_TOKEN)
    else:
        monkeypatch.delenv("EDUFLOW_EVENT_SOURCE_ID", raising=False)
        monkeypatch.delenv("EDUFLOW_EVENT_SOURCE_TOKEN", raising=False)
    monkeypatch.delenv("EDUFLOW_RETRIEVAL_INDEX", raising=False)
    return db, ckpt


def forbid_live_network(monkeypatch) -> None:
    real_post = httpx.AsyncClient.post

    async def no_chat_post(self, url, *args, **kwargs):
        if "/api/chat" in str(url) or "model.invalid" in str(url) or ":11434" in str(url):
            pytest.fail("Interactive interface tests must not perform live model/network calls")
        return await real_post(self, url, *args, **kwargs)

    async def no_model_turn(*args, **kwargs):
        pytest.fail("Interactive interface tests must not call request_model_turn")

    monkeypatch.setattr(httpx.AsyncClient, "post", no_chat_post)
    monkeypatch.setattr(model_client, "request_model_turn", no_model_turn)
    monkeypatch.setattr(specialist_runtime, "request_model_turn", no_model_turn)
    monkeypatch.setattr(qa, "request_model_turn", no_model_turn)


def stub_router(monkeypatch, **decision):
    async def route(*args, **kwargs):
        return ({"message": {"role": "assistant", "content": json.dumps(decision)}},
                TokenUsage(input_tokens=1, output_tokens=1))

    monkeypatch.setattr(nl_router, "request_model_turn", route)


ROLE_COLLISIONS = [
    ("EDUFLOW_OPERATOR_TOKEN", REV_TOKEN),
    ("EDUFLOW_OPERATOR_TOKEN", SRC_TOKEN),
    ("EDUFLOW_REVIEWER_TOKEN", SRC_TOKEN),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "collision"), ROLE_COLLISIONS, ids=["operator-reviewer", "operator-source", "reviewer-source"])
async def test_fastapi_rejects_role_collisions_before_starting(tmp_path, monkeypatch, role, collision):
    db, _ = configure_env(monkeypatch, tmp_path, with_trigger=True)
    monkeypatch.setenv(role, collision)
    with pytest.raises(TriggerError) as error:
        async with app.router.lifespan_context(app):
            pass
    assert error.value.code == "PERSISTENCE_UNAVAILABLE"
    assert collision not in str(error.value)
    assert not db.exists()


@pytest.mark.parametrize(
    ("role", "token"),
    [*ROLE_COLLISIONS, ("EDUFLOW_OPERATOR_TOKEN", None)],
    ids=["operator-reviewer", "operator-source", "reviewer-source", "reviewer-only"],
)
def test_cli_requires_an_explicit_separate_operator(tmp_path, monkeypatch, capsys, role, token):
    db, _ = configure_env(monkeypatch, tmp_path, with_trigger=True)
    if token is None:
        monkeypatch.delenv("EDUFLOW_OPERATOR_ID")
        monkeypatch.delenv("EDUFLOW_OPERATOR_TOKEN")
    else:
        monkeypatch.setenv(role, token)
    monkeypatch.setenv("EDUFLOW_CLI_OPERATOR_TOKEN", os.environ.get("EDUFLOW_OPERATOR_TOKEN", REV_TOKEN))
    payload = {"text": "A synthetic request", "idempotency_key": "fixture"}
    monkeypatch.setattr(cli.sys, "stdin", StringIO(json.dumps(payload)))
    forbid_live_network(monkeypatch)
    stub_router(monkeypatch, disposition="CLARIFICATION", clarification="Which course?", reason="Clarify")
    exit_code = cli.main(["request", "submit"])

    assert (exit_code, db.exists()) == (1, False)
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "PERSISTENCE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_fastapi_preserves_reviewer_only_mode_without_operator_access(tmp_path, monkeypatch):
    configure_env(monkeypatch, tmp_path)
    monkeypatch.delenv("EDUFLOW_OPERATOR_ID")
    monkeypatch.delenv("EDUFLOW_OPERATOR_TOKEN")
    forbid_live_network(monkeypatch)
    stub_router(monkeypatch, disposition="CLARIFICATION", clarification="Which course?", reason="Clarify")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            assert (await client.get("/approvals/unknown", headers=REV_HEADERS)).status_code == 404
            response = await client.post("/requests", headers=REV_HEADERS, json={
                "text": "A synthetic request", "idempotency_key": "fixture",
            })
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "PERSISTENCE_UNAVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, REV_HEADERS],
                         ids=["missing", "wrong", "reviewer"])
async def test_full_mode_chat_denies_non_operator_credentials(tmp_path, monkeypatch, headers):
    db, _ = configure_env(monkeypatch, tmp_path)
    forbid_live_network(monkeypatch)
    calls = []

    async def qa_answer(message, **kwargs):
        calls.append(message)
        return TeachingAnswer(answer="Synthetic answer", key_points=["Point"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    monkeypatch.setattr(api_module, "run_qa", qa_answer)
    monkeypatch.setattr(qa, "run_qa", qa_answer)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            response = await client.post("/chat", headers=headers, json={"message": "A synthetic question"})
    assert response.status_code in (401, 403)
    assert calls == []
    assert sql(db, "SELECT COUNT(*) FROM tasks") == [(0,)]


@pytest.mark.asyncio
async def test_full_mode_chat_uses_the_shared_queue_and_persists_completion(tmp_path, monkeypatch):
    db, _ = configure_env(monkeypatch, tmp_path, with_reviewer=False)
    forbid_live_network(monkeypatch)
    hold, saturated = asyncio.Event(), asyncio.Event()
    running = 0
    usage = TokenUsage(input_tokens=1, output_tokens=1)

    async def scheduled_qa(message, **kwargs):
        nonlocal running
        if message == "Hold queue fixture":
            running += 1
            if running == 3:
                saturated.set()
            await hold.wait()
        return TeachingAnswer(answer="Scheduled answer", key_points=["Point"], needs_teacher_review=False), usage

    async def legacy_qa(message, **kwargs):
        return TeachingAnswer(answer="Legacy answer", key_points=["Point"], needs_teacher_review=False), usage

    monkeypatch.setattr(qa, "run_qa", scheduled_qa)
    monkeypatch.setattr(api_module, "run_qa", legacy_qa)
    async with app.router.lifespan_context(app):
        orchestrator = app.state.orchestrator
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            try:
                for index in range(35):
                    task_id = f"occupy-{index}"
                    await orchestrator.submit(TaskSpec(task_id=task_id, correlation_id=task_id, origin_type="REQUEST",
                                                       origin_id=task_id, worker_type="RAG_QA", input="Hold queue fixture"))
                await asyncio.wait_for(saturated.wait(), 5)
                assert orchestrator.active_count == 3 and orchestrator.queued_count == 32
                overflow = await client.post("/chat", headers=OP_HEADERS, json={"message": "Overflow"})
                assert overflow.status_code == 503
                assert overflow.json()["error"]["code"] == "QUEUE_FULL"
                assert sql(db, "SELECT COUNT(*) FROM tasks") == [(35,)]
            finally:
                hold.set()
            await orchestrator.collect([f"occupy-{index}" for index in range(35)])
            response = await client.post("/chat", headers=OP_HEADERS, json={"message": "Run inside the scheduler"})

    assert response.status_code == 200
    assert response.json()["result"]["answer"] == "Scheduled answer"
    task_id, status = sql(db, "SELECT task_id, status FROM tasks WHERE task_id NOT LIKE 'occupy-%'")[0]
    assert status == "SUCCEEDED"
    assert sql(db, "SELECT to_status FROM task_audit_events WHERE task_id = ? ORDER BY audit_id", task_id) == [
        ("QUEUED",), ("RUNNING",), ("SUCCEEDED",),
    ]


def test_cli_rejects_standalone_no_wait_before_admission(tmp_path, monkeypatch, capsys):
    db, _ = configure_env(monkeypatch, tmp_path, with_reviewer=False)
    initialize_database(db)
    monkeypatch.setenv("EDUFLOW_CLI_OPERATOR_TOKEN", OP_TOKEN)
    monkeypatch.setattr(cli.sys, "stdin", StringIO(json.dumps({
        "text": "A synthetic question", "idempotency_key": "fixture",
    })))
    forbid_live_network(monkeypatch)
    stub_router(monkeypatch, disposition="DISPATCH", workers=[{"worker_type": "RAG_QA", "query": "A synthetic question"}], reason="Question")
    exit_code = cli.main(["request", "submit", "--no-wait"])

    assert (exit_code, sql(db, "SELECT COUNT(*) FROM tasks")) == (1, [(0,)])
    error = json.loads(capsys.readouterr().out)["error"]
    assert "--no-wait" in error["message"]
    assert sql(db, "SELECT COUNT(*) FROM interactive_requests") == [(0,)]

    async def answer(query, **kwargs):
        return TeachingAnswer(answer="Synthetic answer", key_points=["Point"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    monkeypatch.setattr(qa, "run_qa", answer)
    assert cli.main(["request", "submit"]) == 0
    submitted = json.loads(capsys.readouterr().out)
    assert submitted["tasks"][0]["status"] == "SUCCEEDED"
    task_id = submitted["task_ids"][0]
    assert cli.main(["task", "status", task_id]) == 0
    inspected = json.loads(capsys.readouterr().out)
    assert (inspected["task_id"], inspected["status"]) == (task_id, "SUCCEEDED")


def make_grading_request(submission_id: str = "sub-int-1") -> GradingRequest:
    return GradingRequest(
        student_id="stu-int-1",
        course_id="EP0736",
        assignment_id="assign-int-1",
        submission_id=submission_id,
        submission_revision=1,
        submission_evidence={"line-1": f"Evidence for {submission_id}"},
        rubric={
            "rubric_id": "rubric-int",
            "version": "v1",
            "course_id": "EP0736",
            "assignment_id": "assign-int-1",
            "criteria": [{"criterion_id": "C1", "description": "Clarity", "maximum": 10.0}],
        },
    )


def make_grading_outcome(request: GradingRequest, run_id: str) -> GradingOutcome:
    draft = GradingDraft(
        submission_id=request.submission_id,
        submission_revision=request.submission_revision,
        rubric_id=request.rubric.rubric_id,
        rubric_version=request.rubric.version,
        rubric_assessments=[
            {"criterion_id": "C1", "score": 8.0, "evidence_refs": ["line-1"], "explanation": "Clear proof."}
        ],
        feedback_draft="Good work on problem 1.",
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


def seed_submission(db: Path, submission_id: str = "sub-int-1") -> GradingRequest:
    initialize_database(db)
    req = make_grading_request(submission_id)
    recipient = MessageTarget(
        student_id=req.student_id,
        course_id=req.course_id,
        recipient_id="parent-int-1",
        recipient_kind="PARENT",
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)",
            (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind),
        )
    seed_assignment(db, req, content_ref=f"ref-{submission_id}", recipient=recipient)
    return req


@pytest.mark.asyncio
async def test_fastapi_interactive_grading_to_approval_zero_slot_hold_and_zero_unauthorized_effects(
    tmp_path: Path, monkeypatch,
):
    forbid_live_network(monkeypatch)
    db, _ = configure_env(monkeypatch, tmp_path)
    seed_submission(db, "sub-int-grade")

    router_calls = 0

    async def fake_router(client, **kwargs):
        nonlocal router_calls
        router_calls += 1
        user_msg = json.loads(kwargs["messages"][1]["content"])
        if "Grade" in user_msg["text"]:
            content = json.dumps(
                {
                    "disposition": "DISPATCH",
                    "workers": [{"worker_type": "ASSIGNMENT_GRADING", "submission_id": "sub-int-grade"}],
                    "reason": "Submission grade requested.",
                }
            )
        elif "Clarify" in user_msg["text"]:
            content = json.dumps(
                {
                    "disposition": "CLARIFICATION",
                    "workers": [],
                    "clarification": "Which course policy or submission do you mean?",
                    "reason": "Ambiguous input.",
                }
            )
        else:
            content = json.dumps(
                {
                    "disposition": "DISPATCH",
                    "workers": [{"worker_type": "RAG_QA", "query": user_msg["text"]}],
                    "reason": "Policy question.",
                }
            )
        return (
            {"message": {"role": "assistant", "content": content}},
            TokenUsage(input_tokens=10, output_tokens=5),
        )

    qa_started = 0
    all_three = asyncio.Event()
    release_qa = asyncio.Event()

    async def fake_grade(request: GradingRequest, *, db_path, run_id: str):
        return make_grading_outcome(request, run_id)

    async def overlap_qa(query: str, **kwargs):
        nonlocal qa_started
        qa_started += 1
        if qa_started == 3:
            all_three.set()
        await release_qa.wait()
        return (
            TeachingAnswer(answer=f"Answer:{query}", key_points=["K"], needs_teacher_review=False),
            TokenUsage(input_tokens=5, output_tokens=5),
        )

    monkeypatch.setattr(nl_router, "request_model_turn", fake_router)
    monkeypatch.setattr(grading, "run_grading", fake_grade)
    monkeypatch.setattr(qa, "run_qa", overlap_qa)

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as client:
            # 1. Unauthorized / spoofed actor / malformed input checks
            assert (await client.post("/requests", json={"idempotency_key": "k0", "text": "Hi"})).status_code == 403
            assert (await client.post("/requests", headers={"Authorization": "Bearer wrong"}, json={"idempotency_key": "k0", "text": "Hi"})).status_code == 403
            assert (await client.post("/requests", headers=OP_HEADERS, json={"idempotency_key": "k0", "actor_id": "spoof", "text": "Hi"})).status_code == 403
            assert (await client.post("/requests", headers=OP_HEADERS, json={"idempotency_key": "k0", "text": "   "})).status_code == 422

            # 2. Clarification returns 200 with zero tasks created
            clar_resp = await client.post(
                "/requests",
                headers=OP_HEADERS,
                json={"idempotency_key": "clar-1", "text": "Clarify something vague"},
            )
            assert clar_resp.status_code == 200
            assert clar_resp.json()["disposition"] == "CLARIFICATION"
            assert clar_resp.json()["workers"] == []
            assert clar_resp.json()["task_ids"] == []
            assert sql(db, "SELECT COUNT(*) FROM tasks") == [(0,)]

            # 3. Interactive Grading via POST /requests -> HTTP 202 -> PENDING_APPROVAL
            grade_resp = await client.post(
                "/requests",
                headers=OP_HEADERS,
                json={
                    "idempotency_key": "grade-1",
                    "text": "Grade submission sub-int-grade please.",
                    "submission_refs": [{"submission_id": "sub-int-grade"}],
                },
            )
            assert grade_resp.status_code == 202
            grade_body = grade_resp.json()
            assert grade_body["workers"] == ["ASSIGNMENT_GRADING"]
            task_id = grade_body["task_ids"][0]

            # Exact replay and idempotency conflict via HTTP
            replay = await client.post(
                "/requests",
                headers=OP_HEADERS,
                json={
                    "idempotency_key": "grade-1",
                    "text": "Grade submission sub-int-grade please.",
                    "submission_refs": [{"submission_id": "sub-int-grade"}],
                },
            )
            assert replay.status_code == 202 and replay.json()["replayed"] is True
            assert replay.json()["request_id"] == grade_body["request_id"]
            assert router_calls == 2

            conflict = await client.post(
                "/requests",
                headers=OP_HEADERS,
                json={"idempotency_key": "grade-1", "text": "Different text under same key"},
            )
            assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

            # Wait for grading task terminal inspection
            inspected = None
            for _ in range(100):
                r = await client.get(f"/tasks/{task_id}", headers=OP_HEADERS)
                assert r.status_code == 200
                if r.json()["status"] == "SUCCEEDED":
                    inspected = r.json()
                    break
                await asyncio.sleep(0.02)
            assert inspected is not None
            assert [e["to_status"] for e in inspected["audit_events"]] == ["QUEUED", "RUNNING", "SUCCEEDED"]
            assert len(inspected["approval_ids"]) == 2
            assert app.state.orchestrator.active_count == 0
            assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
            assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

            # 4. While approvals wait PENDING_APPROVAL, 3 Q&A requests run at full concurrency (0 slots held by pending reviews)
            for i in range(3):
                qa_r = await client.post(
                    "/requests",
                    headers=OP_HEADERS,
                    json={"idempotency_key": f"qa-conc-{i}", "text": f"Policy question {i}?"},
                )
                assert qa_r.status_code == 202
            await asyncio.wait_for(all_three.wait(), timeout=2.0)
            assert app.state.orchestrator.active_count == 3
            assert app.state.orchestrator.peak_active == 3
            release_qa.set()

            # 5. Human approves and executes grade proposal via Gate A
            grade_app_id, grade_act_id = sql(
                db,
                "SELECT approval_id, action_id FROM approval_requests JOIN proposed_actions USING(action_id) "
                "WHERE origin_id = ? AND action_type = 'CHANGE_RECORDED_GRADE'",
                task_id,
            )[0]
            dec = await client.post(
                f"/approvals/{grade_app_id}/decision",
                headers=REV_HEADERS,
                json={"action_id": grade_act_id, "idempotency_key": "app-dec-1", "decision": "APPROVE"},
            )
            assert dec.status_code == 200
            exe = await client.post(f"/actions/{grade_act_id}/execute", headers=REV_HEADERS)
            assert exe.status_code == 200
            assert sql(db, "SELECT score, grade_revision FROM recorded_grades") == [(8.0, 1)]
            assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]
            assert (await client.get("/tasks/nonexistent-task", headers=OP_HEADERS)).status_code == 404


@pytest.mark.asyncio
async def test_fastapi_shared_global_cap_queue_full_no_phantom_rows_and_fault_inspection(
    tmp_path: Path, monkeypatch,
):
    forbid_live_network(monkeypatch)
    db, _ = configure_env(monkeypatch, tmp_path, with_trigger=True)
    req_trig = seed_submission(db, "sub-cap-trig")

    hold = asyncio.Event()
    three_active = asyncio.Event()
    active_seen = 0

    async def slow_qa(query: str, **kwargs):
        nonlocal active_seen
        active_seen += 1
        if active_seen == 3:
            three_active.set()
        await hold.wait()
        if "explode" in query:
            raise RuntimeError("SECRET_INTERNAL_TRACEBACK_MARKER")
        if "sleep-timeout" in query:
            await asyncio.sleep(5.0)
        return TeachingAnswer(answer=f"Ok:{query}", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    async def fake_grade(request: GradingRequest, *, db_path, run_id: str):
        await hold.wait()
        return make_grading_outcome(request, run_id)

    async def qa_router(client, **kwargs):
        text = json.loads(kwargs["messages"][1]["content"])["text"]
        return (
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "disposition": "DISPATCH",
                            "workers": [{"worker_type": "RAG_QA", "query": text}],
                            "reason": "Q&A.",
                        }
                    ),
                }
            },
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(qa, "run_qa", slow_qa)
    monkeypatch.setattr(grading, "run_grading", fake_grade)
    monkeypatch.setattr(nl_router, "request_model_turn", qa_router)

    async with app.router.lifespan_context(app):
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
            ) as client:
                # 1 trigger + 2 interactive requests fill 3 active slots globally
                trig_ev = {
                    "event_id": "ev-cap-1",
                    "event_type": "ASSIGNMENT_SUBMISSION",
                    "entity_id": "sub-cap-trig",
                    "entity_revision": 1,
                    "event_time": "2026-11-28T00:00:00Z",
                    "effective_time": "2026-11-28T00:00:00Z",
                    "payload": {
                        "student_id": req_trig.student_id,
                        "course_id": req_trig.course_id,
                        "assignment_id": req_trig.assignment_id,
                        "submission_id": req_trig.submission_id,
                        "submission_revision": 1,
                        "submission_content_ref": "ref-sub-cap-trig",
                        "rubric_id": req_trig.rubric.rubric_id,
                        "rubric_version": req_trig.rubric.version,
                    },
                    "correlation_id": "corr-cap-trig",
                    "idempotency_key": "idem-cap-trig",
                }
                assert (await client.post("/triggers/assignment-submissions", headers=SRC_HEADERS, json=trig_ev)).status_code == 202
                r1 = await client.post("/requests", headers=OP_HEADERS, json={"idempotency_key": "act-1", "text": "hold-1"})
                r2 = await client.post("/requests", headers=OP_HEADERS, json={"idempotency_key": "act-2", "text": "hold-2"})
                assert r1.status_code == 202 and r2.status_code == 202

                # Wait until at least the 2 interactive tasks + 1 trigger task hold 3 slots
                while app.state.orchestrator.active_count < 3:
                    await asyncio.sleep(0.01)

                # Fill all 32 queue positions
                queued_task_ids = []
                for idx in range(32):
                    qr = await client.post(
                        "/requests",
                        headers=OP_HEADERS,
                        json={"idempotency_key": f"q-{idx}", "text": "explode" if idx == 0 else f"wait-{idx}"},
                    )
                    assert qr.status_code == 202
                    queued_task_ids.append(qr.json()["task_ids"][0])

                assert sql(db, "SELECT COUNT(*) FROM tasks") == [(35,)]
                assert sql(db, "SELECT COUNT(*) FROM interactive_requests") == [(34,)]

                # 36th task via POST /requests -> 503 QUEUE_FULL with ZERO phantom rows
                full_resp = await client.post(
                    "/requests",
                    headers=OP_HEADERS,
                    json={"idempotency_key": "overflow-36", "text": "This must bounce cleanly"},
                )
                assert full_resp.status_code == 503
                assert full_resp.json()["error"]["code"] == "QUEUE_FULL"
                assert sql(db, "SELECT COUNT(*) FROM tasks") == [(35,)]
                assert sql(db, "SELECT COUNT(*) FROM interactive_requests") == [(34,)]
                assert sql(db, "SELECT COUNT(*) FROM interactive_request_tasks") == [(34,)]
                assert app.state.orchestrator.peak_active == 3

                # Release active tasks -> queued tasks finish, and retry under same key succeeds!
                hold.set()
                explode_id = queued_task_ids[0]
                for _ in range(150):
                    r = await client.get(f"/tasks/{explode_id}", headers=OP_HEADERS)
                    if r.json()["status"] == "FAILED":
                        break
                    await asyncio.sleep(0.02)
                exp_body = (await client.get(f"/tasks/{explode_id}", headers=OP_HEADERS)).json()
                assert exp_body["status"] == "FAILED"
                assert exp_body["error_code"] == "WORKER_FAILED"
                assert "SECRET_INTERNAL_TRACEBACK_MARKER" not in json.dumps(exp_body)
                assert [e["to_status"] for e in exp_body["audit_events"]] == ["QUEUED", "RUNNING", "FAILED"]

                retry_resp = await client.post(
                    "/requests",
                    headers=OP_HEADERS,
                    json={"idempotency_key": "overflow-36", "text": "This must bounce cleanly"},
                    params={"wait": "true"},
                )
                assert retry_resp.status_code == 200
                assert retry_resp.json()["tasks"][0]["status"] == "SUCCEEDED"

                # Also verify TIMED_OUT exposure on GET /tasks/{task_id} via scheduler config timeout override
                app.state.orchestrator.config = SchedulerConfig(default_worker_timeout_seconds=0.05)
                to_resp = await client.post(
                    "/requests",
                    headers=OP_HEADERS,
                    json={"idempotency_key": "timeout-req", "text": "sleep-timeout-trigger"},
                )
                assert to_resp.status_code == 202
                to_tid = to_resp.json()["task_ids"][0]
                # Make qa sleep without waiting for hold (which is set)
                to_rec = None
                for _ in range(100):
                    tr = await client.get(f"/tasks/{to_tid}", headers=OP_HEADERS)
                    if tr.json()["status"] == "TIMED_OUT":
                        to_rec = tr.json()
                        break
                    await asyncio.sleep(0.02)
                assert to_rec is not None
                assert to_rec["error_code"] == "TASK_TIMEOUT"
                assert [e["to_status"] for e in to_rec["audit_events"]] == ["QUEUED", "RUNNING", "TIMED_OUT"]
        finally:
            hold.set()


@pytest.mark.asyncio
async def test_real_loopback_http_interactive_202_returns_before_blocked_worker(tmp_path: Path, monkeypatch):
    forbid_live_network(monkeypatch)
    db, _ = configure_env(monkeypatch, tmp_path)
    initialize_database(db)

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs):
        entered.set()
        await release.wait()
        return LessonResult(
            run_id=run_id,
            complete=True,
            needs_teacher_review=False,
            termination_reason="COMPLETE",
            kind="preparation",
            plan=LessonPlan(plan_id=f"lp-{run_id}", revision=1, steps=[PlanStep(step_id="S1", description="Teach", expected_output="Draft", dependencies=[])]),
            completed_steps=[StepResult(step_id="S1", plan_revision=1, status="succeeded", content="Fractions lesson content.", evidence_refs=sorted(request.context.keys()), issues=[])],
            step_attempts=1,
            replans=0,
            usage=TokenUsage(input_tokens=None, output_tokens=None),
        )

    async def lesson_router(client, **kwargs):
        return (
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "disposition": "DISPATCH",
                            "workers": [
                                {
                                    "worker_type": "LESSON_PREPARATION",
                                    "lesson_course_id": "MATH101",
                                    "lesson_topic": "Fractions",
                                    "lesson_objectives": ["Compare unit fractions"],
                                    "lesson_audience": "Grade 5 beginners",
                                }
                            ],
                            "reason": "Direct lesson prep requested.",
                        }
                    ),
                }
            },
            TokenUsage(input_tokens=5, output_tokens=5),
        )

    monkeypatch.setattr(lesson_preparation, "run_lesson", slow_lesson)
    monkeypatch.setattr(nl_router, "request_model_turn", lesson_router)

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serve_task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.01)

        real_client_cls = httpx.AsyncClient
        async with real_client_cls(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as real_http:
            resp = await real_http.post(
                "/requests",
                headers=OP_HEADERS,
                json={"idempotency_key": "loop-lesson-1", "text": "Prepare a unit fractions lesson for Grade 5."},
            )
            assert resp.status_code == 202
            body = resp.json()
            assert body["workers"] == ["LESSON_PREPARATION"]
            tid = body["task_ids"][0]

            await asyncio.wait_for(entered.wait(), timeout=2.0)
            running_view = await real_http.get(f"/tasks/{tid}", headers=OP_HEADERS)
            assert running_view.status_code == 200 and running_view.json()["status"] == "RUNNING"

            release.set()
            final_view = None
            for _ in range(100):
                polled = await real_http.get(f"/tasks/{tid}", headers=OP_HEADERS)
                if polled.json()["status"] == "SUCCEEDED":
                    final_view = polled.json()
                    break
                await asyncio.sleep(0.02)
            assert final_view is not None
            assert final_view["result"]["output"]["kind"] == "preparation"
            assert [e["to_status"] for e in final_view["audit_events"]] == ["QUEUED", "RUNNING", "SUCCEEDED"]
    finally:
        release.set()
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=10.0)


def test_cli_interactive_request_submit_and_task_status_parity(tmp_path: Path, monkeypatch):
    forbid_live_network(monkeypatch)
    db, ckpt = configure_env(monkeypatch, tmp_path)
    seed_submission(db, "sub-cli-int")

    monkeypatch.setenv("EDUFLOW_CLI_OPERATOR_TOKEN", OP_TOKEN)
    monkeypatch.setenv("EDUFLOW_CLI_REVIEWER_TOKEN", REV_TOKEN)

    def run_cli(*args: str, stdin_payload: dict | None = None, check_unlocked: bool = True) -> tuple[int, dict]:
        wrapper = (
            "import json, sys\n"
            "from eduflow.api.schemas import TeachingAnswer, TokenUsage\n"
            "from eduflow.cli.__main__ import main\n"
            "from eduflow.router import nl_router\n"
            "from eduflow.workers import grading, lesson_preparation, qa\n"
            "from eduflow.workers.grading import validate_grading_draft\n"
            "from eduflow.workers.specialist_schemas import GradingDraft, GradingOutcome, LessonPlan, LessonResult, PlanStep, StepResult\n"
            "async def mock_router(client, **kwargs):\n"
            "    text = json.loads(kwargs['messages'][1]['content'])['text']\n"
            "    if 'Grade' in text:\n"
            "        d = {'disposition': 'DISPATCH', 'workers': [{'worker_type': 'ASSIGNMENT_GRADING', 'submission_id': 'sub-cli-int'}], 'reason': 'Grade submission.'}\n"
            "    elif 'lesson' in text:\n"
            "        d = {'disposition': 'DISPATCH', 'workers': [{'worker_type': 'LESSON_PREPARATION', 'lesson_course_id': 'EP0736', 'lesson_topic': 'Loops', 'lesson_objectives': ['Explain for loops'], 'lesson_audience': 'Beginners'}], 'reason': 'Lesson prep.'}\n"
            "    elif 'Clarify' in text:\n"
            "        d = {'disposition': 'CLARIFICATION', 'workers': [], 'clarification': 'Please clarify.', 'reason': 'Ambiguous.'}\n"
            "    elif 'fail_me' in text:\n"
            "        d = {'disposition': 'DISPATCH', 'workers': [{'worker_type': 'RAG_QA', 'query': 'fail_me'}], 'reason': 'Q&A.'}\n"
            "    else:\n"
            "        d = {'disposition': 'DISPATCH', 'workers': [{'worker_type': 'RAG_QA', 'query': text}], 'reason': 'Q&A.'}\n"
            "    return ({'message': {'role': 'assistant', 'content': json.dumps(d)}}, TokenUsage(input_tokens=1, output_tokens=1))\n"
            "async def mock_qa(q, **kw):\n"
            "    if 'fail_me' in q:\n"
            "        raise RuntimeError('CLI_SECRET_ERR')\n"
            "    return TeachingAnswer(answer=f'CLI:{q}', key_points=['K'], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)\n"
            "async def mock_grade(req, *, db_path, run_id):\n"
            "    draft = GradingDraft(submission_id=req.submission_id, submission_revision=req.submission_revision, rubric_id=req.rubric.rubric_id, rubric_version=req.rubric.version, rubric_assessments=[{'criterion_id': 'C1', 'score': 9.0, 'evidence_refs': ['line-1'], 'explanation': 'Solid.'}], feedback_draft='Nice!', uncertainty=[], needs_teacher_review=True)\n"
            "    return GradingOutcome(run_id=run_id, status='proposed', termination_reason='EVALUATION_PASSED', result=validate_grading_draft(draft, req), usage=TokenUsage(input_tokens=None, output_tokens=None))\n"
            "async def mock_lesson(req, *, db_path, run_id, **kw):\n"
            "    return LessonResult(run_id=run_id, complete=True, needs_teacher_review=False, termination_reason='COMPLETE', kind='preparation', plan=LessonPlan(plan_id=f'p-{run_id}', revision=1, steps=[PlanStep(step_id='S1', description='D', expected_output='O', dependencies=[])]), completed_steps=[StepResult(step_id='S1', plan_revision=1, status='succeeded', content='Loop lesson', evidence_refs=sorted(req.context.keys()), issues=[])], step_attempts=1, replans=0, usage=TokenUsage(input_tokens=None, output_tokens=None))\n"
            "nl_router.request_model_turn = mock_router\n"
            "qa.run_qa = mock_qa\n"
            "grading.run_grading = mock_grade\n"
            "lesson_preparation.run_lesson = mock_lesson\n"
            "raise SystemExit(main(sys.argv[1:]))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", wrapper, *args],
            input=json.dumps(stdin_payload) if stdin_payload is not None else "",
            text=True,
            capture_output=True,
            env=dict(os.environ),
            timeout=30,
        )
        if check_unlocked:
            assert _IN_PROCESS_OWNERS == set()
        return proc.returncode, json.loads(proc.stdout)

    # 1. Q&A via CLI
    rc, qa_out = run_cli("request", "submit", stdin_payload={"idempotency_key": "cli-qa", "text": "What is the attendance policy?"})
    assert rc == 0 and qa_out["workers"] == ["RAG_QA"] and qa_out["tasks"][0]["status"] == "SUCCEEDED"

    # 2. Direct Lesson Prep via CLI
    rc, lp_out = run_cli("request", "submit", stdin_payload={"idempotency_key": "cli-lp", "text": "Prepare a loops lesson."})
    assert rc == 0 and lp_out["workers"] == ["LESSON_PREPARATION"] and lp_out["tasks"][0]["status"] == "SUCCEEDED"

    # 3. Clarification via CLI (0 tasks)
    rc, cl_out = run_cli("request", "submit", stdin_payload={"idempotency_key": "cli-cl", "text": "Clarify my request"})
    assert rc == 0 and cl_out["disposition"] == "CLARIFICATION" and cl_out["task_ids"] == []

    # 4. Direct Grading -> PENDING_APPROVAL + 0 unauthorized effects -> task status -> CLI approval execute
    rc, gr_out = run_cli(
        "request",
        "submit",
        stdin_payload={
            "idempotency_key": "cli-gr",
            "text": "Grade sub-cli-int",
            "submission_refs": [{"submission_id": "sub-cli-int"}],
        },
    )
    assert rc == 0 and gr_out["tasks"][0]["status"] == "SUCCEEDED"
    tid = gr_out["task_ids"][0]
    assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
    assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

    rc, st_out = run_cli("task", "status", tid)
    assert rc == 0 and st_out["status"] == "SUCCEEDED" and len(st_out["approval_ids"]) == 2
    assert [e["to_status"] for e in st_out["audit_events"]] == ["QUEUED", "RUNNING", "SUCCEEDED"]

    grade_app_id, grade_act_id = sql(
        db,
        "SELECT approval_id, action_id FROM approval_requests JOIN proposed_actions USING(action_id) "
        "WHERE origin_id = ? AND action_type = 'CHANGE_RECORDED_GRADE'",
        tid,
    )[0]
    rc, dec_out = run_cli(
        "approval", "decide", grade_app_id,
        stdin_payload={"action_id": grade_act_id, "idempotency_key": "cli-dec", "decision": "APPROVE"},
    )
    assert rc == 0 and dec_out["decision"]["decision"] == "APPROVE"
    rc, exe_out = run_cli("approval", "execute", grade_act_id)
    assert rc == 0
    assert exe_out["effect"]["action_type"] == "CHANGE_RECORDED_GRADE"
    assert exe_out["effect"]["grade_revision"] == 1
    assert sql(db, "SELECT score, grade_revision FROM recorded_grades") == [(9.0, 1)]

    # 5. `task status` can inspect DB without acquiring single-owner scheduler lock even while FastAPI/orchestrator holds lock.
    from eduflow.orchestration.scheduler import AsyncOrchestrator
    import asyncio as _asyncio

    async def _hold_lock_and_check():
        holder = AsyncOrchestrator(db)
        await holder.start()
        try:
            rc_ro, ro_out = await _asyncio.to_thread(run_cli, "task", "status", tid, check_unlocked=False)
            assert rc_ro == 0 and ro_out["task_id"] == tid and ro_out["status"] == "SUCCEEDED"
        finally:
            await holder.close()
        assert _IN_PROCESS_OWNERS == set()

    _asyncio.run(_hold_lock_and_check())

    # 5. Failed task returns exit code 1 and safe error via task status
    rc, fail_out = run_cli("request", "submit", stdin_payload={"idempotency_key": "cli-fail", "text": "fail_me"})
    assert rc == 1 and fail_out["tasks"][0]["status"] == "FAILED" and fail_out["tasks"][0]["error_code"] == "WORKER_FAILED"
    rc, fail_st = run_cli("task", "status", fail_out["task_ids"][0])
    assert rc == 0 and fail_st["status"] == "FAILED" and "CLI_SECRET_ERR" not in json.dumps(fail_st)



@pytest.mark.asyncio
async def test_fastapi_operator_only_lifespan_multi_worker_and_partial_queue_full(tmp_path: Path, monkeypatch):
    forbid_live_network(monkeypatch)
    db, _ = configure_env(monkeypatch, tmp_path, with_trigger=False, with_reviewer=False)
    initialize_database(db)

    hold = asyncio.Event()

    async def mock_qa(query: str, **kwargs):
        await hold.wait()
        return TeachingAnswer(answer=f"QA:{query}", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    async def mock_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs):
        return LessonResult(
            run_id=run_id,
            complete=True,
            needs_teacher_review=False,
            termination_reason="COMPLETE",
            kind="preparation",
            plan=LessonPlan(plan_id=f"p-{run_id}", revision=1, steps=[PlanStep(step_id="S1", description="D", expected_output="O", dependencies=[])]),
            completed_steps=[StepResult(step_id="S1", plan_revision=1, status="succeeded", content="Draft.", evidence_refs=sorted(request.context.keys()), issues=[])],
            step_attempts=1,
            replans=0,
            usage=TokenUsage(input_tokens=None, output_tokens=None),
        )

    async def multi_router(client, **kwargs):
        text = json.loads(kwargs["messages"][1]["content"])["text"]
        if "two-worker" in text:
            payload = {
                "disposition": "DISPATCH",
                "workers": [
                    {"worker_type": "RAG_QA", "query": "What is the quiz weight?"},
                    {
                        "worker_type": "LESSON_PREPARATION",
                        "lesson_course_id": "EP0736",
                        "lesson_topic": "Quizzes",
                        "lesson_objectives": ["Explain assessment weights"],
                        "lesson_audience": "Beginners",
                    },
                ],
                "reason": "Multi-worker request.",
            }
        else:
            payload = {
                "disposition": "DISPATCH",
                "workers": [{"worker_type": "RAG_QA", "query": text}],
                "reason": "Single Q&A.",
            }
        return ({"message": {"role": "assistant", "content": json.dumps(payload)}}, TokenUsage(input_tokens=1, output_tokens=1))

    monkeypatch.setattr(qa, "run_qa", mock_qa)
    monkeypatch.setattr(lesson_preparation, "run_lesson", mock_lesson)
    monkeypatch.setattr(nl_router, "request_model_turn", multi_router)

    async with app.router.lifespan_context(app):
        try:
            app.state.orchestrator.config = SchedulerConfig(max_active=1, max_queued=2)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
            ) as client:
                # 1 active + 1 queued -> only 1 queue slot remains (need 2 for multi-worker request -> must reject atomically!)
                assert (await client.post("/requests", headers=OP_HEADERS, json={"idempotency_key": "m-act", "text": "hold-active"})).status_code == 202
                while app.state.orchestrator.active_count < 1:
                    await asyncio.sleep(0.01)
                assert (await client.post("/requests", headers=OP_HEADERS, json={"idempotency_key": "m-q1", "text": "hold-queue-1"})).status_code == 202

                reject = await client.post("/requests", headers=OP_HEADERS, json={"idempotency_key": "m-pair", "text": "Run two-worker batch"})
                assert reject.status_code == 503 and reject.json()["error"]["code"] == "QUEUE_FULL"
                assert sql(db, "SELECT COUNT(*) FROM tasks") == [(2,)]
                assert sql(db, "SELECT COUNT(*) FROM interactive_requests") == [(2,)]

                hold.set()
                ok_multi = await client.post(
                    "/requests",
                    headers=OP_HEADERS,
                    json={"idempotency_key": "m-pair", "text": "Run two-worker batch"},
                    params={"wait": "true"},
                )
                assert ok_multi.status_code == 200
                body = ok_multi.json()
                assert body["workers"] == ["RAG_QA", "LESSON_PREPARATION"]
                assert [t["status"] for t in body["tasks"]] == ["SUCCEEDED", "SUCCEEDED"]
        finally:
            hold.set()
