"""Authenticate and record assignment events with a single dispatch reservation."""

import sqlite3
from datetime import UTC, datetime
from hmac import compare_digest
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import Identifier
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.schemas import TaskSnapshot

from .errors import TriggerError
from .schemas import CanonicalEventReceipt, InternalDispatchReservation, TriggerEvent
from .sources import resolve_assignment

_SOURCE_ID = TypeAdapter(Identifier)
IntakeResult = tuple[CanonicalEventReceipt, InternalDispatchReservation | None]


def _resolve_identities(conn: sqlite3.Connection, event: TriggerEvent) -> list[str]:
    rows = conn.execute("""
        SELECT canonical_event_id FROM trigger_event_ids WHERE event_id=?
        UNION ALL
        SELECT canonical_event_id FROM trigger_idempotency_keys WHERE idempotency_key=?
        UNION ALL
        SELECT event_id FROM trigger_events WHERE (event_type, entity_id, entity_revision)=(?,?,?)
    """, (event.event_id, event.idempotency_key, event.event_type, event.entity_id, event.entity_revision))
    return [row[0] for row in rows]


def _event_record(conn: sqlite3.Connection, event_id: str) -> sqlite3.Row:
    row = conn.execute("""
        SELECT e.*, d.dispatch_id, d.task_id, d.thread_id, d.owner_attempt_id, t.started
        FROM trigger_events AS e
        LEFT JOIN trigger_dispatch_reservations AS d ON d.event_id=e.event_id
        LEFT JOIN admitted_completion_tasks AS t ON t.task_id=d.task_id
        WHERE e.event_id=?
    """, (event_id,)).fetchone()
    if row is None:
        raise TriggerError("PERSISTENCE_UNAVAILABLE")
    return row


def _intake_result(row: sqlite3.Row, attempt_id: str) -> IntakeResult:
    receipt = CanonicalEventReceipt(
        event_id=row["event_id"], event_type=row["event_type"], entity_id=row["entity_id"],
        entity_revision=row["entity_revision"], correlation_id=row["correlation_id"],
        received_at=datetime.fromisoformat(row["received_at"]), disposition=row["disposition"],
        task_id=row["task_id"], thread_id=row["thread_id"],
    )
    grant = None
    if row["owner_attempt_id"] == attempt_id and row["started"] == 0:
        grant = InternalDispatchReservation(
            event_id=receipt.event_id, dispatch_id=row["dispatch_id"], task_id=row["task_id"],
            thread_id=row["thread_id"], correlation_id=receipt.correlation_id,
            owner_attempt_id=row["owner_attempt_id"],
        )
    return receipt, grant


def _register_aliases(conn: sqlite3.Connection, event: TriggerEvent, event_id: str) -> bool:
    event_id_insert = conn.execute("""
        INSERT INTO trigger_event_ids VALUES (?, ?) ON CONFLICT(event_id) DO NOTHING
    """, (event.event_id, event_id)).rowcount
    key_insert = conn.execute("""
        INSERT INTO trigger_idempotency_keys VALUES (?, ?) ON CONFLICT(idempotency_key) DO NOTHING
    """, (event.idempotency_key, event_id)).rowcount
    return bool(event_id_insert or key_insert)


def _audit(conn: sqlite3.Connection, event_id: str, kind: str, when: str) -> None:
    conn.execute("INSERT INTO trigger_event_audit (event_id, kind, occurred_at) VALUES (?, ?, ?)",
                 (event_id, kind, when))


