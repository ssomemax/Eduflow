"""Deterministic Gate C4 HTTP and CLI interface tests for STUDENT_RISK."""

import asyncio
from contextlib import asynccontextmanager, closing
import io
import json
from pathlib import Path
import socket
import sqlite3
import sys

import httpx
import pytest
import uvicorn

from eduflow.api import model_client
from eduflow.api.api import app
from eduflow.cli.__main__ import main as cli_main
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.risk_sources import seed_risk_enrollment
from eduflow.workers import lesson_preparation, specialist_runtime
from eduflow.workers.specialist_schemas import LessonRequest, LessonResult

from tests.test_risk_trigger import (
    DEFAULT_LESSON_CONTEXT,
    _approved_recipient,
    make_lesson_outcome,
    seed_dev_risk_01,
)

SOURCE_ID = "synthetic-risk-source"
SOURCE_TOKEN = "synthetic-risk-http-source-token"
REVIEWER_ID = "teacher-c4"
REVIEWER_TOKEN = "synthetic-risk-http-reviewer-token"
EVENT_HEADERS = {"X-EduFlow-Event-Token": SOURCE_TOKEN}
REVIEWER_HEADERS = {"Authorization": f"Bearer {REVIEWER_TOKEN}"}


def sql(db: Path, statement: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()


def forbid_live_model_calls(monkeypatch) -> None:
    async def no_model(*args, **kwargs):
        pytest.fail("Gate C4 deterministic interface tests must not call request_model_turn")

    monkeypatch.setattr(model_client, "request_model_turn", no_model)
    monkeypatch.setattr(specialist_runtime, "request_model_turn", no_model)


def configure_env(monkeypatch, db: Path, checkpoint: Path, *, with_reviewer: bool = True) -> None:
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    monkeypatch.delenv("EDUFLOW_RETRIEVAL_INDEX", raising=False)
    monkeypatch.setenv("EDUFLOW_BUSINESS_DB", str(db))
    monkeypatch.setenv("EDUFLOW_CHECKPOINT_DB", str(checkpoint))
    monkeypatch.setenv("EDUFLOW_EVENT_SOURCE_ID", SOURCE_ID)
    monkeypatch.setenv("EDUFLOW_EVENT_SOURCE_TOKEN", SOURCE_TOKEN)
    if with_reviewer:
        monkeypatch.setenv("EDUFLOW_REVIEWER_ID", REVIEWER_ID)
        monkeypatch.setenv("EDUFLOW_REVIEWER_TOKEN", REVIEWER_TOKEN)
    else:
        monkeypatch.delenv("EDUFLOW_REVIEWER_ID", raising=False)
        monkeypatch.delenv("EDUFLOW_REVIEWER_TOKEN", raising=False)


@asynccontextmanager
async def loopback_client():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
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


@asynccontextmanager
async def asgi_client():
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            yield client


@pytest.fixture
def c4_env(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    checkpoint = tmp_path / "checkpoint.sqlite"
    initialize_database(db)
    event_data = seed_dev_risk_01(db, with_recipient=True)
    configure_env(monkeypatch, db, checkpoint, with_reviewer=True)
    forbid_live_model_calls(monkeypatch)
    return db, checkpoint, event_data


@pytest.mark.asyncio
async def test_real_loopback_academic_risk_http_202_returns_before_blocked_worker_and_completes_to_gate_a(
    c4_env, monkeypatch,
):
    db, _, event_data = c4_env
    worker_started = asyncio.Event()
    release_worker = asyncio.Event()
    calls: list[str] = []

    async def blocked_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs) -> LessonResult:
        calls.append(run_id)
        worker_started.set()
        await release_worker.wait()
        return make_lesson_outcome(request, run_id, draft_message="Loopback risk intervention body.")

    monkeypatch.setattr(lesson_preparation, "run_lesson", blocked_lesson)

    async with loopback_client() as client:
        try:
            response = await client.post("/triggers/academic-risk", json=event_data, headers=EVENT_HEADERS)
            assert response.status_code == 202
            assert release_worker.is_set() is False
            body = response.json()
            assert body["receipt_scope"] == "DURABLE_EVENT_RECEIPT"
            assert body["dispatch_scheduled"] is True
            assert body["receipt"]["disposition"] == "RESERVED"
            assert body["risk_case"]["case_id"] == "DEV-RISK-01"
            assert body["risk_case"]["qualifies"] is True
            assert SOURCE_TOKEN not in response.text
            assert REVIEWER_TOKEN not in response.text

            assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]
            assert sql(db, "SELECT COUNT(*) FROM approval_requests") == [(0,)]

            await asyncio.wait_for(worker_started.wait(), timeout=5.0)
            claimed = await client.get(f"/triggers/events/{event_data['event_id']}", headers=EVENT_HEADERS)
            assert claimed.status_code == 200
            assert claimed.json()["dispatch_status"] == "CLAIMED"

            release_worker.set()
            status_body = None
            for _ in range(100):
                polled = await client.get(f"/triggers/events/{event_data['event_id']}", headers=EVENT_HEADERS)
                assert polled.status_code == 200
                status_body = polled.json()
                if status_body["dispatch_status"] == "DISPATCHED":
                    break
                await asyncio.sleep(0.02)
            assert status_body is not None and status_body["dispatch_status"] == "DISPATCHED"
            assert status_body["task_status"] == "SUCCEEDED"
            assert status_body["risk_case"]["case_id"] == "DEV-RISK-01"
            assert len(status_body["approval_ids"]) == 1
            assert calls == [body["receipt"]["task_id"]]
            assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

            approval_id = status_body["approval_ids"][0]
            view = await client.get(f"/approvals/{approval_id}", headers=REVIEWER_HEADERS)
            assert view.status_code == 200
            action_id = view.json()["action_id"]

            decided = await client.post(
                f"/approvals/{approval_id}/decision",
                json={"action_id": action_id, "idempotency_key": "c4-approve", "decision": "APPROVE"},
                headers=REVIEWER_HEADERS,
            )
            assert decided.status_code == 200
            assert decided.json()["review"]["pending_approval_id"] is None
            assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

            executed = await client.post(f"/actions/{action_id}/execute", headers=REVIEWER_HEADERS)
            replayed = await client.post(f"/actions/{action_id}/execute", headers=REVIEWER_HEADERS)
            assert executed.status_code == 200 and replayed.status_code == 200
            assert replayed.json() == executed.json()
            assert sql(db, "SELECT body FROM simulated_deliveries") == [("Loopback risk intervention body.",)]
        finally:
            release_worker.set()


