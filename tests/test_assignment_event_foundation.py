import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest
from pydantic import ValidationError


@pytest.fixture
def event_data():
    return {
        "event_id": "event-1",
        "event_type": "ASSIGNMENT_SUBMISSION",
        "entity_id": "submission-1",
        "entity_revision": 1,
        "event_time": "2026-11-26T01:30:00Z",
        "effective_time": "2026-11-26T01:00:00Z",
        "correlation_id": "correlation-1",
        "idempotency_key": "key-1",
        "payload": {
            "student_id": "student-1", "course_id": "course-1",
            "assignment_id": "assignment-1", "submission_id": "submission-1",
            "submission_revision": 1, "submission_content_ref": "submission-content-1",
            "rubric_id": "rubric-1", "rubric_version": "v1",
        },
    }


@pytest.fixture
def authority(tmp_path, event_data):
    from eduflow.storage.sqlite_store import initialize_database
    from eduflow.triggers.sources import seed_assignment
    from eduflow.workers.specialist_schemas import GradingRequest

    db = tmp_path / "business.sqlite"
    initialize_database(db)
    payload = event_data["payload"]
    request = GradingRequest(
        **{k: payload[k] for k in ("student_id", "course_id", "assignment_id",
                                  "submission_id", "submission_revision")},
        submission_evidence={"line-1": "Synthetic assignment evidence"},
        rubric={
            "rubric_id": payload["rubric_id"], "version": payload["rubric_version"],
            "course_id": payload["course_id"], "assignment_id": payload["assignment_id"],
            "criteria": [{"criterion_id": "C1", "description": "Explains the method", "maximum": 10.0}],
        },
    )
    seed_assignment(db, request, content_ref=payload["submission_content_ref"])
    return db, request


def parse(data):
    from eduflow.triggers.schemas import TriggerEvent

    return TriggerEvent.model_validate_json(json.dumps(data))


def test_valid_event_contract_and_equivalent_utc(event_data):
    original = parse(event_data)
    equivalent = parse({
        **event_data, "event_time": "2026-11-26T01:30:00.000000+00:00",
        "event_id": "alias", "idempotency_key": "alias-key", "correlation_id": "another",
    })
    assert original.model_dump(mode="json")["event_time"] == "2026-11-26T01:30:00.000000Z"
    assert original.canonical_content() == equivalent.canonical_content()
    for field in ("event_time", "effective_time"):
        changed = parse({**event_data, field: "2026-11-26T02:00:00Z"})
        assert changed.canonical_content() != original.canonical_content()


@pytest.mark.parametrize(("field", "value"), [
    ("event_type", "STUDENT_RISK"), ("event_id", " "), ("entity_id", "different"),
    ("entity_revision", 2), ("entity_revision", "1"), ("entity_revision", True),
    ("entity_revision", 0), ("entity_revision", 2**63),
    ("event_time", "2026-11-26T01:30:00"), ("event_time", "2026-11-26T01:30:00.0000001Z"),
    ("event_time", "2026-11-26T01:30:00+08:00"), ("effective_time", 42),
    ("idempotency_key", "x" * 257), ("extra", "invalid"),
])
def test_rejects_invalid_envelope(event_data, field, value):
    with pytest.raises(ValidationError):
        parse({**event_data, field: value})


@pytest.mark.parametrize("field", ["submission_body", "rubric", "grade", "recipient_id"])
def test_academic_content_is_not_an_event_field(event_data, field):
    event_data["payload"][field] = "caller content"
    with pytest.raises(ValidationError):
        parse(event_data)


def test_requires_effective_time(event_data):
    del event_data["effective_time"]
    with pytest.raises(ValidationError):
        parse(event_data)


def read_assignment(db: Path, data):
    from eduflow.triggers.sources import resolve_assignment

    with closing(sqlite3.connect(db)) as connection:
        return resolve_assignment(connection, parse(data).payload)


def test_authoritative_inputs_and_history(authority, event_data):
    from eduflow.triggers.sources import seed_assignment

    db, request = authority
    assert read_assignment(db, event_data).request == request
    assert read_assignment(db, event_data).recipient is None
    correction = request.model_copy(update={"submission_revision": 2,
                                            "submission_evidence": {"line-1": "Corrected synthetic evidence"}})
    seed_assignment(db, correction, content_ref="submission-content-2")
    seed_assignment(db, request, content_ref="submission-content-1")
    assert read_assignment(db, event_data).superseded is True
    event_data["entity_revision"] = 2
    event_data["payload"].update(submission_revision=2, submission_content_ref="submission-content-2")
    current = read_assignment(db, event_data)
    assert current.superseded is False
    assert current.request == correction


