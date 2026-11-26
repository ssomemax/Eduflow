"""Gate A2 invariants and executable specifications for the A3 handoff."""
import json
import sqlite3
import subprocess
import sys
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from threading import Barrier

import pytest
from pydantic import ValidationError

from eduflow.approval.schemas import (
    ApprovalDecision, ApprovalRequest, DecisionInput, ExecutionReceipt, ProposedAction, ReplaceFeedbackInput,
)
from eduflow.approval import service as approval_module
from eduflow.approval.service import ApprovalService, ReviewerPrincipal
from eduflow.approval.errors import ApprovalServiceError
from eduflow.storage.sqlite_store import initialize_database


NOW = datetime(2026, 11, 26, tzinfo=timezone.utc)


def grade_proposal(**updates):
    body = dict(
        action_id="grade-action", correlation_id="correlation", origin_type="TASK",
        origin_id="task", proposal_key="grade", action_type="CHANGE_RECORDED_GRADE",
        target={"student_id": "synthetic-A", "course_id": "course", "assignment_id": "assignment"},
        payload={"proposed_score": 9.0, "maximum_score": 10.0},
        preconditions={"kind": "grade", "submission_id": "submission", "submission_revision": 1,
                       "rubric_id": "rubric", "rubric_version": "v1", "expected_grade_revision": None},
        reason="Synthetic proposal",
    )
    body.update(updates)
    return ProposedAction.model_validate(body)


def test_proposal_is_typed_bounded_and_immutable():
    proposal = grade_proposal()
    assert proposal.preconditions.expected_grade_revision is None
    with pytest.raises(ValidationError):
        grade_proposal(payload={"proposed_score": 11.0, "maximum_score": 10.0})
    with pytest.raises(ValidationError):
        grade_proposal(action_type="RELEASE_MESSAGE")
    with pytest.raises(ValidationError):
        proposal.payload.proposed_score = 4.0


def test_teacher_input_rejects_caller_identity_and_requires_rejection_reason():
    with pytest.raises(ValidationError):
        DecisionInput(approval_id="approval", action_id="grade-action", idempotency_key="retry",
                      decision="APPROVE", reviewer_id="caller-claim")
    with pytest.raises(ValidationError):
        DecisionInput(approval_id="approval", action_id="grade-action", idempotency_key="retry",
                      decision="REJECT")
    with pytest.raises(ValidationError):
        ApprovalDecision(
            approval_id="approval", action_id="grade-action", idempotency_key="retry",
            decision="REJECT", decision_id="d", correlation_id="correlation",
            reviewer_id="trusted-teacher", decided_at=NOW,
        )


def test_review_view_binds_exact_proposal_and_requires_state_fields():
    fields = dict(approval_id="approval", action_id="grade-action", correlation_id="correlation",
                  thread_id="thread", created_at=NOW, proposal=grade_proposal())
    assert ApprovalRequest(**fields, status="PENDING_APPROVAL").proposal == grade_proposal()
    with pytest.raises(ValidationError):
        ApprovalRequest(**{**fields, "action_id": "different"}, status="PENDING_APPROVAL")
    with pytest.raises(ValidationError):
        ApprovalRequest(**fields, status="APPROVED")
    with pytest.raises(ValidationError):
        ApprovalRequest(**fields, status="EXECUTED", decision_id="d")


@pytest.mark.parametrize("kind,version_fields", [
    ("grading_feedback", {"submission_id": "s", "submission_revision": 1, "rubric_id": "r", "rubric_version": "v1"}),
    ("risk_intervention", {"case_id": "case", "case_revision": 1, "evidence_fingerprint": "fingerprint", "policy_version": "v1"}),
    ("lesson_message", {"draft_id": "draft", "draft_revision": 1}),
])
def test_release_message_binds_exact_body_and_source_version(kind, version_fields):
    proposal = grade_proposal(
        action_type="RELEASE_MESSAGE",
        target={"student_id": "synthetic-A", "course_id": "course",
                "recipient_kind": "STUDENT", "recipient_id": "synthetic-A"},
        payload={"body": " Review this exact text. "},
        preconditions={"kind": kind, **version_fields},
    )
    assert proposal.payload.body == " Review this exact text. "
    assert proposal.preconditions.model_dump() == {"kind": kind, **version_fields}
    receipt = ExecutionReceipt(
        action_id=proposal.action_id, approval_id="approval", decision_id="decision",
        correlation_id=proposal.correlation_id, executed_at=NOW,
        effect={"action_type": "RELEASE_MESSAGE", "delivery_id": "simulated-delivery"},
    )
    assert receipt.effect.delivery_id == "simulated-delivery"