@pytest.mark.asyncio
async def test_risk_http_auth_validation_dedup_and_no_dispatch_status(c4_env, monkeypatch):
    db, _, event_data = c4_env

    async def mock_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs) -> LessonResult:
        return make_lesson_outcome(request, run_id)

    monkeypatch.setattr(lesson_preparation, "run_lesson", mock_lesson)

    async with asgi_client() as client:
        # Auth enforcement
        for headers in ({}, {"X-EduFlow-Event-Token": "wrong"}, {"X-EduFlow-Event-Token": REVIEWER_TOKEN}):
            r = await client.post("/triggers/academic-risk", json=event_data, headers=headers)
            assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN"

        bad_json = await client.post("/triggers/academic-risk", content=b"{bad", headers=EVENT_HEADERS)
        assert bad_json.status_code == 422 and bad_json.json()["error"]["code"] == "INVALID_EVENT"

        missing = {**event_data, "entity_id": "missing-enr"}
        r_missing = await client.post("/triggers/academic-risk", json=missing, headers=EVENT_HEADERS)
        assert r_missing.status_code == 404 and r_missing.json()["error"]["code"] == "NOT_FOUND"

        r1 = await client.post("/triggers/academic-risk", json=event_data, headers=EVENT_HEADERS)
        assert r1.status_code == 202 and r1.json()["dispatch_scheduled"] is True

        # Alias replay
        alias = {**event_data, "event_id": "evt-alias", "idempotency_key": "key-alias"}
        r2 = await client.post("/triggers/academic-risk", json=alias, headers=EVENT_HEADERS)
        assert r2.status_code == 202 and r2.json()["dispatch_scheduled"] is False
        assert r2.json()["receipt"]["event_id"] == event_data["event_id"]

        # Same idempotency key with different payload -> 409
        conflict = {**event_data, "event_id": "evt-conflict", "entity_revision": 99}
        r3 = await client.post("/triggers/academic-risk", json=conflict, headers=EVENT_HEADERS)
        assert r3.status_code == 409 and r3.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

        # Advance enrollment revision without altering evidence -> NO_DISPATCH + reused_case_revision=True
        seed_risk_enrollment(
            db,
            enrollment_id=event_data["entity_id"],
            student_id=event_data["payload"]["student_id"],
            course_id=event_data["payload"]["course_id"],
            evidence_revision=8,
            cutoff_at="2026-11-24T00:00:00Z",
            lesson_context=DEFAULT_LESSON_CONTEXT,
            recipient=_approved_recipient(db, event_data["payload"]["student_id"], event_data["payload"]["course_id"]),
        )
        unchanged = {
            **event_data,
            "event_id": "evt-unchanged-8",
            "entity_revision": 8,
            "idempotency_key": "key-unchanged-8",
        }
        r4 = await client.post("/triggers/academic-risk", json=unchanged, headers=EVENT_HEADERS)
        assert r4.status_code == 202
        assert r4.json()["dispatch_scheduled"] is False
        assert r4.json()["receipt"]["disposition"] == "NO_DISPATCH"
        assert r4.json()["risk_case"]["reused_case_revision"] is True

        st4 = await client.get("/triggers/events/evt-unchanged-8", headers=EVENT_HEADERS)
        assert st4.status_code == 200
        assert st4.json()["dispatch_status"] == "NO_DISPATCH"
        assert st4.json()["receipt"]["task_id"] == r1.json()["receipt"]["task_id"]
        assert st4.json()["risk_case"]["case_id"] == "DEV-RISK-01"