@pytest.mark.parametrize(("field", "value", "code"), [
    ("student_id", "other", "INVALID_EVENT"), ("course_id", "other", "INVALID_EVENT"),
    ("assignment_id", "other", "INVALID_EVENT"),
    ("submission_content_ref", "other", "INVALID_EVENT"),
    ("rubric_version", "missing", "NOT_FOUND"), ("submission_id", "missing", "NOT_FOUND"),
    ("submission_revision", 2, "INVALID_EVENT"),
])
def test_source_resolution_rejects_unknown_or_mismatched_refs(authority, event_data, field, value, code):
    from eduflow.triggers.sources import TriggerError

    db, _ = authority
    event_data["payload"][field] = value
    if field == "submission_id":
        event_data["entity_id"] = value
    if field == "submission_revision":
        event_data["entity_revision"] = value
    with pytest.raises(TriggerError) as error:
        read_assignment(db, event_data)
    assert error.value.code == code


def test_immutable_source_conflict(authority, event_data):
    from eduflow.triggers.sources import TriggerError, seed_assignment

    db, request = authority
    replacement = request.model_copy(update={"submission_evidence": {"line-1": "Different evidence"}})
    with pytest.raises(TriggerError) as error:
        seed_assignment(db, replacement, content_ref="submission-content-1")
    assert error.value.code == "IDEMPOTENCY_CONFLICT"
    assert read_assignment(db, event_data).request == request


def test_event_alias_requires_a_canonical_event(authority):
    db, _ = authority
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO trigger_event_ids VALUES ('alias', 'missing')")


def test_sqlite_enforces_event_identity_and_reservation_binding(authority, event_data):
    from eduflow.approval.service import ApprovalService
    from eduflow.orchestration.completion import CompletionService
    from eduflow.orchestration.schemas import TaskSnapshot

    db, request = authority
    event = parse(event_data)
    task = TaskSnapshot(request_id=event.event_id, task_id="task-1", position=0,
                        worker_type="ASSIGNMENT_GRADING", input=request)
    completion = CompletionService(ApprovalService(db))
    canonical = (event.event_type, event.entity_id, event.entity_revision, event.canonical_content(),
                 event.correlation_id, "source", "2026-11-26T01:30:00Z", "RESERVED")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("INSERT INTO trigger_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (event.event_id, *canonical))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO trigger_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               ("second-event", *canonical))
        completion.stage_task_snapshot(connection, task, thread_id="thread-1",
                                       correlation_id=event.correlation_id)
        reserve = """
            INSERT INTO trigger_dispatch_reservations
            (event_id, dispatch_id, task_id, thread_id, correlation_id, owner_attempt_id)
            VALUES (?, ?, ?, ?, ?, ?)
        """
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(reserve, (event.event_id, "dispatch-1", task.task_id,
                                         "wrong-thread", event.correlation_id, "attempt-1"))
        connection.execute(reserve, (event.event_id, "dispatch-1", task.task_id,
                                     "thread-1", event.correlation_id, "attempt-1"))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(reserve, (event.event_id, "dispatch-2", task.task_id,
                                         "thread-1", event.correlation_id, "attempt-2"))
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_rubric_version_conflict_preserves_criteria(authority, event_data):
    from eduflow.triggers.sources import TriggerError, seed_assignment

    db, request = authority
    criterion = request.rubric.criteria[0].model_copy(update={"description": "Changed grading rule"})
    rubric = request.rubric.model_copy(update={"criteria": [criterion]})
    with pytest.raises(TriggerError) as error:
        seed_assignment(db, request.model_copy(update={"rubric": rubric}), content_ref="submission-content-1")
    assert error.value.code == "IDEMPOTENCY_CONFLICT"
    assert read_assignment(db, event_data).request.rubric == request.rubric

    other = rubric.model_copy(update={"version": "v2"})
    other_request = request.model_copy(update={"submission_id": "submission-2", "rubric": other})
    seed_assignment(db, other_request, content_ref="other-content")
    event_data["payload"]["rubric_version"] = "v2"
    with pytest.raises(TriggerError) as error:
        read_assignment(db, event_data)
    assert error.value.code == "INVALID_EVENT"


def test_recipient_policy_requires_an_authorized_matching_record(authority, event_data):
    from eduflow.approval.schemas import MessageTarget
    from eduflow.triggers.sources import TriggerError, seed_assignment

    db, request = authority
    recipient = MessageTarget(student_id=request.student_id, course_id=request.course_id,
                              recipient_id="synthetic-parent", recipient_kind="PARENT")
    correction = request.model_copy(update={"submission_revision": 2})
    with pytest.raises(TriggerError) as error:
        seed_assignment(db, correction, content_ref="submission-content-2", recipient=recipient)
    assert error.value.code == "INVALID_EVENT"
    assert read_assignment(db, event_data).superseded is False

    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)",
                     (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind))
    seed_assignment(db, correction, content_ref="submission-content-2", recipient=recipient)
    event_data["entity_revision"] = 2
    event_data["payload"].update(submission_revision=2, submission_content_ref="submission-content-2")
    assert read_assignment(db, event_data).recipient == recipient