def test_additive_approval_schema_enforces_sqlite_identities(tmp_path):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO worker_runs (run_id,worker_type,input_json,status) VALUES ('run','LESSON_PREPARATION','{}','RUNNING')")
    initialize_database(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        assert conn.execute("SELECT run_id FROM worker_runs").fetchone() == ("run",)
        sql = """INSERT INTO proposed_actions
            (action_id,correlation_id,origin_type,origin_id,proposal_key,action_type,proposal_json)
            VALUES (?,?, 'TASK','task','grade','CHANGE_RECORDED_GRADE',?)"""
        conn.execute(sql, ("grade-action", "correlation", grade_proposal().model_dump_json()))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, ("another", "correlation", grade_proposal(action_id="another").model_dump_json()))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE proposed_actions SET proposal_json='{}' WHERE action_id='grade-action'")
        request_sql = """INSERT INTO approval_requests
            (approval_id,action_id,correlation_id,thread_id,created_at,status)
            VALUES (?,?,'correlation','thread',?,'PENDING_APPROVAL')"""
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(request_sql, ("wrong", "missing-action", NOW.isoformat()))
        conn.execute(request_sql, ("approval", "grade-action", NOW.isoformat()))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE approval_requests SET thread_id='different' WHERE approval_id='approval'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(request_sql, ("again", "grade-action", NOW.isoformat()))
        decision_sql = """INSERT INTO approval_decisions
            (decision_id,approval_id,action_id,correlation_id,reviewer_id,idempotency_key,decision,decided_at)
            VALUES (?,?,'grade-action','correlation','teacher',?,'APPROVE',?)"""
        conn.execute(decision_sql, ("d", "approval", "retry", NOW.isoformat()))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(decision_sql, ("d2", "approval", "another", NOW.isoformat()))
        receipt_sql = """INSERT INTO approval_execution_receipts
            (action_id,approval_id,decision_id,correlation_id,executed_at,effect_json)
            VALUES ('grade-action','approval','d','correlation',?,'{}')"""
        conn.execute(receipt_sql, (NOW.isoformat(),))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(receipt_sql, (NOW.isoformat(),))


def seed_grade_task(db, proposal, *, extra=(), worker="ASSIGNMENT_GRADING"):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT INTO accepted_approval_tasks VALUES (?, ?, ?, ?, ?)",
                     ("task", "correlation", "thread", worker,
                      json.dumps([p.model_dump(mode="json") for p in (proposal, *extra)])))
        conn.execute("INSERT INTO approval_rubric_versions VALUES ('rubric','v1','course','assignment',10)")
        conn.execute("""INSERT INTO approval_current_submissions
                     VALUES ('submission','synthetic-A','course','assignment',1,'rubric','v1')""")
        conn.execute("""INSERT INTO approved_synthetic_recipients
                     VALUES ('synthetic-A','course','synthetic-parent','PARENT')""")


def test_proposal_acceptance_reuses_the_canonical_approval(tmp_path):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    service = ApprovalService(db)
    proposal = grade_proposal()
    seed_grade_task(db, proposal)
    first = service.accept_proposal(proposal, thread_id="thread")
    assert service.accept_proposal(proposal, thread_id="thread") == first
    assert first.status == "PENDING_APPROVAL" and first.proposal == proposal


def test_decision_and_effect_are_separate_and_execution_replays(tmp_path):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    proposal = grade_proposal()
    seed_grade_task(db, proposal)
    token = "synthetic-test-reviewer-credential"
    service = ApprovalService(db, reviewer_id="trusted-teacher", reviewer_token=token)
    principal = service.authenticate_reviewer(token)
    pending = service.accept_proposal(grade_proposal(), thread_id="thread")
    command = DecisionInput(approval_id=pending.approval_id, action_id=pending.action_id,
                            decision="APPROVE", idempotency_key="retry")
    decision = service.record_decision(command, principal=principal)
    assert service.record_decision(command, principal=principal) == decision
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM approval_execution_receipts").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM recorded_grades").fetchone()[0] == 0
    receipt = service.execute_action(pending.action_id, principal=principal)
    assert service.execute_action(pending.action_id, principal=principal) == receipt
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM approval_execution_receipts").fetchone()[0] == 1
        assert conn.execute("SELECT score, grade_revision FROM recorded_grades").fetchone() == (9.0, 1)


TOKEN = "synthetic-A3-review-credential"


def feedback_proposal(**updates):
    body = dict(action_id="message-action", proposal_key="feedback", action_type="RELEASE_MESSAGE",
                target={"student_id": "synthetic-A", "course_id": "course",
                        "recipient_id": "synthetic-parent", "recipient_kind": "PARENT"},
                payload={"body": " Feedback reviewed exactly as written. "},
                preconditions={"kind": "grading_feedback", "submission_id": "submission",
                               "submission_revision": 1, "rubric_id": "rubric", "rubric_version": "v1"})
    body.update(updates)
    return grade_proposal(**body)


