"""Gate B4 FastAPI assignment Trigger routes, HTTP 202 loopback timing, and auth tests."""

import asyncio
import json
import socket
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx
import pytest
import uvicorn

from eduflow.api import api as api_module, model_client
from eduflow.api.api import app
from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.approval.schemas import MessageTarget
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.errors import TriggerError
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import grading, qa, specialist_runtime
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.specialist_schemas import GradingDraft, GradingOutcome, GradingRequest

SOURCE_ID = "synthetic-source"
SOURCE_TOKEN = "synthetic-event-source-token"
REVIEWER_ID = "teacher-b4"
REVIEWER_TOKEN = "synthetic-reviewer-token"
EVENT_HEADERS = {"X-EduFlow-Event-Token": SOURCE_TOKEN}
REVIEWER_HEADERS = {"Authorization": f"Bearer {REVIEWER_TOKEN}"}


def sql(db: Path, statement: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()


def make_event_data(
    *,
    event_id: str = "event-b4-1",
    idempotency_key: str = "key-b4-1",
    correlation_id: str = "corr-b4-1",
    submission_id: str = "submission-b4-1",
    submission_revision: int = 1,
    content_ref: str = "submission-content-b4-1",
) -> dict:
    return {
        "event_id": event_id,
        "event_type": "ASSIGNMENT_SUBMISSION",
        "entity_id": submission_id,
        "entity_revision": submission_revision,
        "event_time": "2026-11-26T04:30:00Z",
        "effective_time": "2026-11-26T04:00:00Z",
        "correlation_id": correlation_id,
        "idempotency_key": idempotency_key,
        "payload": {
            "student_id": "student-b4-1",
            "course_id": "course-b4-1",
            "assignment_id": "assignment-b4-1",
            "submission_id": submission_id,
            "submission_revision": submission_revision,
            "submission_content_ref": content_ref,
            "rubric_id": "rubric-b4-1",
            "rubric_version": "v1",
        },
    }


def seed_submission(
    db: Path,
    event_data: dict,
    *,
    with_recipient: bool = True,
    evidence_text: str = "Synthetic assignment evidence",
) -> GradingRequest:
    payload = event_data["payload"]
    request = GradingRequest(
        student_id=payload["student_id"],
        course_id=payload["course_id"],
        assignment_id=payload["assignment_id"],
        submission_id=payload["submission_id"],
        submission_revision=payload["submission_revision"],
        submission_evidence={"line-1": evidence_text},
        rubric={
            "rubric_id": payload["rubric_id"],
            "version": payload["rubric_version"],
            "course_id": payload["course_id"],
            "assignment_id": payload["assignment_id"],
            "criteria": [{"criterion_id": "C1", "description": "Explains the method", "maximum": 10.0}],
        },
    )
    recipient = None
    if with_recipient:
        recipient = MessageTarget(
            student_id=request.student_id,
            course_id=request.course_id,
            recipient_id="synthetic-parent-b4",
            recipient_kind="PARENT",
        )
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO approved_synthetic_recipients
                  (student_id, course_id, recipient_id, recipient_kind)
                VALUES (?, ?, ?, ?)
                """,
                (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind),
            )
    seed_assignment(db, request, content_ref=payload["submission_content_ref"], recipient=recipient)
    return request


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
                "explanation": "Matches rubric expectation.",
            }
        ],
        feedback_draft="Synthetic feedback from Gate B4 grading Worker.",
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


def forbid_live_model_calls(monkeypatch) -> None:
    async def no_model(*args, **kwargs):
        pytest.fail("Gate B4 deterministic tests must not call request_model_turn")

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


def install_mock_worker(monkeypatch, *, error_to_raise: BaseException | None = None):
    calls: list[str] = []

    async def fake_run_grading(request: GradingRequest, *, db_path, run_id: str) -> GradingOutcome:
        calls.append(run_id)
        if error_to_raise is not None:
            raise error_to_raise
        return make_grading_outcome(request, run_id)

    monkeypatch.setattr(grading, "run_grading", fake_run_grading)
    return calls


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
def b4_env(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    checkpoint = tmp_path / "checkpoint.sqlite"
    initialize_database(db)
    event_data = make_event_data()
    seed_submission(db, event_data)
    configure_env(monkeypatch, db, checkpoint, with_reviewer=True)
    forbid_live_model_calls(monkeypatch)
    return db, checkpoint, event_data


@pytest.mark.asyncio
async def test_real_loopback_http_202_returns_before_blocked_worker_and_completes_to_gate_a_review(
    b4_env, monkeypatch,
):
    db, _, event_data = b4_env
    worker_started = asyncio.Event()
    release_worker = asyncio.Event()
    calls: list[str] = []

    async def blocked_grading(request: GradingRequest, *, db_path, run_id: str) -> GradingOutcome:
        calls.append(run_id)
        worker_started.set()
        await release_worker.wait()
        return make_grading_outcome(request, run_id)

    monkeypatch.setattr(grading, "run_grading", blocked_grading)

    async with loopback_client() as client:
        try:
            response = await client.post(
                "/triggers/assignment-submissions",
                json=event_data,
                headers=EVENT_HEADERS,
            )
            # 1. HTTP 202 arrives while the Worker is still blocked (before grading and human approval).
            assert response.status_code == 202
            assert release_worker.is_set() is False
            body = response.json()
            assert body["receipt_scope"] == "DURABLE_EVENT_RECEIPT"
            assert body["dispatch_scheduled"] is True
            assert body["receipt"]["disposition"] == "RESERVED"
            assert body["receipt"]["event_id"] == event_data["event_id"]
            assert "owner_attempt_id" not in response.text
            assert SOURCE_TOKEN not in response.text

            # 2. Durable B2 intake receipt is already committed in SQLite when 202 returns.
            assert sql(db, "SELECT disposition FROM trigger_events WHERE event_id=?", event_data["event_id"]) == [
                ("RESERVED",),
            ]
            assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_reservations") == [(1,)]
            assert sql(db, "SELECT COUNT(*) FROM application_task_results") == [(0,)]
            assert sql(db, "SELECT COUNT(*) FROM approval_requests") == [(0,)]
            assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
            assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

            # 3. BackgroundTasks triggers dispatch; status endpoint reports CLAIMED while blocked.
            await asyncio.wait_for(worker_started.wait(), timeout=5.0)
            claimed_status = await client.get(
                f"/triggers/events/{event_data['event_id']}",
                headers=EVENT_HEADERS,
            )
            assert claimed_status.status_code == 200
            assert claimed_status.json()["dispatch_status"] == "CLAIMED"

            # 4. Release the Worker and poll until durable DISPATCHED + PENDING_APPROVAL rows exist.
            release_worker.set()
            status_body = None
            for _ in range(100):
                polled = await client.get(
                    f"/triggers/events/{event_data['event_id']}",
                    headers=EVENT_HEADERS,
                )
                assert polled.status_code == 200
                status_body = polled.json()
                if status_body["dispatch_status"] == "DISPATCHED":
                    break
                await asyncio.sleep(0.02)
            assert status_body is not None and status_body["dispatch_status"] == "DISPATCHED"
            assert status_body["task_status"] == "SUCCEEDED"
            assert len(status_body["approval_ids"]) == 2
            assert calls == [body["receipt"]["task_id"]]
            assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
            assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

            # 5. Gate A approval endpoints inspect and advance review on the same thread_id.
            grade_approval_id = status_body["approval_ids"][0]
            approval_view = await client.get(f"/approvals/{grade_approval_id}", headers=REVIEWER_HEADERS)
            assert approval_view.status_code == 200
            action_id = approval_view.json()["action_id"]
            decided = await client.post(
                f"/approvals/{grade_approval_id}/decision",
                json={"action_id": action_id, "idempotency_key": "b4-approve-grade", "decision": "APPROVE"},
                headers=REVIEWER_HEADERS,
            )
            assert decided.status_code == 200
            assert decided.json()["decision_committed"] is True
            assert decided.json()["review"]["thread_id"] == body["receipt"]["thread_id"]
            assert decided.json()["review"]["pending_approval_id"] == status_body["approval_ids"][1]
            assert len(calls) == 1
            assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
            assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]
        finally:
            release_worker.set()


@pytest.mark.asyncio
async def test_trigger_http_auth_rejects_missing_wrong_and_reviewer_credentials(b4_env, monkeypatch):
    db, checkpoint, event_data = b4_env
    calls = install_mock_worker(monkeypatch)

    async with asgi_client() as client:
        for headers in (
            {},
            {"X-EduFlow-Event-Token": "wrong-token"},
            {"X-EduFlow-Event-Token": REVIEWER_TOKEN},
            REVIEWER_HEADERS,
        ):
            posted = await client.post("/triggers/assignment-submissions", json=event_data, headers=headers)
            assert posted.status_code == 403
            assert posted.json()["error"]["code"] == "FORBIDDEN"
            assert SOURCE_TOKEN not in posted.text and REVIEWER_TOKEN not in posted.text

            fetched = await client.get(f"/triggers/events/{event_data['event_id']}", headers=headers)
            assert fetched.status_code == 403
            assert fetched.json()["error"]["code"] == "FORBIDDEN"

    assert calls == []
    assert sql(db, "SELECT COUNT(*) FROM trigger_events") == [(0,)]

    # Identical event-source and reviewer tokens must fail closed at startup.
    monkeypatch.setenv("EDUFLOW_EVENT_SOURCE_TOKEN", REVIEWER_TOKEN)
    with pytest.raises(TriggerError, match="unavailable"):
        async with asgi_client():
            pytest.fail("Startup accepted identical reviewer and event-source tokens")

    # With event-source env vars absent, Trigger routes fail closed without breaking /chat.
    monkeypatch.delenv("EDUFLOW_EVENT_SOURCE_ID", raising=False)
    monkeypatch.delenv("EDUFLOW_EVENT_SOURCE_TOKEN", raising=False)
    monkeypatch.delenv("EDUFLOW_REVIEWER_ID", raising=False)
    monkeypatch.delenv("EDUFLOW_REVIEWER_TOKEN", raising=False)
    monkeypatch.delenv("EDUFLOW_CHECKPOINT_DB", raising=False)
    async with asgi_client() as client:
        disabled = await client.post("/triggers/assignment-submissions", json=event_data, headers=EVENT_HEADERS)
        assert disabled.status_code == 503
        assert disabled.json()["error"]["code"] == "PERSISTENCE_UNAVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_body",
    [
        b"{not-json",
        b'{"event_id": "only-one-field"}',
        None,  # replaced with caller-injected academic payload
    ],
)
async def test_trigger_http_invalid_payload_and_malformed_json_return_422_without_dispatch(
    b4_env, monkeypatch, raw_body,
):
    db, _, event_data = b4_env
    calls = install_mock_worker(monkeypatch)
    if raw_body is None:
        tampered = {**event_data, "payload": {**event_data["payload"], "grade": 10}}
        raw_body = json.dumps(tampered).encode("utf-8")

    async with asgi_client() as client:
        unauth = await client.post("/triggers/assignment-submissions", content=raw_body)
        assert unauth.status_code == 403

        invalid = await client.post(
            "/triggers/assignment-submissions",
            content=raw_body,
            headers={**EVENT_HEADERS, "Content-Type": "application/json"},
        )
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "INVALID_EVENT"

    assert calls == []
    assert sql(db, "SELECT COUNT(*) FROM trigger_events") == [(0,)]


@pytest.mark.asyncio
async def test_trigger_http_replay_and_alias_return_canonical_receipt_without_extra_dispatch(b4_env, monkeypatch):
    db, _, event_data = b4_env
    calls = install_mock_worker(monkeypatch)

    async with asgi_client() as client:
        first = await client.post("/triggers/assignment-submissions", json=event_data, headers=EVENT_HEADERS)
        assert first.status_code == 202
        assert first.json()["dispatch_scheduled"] is True
        await app.state.trigger_application.wait_idle()

        replay = await client.post("/triggers/assignment-submissions", json=event_data, headers=EVENT_HEADERS)
        assert replay.status_code == 202
        assert replay.json()["dispatch_scheduled"] is False
        assert replay.json()["receipt"] == first.json()["receipt"]

        alias_event = {
            **event_data,
            "event_id": "event-b4-alias",
            "idempotency_key": "key-b4-alias",
            "correlation_id": "corr-b4-alias",
        }
        alias = await client.post("/triggers/assignment-submissions", json=alias_event, headers=EVENT_HEADERS)
        assert alias.status_code == 202
        assert alias.json()["dispatch_scheduled"] is False
        assert alias.json()["receipt"] == first.json()["receipt"]

        await app.state.trigger_application.wait_idle()
        alias_status = await client.get("/triggers/events/event-b4-alias", headers=EVENT_HEADERS)
        assert alias_status.status_code == 200
        assert alias_status.json()["receipt"] == first.json()["receipt"]
        assert alias_status.json()["dispatch_status"] == "DISPATCHED"

    assert len(calls) == 1
    assert sql(db, "SELECT COUNT(*) FROM trigger_events") == [(1,)]
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_claims") == [(1,)]


@pytest.mark.asyncio
async def test_trigger_http_concurrent_duplicate_submissions_invoke_worker_once(b4_env, monkeypatch):
    db, _, event_data = b4_env
    calls = install_mock_worker(monkeypatch)

    async with asgi_client() as client:
        barrier = asyncio.Barrier(2)

        async def submit():
            await barrier.wait()
            return await client.post("/triggers/assignment-submissions", json=event_data, headers=EVENT_HEADERS)

        left, right = await asyncio.gather(submit(), submit())
        await app.state.trigger_application.wait_idle()

    assert left.status_code == right.status_code == 202
    assert left.json()["receipt"] == right.json()["receipt"]
    assert sorted((left.json()["dispatch_scheduled"], right.json()["dispatch_scheduled"])) == [False, True]
    assert len(calls) == 1
    assert sql(db, "SELECT COUNT(*) FROM trigger_events") == [(1,)]
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_outcomes WHERE status='DISPATCHED'") == [(1,)]


@pytest.mark.asyncio
async def test_trigger_http_idempotency_conflict_returns_409_without_dispatch(b4_env, monkeypatch):
    db, _, event_data = b4_env
    calls = install_mock_worker(monkeypatch)
    second_event = make_event_data(
        event_id="event-b4-2",
        idempotency_key="key-b4-1",  # reused key with different submission
        submission_id="submission-b4-2",
        content_ref="submission-content-b4-2",
    )
    seed_submission(db, second_event)

    async with asgi_client() as client:
        first = await client.post("/triggers/assignment-submissions", json=event_data, headers=EVENT_HEADERS)
        assert first.status_code == 202
        await app.state.trigger_application.wait_idle()

        conflict = await client.post("/triggers/assignment-submissions", json=second_event, headers=EVENT_HEADERS)
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    assert len(calls) == 1
    assert sql(db, "SELECT COUNT(*) FROM trigger_events") == [(1,)]


@pytest.mark.asyncio
async def test_trigger_http_superseded_revision_returns_202_durable_receipt_without_dispatch(b4_env, monkeypatch):
    db, _, event_data = b4_env
    calls = install_mock_worker(monkeypatch)
    rev2 = make_event_data(
        event_id="event-b4-2",
        idempotency_key="key-b4-2",
        correlation_id="corr-b4-2",
        submission_revision=2,
        content_ref="submission-content-b4-2",
    )
    seed_submission(db, rev2, evidence_text="Corrected synthetic evidence")

    async with asgi_client() as client:
        response = await client.post("/triggers/assignment-submissions", json=event_data, headers=EVENT_HEADERS)
        assert response.status_code == 202
        body = response.json()
        assert body["dispatch_scheduled"] is False
        assert body["receipt"]["disposition"] == "SUPERSEDED"
        assert body["receipt"]["task_id"] is None

        status = await client.get(f"/triggers/events/{event_data['event_id']}", headers=EVENT_HEADERS)
        assert status.status_code == 200
        assert status.json()["dispatch_status"] == "SUPERSEDED"

    assert calls == []
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_reservations") == [(0,)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: httpx.ConnectError("PRIVATE_API_SENTINEL"),
        lambda: RuntimeError("PRIVATE_API_SENTINEL"),
    ],
)
async def test_trigger_http_background_worker_failure_preserves_receipt_and_records_safe_audit(
    b4_env, monkeypatch, error_factory,
):
    db, _, event_data = b4_env
    calls = install_mock_worker(monkeypatch, error_to_raise=error_factory())

    async with asgi_client() as client:
        response = await client.post("/triggers/assignment-submissions", json=event_data, headers=EVENT_HEADERS)
        assert response.status_code == 202
        assert response.json()["dispatch_scheduled"] is True
        await app.state.trigger_application.wait_idle()

        status = await client.get(f"/triggers/events/{event_data['event_id']}", headers=EVENT_HEADERS)
        assert status.status_code == 200
        status_body = status.json()
        assert status_body["dispatch_status"] == "FAILED"
        assert status_body["error_code"]
        assert "PRIVATE_API_SENTINEL" not in status.text

    assert len(calls) == 1
    assert sql(db, "SELECT kind FROM trigger_event_audit ORDER BY audit_id") == [
        ("EVENT_RECEIVED",),
        ("DISPATCH_RESERVED",),
        ("DISPATCH_CLAIMED",),
        ("DISPATCH_FAILED",),
    ]
    for table in ("proposed_actions", "approval_requests", "recorded_grades", "simulated_deliveries"):
        assert sql(db, f"SELECT COUNT(*) FROM {table}") == [(0,)]


@pytest.mark.asyncio
async def test_trigger_http_preserves_chat_and_gate_a_routes_and_drains_on_shutdown(b4_env, monkeypatch):
    db, _, event_data = b4_env
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_qa(message, **kwargs):
        return (
            TeachingAnswer(answer="Synthetic answer", key_points=["Point"], needs_teacher_review=False),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    async def slow_grading(request: GradingRequest, *, db_path, run_id: str) -> GradingOutcome:
        entered.set()
        await release.wait()
        return make_grading_outcome(request, run_id)

    monkeypatch.setattr(qa, "run_qa", fake_qa)
    monkeypatch.setattr(api_module, "run_qa", fake_qa)
    monkeypatch.setattr(grading, "run_grading", slow_grading)

    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    shutdown_task = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            chat_resp = await client.post("/chat", json={"message": "Explain equivalent fractions."})
            assert chat_resp.status_code == 200
            assert chat_resp.json()["result"]["answer"] == "Synthetic answer"

            trig_resp = await client.post("/triggers/assignment-submissions", json=event_data, headers=EVENT_HEADERS)
            assert trig_resp.status_code == 202
            await asyncio.wait_for(entered.wait(), timeout=5.0)

        # Trigger lifespan shutdown while background dispatch is still in flight; verify drain completes before exit.
        shutdown_task = asyncio.create_task(lifespan.__aexit__(None, None, None))
        await asyncio.sleep(0.05)
        assert not shutdown_task.done()
        release.set()
        await asyncio.wait_for(shutdown_task, timeout=5.0)
    finally:
        release.set()
        if shutdown_task is None:
            await lifespan.__aexit__(None, None, None)
        elif not shutdown_task.done():
            await shutdown_task

    assert sql(db, "SELECT status FROM trigger_dispatch_outcomes") == [("DISPATCHED",)]
    assert sql(db, "SELECT COUNT(*) FROM approval_requests WHERE status='PENDING_APPROVAL'") == [(2,)]
    assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
    assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]