@pytest.mark.parametrize("grade_revision", [None, 4])
def test_snapshot_captures_grade_precondition_on_callers_transaction(authority, grade_revision):
    from eduflow.approval.service import ApprovalService
    from eduflow.orchestration.completion import CompletionService
    from eduflow.orchestration.schemas import TaskSnapshot

    db, request = authority
    completion = CompletionService(ApprovalService(db))
    task = TaskSnapshot(request_id="event-1", task_id="task-1", position=0,
                        worker_type="ASSIGNMENT_GRADING", input=request)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        if grade_revision is not None:
            conn.execute("INSERT INTO recorded_grades VALUES (?, ?, ?, ?, ?, ?)",
                         (request.student_id, request.course_id, request.assignment_id, grade_revision, 4, 10))
        completion.stage_task_snapshot(conn, task, thread_id="thread-1", correlation_id="correlation-1")
        assert conn.execute("SELECT expected_grade_revision FROM admitted_completion_tasks").fetchone() == (grade_revision,)
        with closing(sqlite3.connect(db)) as reader:
            assert reader.execute("SELECT COUNT(*) FROM admitted_completion_tasks").fetchone() == (0,)
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM admitted_completion_tasks").fetchone() == (0,)


@pytest.fixture
def intake(authority):
    from eduflow.approval.service import ApprovalService
    from eduflow.orchestration.completion import CompletionService
    from eduflow.triggers.intake import AssignmentEventIntake

    db, _ = authority
    approvals = ApprovalService(db, reviewer_id="teacher", reviewer_token="synthetic-reviewer-token")
    return AssignmentEventIntake(CompletionService(approvals),
                                 source_id="synthetic-source", source_token="synthetic-source-token")


def submit(intake, data, token="synthetic-source-token"):
    return intake.accept(json.dumps(data), token=token)


def ledger_counts(db):
    with closing(sqlite3.connect(db)) as conn:
        return tuple(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in (
            "trigger_events", "trigger_event_ids", "trigger_idempotency_keys",
            "trigger_dispatch_reservations", "admitted_completion_tasks",
        ))


def test_first_receipt_and_equivalent_replay(intake, authority, event_data):
    db, _ = authority
    receipt, ownership = submit(intake, event_data)
    assert receipt.disposition == "RESERVED"
    assert receipt.event_id == event_data["event_id"]
    assert receipt.correlation_id == event_data["correlation_id"]
    assert ownership is not None and ownership.dispatch_id
    assert (ownership.task_id, ownership.thread_id) == (receipt.task_id, receipt.thread_id)
    assert submit(intake, event_data) == (receipt, None)
    alias = {**event_data, "event_id": "alias", "idempotency_key": "alias-key",
             "correlation_id": "other", "event_time": "2026-11-26T01:30:00+00:00"}
    assert submit(intake, alias) == (receipt, None)
    assert ledger_counts(db) == (1, 2, 2, 1, 1)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT started FROM admitted_completion_tasks").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM worker_runs").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM recorded_grades").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM simulated_deliveries").fetchone() == (0,)
        assert conn.execute("SELECT kind FROM trigger_event_audit ORDER BY audit_id").fetchall() == [
            ("EVENT_RECEIVED",), ("DISPATCH_RESERVED",), ("ALIASES_REGISTERED",),
        ]