@pytest.fixture
def ledger(tmp_path):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    svc = ApprovalService(db, reviewer_id="teacher", reviewer_token=TOKEN)
    return db, svc, svc.authenticate_reviewer(TOKEN)


def rows(db, sql, args=()):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(sql, args).fetchall()


def command(approval, **updates):
    body = dict(approval_id=approval.approval_id, action_id=approval.action_id,
                decision="APPROVE", idempotency_key=f"key-{approval.action_id}")
    body.update(updates)
    return DecisionInput(**body)


def pending_grade(ledger, proposal=None):
    db, svc, _ = ledger
    proposal = proposal or grade_proposal()
    seed_grade_task(db, proposal)
    return svc.accept_proposal(proposal, thread_id="thread")


def check_error(code, fn, *args, **kwargs):
    with pytest.raises(ApprovalServiceError) as failure:
        fn(*args, **kwargs)
    assert failure.value.code == code


@pytest.mark.parametrize("change", ["payload", "action_id", "proposal_key", "thread"])
def test_proposal_conflict_never_replaces_original(ledger, change):
    db, svc, _ = ledger
    pending = pending_grade(ledger)
    proposal = {
        "payload": grade_proposal(payload={"proposed_score": 8.0, "maximum_score": 10.0}),
        "action_id": grade_proposal(action_id="new"),
        "proposal_key": grade_proposal(proposal_key="new"),
        "thread": grade_proposal(),
    }[change]
    check_error("IDEMPOTENCY_CONFLICT", svc.accept_proposal, proposal,
                thread_id="different" if change == "thread" else "thread")
    assert rows(db, "SELECT proposal_json FROM proposed_actions") == [(pending.proposal.model_dump_json(),)]
    assert rows(db, "SELECT event_type FROM approval_audit") == [("PROPOSAL_ACCEPTED",)]


@pytest.mark.parametrize("invalid", ["worker", "origin", "body", "thread"])
def test_proposal_requires_accepted_result_provenance(ledger, invalid):
    db, svc, _ = ledger
    proposal = grade_proposal()
    if invalid != "origin":
        seed_grade_task(db, proposal, worker="LESSON_PREPARATION" if invalid == "worker" else "ASSIGNMENT_GRADING")
    if invalid == "body":
        proposal = grade_proposal(reason="Different reason")
    check_error("INVALID_PROPOSAL", svc.accept_proposal, proposal,
                thread_id="different" if invalid == "thread" else "thread")
    assert rows(db, "SELECT action_id FROM proposed_actions") == []


def test_authorization_blocks_reads_decisions_execution_and_replay(ledger):
    db, svc, principal = ledger
    pending = pending_grade(ledger)
    check_error("FORBIDDEN", svc.authenticate_reviewer, "wrong-credential")
    another = ApprovalService(db, reviewer_id="teacher", reviewer_token=TOKEN)
    for forged in (ReviewerPrincipal(reviewer_id="teacher"), another.authenticate_reviewer(TOKEN)):
        check_error("FORBIDDEN", svc.get_approval, pending.approval_id, principal=forged)
        check_error("FORBIDDEN", svc.record_decision, command(pending), principal=forged)
        check_error("FORBIDDEN", svc.execute_action, pending.action_id, principal=forged)
    assert svc.get_approval(pending.approval_id, principal=principal) == pending
    svc.record_decision(command(pending), principal=principal)
    receipt = svc.execute_action(pending.action_id, principal=principal)
    check_error("FORBIDDEN", svc.record_decision, command(pending), principal=ReviewerPrincipal(reviewer_id="teacher"))
    check_error("FORBIDDEN", svc.execute_action, receipt.action_id, principal=ReviewerPrincipal(reviewer_id="teacher"))
    assert TOKEN.encode() not in db.read_bytes()


def test_rejection_and_pending_actions_have_no_effect(ledger):
    db, svc, principal = ledger
    pending = pending_grade(ledger)
    check_error("APPROVAL_REQUIRED", svc.execute_action, pending.action_id, principal=principal)
    unvalidated = DecisionInput.model_construct(
        approval_id=pending.approval_id, action_id=pending.action_id,
        decision="REJECT", idempotency_key="missing-reason",
    )
    check_error("INVALID_INPUT", svc.record_decision, unvalidated, principal=principal)
    reject = command(pending, decision="REJECT", reason="Synthetic rejection")
    svc.record_decision(reject, principal=principal)
    check_error("INVALID_APPROVAL_STATE", svc.execute_action, pending.action_id, principal=principal)
    assert rows(db, "SELECT status FROM approval_requests") == [("REJECTED",)]
    assert rows(db, "SELECT count(*) FROM approval_decisions") == [(1,)]
    for table in ("recorded_grades", "simulated_deliveries", "approval_execution_receipts"):
        assert rows(db, f"SELECT count(*) FROM {table}") == [(0,)]