class AssignmentEventIntake:
    def __init__(self, completion: CompletionService, *, source_id: str, source_token: str):
        self.completion = completion
        self._source_id = _SOURCE_ID.validate_python(source_id)
        if not isinstance(source_token, str) or not source_token.strip():
            raise ValueError("A nonblank event-source credential is required")
        self._source_token = source_token.encode("utf-8")

    @staticmethod
    def _commit(conn: sqlite3.Connection) -> None:
        """Explicit commit boundary for lost-acknowledgement fault injection."""
        conn.commit()

    def _authorize(self, token: str) -> None:
        try:
            authorized = isinstance(token, str) and compare_digest(token.encode("utf-8"), self._source_token)
        except UnicodeEncodeError:
            authorized = False
        if not authorized:
            raise TriggerError("FORBIDDEN")

    def _insert_event(self, conn, event, content, attempt_id, when):
        resolved = resolve_assignment(conn, event.payload)
        disposition = "SUPERSEDED" if resolved.superseded else "RESERVED"
        conn.execute("""
            INSERT INTO trigger_events
              (event_id, event_type, entity_id, entity_revision, business_json,
               correlation_id, source_id, received_at, disposition)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (event.event_id, event.event_type, event.entity_id, event.entity_revision, content,
              event.correlation_id, self._source_id, when, disposition))
        _register_aliases(conn, event, event.event_id)
        _audit(conn, event.event_id, "EVENT_RECEIVED", when)
        if resolved.superseded:
            _audit(conn, event.event_id, "SUPERSEDED", when)
            return

        task = TaskSnapshot(
            task_id=str(uuid4()), request_id=event.event_id, worker_type="ASSIGNMENT_GRADING",
            position=0, input=resolved.request,
        )
        thread_id = str(uuid4())
        self.completion.stage_task_snapshot(
            conn, task, thread_id=thread_id, correlation_id=event.correlation_id, recipient=resolved.recipient,
        )
        conn.execute("""
            INSERT INTO trigger_dispatch_reservations
              (event_id, dispatch_id, task_id, thread_id, correlation_id, owner_attempt_id)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (event.event_id, str(uuid4()), task.task_id, thread_id, event.correlation_id, attempt_id))
        _audit(conn, event.event_id, "DISPATCH_RESERVED", when)

    def _recover_commit(self, event: TriggerEvent, content: str, attempt_id: str) -> IntakeResult:
        try:
            with self.completion.approvals._connection() as conn:
                conn.execute("BEGIN")
                identities = _resolve_identities(conn, event)
                if len(identities) == 3 and len(set(identities)) == 1:
                    row = _event_record(conn, identities[0])
                    if row["business_json"] == content:
                        return _intake_result(row, attempt_id)
        except (sqlite3.Error, TriggerError, ValueError):
            raise TriggerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=True) from None
        raise TriggerError("PERSISTENCE_UNAVAILABLE")

    def accept(self, raw_event: str | bytes, *, token: str) -> IntakeResult:
        """Return the durable receipt and the live attempt's optional ownership grant."""
        self._authorize(token)
        try:
            event = TriggerEvent.model_validate_json(raw_event)
        except ValidationError:
            raise TriggerError("INVALID_EVENT") from None
        content = event.canonical_content()
        attempt_id = str(uuid4())
        commit_attempted = False
        try:
            with self.completion.approvals._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                when = datetime.now(UTC).isoformat()
                identities = set(_resolve_identities(conn, event))
                if identities:
                    if len(identities) != 1:
                        raise TriggerError("IDEMPOTENCY_CONFLICT")
                    event_id = identities.pop()
                    row = _event_record(conn, event_id)
                    if row["business_json"] != content:
                        raise TriggerError("IDEMPOTENCY_CONFLICT")
                    if _register_aliases(conn, event, event_id):
                        _audit(conn, event_id, "ALIASES_REGISTERED", when)
                else:
                    self._insert_event(conn, event, content, attempt_id, when)
                    row = _event_record(conn, event.event_id)
                result = _intake_result(row, attempt_id)
                commit_attempted = True
                self._commit(conn)
                return result
        except sqlite3.Error:
            if commit_attempted:
                return self._recover_commit(event, content, attempt_id)
            raise TriggerError("PERSISTENCE_UNAVAILABLE") from None
        except (ApprovalServiceError, ValueError):
            raise TriggerError("PERSISTENCE_UNAVAILABLE") from None