@pytest.mark.parametrize("identity", ["event_id", "idempotency_key", "semantic", "crossed"])
def test_conflicting_identities_are_atomic(intake, authority, event_data, identity):
    from eduflow.triggers.errors import TriggerError
    from eduflow.triggers.sources import seed_assignment

    db, request = authority
    second_payload = {**event_data["payload"], "submission_id": "submission-2",
                      "submission_content_ref": "second-content"}
    seed_assignment(db, request.model_copy(update={"submission_id": "submission-2"}), content_ref="second-content")
    submit(intake, event_data)
    second = {**event_data, "event_id": "event-2", "idempotency_key": "key-2",
              "entity_id": "submission-2", "payload": second_payload}
    if identity == "event_id":
        conflicting = {**second, "event_id": "event-1"}
    elif identity == "idempotency_key":
        conflicting = {**second, "idempotency_key": "key-1"}
    elif identity == "semantic":
        conflicting = {**event_data, "event_id": "event-3", "idempotency_key": "key-3",
                       "effective_time": "2026-11-26T02:00:00Z"}
    else:
        submit(intake, second)
        conflicting = {**event_data, "idempotency_key": "key-2"}
    before = ledger_counts(db)
    with pytest.raises(TriggerError) as error:
        submit(intake, conflicting)
    assert error.value.code == "IDEMPOTENCY_CONFLICT"
    assert ledger_counts(db) == before


@pytest.mark.parametrize("conflicting", [False, True])
def test_concurrent_delivery_has_one_owner(intake, authority, event_data, conflicting):
    from eduflow.triggers.errors import TriggerError

    db, _ = authority
    barrier = Barrier(2, timeout=5)
    other = {**event_data}
    if conflicting:
        other["event_time"] = "2026-11-26T02:00:00Z"

    def deliver(data):
        barrier.wait()
        try:
            return submit(intake, data)
        except TriggerError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(deliver, [event_data, other]))
    accepted = [result for result in results if isinstance(result, tuple)]
    assert sum(ownership is not None for _, ownership in accepted) == 1
    assert ledger_counts(db) == (1, 1, 1, 1, 1)
    if conflicting:
        assert "IDEMPOTENCY_CONFLICT" in results and len(accepted) == 1
    else:
        assert len(accepted) == 2 and accepted[0][0] == accepted[1][0]


@pytest.mark.parametrize("already_received", [False, True])
def test_correction_preserves_original_history(intake, authority, event_data, already_received):
    from eduflow.triggers.sources import seed_assignment

    db, request = authority
    original = submit(intake, event_data)[0] if already_received else None
    correction = request.model_copy(update={"submission_revision": 2})
    seed_assignment(db, correction, content_ref="submission-content-2")
    old, grant = submit(intake, event_data)
    assert grant is None
    if original is not None:
        assert old == original
    else:
        assert old.disposition == "SUPERSEDED"
        assert old.task_id is None and old.thread_id is None
    fresh, grant = submit(intake, {
        **event_data, "event_id": "event-2", "idempotency_key": "key-2", "entity_revision": 2,
        "payload": {**event_data["payload"], "submission_revision": 2,
                    "submission_content_ref": "submission-content-2"},
    })
    assert grant is not None
    assert fresh.task_id != old.task_id and fresh.thread_id != old.thread_id
    assert ledger_counts(db) == (2, 2, 2, 2 if already_received else 1, 2 if already_received else 1)


@pytest.mark.parametrize("token", ["wrong", "synthetic-reviewer-token"])
def test_separate_event_source_authority(intake, authority, event_data, token):
    from eduflow.triggers.errors import TriggerError

    db, _ = authority
    with pytest.raises(TriggerError) as error:
        submit(intake, event_data, token)
    assert error.value.code == "FORBIDDEN"
    assert ledger_counts(db) == (0, 0, 0, 0, 0)