def test_decision_replay_and_conflicts(ledger):
    db, svc, principal = ledger
    pending = pending_grade(ledger)
    wrong = command(pending, action_id="other")
    check_error("INVALID_APPROVAL_STATE", svc.record_decision, wrong, principal=principal)
    approve = command(pending)
    canonical = svc.record_decision(approve, principal=principal)
    assert svc.record_decision(approve, principal=principal) == canonical
    check_error("IDEMPOTENCY_CONFLICT", svc.record_decision, command(pending, comment="different"), principal=principal)
    check_error("INVALID_APPROVAL_STATE", svc.record_decision, command(pending, idempotency_key="another"), principal=principal)
    assert rows(db, "SELECT decision_id FROM approval_decisions") == [(canonical.decision_id,)]
    assert rows(db, "SELECT event_type FROM approval_audit ORDER BY audit_id") == [
        ("PROPOSAL_ACCEPTED",), ("APPROVED",),
    ]
    assert rows(db, "SELECT count(*) FROM recorded_grades") == [(0,)]


@pytest.mark.parametrize("same_key", [True, False])
def test_concurrent_decisions_have_one_accepted_row(ledger, same_key):
    db, svc, principal = ledger
    pending = pending_grade(ledger)
    barrier = Barrier(2)

    def decide(index):
        barrier.wait(timeout=5)
        try:
            return svc.record_decision(command(pending, idempotency_key=f"race-{0 if same_key else index}"),
                                       principal=principal).decision_id
        except ApprovalServiceError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(decide, range(2)))
    [(stored,)] = rows(db, "SELECT decision_id FROM approval_decisions")
    assert sorted(results) == sorted([stored, stored if same_key else "INVALID_APPROVAL_STATE"])
    assert rows(db, "SELECT count(*) FROM recorded_grades") == [(0,)]


def test_concurrent_execution_commits_one_effect_and_returns_one_receipt(ledger):
    db, svc, principal = ledger
    pending = pending_grade(ledger)
    svc.record_decision(command(pending), principal=principal)
    barrier = Barrier(2)

    def execute(_):
        barrier.wait(timeout=5)
        return svc.execute_action(pending.action_id, principal=principal)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(execute, range(2))
    assert first == second and first.effect.grade_revision == 1
    assert rows(db, "SELECT score,grade_revision FROM recorded_grades") == [(9.0, 1)]
    assert rows(db, "SELECT count(*) FROM approval_execution_receipts") == [(1,)]
    assert rows(db, "SELECT count(*) FROM approval_audit WHERE event_type='EXECUTED'") == [(1,)]


def test_approved_grade_advances_the_expected_existing_revision_once(ledger):
    db, svc, principal = ledger
    base = grade_proposal()
    proposal = grade_proposal(preconditions={**base.preconditions.model_dump(), "expected_grade_revision": 4})
    rows(db, "INSERT INTO recorded_grades VALUES ('synthetic-A','course','assignment',4,5,10)")
    pending = pending_grade(ledger, proposal)
    svc.record_decision(command(pending), principal=principal)
    assert rows(db, "SELECT score,grade_revision FROM recorded_grades") == [(5.0, 4)]
    first = svc.execute_action(pending.action_id, principal=principal)
    assert svc.execute_action(pending.action_id, principal=principal) == first
    assert first.effect.grade_revision == 5
    assert rows(db, "SELECT score,grade_revision FROM recorded_grades") == [(9.0, 5)]


@pytest.mark.parametrize("change", ["grade", "submission", "rubric"])
def test_stale_grade_target_leaves_approved_action_unexecuted(ledger, change):
    db, svc, principal = ledger
    pending = pending_grade(ledger)
    svc.record_decision(command(pending), principal=principal)
    if change == "grade":
        rows(db, "INSERT INTO recorded_grades VALUES ('synthetic-A','course','assignment',1,5,10)")
    if change == "submission":
        rows(db, "UPDATE approval_current_submissions SET submission_revision=2")
    if change == "rubric":
        rows(db, "INSERT INTO approval_rubric_versions VALUES ('rubric','v2','course','assignment',10)")
        rows(db, "UPDATE approval_current_submissions SET rubric_version='v2'")
    before = rows(db, "SELECT * FROM recorded_grades")
    check_error("STALE_TARGET", svc.execute_action, pending.action_id, principal=principal)
    assert rows(db, "SELECT status FROM approval_requests") == [("APPROVED",)]
    assert rows(db, "SELECT * FROM recorded_grades") == before
    assert rows(db, "SELECT count(*) FROM approval_execution_receipts") == [(0,)]
    assert rows(db, "SELECT error_code FROM approval_audit WHERE event_type='EXECUTION_FAILED'") == [("STALE_TARGET",)]