def _run_cli(monkeypatch, argv: list[str], *, stdin_text: str | None = None, token_env: str = "EDUFLOW_CLI_EVENT_SOURCE_TOKEN", token: str = SOURCE_TOKEN) -> tuple[int, dict]:
    monkeypatch.setenv(token_env, token)
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    if stdin_text is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
    code = cli_main(argv)
    return code, json.loads(stdout.getvalue())


def test_cli_submit_risk_no_dispatch_fresh_reopen_manual_recover_and_gate_a_parity(c4_env, monkeypatch):
    db, _, event_data = c4_env

    async def mock_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs) -> LessonResult:
        return make_lesson_outcome(request, run_id, draft_message="CLI risk intervention message.")

    monkeypatch.setattr(lesson_preparation, "run_lesson", mock_lesson)

    # 1. submit-risk --no-dispatch leaves UNSTARTED reservation in SQLite.
    code, body = _run_cli(monkeypatch, ["trigger", "submit-risk", "--no-dispatch"], stdin_text=json.dumps(event_data))
    assert code == 0
    assert body["dispatch_scheduled"] is False
    assert body["dispatch"] is None
    assert body["risk_case"]["case_id"] == "DEV-RISK-01"
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_claims") == [(0,)]

    # 2. Fresh CLI status inspection across reopen shows UNSTARTED with zero auto-replay.
    code_st, body_st = _run_cli(monkeypatch, ["trigger", "status", event_data["event_id"]])
    assert code_st == 0
    assert body_st["dispatch_status"] == "UNSTARTED"
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_claims") == [(0,)]

    # 3. Manual CLI recover runs the Lesson Worker once.
    code_rec, body_rec = _run_cli(monkeypatch, ["trigger", "recover", "--event-id", event_data["event_id"]])
    assert code_rec == 0
    assert body_rec["status"] == "DISPATCHED"
    assert body_rec["claim_kind"] == "MANUAL_RECOVERY"
    assert body_rec["worker_invoked"] is True
    approval_id = body_rec["pending_approval_id"]
    action_id = body_rec["pending_action_id"]

    # Second recover returns ALREADY_CLAIMED without re-invoking Worker.
    code_rec2, body_rec2 = _run_cli(monkeypatch, ["trigger", "recover", "--dispatch-id", body_rec["dispatch_id"]])
    assert code_rec2 == 0
    assert body_rec2["status"] == "ALREADY_CLAIMED"
    assert body_rec2["worker_invoked"] is False

    # 4. Gate A CLI approval and execution.
    code_dec, _ = _run_cli(
        monkeypatch,
        ["approval", "decide", approval_id],
        stdin_text=json.dumps({"action_id": action_id, "idempotency_key": "cli-approve-risk", "decision": "APPROVE"}),
        token_env="EDUFLOW_CLI_REVIEWER_TOKEN",
        token=REVIEWER_TOKEN,
    )
    assert code_dec == 0
    assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

    code_ex, _ = _run_cli(
        monkeypatch,
        ["approval", "execute", action_id],
        token_env="EDUFLOW_CLI_REVIEWER_TOKEN",
        token=REVIEWER_TOKEN,
    )
    assert code_ex == 0
    assert sql(db, "SELECT body FROM simulated_deliveries") == [("CLI risk intervention message.",)]


def test_cli_submit_risk_immediate_dispatch_and_exit_codes(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    checkpoint = tmp_path / "checkpoint.sqlite"
    initialize_database(db)
    event_data = seed_dev_risk_01(db, with_recipient=True)
    configure_env(monkeypatch, db, checkpoint, with_reviewer=True)
    forbid_live_model_calls(monkeypatch)

    async def failing_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs) -> LessonResult:
        raise RuntimeError("boom")

    monkeypatch.setattr(lesson_preparation, "run_lesson", failing_lesson)
    code_fail, body_fail = _run_cli(monkeypatch, ["trigger", "submit-risk"], stdin_text=json.dumps(event_data))
    assert code_fail == 1
    assert body_fail["dispatch_scheduled"] is True
    assert body_fail["dispatch"]["status"] == "FAILED"

    # Second fresh DB: immediate dispatch succeeds -> exit 0.
    db2 = tmp_path / "business2.sqlite"
    cp2 = tmp_path / "checkpoint2.sqlite"
    initialize_database(db2)
    event_2 = seed_dev_risk_01(db2, with_recipient=True)
    configure_env(monkeypatch, db2, cp2, with_reviewer=True)

    async def ok_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs) -> LessonResult:
        return make_lesson_outcome(request, run_id)

    monkeypatch.setattr(lesson_preparation, "run_lesson", ok_lesson)
    code_ok, body_ok = _run_cli(monkeypatch, ["trigger", "submit-risk"], stdin_text=json.dumps(event_2))
    assert code_ok == 0
    assert body_ok["dispatch_scheduled"] is True
    assert body_ok["dispatch"]["status"] == "DISPATCHED"
    assert body_ok["dispatch"]["pending_approval_id"] is not None
