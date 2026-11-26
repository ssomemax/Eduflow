"""Gate B3 deterministic assignment dispatch scaffold and TDD contract tests."""

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from pathlib import Path
from threading import Barrier

import httpx
import pytest
from pydantic import ValidationError

from eduflow.api import model_client
from eduflow.api.schemas import TokenUsage
from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import DecisionInput, MessageTarget
from eduflow.approval.service import ApprovalService
from eduflow.orchestration.checkpointing import open_checkpointer
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.graph import build_graph
from eduflow.orchestration.review import ReviewProgress, ReviewWorkflow
from eduflow.orchestration.schemas import TaskSnapshot
from eduflow.router import routing
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.dispatch import (
    AssignmentDispatcher,
    ClaimResult,
    DispatchOutcome,
    LocalAssignmentDispatcher,
    build_grading_graph_request,
    claim_reservation,
    open_dispatch_connection,
    record_dispatch_outcome,
)
from eduflow.triggers.errors import TriggerError
from eduflow.triggers.intake import AssignmentEventIntake
from eduflow.triggers.schemas import InternalDispatchReservation
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import grading
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.specialist_schemas import GradingDraft, GradingOutcome, GradingRequest

SOURCE_ID = "synthetic-source"
SOURCE_TOKEN = "synthetic-source-token"
REVIEWER_ID = "teacher-b3"
REVIEWER_TOKEN = "synthetic-reviewer-token"