def test_grade_and_message_approval_are_independent(ledger):
    db, svc, principal = ledger
    grade, message = grade_proposal(), feedback_proposal()
    seed_grade_task(db, grade, extra=(message,))
    first = svc.accept_proposal(grade, thread_id="thread")
    second = svc.accept_proposal(message, thread_id="thread")
    svc.record_decision(command(first), principal=principal)
    grade_receipt = svc.execute_action(first.action_id, principal=principal)
    check_error("APPROVAL_REQUIRED", svc.execute_action, second.action_id, principal=principal)
    assert rows(db, "SELECT body FROM simulated_deliveries") == []
    svc.record_decision(command(second), principal=principal)
    assert rows(db, "SELECT body FROM simulated_deliveries") == []
    receipt = svc.execute_action(second.action_id, principal=principal)
    rows(db, "UPDATE approval_current_submissions SET submission_revision=2")
    assert svc.execute_action(second.action_id, principal=principal) == receipt
    assert svc.execute_action(first.action_id, principal=principal) == grade_receipt
    assert rows(db, "SELECT recipient_id,body FROM simulated_deliveries") == [
        ("synthetic-parent", message.payload.body),
    ]
    assert rows(db, "SELECT score,grade_revision FROM recorded_grades") == [(9.0, 1)]
    assert rows(db, "SELECT count(*) FROM approval_execution_receipts") == [(2,)]


def test_revoked_recipient_leaves_approved_message_unexecuted(ledger):
    db, svc, principal = ledger
    message = feedback_proposal()
    seed_grade_task(db, message)
    pending = svc.accept_proposal(message, thread_id="thread")
    svc.record_decision(command(pending), principal=principal)
    rows(db, "DELETE FROM approved_synthetic_recipients")
    check_error("STALE_TARGET", svc.execute_action, pending.action_id, principal=principal)
    assert rows(db, "SELECT status FROM approval_requests") == [("APPROVED",)]
    assert rows(db, "SELECT * FROM simulated_deliveries") == []


def test_risk_release_fails_closed_without_gate_c_authority(ledger):
    db, svc, _ = ledger
    message = feedback_proposal(preconditions={"kind": "risk_intervention", "case_id": "case",
        "case_revision": 1, "evidence_fingerprint": "fingerprint", "policy_version": "v1"})
    seed_grade_task(db, message, worker="LESSON_PREPARATION")
    check_error("RISK_AUTHORITY_UNAVAILABLE", svc.accept_proposal, message, thread_id="thread")
    assert rows(db, "SELECT * FROM approval_requests") == []
    assert rows(db, "SELECT * FROM simulated_deliveries") == []


@pytest.mark.parametrize("draft_changed", [False, True])
def test_lesson_delivery_checks_the_exact_reviewed_draft(ledger, draft_changed):
    db, svc, principal = ledger
    message = feedback_proposal(preconditions={"kind": "lesson_message", "draft_id": "draft",
                                                "draft_revision": 1})
    seed_grade_task(db, message, worker="LESSON_PREPARATION")
    rows(db, "INSERT INTO approval_reviewed_lesson_drafts VALUES ('draft',1,'synthetic-A','course',"
             "'synthetic-parent','PARENT',?)", (message.payload.body,))
    pending = svc.accept_proposal(message, thread_id="thread")
    svc.record_decision(command(pending), principal=principal)
    if draft_changed:
        rows(db, "UPDATE approval_reviewed_lesson_drafts SET draft_revision=2, body='Revised draft'")
        check_error("STALE_TARGET", svc.execute_action, pending.action_id, principal=principal)
        assert rows(db, "SELECT status FROM approval_requests") == [("APPROVED",)]
        assert rows(db, "SELECT body FROM simulated_deliveries") == []
    else:
        receipt = svc.execute_action(pending.action_id, principal=principal)
        assert rows(db, "SELECT delivery_id, body FROM simulated_deliveries") == [
            (receipt.effect.delivery_id, message.payload.body),
        ]


@pytest.mark.parametrize("effect", ["grade", "delivery"])
def test_fault_after_effect_write_rolls_back_effect_receipt_and_state(ledger, effect):
    db, svc, principal = ledger
    if effect == "grade":
        pending = pending_grade(ledger)
    else:
        message = feedback_proposal()
        seed_grade_task(db, message)
        pending = svc.accept_proposal(message, thread_id="thread")
    svc.record_decision(command(pending), principal=principal)
    rows(db, """CREATE TRIGGER fail_execution_audit BEFORE INSERT ON approval_audit
             WHEN NEW.event_type='EXECUTED' BEGIN SELECT RAISE(ABORT, 'PRIVATE_FAULT_SENTINEL'); END""")
    check_error("PERSISTENCE_UNAVAILABLE", svc.execute_action, pending.action_id, principal=principal)
    for table in ("recorded_grades", "simulated_deliveries", "approval_execution_receipts"):
        assert rows(db, f"SELECT * FROM {table}") == []
    assert rows(db, "SELECT status FROM approval_requests") == [("APPROVED",)]
    assert rows(db, "SELECT error_code FROM approval_audit WHERE event_type='EXECUTION_FAILED'") == [
        ("PERSISTENCE_UNAVAILABLE",),
    ]