def test_precommit_failure_rolls_back_snapshot_and_reservation(intake, authority, event_data, monkeypatch):
    from eduflow.triggers.errors import TriggerError

    db, _ = authority
    stage = intake.completion.stage_task_snapshot

    def fail_after_snapshot(*args, **kwargs):
        stage(*args, **kwargs)
        raise sqlite3.OperationalError("synthetic precommit fault")

    monkeypatch.setattr(intake.completion, "stage_task_snapshot", fail_after_snapshot)
    with pytest.raises(TriggerError) as error:
        submit(intake, event_data)
    assert error.value.code == "PERSISTENCE_UNAVAILABLE"
    assert ledger_counts(db) == (0, 0, 0, 0, 0)


@pytest.mark.parametrize("readback_available", [True, False])
def test_lost_commit_acknowledgement(intake, authority, event_data, monkeypatch, readback_available):
    from eduflow.triggers.errors import TriggerError

    db, _ = authority

    def lose_ack(conn):
        def unavailable(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic readback fault")

        conn.commit()
        if not readback_available:
            monkeypatch.setattr(sqlite3, "connect", unavailable)
        raise sqlite3.OperationalError("synthetic lost acknowledgement")

    monkeypatch.setattr(intake, "_commit", lose_ack)
    if readback_available:
        receipt, grant = submit(intake, event_data)
        assert grant is not None and grant.task_id == receipt.task_id
    else:
        with pytest.raises(TriggerError) as error:
            submit(intake, event_data)
        assert error.value.code == "PERSISTENCE_UNAVAILABLE"
        assert error.value.outcome_unknown is True
    monkeypatch.undo()
    stored, grant = submit(intake, event_data)
    assert stored.event_id == event_data["event_id"] and grant is None
    assert ledger_counts(db) == (1, 1, 1, 1, 1)


def test_ack_loss_on_alias_does_not_grant_existing_unstarted_reservation(intake, authority, event_data, monkeypatch):
    db, _ = authority
    original, grant = submit(intake, event_data)
    assert grant is not None

    def lose_ack(conn):
        conn.commit()
        raise sqlite3.OperationalError("synthetic lost acknowledgement")

    monkeypatch.setattr(intake, "_commit", lose_ack)
    alias = {**event_data, "event_id": "alias", "idempotency_key": "alias-key"}
    assert submit(intake, alias) == (original, None)
    assert ledger_counts(db) == (1, 2, 2, 1, 1)


def test_uncommitted_alias_is_not_acknowledged(intake, authority, event_data, monkeypatch):
    from eduflow.triggers.errors import TriggerError

    db, _ = authority
    original, _ = submit(intake, event_data)

    def fail_commit(conn):
        raise sqlite3.OperationalError("synthetic commit failed")

    monkeypatch.setattr(intake, "_commit", fail_commit)
    alias = {**event_data, "event_id": "alias", "idempotency_key": "alias-key"}
    with pytest.raises(TriggerError) as error:
        submit(intake, alias)
    assert error.value.code == "PERSISTENCE_UNAVAILABLE"
    assert error.value.outcome_unknown is False
    assert ledger_counts(db) == (1, 1, 1, 1, 1)
    monkeypatch.undo()
    assert submit(intake, alias) == (original, None)


@pytest.mark.parametrize(("token", "code"), [
    ("synthetic-source-token", "INVALID_EVENT"), ("wrong", "FORBIDDEN"),
])
def test_malformed_event_fails_after_authentication(intake, authority, token, code):
    from eduflow.triggers.errors import TriggerError

    with pytest.raises(TriggerError) as error:
        intake.accept("{", token=token)
    assert error.value.code == code
    assert ledger_counts(authority[0]) == (0, 0, 0, 0, 0)


@pytest.mark.parametrize(("field", "value", "code"), [
    ("student_id", "another-student", "INVALID_EVENT"),
    ("submission_content_ref", "incorrect-content", "INVALID_EVENT"),
    ("rubric_version", "missing-version", "NOT_FOUND"),
    ("submission_revision", 2, "INVALID_EVENT"),
])
def test_invalid_source_leaves_no_event_or_dispatch(intake, authority, event_data, field, value, code):
    from eduflow.triggers.errors import TriggerError

    event_data["payload"][field] = value
    if field == "submission_revision":
        event_data["entity_revision"] = value
    with pytest.raises(TriggerError) as error:
        submit(intake, event_data)
    assert error.value.code == code
    assert ledger_counts(authority[0]) == (0, 0, 0, 0, 0)
