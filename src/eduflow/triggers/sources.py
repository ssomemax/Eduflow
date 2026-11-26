"""Trusted synthetic source import and exact, transaction-local resolution."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite

from pydantic import TypeAdapter, ValidationError

from eduflow.approval.schemas import Identifier, MessageTarget
from eduflow.storage.sqlite_store import DatabasePath
from eduflow.workers.specialist_schemas import GradingRequest, Rubric

from .errors import TriggerError
from .schemas import AssignmentSubmissionPayload, SourceRevision

_ID = TypeAdapter(Identifier)
_REVISION = TypeAdapter(SourceRevision)


@dataclass(frozen=True)
class ResolvedAssignment:
    request: GradingRequest
    superseded: bool
    recipient: MessageTarget | None


def _encode(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _maximum(rubric: Rubric) -> float:
    return float(sum(Decimal(str(criterion.maximum)) for criterion in rubric.criteria))


def _current(conn: sqlite3.Connection, submission_id: str):
    return conn.execute("""
        SELECT student_id, course_id, assignment_id, submission_revision, rubric_id, rubric_version
        FROM approval_current_submissions WHERE submission_id=?
    """, (submission_id,)).fetchone()


def _revision(conn: sqlite3.Connection, identity: tuple[str, int]):
    return conn.execute("""
        SELECT content_ref, evidence_json, rubric_id, rubric_version
        FROM assignment_submission_revisions WHERE (submission_id, submission_revision)=(?,?)
    """, identity).fetchone()


def _rubric(conn: sqlite3.Connection, key: tuple[str, str]):
    return conn.execute("""
        SELECT m.course_id, m.assignment_id, m.maximum_score, d.rubric_json
        FROM approval_rubric_versions AS m LEFT JOIN assignment_rubric_details AS d USING (rubric_id, rubric_version)
        WHERE (m.rubric_id, m.rubric_version)=(?,?)
    """, key).fetchone()


def _save_rubric(conn: sqlite3.Connection, rubric: Rubric) -> None:
    key = rubric.rubric_id, rubric.version
    metadata = rubric.course_id, rubric.assignment_id, _maximum(rubric)
    serialized = _encode(rubric.model_dump(mode="json"))
    previous = _rubric(conn, key)
    if previous is None:
        conn.execute("INSERT INTO approval_rubric_versions VALUES (?, ?, ?, ?, ?)", (*key, *metadata))
    elif tuple(previous[:3]) != metadata or previous[3] not in (None, serialized):
        raise TriggerError("IDEMPOTENCY_CONFLICT")
    if previous is None or previous[3] is None:
        conn.execute("INSERT INTO assignment_rubric_details VALUES (?, ?, ?)", (*key, serialized))


def _recipient(conn: sqlite3.Connection, identity: tuple[str, int]) -> MessageTarget | None:
    row = conn.execute("""
        SELECT student_id, course_id, recipient_id, recipient_kind
        FROM assignment_feedback_recipients WHERE (submission_id, submission_revision)=(?,?)
    """, identity).fetchone()
    return MessageTarget.model_validate(dict(zip(MessageTarget.model_fields, row, strict=True))) if row else None


def _store_assignment(conn, request, content_ref, recipient):
    identity = request.submission_id, request.submission_revision
    ownership = request.student_id, request.course_id, request.assignment_id
    rubric_key = request.rubric.rubric_id, request.rubric.version
    previous = _current(conn, request.submission_id)
    if previous is not None and tuple(previous[:3]) != ownership:
        raise TriggerError("IDEMPOTENCY_CONFLICT")

    _save_rubric(conn, request.rubric)
    content = content_ref, _encode(request.submission_evidence), *rubric_key
    stored = _revision(conn, identity)
    if stored is not None:
        if tuple(stored) != content or _recipient(conn, identity) != recipient:
            raise TriggerError("IDEMPOTENCY_CONFLICT")
        return

    if previous is None:
        conn.execute("INSERT INTO approval_current_submissions VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (request.submission_id, *ownership, request.submission_revision, *rubric_key))
    elif request.submission_revision > previous[3]:
        conn.execute("""
            UPDATE approval_current_submissions SET submission_revision=?, rubric_id=?, rubric_version=?
            WHERE submission_id=?
        """, (request.submission_revision, *rubric_key, request.submission_id))
    elif request.submission_revision == previous[3] and tuple(previous[4:]) != rubric_key:
        raise TriggerError("IDEMPOTENCY_CONFLICT")

    conn.execute("INSERT INTO assignment_submission_revisions VALUES (?, ?, ?, ?, ?, ?)", (*identity, *content))
    if recipient is not None:
        scope = recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind
        if scope[:2] != ownership[:2] or not conn.execute("""
            SELECT 1 FROM approved_synthetic_recipients
            WHERE (student_id, course_id, recipient_id, recipient_kind)=(?,?,?,?)
        """, scope).fetchone():
            raise TriggerError("INVALID_EVENT")
        conn.execute("INSERT INTO assignment_feedback_recipients VALUES (?, ?, ?, ?, ?, ?)", (*identity, *scope))


def seed_assignment(
    db_path: DatabasePath, request: GradingRequest, *, content_ref: str,
    recipient: MessageTarget | None = None,
) -> None:
    """Import a trusted synthetic revision separately from any event delivery."""
    try:
        request = GradingRequest.model_validate(request.model_dump())
        for value in (content_ref, request.student_id, request.course_id, request.assignment_id,
                      request.submission_id, request.rubric.rubric_id, request.rubric.version):
            _ID.validate_python(value)
        _REVISION.validate_python(request.submission_revision)
        if recipient is not None:
            recipient = MessageTarget.model_validate(recipient.model_dump())
    except (AttributeError, ValidationError):
        raise TriggerError("INVALID_EVENT") from None
    if not isfinite(_maximum(request.rubric)):
        raise TriggerError("INVALID_EVENT")
    try:
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            _store_assignment(conn, request, content_ref, recipient)
    except sqlite3.Error:
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None


def resolve_assignment(conn: sqlite3.Connection, payload: AssignmentSubmissionPayload) -> ResolvedAssignment:
    """Read exact source records using the caller's consistent SQLite snapshot."""
    identity = payload.submission_id, payload.submission_revision
    ownership = payload.student_id, payload.course_id, payload.assignment_id
    rubric_key = payload.rubric_id, payload.rubric_version
    current = _current(conn, payload.submission_id)
    if current is None:
        raise TriggerError("NOT_FOUND")
    if tuple(current[:3]) != ownership or payload.submission_revision > current[3]:
        raise TriggerError("INVALID_EVENT")
    stored = _revision(conn, identity)
    if stored is None:
        code = "NOT_FOUND" if payload.submission_revision == current[3] else "INVALID_EVENT"
        raise TriggerError(code)
    if stored[0] != payload.submission_content_ref:
        raise TriggerError("INVALID_EVENT")
    rubric_row = _rubric(conn, rubric_key)
    if rubric_row is None:
        raise TriggerError("NOT_FOUND")
    superseded = payload.submission_revision < current[3]
    if tuple(stored[2:]) != rubric_key or (not superseded and tuple(current[4:]) != rubric_key):
        raise TriggerError("INVALID_EVENT")
    if rubric_row[3] is None:
        raise TriggerError("NOT_FOUND")
    try:
        rubric = Rubric.model_validate_json(rubric_row[3])
        if (rubric.rubric_id, rubric.version) != rubric_key or (
            rubric.course_id, rubric.assignment_id, _maximum(rubric)
        ) != tuple(rubric_row[:3]):
            raise TriggerError("PERSISTENCE_UNAVAILABLE")
        request = GradingRequest(
            student_id=payload.student_id, course_id=payload.course_id, assignment_id=payload.assignment_id,
            submission_id=payload.submission_id, submission_revision=payload.submission_revision,
            submission_evidence=json.loads(stored[1]), rubric=rubric,
        )
        recipient = _recipient(conn, identity)
        if recipient is not None and (recipient.student_id, recipient.course_id) != ownership[:2]:
            raise TriggerError("PERSISTENCE_UNAVAILABLE")
    except (ValidationError, ValueError):
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None
    return ResolvedAssignment(request, superseded, recipient)