@pytest.mark.parametrize("resolution_available", [True, False])
def test_lost_commit_acknowledgement_resolves_only_by_original_action(ledger, monkeypatch, resolution_available):
    db, svc, principal = ledger
    pending = pending_grade(ledger)
    svc.record_decision(command(pending), principal=principal)
    original_find = approval_module._find_receipt
    committed = False

    def commit_then_lose_ack(conn):
        nonlocal committed
        conn.commit()
        committed = True
        raise sqlite3.OperationalError("PRIVATE_ACK_SENTINEL")

    def read_receipt(conn, action_id):
        assert action_id == pending.action_id
        if committed and not resolution_available:
            raise sqlite3.OperationalError("Temporary storage outage")
        return original_find(conn, action_id)

    with monkeypatch.context() as patch:
        patch.setattr(svc, "_commit_effect", commit_then_lose_ack)
        patch.setattr(approval_module, "_find_receipt", read_receipt)
        if resolution_available:
            assert svc.execute_action(pending.action_id, principal=principal).action_id == pending.action_id
        else:
            check_error("EXECUTION_OUTCOME_UNKNOWN", svc.execute_action, pending.action_id, principal=principal)
    assert svc.execute_action(pending.action_id, principal=principal).effect.grade_revision == 1
    assert rows(db, "SELECT score,grade_revision FROM recorded_grades") == [(9.0, 1)]
    assert rows(db, "SELECT action_id FROM approval_execution_receipts") == [(pending.action_id,)]
    assert rows(db, "SELECT count(*) FROM approval_audit WHERE event_type='EXECUTION_FAILED'") == [(0,)]


def test_restart_leaves_approved_actions_unexecuted(ledger):
    db, svc, principal = ledger
    first, second = grade_proposal(), feedback_proposal()
    seed_grade_task(db, first, extra=(second,))
    pending = svc.accept_proposal(first, thread_id="thread")
    svc.accept_proposal(second, thread_id="thread")
    svc.record_decision(command(pending), principal=principal)
    process = subprocess.run([sys.executable, "-B", "-c", """
from eduflow.approval.service import ApprovalService
from eduflow.storage.sqlite_store import initialize_database
import os, sys
initialize_database(sys.argv[1])
service = ApprovalService(sys.argv[1], reviewer_id="teacher", reviewer_token=os.environ["TEST_REVIEWER_TOKEN"])
principal = service.authenticate_reviewer(os.environ["TEST_REVIEWER_TOKEN"])
assert service.get_approval(sys.argv[2], principal=principal).status == "APPROVED"
""", str(db), pending.approval_id], capture_output=True, text=True, timeout=20,
        env={**os.environ, "TEST_REVIEWER_TOKEN": TOKEN})
    assert process.returncode == 0, process.stderr
    assert rows(db, "SELECT status FROM approval_requests ORDER BY status") == [("APPROVED",), ("PENDING_APPROVAL",)]
    assert rows(db, "SELECT * FROM approval_execution_receipts") == []
    assert rows(db, "SELECT * FROM recorded_grades") == []
    assert rows(db, "SELECT * FROM simulated_deliveries") == []


def test_replacement_command_preserves_the_exact_body():
    value = ReplaceFeedbackInput(
        original_approval_id="approval", original_action_id="action", idempotency_key="edit",
        edited_body="  Revised synthetic feedback.\n ",
    )
    assert value.edited_body == "  Revised synthetic feedback.\n "


@pytest.mark.parametrize("invalid", [
    {"edited_body": ""}, {"edited_body": " \n\t "}, {"edited_body": 3},
    {"edited_body": "a" * 20_001}, {"target": {"recipient_id": "unrelated"}},
    {"recipient_id": "unrelated"}, {"reviewer_id": "teacher"},
    {"preconditions": {"submission_revision": 3}},
])
def test_replacement_command_rejects_invalid_body_and_scope_fields(invalid):
    body = dict(original_approval_id="approval", original_action_id="action",
                idempotency_key="edit", edited_body="Revised synthetic feedback.")
    with pytest.raises(ValidationError):
        ReplaceFeedbackInput.model_validate({**body, **invalid})


def pending_feedback(ledger):
    db, svc, _ = ledger
    proposal = feedback_proposal()
    seed_grade_task(db, proposal)
    return svc.accept_proposal(proposal, thread_id="thread")