def sql(db: Path, statement: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()


def make_event_data(
    *,
    event_id: str = "event-b3-1",
    idempotency_key: str = "key-b3-1",
    correlation_id: str = "corr-b3-1",
    submission_id: str = "submission-b3-1",
    submission_revision: int = 1,
    content_ref: str = "submission-content-b3-1",
) -> dict:
    return {
        "event_id": event_id,
        "event_type": "ASSIGNMENT_SUBMISSION",
        "entity_id": submission_id,
        "entity_revision": submission_revision,
        "event_time": "2026-11-26T02:30:00Z",
        "effective_time": "2026-11-26T02:00:00Z",
        "correlation_id": correlation_id,
        "idempotency_key": idempotency_key,
        "payload": {
            "student_id": "student-b3-1",
            "course_id": "course-b3-1",
            "assignment_id": "assignment-b3-1",
            "submission_id": submission_id,
            "submission_revision": submission_revision,
            "submission_content_ref": content_ref,
            "rubric_id": "rubric-b3-1",
            "rubric_version": "v1",
        },
    }


def make_grading_request(event_data: dict, *, evidence_text: str = "Synthetic assignment evidence") -> GradingRequest:
    payload = event_data["payload"]
    return GradingRequest(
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


def make_grading_outcome(
    request: GradingRequest,
    run_id: str,
    *,
    score: float = 8.0,
    feedback: str = "Synthetic feedback from grading Worker.",
) -> GradingOutcome:
    draft = GradingDraft(
        submission_id=request.submission_id,
        submission_revision=request.submission_revision,
        rubric_id=request.rubric.rubric_id,
        rubric_version=request.rubric.version,
        rubric_assessments=[
            {
                "criterion_id": request.rubric.criteria[0].criterion_id,
                "score": score,
                "evidence_refs": ["line-1"],
                "explanation": "Matches rubric expectation.",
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


def seed_submission(
    db: Path,
    event_data: dict,
    *,
    with_recipient: bool = False,
    evidence_text: str = "Synthetic assignment evidence",
) -> tuple[GradingRequest, MessageTarget | None]:
    request = make_grading_request(event_data, evidence_text=evidence_text)
    recipient = None
    if with_recipient:
        recipient = MessageTarget(
            student_id=request.student_id,
            course_id=request.course_id,
            recipient_id="synthetic-parent-b3",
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
    seed_assignment(
        db,
        request,
        content_ref=event_data["payload"]["submission_content_ref"],
        recipient=recipient,
    )
    return request, recipient


def forbid_live_model_calls(monkeypatch) -> None:
    monkeypatch.delenv("EDUFLOW_MODEL", raising=False)

    def no_http(*args, **kwargs):
        pytest.fail("Gate B3 deterministic dispatch must not initialize httpx.AsyncClient")

    async def no_model_turn(*args, **kwargs):
        pytest.fail("Gate B3 deterministic dispatch must not call request_model_turn")

    monkeypatch.setattr(httpx, "AsyncClient", no_http)
    monkeypatch.setattr(model_client, "request_model_turn", no_model_turn)


def install_mock_grading_worker(monkeypatch, *, error_to_raise: BaseException | None = None, delay: float = 0.0):
    calls: list[dict] = []

    async def fake_run_grading(request: GradingRequest, *, db_path, run_id: str) -> GradingOutcome:
        calls.append({"run_id": run_id, "request": request.model_copy(deep=True)})
        if delay:
            await asyncio.sleep(delay)
        if error_to_raise is not None:
            raise error_to_raise
        return make_grading_outcome(request, run_id)

    monkeypatch.setattr(grading, "run_grading", fake_run_grading)
    return calls


@asynccontextmanager
async def open_b3_runtime(db: Path, checkpoint: Path):
    approvals = ApprovalService(db, reviewer_id=REVIEWER_ID, reviewer_token=REVIEWER_TOKEN)
    completion = CompletionService(approvals)
    intake = AssignmentEventIntake(completion, source_id=SOURCE_ID, source_token=SOURCE_TOKEN)
    async with open_checkpointer(checkpoint, business_path=db) as saver:
        graph = build_graph(db_path=db, checkpointer=saver, completion=completion)
        workflow = ReviewWorkflow(graph, completion)
        dispatcher = LocalAssignmentDispatcher(workflow, db_path=db)
        yield approvals, completion, intake, workflow, dispatcher


@pytest.fixture
def b3_db(tmp_path: Path) -> tuple[Path, Path, dict, GradingRequest]:
    db = tmp_path / "business.sqlite"
    checkpoint = tmp_path / "checkpoint.sqlite"
    initialize_database(db)
    event_data = make_event_data()
    request, _ = seed_submission(db, event_data, with_recipient=True)
    return db, checkpoint, event_data, request


# ---------------------------------------------------------------------------
# Scaffold, DDL, Seam & Invariant Checks (Expected to PASS in TDD scaffold)
# ---------------------------------------------------------------------------


def test_dispatch_schema_enforces_foreign_keys_primary_attempt_and_immutability(b3_db):
    db, _, event_data, _ = b3_db
    approvals = ApprovalService(db, reviewer_id=REVIEWER_ID, reviewer_token=REVIEWER_TOKEN)
    intake = AssignmentEventIntake(CompletionService(approvals), source_id=SOURCE_ID, source_token=SOURCE_TOKEN)
    _, reservation = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
    assert reservation is not None

    with open_dispatch_connection(db) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO trigger_dispatch_claims
                  (event_id, dispatch_id, task_id, thread_id, correlation_id, claim_kind, claimed_by_attempt_id, claimed_at)
                VALUES (?, ?, ?, ?, ?, 'PRIMARY', ?, '2026-11-26T02:31:00Z')
                """,
                (
                    reservation.event_id,
                    reservation.dispatch_id,
                    reservation.task_id,
                    reservation.thread_id,
                    reservation.correlation_id,
                    "wrong-attempt-id",
                ),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO trigger_dispatch_claims
                  (event_id, dispatch_id, task_id, thread_id, correlation_id, claim_kind, claimed_by_attempt_id, claimed_at)
                VALUES (?, ?, ?, ?, ?, 'PRIMARY', ?, '2026-11-26T02:31:00Z')
                """,
                (
                    reservation.event_id,
                    reservation.dispatch_id,
                    reservation.task_id,
                    "wrong-thread-id",
                    reservation.correlation_id,
                    reservation.owner_attempt_id,
                ),
            )
        with pytest.raises(sqlite3.IntegrityError):
            record_dispatch_outcome(conn, reservation=reservation, status="DISPATCHED")

        conn.execute(
            """
            INSERT INTO trigger_dispatch_claims
              (event_id, dispatch_id, task_id, thread_id, correlation_id, claim_kind, claimed_by_attempt_id, claimed_at)
            VALUES (?, ?, ?, ?, ?, 'PRIMARY', ?, '2026-11-26T02:31:00Z')
            """,
            (
                reservation.event_id,
                reservation.dispatch_id,
                reservation.task_id,
                reservation.thread_id,
                reservation.correlation_id,
                reservation.owner_attempt_id,
            ),
        )
        record_dispatch_outcome(
            conn,
            reservation=reservation,
            status="DISPATCHED",
            completed_at="2026-11-26T02:31:01Z",
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE trigger_dispatch_claims SET claim_kind='MANUAL_RECOVERY'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM trigger_dispatch_claims")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE trigger_dispatch_outcomes SET status='FAILED'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM trigger_dispatch_outcomes")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_build_grading_graph_request_is_typed_and_rejects_non_grading(b3_db):
    _, _, event_data, request = b3_db
    task = TaskSnapshot(
        request_id=event_data["event_id"],
        task_id="task-b3-1",
        position=0,
        worker_type="ASSIGNMENT_GRADING",
        input=request,
    )
    graph_req = build_grading_graph_request(task)
    assert graph_req.intent == "GRADING"
    assert graph_req.request_id == event_data["event_id"]
    assert graph_req.grading_requests == [request]
    graph_req.grading_requests[0].submission_evidence["line-1"] = "mutated"
    assert task.input.submission_evidence["line-1"] == "Synthetic assignment evidence"

    qa_task = TaskSnapshot(
        request_id="req-qa",
        task_id="task-qa",
        position=0,
        worker_type="RAG_QA",
        input="What is the attendance policy?",
    )
    with pytest.raises(TriggerError) as error:
        build_grading_graph_request(qa_task)
    assert error.value.code == "INVALID_DISPATCH_RESERVATION"


def test_claim_and_dispatch_result_invariants(b3_db):
    _, _, event_data, request = b3_db
    reservation = InternalDispatchReservation(
        event_id=event_data["event_id"],
        dispatch_id="disp-1",
        task_id="task-1",
        thread_id="thread-1",
        correlation_id=event_data["correlation_id"],
        owner_attempt_id="attempt-1",
    )
    task = TaskSnapshot(
        request_id=reservation.event_id,
        task_id=reservation.task_id,
        position=0,
        worker_type="ASSIGNMENT_GRADING",
        input=request,
    )
    claimed = ClaimResult(status="CLAIMED", reservation=reservation, task=task, claim_kind="PRIMARY")
    assert claimed.claimed is True
    assert ClaimResult(status="ALREADY_CLAIMED", reservation=reservation).claimed is False

    with pytest.raises(ValueError):
        ClaimResult(status="CLAIMED", reservation=reservation)
    with pytest.raises(ValueError):
        ClaimResult(status="ALREADY_CLAIMED", reservation=reservation, task=task)
    with pytest.raises(ValueError):
        DispatchOutcome(status="DISPATCHED", event_id="e1", worker_invoked=False)
    with pytest.raises(ValueError):
        DispatchOutcome(status="FAILED", error_code=None)
    with pytest.raises(ValueError):
        DispatchOutcome(
            status="ALREADY_CLAIMED",
            worker_invoked=True,
            progress=ReviewProgress(outcomes=[], pending=None, interrupt_id=None),
        )


@pytest.mark.asyncio
async def test_dispatcher_seam_conformance_and_db_path_validation(b3_db, tmp_path: Path):
    db, checkpoint, _, _ = b3_db
    async with open_b3_runtime(db, checkpoint) as (_, _, _, workflow, dispatcher):
        assert isinstance(dispatcher, AssignmentDispatcher)
        assert dispatcher.db_path.resolve() == db.resolve()
        with pytest.raises(ValueError):
            LocalAssignmentDispatcher(workflow, db_path=tmp_path / "other.sqlite")


# ---------------------------------------------------------------------------
# Developer-Owned Gate B3 Behavioral TDD Tests (Failing-First on Stubs)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_winning_reservation_claims_and_dispatches_grading_worker_once_without_llm_routing(b3_db, monkeypatch):
    db, checkpoint, event_data, expected_request = b3_db
    forbid_live_model_calls(monkeypatch)
    calls = install_mock_grading_worker(monkeypatch)

    route_calls = []
    original_classify = routing.classify_request

    def spy_classify(req):
        route_calls.append(req.intent)
        return original_classify(req)

    monkeypatch.setattr(routing, "classify_request", spy_classify)

    async with open_b3_runtime(db, checkpoint) as (_, _, intake, _, dispatcher):
        receipt, reservation = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
        assert receipt.disposition == "RESERVED"
        assert reservation is not None

        outcome = await dispatcher.dispatch_reservation(reservation)

    assert outcome.status == "DISPATCHED"
    assert outcome.claim_kind == "PRIMARY"
    assert outcome.worker_invoked is True
    assert (outcome.event_id, outcome.dispatch_id, outcome.task_id, outcome.thread_id, outcome.correlation_id) == (
        reservation.event_id,
        reservation.dispatch_id,
        reservation.task_id,
        reservation.thread_id,
        reservation.correlation_id,
    )
    assert len(calls) == 1
    assert calls[0]["run_id"] == reservation.task_id
    assert calls[0]["request"] == expected_request
    assert route_calls == ["GRADING"]
    assert sql(db, "SELECT claim_kind, claimed_by_attempt_id FROM trigger_dispatch_claims") == [
        ("PRIMARY", reservation.owner_attempt_id),
    ]
    assert sql(db, "SELECT status, error_code FROM trigger_dispatch_outcomes") == [("DISPATCHED", None)]
    assert sql(db, "SELECT kind FROM trigger_event_audit ORDER BY audit_id") == [
        ("EVENT_RECEIVED",),
        ("DISPATCH_RESERVED",),
        ("DISPATCH_CLAIMED",),
        ("DISPATCH_COMPLETED",),
    ]


@pytest.mark.asyncio
async def test_duplicate_and_alias_intake_replays_trigger_zero_worker_executions(b3_db, monkeypatch):
    db, checkpoint, event_data, _ = b3_db
    forbid_live_model_calls(monkeypatch)
    calls = install_mock_grading_worker(monkeypatch)

    async with open_b3_runtime(db, checkpoint) as (_, _, intake, _, dispatcher):
        receipt, reservation = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
        assert reservation is not None

        replay_receipt, replay_grant = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
        alias_receipt, alias_grant = intake.accept(
            json.dumps({
                **event_data,
                "event_id": "event-b3-alias",
                "idempotency_key": "key-b3-alias",
                "correlation_id": "corr-b3-alias",
            }),
            token=SOURCE_TOKEN,
        )
        assert replay_receipt == receipt and replay_grant is None
        assert alias_receipt == receipt and alias_grant is None

        forged = reservation.model_copy(update={"owner_attempt_id": "forged-attempt-id"})
        with open_dispatch_connection(db) as conn:
            forged_claim = claim_reservation(conn, forged, claim_kind="PRIMARY")
        assert forged_claim == ClaimResult(status="OWNER_MISMATCH", reservation=forged)

        forged_outcome = await dispatcher.dispatch_reservation(forged)
        assert forged_outcome.status == "OWNER_MISMATCH"
        assert forged_outcome.worker_invoked is False
        assert calls == []
        assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_claims") == [(0,)]

        winning = await dispatcher.dispatch_reservation(reservation)
        assert winning.status == "DISPATCHED"
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_redispatching_claimed_or_completed_reservation_does_not_reinvoke_worker(b3_db, monkeypatch):
    db, checkpoint, event_data, _ = b3_db
    forbid_live_model_calls(monkeypatch)
    calls = install_mock_grading_worker(monkeypatch)

    async with open_b3_runtime(db, checkpoint) as (_, _, intake, _, dispatcher):
        _, reservation = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
        assert reservation is not None

        first = await dispatcher.dispatch_reservation(reservation)
        second = await dispatcher.dispatch_reservation(reservation)

        assert first.status == "DISPATCHED" and first.worker_invoked is True
        assert second.status == "ALREADY_CLAIMED" and second.worker_invoked is False
        assert len(calls) == 1

        with open_dispatch_connection(db) as conn:
            third_claim = claim_reservation(conn, reservation, claim_kind="PRIMARY")
        assert third_claim == ClaimResult(status="ALREADY_CLAIMED", reservation=reservation)


@pytest.mark.asyncio
async def test_concurrent_dispatch_barrier_claims_and_executes_worker_once(b3_db, tmp_path: Path, monkeypatch):
    db, checkpoint, event_data, _ = b3_db
    forbid_live_model_calls(monkeypatch)
    calls = install_mock_grading_worker(monkeypatch, delay=0.05)

    async with open_b3_runtime(db, checkpoint) as (_, _, intake, _, dispatcher):
        _, reservation = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
        assert reservation is not None

        barrier = asyncio.Barrier(2)

        async def run_one():
            await barrier.wait()
            return await dispatcher.dispatch_reservation(reservation)

        one, two = await asyncio.gather(run_one(), run_one())

    statuses = sorted((one.status, two.status))
    assert statuses == ["ALREADY_CLAIMED", "DISPATCHED"]
    assert sum(item.worker_invoked for item in (one, two)) == 1
    assert len(calls) == 1
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_claims") == [(1,)]
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_outcomes") == [(1,)]

    # Verify raw claim_reservation atomicity across two independent SQLite connections on threads.
    db2 = tmp_path / "business-threads.sqlite"
    initialize_database(db2)
    event2 = make_event_data(event_id="event-thread-1", idempotency_key="key-thread-1")
    seed_submission(db2, event2)
    intake2 = AssignmentEventIntake(
        CompletionService(ApprovalService(db2, reviewer_id=REVIEWER_ID, reviewer_token=REVIEWER_TOKEN)),
        source_id=SOURCE_ID,
        source_token=SOURCE_TOKEN,
    )
    _, res2 = intake2.accept(json.dumps(event2), token=SOURCE_TOKEN)
    assert res2 is not None
    thread_barrier = Barrier(2, timeout=5)

    def attempt_claim():
        thread_barrier.wait()
        with open_dispatch_connection(db2) as conn:
            return claim_reservation(conn, res2, claim_kind="PRIMARY").status

    with ThreadPoolExecutor(max_workers=2) as pool:
        claim_statuses = sorted(pool.map(lambda _: attempt_claim(), range(2)))
    assert claim_statuses == ["ALREADY_CLAIMED", "CLAIMED"]
    assert sql(db2, "SELECT COUNT(*) FROM trigger_dispatch_claims") == [(1,)]


@pytest.mark.asyncio
async def test_durable_outcomes_and_gate_a_review_handoff_on_same_thread(b3_db, monkeypatch):
    db, checkpoint, event_data, _ = b3_db
    forbid_live_model_calls(monkeypatch)
    calls = install_mock_grading_worker(monkeypatch)

    async with open_b3_runtime(db, checkpoint) as (approvals, _, intake, workflow, dispatcher):
        _, reservation = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
        assert reservation is not None

        outcome = await dispatcher.dispatch_reservation(reservation)
        assert outcome.status == "DISPATCHED"
        assert outcome.progress is not None
        assert outcome.progress.pending is not None
        assert outcome.progress.pending["proposal"]["action_type"] == "CHANGE_RECORDED_GRADE"

        assert sql(db, "SELECT status FROM application_task_results WHERE task_id=?", reservation.task_id) == [
            ("SUCCEEDED",),
        ]
        assert sql(
            db,
            "SELECT action_type, status FROM approval_requests JOIN proposed_actions USING(action_id) "
            "WHERE thread_id=? ORDER BY action_type",
            reservation.thread_id,
        ) == [("CHANGE_RECORDED_GRADE", "PENDING_APPROVAL"), ("RELEASE_MESSAGE", "PENDING_APPROVAL")]
        assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
        assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

        principal = approvals.authenticate_reviewer(REVIEWER_TOKEN)
        first_pending = outcome.progress
        after_grade = await workflow.resume(
            reservation.thread_id,
            first_pending.interrupt_id,
            DecisionInput(
                approval_id=first_pending.pending["approval_id"],
                action_id=first_pending.pending["action_id"],
                idempotency_key="b3-decide-grade",
                decision="APPROVE",
            ),
            principal=principal,
        )
        assert after_grade.pending is not None
        assert after_grade.pending["proposal"]["action_type"] == "RELEASE_MESSAGE"
        assert len(calls) == 1
        assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
        assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]


@pytest.mark.asyncio
async def test_superseded_historical_submission_yields_no_reservation_and_cannot_dispatch(b3_db, monkeypatch):
    db, checkpoint, event_data, request = b3_db
    forbid_live_model_calls(monkeypatch)
    calls = install_mock_grading_worker(monkeypatch)

    rev2_event = make_event_data(
        event_id="event-b3-2",
        idempotency_key="key-b3-2",
        correlation_id="corr-b3-2",
        submission_revision=2,
        content_ref="submission-content-b3-2",
    )
    seed_submission(db, rev2_event, with_recipient=True, evidence_text="Corrected synthetic evidence")

    async with open_b3_runtime(db, checkpoint) as (_, _, intake, _, dispatcher):
        receipt, reservation = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
        assert receipt.disposition == "SUPERSEDED"
        assert reservation is None
        assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_reservations") == [(0,)]

        recovered = await dispatcher.recover_unstarted_reservation(event_id=receipt.event_id)
        assert recovered.status == "NOT_FOUND"
        assert recovered.worker_invoked is False

        forged = InternalDispatchReservation(
            event_id=receipt.event_id,
            dispatch_id="forged-dispatch",
            task_id="forged-task",
            thread_id="forged-thread",
            correlation_id=receipt.correlation_id,
            owner_attempt_id="forged-attempt",
        )
        dispatched = await dispatcher.dispatch_reservation(forged)
        assert dispatched.status == "NOT_FOUND"
        assert dispatched.worker_invoked is False
        assert calls == []


@pytest.mark.asyncio
async def test_correction_revision_dispatches_new_task_and_preserves_prior_pending_proposals(b3_db, monkeypatch):
    db, checkpoint, event_data, _ = b3_db
    forbid_live_model_calls(monkeypatch)
    calls = install_mock_grading_worker(monkeypatch)

    async with open_b3_runtime(db, checkpoint) as (approvals, _, intake, _, dispatcher):
        r1_receipt, r1_res = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
        assert r1_res is not None
        out1 = await dispatcher.dispatch_reservation(r1_res)
        assert out1.status == "DISPATCHED"
        r1_approvals = sql(
            db,
            "SELECT approval_id, action_id FROM approval_requests WHERE thread_id=? ORDER BY action_id",
            r1_res.thread_id,
        )
        assert len(r1_approvals) == 2

        rev2_event = make_event_data(
            event_id="event-b3-2",
            idempotency_key="key-b3-2",
            correlation_id="corr-b3-2",
            submission_revision=2,
            content_ref="submission-content-b3-2",
        )
        seed_submission(db, rev2_event, with_recipient=True, evidence_text="Corrected synthetic evidence")

        r2_receipt, r2_res = intake.accept(json.dumps(rev2_event), token=SOURCE_TOKEN)
        assert r2_res is not None
        assert r2_receipt.event_id != r1_receipt.event_id
        assert r2_res.task_id != r1_res.task_id
        assert r2_res.thread_id != r1_res.thread_id

        out2 = await dispatcher.dispatch_reservation(r2_res)
        assert out2.status == "DISPATCHED"
        assert len(calls) == 2
        assert sql(db, "SELECT COUNT(*) FROM approval_requests WHERE status='PENDING_APPROVAL'") == [(4,)]

        principal = approvals.authenticate_reviewer(REVIEWER_TOKEN)
        stale_approval_id, stale_action_id = r1_approvals[0]
        approvals.record_decision(
            DecisionInput(
                approval_id=stale_approval_id,
                action_id=stale_action_id,
                idempotency_key="approve-stale-r1",
                decision="APPROVE",
            ),
            principal=principal,
        )
        with pytest.raises(ApprovalServiceError) as error:
            approvals.execute_action(stale_action_id, principal=principal)
        assert error.value.code == "STALE_TARGET"
        assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "error_factory"),
    [
        ("expected_transport_error", lambda: httpx.ConnectError("synthetic-private-detail")),
        ("unexpected_runtime_error", lambda: RuntimeError("synthetic-private-detail")),
    ],
)
async def test_worker_and_dispatch_failures_record_durable_audit_without_proposals_or_effects(
    b3_db, monkeypatch, mode, error_factory,
):
    db, checkpoint, event_data, _ = b3_db
    forbid_live_model_calls(monkeypatch)
    calls = install_mock_grading_worker(monkeypatch, error_to_raise=error_factory())

    async with open_b3_runtime(db, checkpoint) as (_, _, intake, _, dispatcher):
        _, reservation = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
        assert reservation is not None

        outcome = await dispatcher.dispatch_reservation(reservation)
        assert outcome.status == "FAILED"
        assert outcome.worker_invoked is True
        assert outcome.error_code
        assert "synthetic-private-detail" not in outcome.error_code

        replay = await dispatcher.dispatch_reservation(reservation)
        assert replay.status == "ALREADY_CLAIMED"
        assert replay.worker_invoked is False

    assert len(calls) == 1
    assert sql(db, "SELECT status, error_code FROM trigger_dispatch_outcomes") == [
        ("FAILED", outcome.error_code),
    ]
    assert sql(db, "SELECT kind FROM trigger_event_audit ORDER BY audit_id") == [
        ("EVENT_RECEIVED",),
        ("DISPATCH_RESERVED",),
        ("DISPATCH_CLAIMED",),
        ("DISPATCH_FAILED",),
    ]
    for table in ("proposed_actions", "approval_requests", "recorded_grades", "simulated_deliveries"):
        assert sql(db, f"SELECT COUNT(*) FROM {table}") == [(0,)]
    with closing(sqlite3.connect(db)) as conn:
        for table in ("trigger_dispatch_outcomes", "trigger_event_audit", "application_task_results"):
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            assert "synthetic-private-detail" not in repr(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup_by", ["event_id", "dispatch_id"])
async def test_crash_before_dispatch_reopen_has_no_auto_replay_and_explicit_recovery_runs_once(
    b3_db, monkeypatch, lookup_by,
):
    db, checkpoint, event_data, _ = b3_db
    forbid_live_model_calls(monkeypatch)
    calls = install_mock_grading_worker(monkeypatch)

    # Phase 1: B2 intake commits reservation, then process/dispatcher drops before dispatch.
    async with open_b3_runtime(db, checkpoint) as (_, _, intake, _, _):
        receipt, reservation = intake.accept(json.dumps(event_data), token=SOURCE_TOKEN)
        assert reservation is not None

    assert sql(db, "SELECT started FROM admitted_completion_tasks") == [(0,)]
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_claims") == [(0,)]

    # Phase 2: Reopen fresh instances against on-disk SQLite; verify zero automatic replay.
    async with open_b3_runtime(db, checkpoint) as (_, _, _, _, reopened_dispatcher):
        assert calls == []
        assert sql(db, "SELECT started FROM admitted_completion_tasks") == [(0,)]
        assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_claims") == [(0,)]
        assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_outcomes") == [(0,)]

        kwargs = {"event_id": receipt.event_id} if lookup_by == "event_id" else {"dispatch_id": reservation.dispatch_id}
        recovered = await reopened_dispatcher.recover_unstarted_reservation(**kwargs)
        assert recovered.status == "DISPATCHED"
        assert recovered.claim_kind == "MANUAL_RECOVERY"
        assert recovered.worker_invoked is True
        assert len(calls) == 1

        second = await reopened_dispatcher.recover_unstarted_reservation(**kwargs)
        assert second.status == "ALREADY_CLAIMED"
        assert second.worker_invoked is False
        assert len(calls) == 1

    assert sql(db, "SELECT claim_kind FROM trigger_dispatch_claims") == [("MANUAL_RECOVERY",)]
    assert sql(db, "SELECT status, error_code FROM trigger_dispatch_outcomes") == [("DISPATCHED", None)]
    assert sql(db, "SELECT kind FROM trigger_event_audit ORDER BY audit_id") == [
        ("EVENT_RECEIVED",),
        ("DISPATCH_RESERVED",),
        ("MANUAL_RECOVERY_CLAIMED",),
        ("DISPATCH_COMPLETED",),
    ]
    assert sql(db, "SELECT status FROM approval_requests") == [("PENDING_APPROVAL",), ("PENDING_APPROVAL",)]
    assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
    assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]