def replacement_command(approval, **updates):
    data = dict(original_approval_id=approval.approval_id, original_action_id=approval.action_id,
                idempotency_key="edit-feedback", edited_body="  Teacher's exact edited feedback.\n")
    return ReplaceFeedbackInput(**{**data, **updates})


def test_feedback_replacement_requires_fresh_approval_and_delivers_exact_body(ledger):
    db, svc, principal = ledger
    original = pending_feedback(ledger)
    edit = replacement_command(original)
    replacement = svc.replace_feedback(edit, principal=principal)
    original_after = svc.get_approval(original.approval_id, principal=principal)
    assert original_after.status == "REJECTED" and original_after.proposal == original.proposal
    assert replacement.status == "PENDING_APPROVAL" and replacement.decision_id is None
    assert replacement.approval_id != original.approval_id
    assert replacement.action_id != original.action_id
    assert replacement.proposal.proposal_key != original.proposal.proposal_key
    assert replacement.thread_id == original.thread_id
    assert replacement.proposal.model_dump(exclude={"action_id", "proposal_key", "payload"}) == (
        original.proposal.model_dump(exclude={"action_id", "proposal_key", "payload"})
    )
    assert replacement.proposal.payload.body == edit.edited_body
    assert rows(db, "SELECT decision,reason FROM approval_decisions WHERE approval_id=?",
                (original.approval_id,)) == [("REJECT", "SUPERSEDED_BY_REPLACEMENT")]
    assert rows(db, """SELECT original_action_id,replacement_action_id,supersession_decision_id
                        FROM approval_feedback_replacements""") == [
        (original.action_id, replacement.action_id, original_after.decision_id),
    ]
    check_error("INVALID_APPROVAL_STATE", svc.execute_action, original.action_id, principal=principal)
    check_error("APPROVAL_REQUIRED", svc.execute_action, replacement.action_id, principal=principal)
    assert rows(db, "SELECT * FROM simulated_deliveries") == []
    check_error("INVALID_APPROVAL_STATE", svc.record_decision,
                command(replacement, action_id=original.action_id), principal=principal)
    svc.record_decision(command(replacement), principal=principal)
    assert rows(db, "SELECT * FROM simulated_deliveries") == []
    receipt = svc.execute_action(replacement.action_id, principal=principal)
    assert rows(db, "SELECT action_id,delivery_id,recipient_id,body FROM simulated_deliveries") == [
        (replacement.action_id, receipt.effect.delivery_id, original.proposal.target.recipient_id, edit.edited_body),
    ]
    assert rows(db, "SELECT * FROM recorded_grades") == []


def test_replacement_replays_canonically_and_rejects_key_conflicts(ledger):
    db, svc, principal = ledger
    original = pending_feedback(ledger)
    edit = replacement_command(original)
    first = svc.replace_feedback(edit, principal=principal)
    assert svc.replace_feedback(edit, principal=principal) == first
    reopened = ApprovalService(db, reviewer_id="teacher", reviewer_token=TOKEN)
    assert reopened.replace_feedback(edit, principal=reopened.authenticate_reviewer(TOKEN)) == first
    check_error("IDEMPOTENCY_CONFLICT", svc.replace_feedback,
                replacement_command(original, edited_body="Different body"), principal=principal)
    check_error("IDEMPOTENCY_CONFLICT", svc.record_decision,
                command(original, idempotency_key=edit.idempotency_key, decision="REJECT",
                        reason="SUPERSEDED_BY_REPLACEMENT"), principal=principal)
    assert rows(db, "SELECT count(*) FROM proposed_actions") == [(2,)]
    assert rows(db, "SELECT count(*) FROM approval_decisions") == [(1,)]
    assert rows(db, "SELECT count(*) FROM approval_feedback_replacements") == [(1,)]
    assert rows(db, "SELECT count(*) FROM simulated_deliveries") == [(0,)]


def test_replacement_cannot_reuse_an_ordinary_decision_key(ledger):
    db, svc, principal = ledger
    grade, feedback = grade_proposal(), feedback_proposal()
    seed_grade_task(db, grade, extra=(feedback,))
    grade_approval = svc.accept_proposal(grade, thread_id="thread")
    original = svc.accept_proposal(feedback, thread_id="thread")
    edit = replacement_command(original)
    svc.record_decision(command(grade_approval, idempotency_key=edit.idempotency_key), principal=principal)
    check_error("IDEMPOTENCY_CONFLICT", svc.replace_feedback, edit, principal=principal)
    assert svc.get_approval(original.approval_id, principal=principal) == original
    assert rows(db, "SELECT * FROM approval_feedback_replacements") == []
    assert rows(db, "SELECT * FROM recorded_grades") == []


@pytest.mark.parametrize("race", ["identical", "competing_edits", "original_approval"])
def test_replacement_races_have_one_serialized_outcome(ledger, race):
    db, svc, principal = ledger
    original = pending_feedback(ledger)
    barrier = Barrier(2)

    def compete(index):
        barrier.wait(timeout=5)
        try:
            if index and race == "original_approval":
                return svc.record_decision(command(original), principal=principal)
            key = "competing-key" if index and race == "competing_edits" else "edit-feedback"
            return svc.replace_feedback(replacement_command(original, idempotency_key=key), principal=principal)
        except ApprovalServiceError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        done = list(pool.map(compete, range(2)))
    approvals = [result for result in done if isinstance(result, ApprovalRequest)]
    if race == "identical":
        assert len(approvals) == 2 and approvals[0] == approvals[1]
    else:
        assert done.count("INVALID_APPROVAL_STATE") == 1
    assert rows(db, "SELECT count(*) FROM approval_decisions") == [(1,)]
    assert rows(db, "SELECT count(*) FROM proposed_actions") == [(2 if approvals else 1,)]
    assert rows(db, "SELECT count(*) FROM approval_feedback_replacements") == [(int(bool(approvals)),)]
    assert rows(db, "SELECT count(*) FROM simulated_deliveries") == [(0,)]


@pytest.mark.parametrize("case,code", [
    ("unauthorized", "FORBIDDEN"), ("grade", "INVALID_PROPOSAL"),
    ("approved", "INVALID_APPROVAL_STATE"), ("executed", "INVALID_APPROVAL_STATE"),
])
def test_only_an_authorized_editor_of_pending_feedback_can_replace(ledger, case, code):
    db, svc, principal = ledger
    original = pending_grade(ledger) if case == "grade" else pending_feedback(ledger)
    if case in {"approved", "executed"}:
        svc.record_decision(command(original), principal=principal)
    if case == "executed":
        svc.execute_action(original.action_id, principal=principal)
    if case == "unauthorized":
        principal = ReviewerPrincipal(reviewer_id="teacher")
    check_error(code, svc.replace_feedback, replacement_command(original), principal=principal)
    assert rows(db, "SELECT count(*) FROM proposed_actions") == [(1,)]
    assert rows(db, "SELECT count(*) FROM simulated_deliveries") == [(int(case == "executed"),)]


def test_failed_replacement_rolls_back_the_original_and_successor(ledger):
    db, svc, principal = ledger
    original = pending_feedback(ledger)
    rows(db, """CREATE TRIGGER fail_supersession BEFORE INSERT ON approval_audit
             WHEN NEW.event_type='FEEDBACK_REPLACEMENT_CREATED'
             BEGIN SELECT RAISE(ABORT, 'private failure'); END""")
    check_error("PERSISTENCE_UNAVAILABLE", svc.replace_feedback, replacement_command(original), principal=principal)
    assert svc.get_approval(original.approval_id, principal=principal) == original
    assert rows(db, "SELECT count(*) FROM proposed_actions") == [(1,)]
    assert rows(db, "SELECT * FROM approval_decisions") == []
    assert rows(db, "SELECT * FROM approval_feedback_replacements") == []
    assert rows(db, "SELECT event_type FROM approval_audit") == [("PROPOSAL_ACCEPTED",)]
    assert rows(db, "SELECT * FROM simulated_deliveries") == []
    rows(db, "DROP TRIGGER fail_supersession")
    successor = svc.replace_feedback(replacement_command(original), principal=principal)
    assert successor.status == "PENDING_APPROVAL"
    assert rows(db, "SELECT count(*) FROM approval_feedback_replacements") == [(1,)]


def test_replacement_execution_rechecks_pinned_target(ledger):
    db, svc, principal = ledger
    original = pending_feedback(ledger)
    replacement = svc.replace_feedback(replacement_command(original), principal=principal)
    svc.record_decision(command(replacement), principal=principal)
    rows(db, "UPDATE approval_current_submissions SET submission_revision=2")
    check_error("STALE_TARGET", svc.execute_action, replacement.action_id, principal=principal)
    assert svc.get_approval(replacement.approval_id, principal=principal).status == "APPROVED"
    assert rows(db, "SELECT * FROM simulated_deliveries") == []
    assert rows(db, "SELECT * FROM approval_execution_receipts") == []


def test_replacement_rejects_a_stale_original_without_superseding_it(ledger):
    db, svc, principal = ledger
    original = pending_feedback(ledger)
    rows(db, "UPDATE approval_current_submissions SET submission_revision=2")
    check_error("STALE_TARGET", svc.replace_feedback, replacement_command(original), principal=principal)
    assert svc.get_approval(original.approval_id, principal=principal) == original
    assert rows(db, "SELECT * FROM approval_feedback_replacements") == []
    assert rows(db, "SELECT * FROM approval_decisions") == []
