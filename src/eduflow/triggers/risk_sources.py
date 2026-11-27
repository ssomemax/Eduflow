"""Trusted synthetic academic-risk source seeding and transaction-local SQLite resolution."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import json
import sqlite3
from typing import TYPE_CHECKING

from pydantic import Field, TypeAdapter, ValidationError, field_validator

from eduflow.approval.schemas import Identifier, MessageTarget
from eduflow.storage.sqlite_store import DatabasePath
from eduflow.workers.specialist_schemas import StrictRecord, Text

from .errors import TriggerError
from .risk_rules import (
    AttendanceRecordInput,
    AttendanceStatusValue,
    GradeRecordInput,
    HeldSession,
    RiskEvaluationResult,
    RiskPolicy,
    evaluate_academic_risk,
    format_utc_timestamp,
    parse_utc_timestamp,
)

if TYPE_CHECKING:
    from .schemas import RiskTriggerEvent

DEFAULT_RISK_POLICY_VERSION = "p1-risk-defaults-v1"
_ID = TypeAdapter(Identifier)
_REV = TypeAdapter(int)


class LessonContextTemplate(StrictRecord, frozen=True):
    objectives: list[Text] = Field(min_length=1)
    audience: Text
    learning_level: Text
    duration_minutes: int = Field(gt=0)
    context_version: Text
    context: dict[Text, Text]

    @field_validator("context")
    @classmethod
    def forbid_reserved_risk_prefix(cls, value: dict[str, str]) -> dict[str, str]:
        if any(key.startswith("risk:") for key in value):
            raise ValueError("Lesson teaching context cannot use the reserved 'risk:' namespace")
        return value


@dataclass(frozen=True)
class ResolvedRiskSource:
    enrollment_id: str
    student_id: str
    course_id: str
    superseded: bool
    cutoff_at: str
    policy_version: str
    lesson_context: LessonContextTemplate
    recipient: MessageTarget | None
    preferred_case_id: str | None


def _encode(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _validate_id(value: object) -> str:
    try:
        return _ID.validate_python(value, strict=True)
    except ValidationError:
        raise TriggerError("INVALID_EVENT") from None


def _validate_rev(value: object) -> int:
    if type(value) is not int or value < 1 or value > 2**63 - 1:
        raise TriggerError("INVALID_EVENT")
    return value


def _normalize_timestamp(value: datetime | str) -> str:
    try:
        return format_utc_timestamp(parse_utc_timestamp(value))
    except ValueError:
        raise TriggerError("INVALID_EVENT") from None


def _normalize_numeric_text(value: str | int | float | Decimal | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise TriggerError("INVALID_EVENT")
    if isinstance(value, str):
        return value
    return str(value)


def _open_write(db_path: DatabasePath):
    conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_default_policy(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT 1 FROM risk_policies WHERE policy_version = ?",
        (DEFAULT_RISK_POLICY_VERSION,),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO risk_policies
              (policy_version, absence_streak_required, grade_drop_threshold_num,
               grade_drop_threshold_den, min_valid_grades, created_at)
            VALUES (?, 3, 15, 1, 4, ?)
            """,
            (DEFAULT_RISK_POLICY_VERSION, datetime.now(UTC).isoformat()),
        )


def seed_risk_policy(
    db_path: DatabasePath,
    *,
    policy_version: str = DEFAULT_RISK_POLICY_VERSION,
    absence_streak_required: int = 3,
    grade_drop_threshold_num: int = 15,
    grade_drop_threshold_den: int = 1,
) -> None:
    policy_version = _validate_id(policy_version)
    if (
        type(absence_streak_required) is not int
        or absence_streak_required < 1
        or type(grade_drop_threshold_num) is not int
        or grade_drop_threshold_num < 1
        or type(grade_drop_threshold_den) is not int
        or grade_drop_threshold_den < 1
    ):
        raise TriggerError("INVALID_EVENT")
    try:
        with closing(_open_write(db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                """
                SELECT absence_streak_required, grade_drop_threshold_num,
                       grade_drop_threshold_den, min_valid_grades
                FROM risk_policies WHERE policy_version = ?
                """,
                (policy_version,),
            ).fetchone()
            target = (absence_streak_required, grade_drop_threshold_num, grade_drop_threshold_den, 4)
            if existing is not None:
                if tuple(existing) != target:
                    raise TriggerError("IDEMPOTENCY_CONFLICT")
                return
            conn.execute(
                """
                INSERT INTO risk_policies
                  (policy_version, absence_streak_required, grade_drop_threshold_num,
                   grade_drop_threshold_den, min_valid_grades, created_at)
                VALUES (?, ?, ?, ?, 4, ?)
                """,
                (policy_version, *target, datetime.now(UTC).isoformat()),
            )
    except sqlite3.Error:
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None


def seed_risk_enrollment(
    db_path: DatabasePath,
    *,
    enrollment_id: str,
    student_id: str,
    course_id: str,
    evidence_revision: int,
    cutoff_at: datetime | str,
    policy_version: str = DEFAULT_RISK_POLICY_VERSION,
    lesson_context: LessonContextTemplate | dict,
    recipient: MessageTarget | None = None,
    preferred_case_id: str | None = None,
) -> None:
    enrollment_id = _validate_id(enrollment_id)
    student_id = _validate_id(student_id)
    course_id = _validate_id(course_id)
    evidence_revision = _validate_rev(evidence_revision)
    cutoff_text = _normalize_timestamp(cutoff_at)
    policy_version = _validate_id(policy_version)
    if preferred_case_id is not None:
        preferred_case_id = _validate_id(preferred_case_id)
    try:
        lesson_tpl = (
            lesson_context
            if isinstance(lesson_context, LessonContextTemplate)
            else LessonContextTemplate.model_validate(lesson_context)
        )
        if recipient is not None:
            recipient = MessageTarget.model_validate(recipient.model_dump())
    except (AttributeError, ValidationError):
        raise TriggerError("INVALID_EVENT") from None
    if recipient is not None and (recipient.student_id, recipient.course_id) != (student_id, course_id):
        raise TriggerError("INVALID_EVENT")

    lesson_json = _encode(lesson_tpl.model_dump(mode="json"))
    recipient_id = recipient.recipient_id if recipient is not None else None
    recipient_kind = recipient.recipient_kind if recipient is not None else None

    try:
        with closing(_open_write(db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if policy_version == DEFAULT_RISK_POLICY_VERSION:
                _ensure_default_policy(conn)
            elif not conn.execute("SELECT 1 FROM risk_policies WHERE policy_version = ?", (policy_version,)).fetchone():
                raise TriggerError("NOT_FOUND")
            if recipient is not None and not conn.execute(
                """
                SELECT 1 FROM approved_synthetic_recipients
                WHERE (student_id, course_id, recipient_id, recipient_kind) = (?, ?, ?, ?)
                """,
                (student_id, course_id, recipient_id, recipient_kind),
            ).fetchone():
                raise TriggerError("INVALID_EVENT")

            existing = conn.execute(
                "SELECT * FROM risk_enrollments WHERE enrollment_id = ?",
                (enrollment_id,),
            ).fetchone()
            scope_conflict = conn.execute(
                "SELECT enrollment_id FROM risk_enrollments WHERE student_id = ? AND course_id = ?",
                (student_id, course_id),
            ).fetchone()
            if scope_conflict is not None and scope_conflict["enrollment_id"] != enrollment_id:
                raise TriggerError("IDEMPOTENCY_CONFLICT")

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO risk_enrollments
                      (enrollment_id, student_id, course_id, current_evidence_revision,
                       cutoff_at, policy_version, lesson_context_json,
                       recipient_id, recipient_kind, preferred_case_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        enrollment_id, student_id, course_id, evidence_revision,
                        cutoff_text, policy_version, lesson_json,
                        recipient_id, recipient_kind, preferred_case_id,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO risk_enrollment_revisions
                      (enrollment_id, evidence_revision, cutoff_at, policy_version, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (enrollment_id, evidence_revision, cutoff_text, policy_version, datetime.now(UTC).isoformat()),
                )
                return

            if (existing["student_id"], existing["course_id"]) != (student_id, course_id):
                raise TriggerError("IDEMPOTENCY_CONFLICT")
            effective_preferred_case = (
                preferred_case_id if preferred_case_id is not None else existing["preferred_case_id"]
            )
            if effective_preferred_case != existing["preferred_case_id"]:
                raise TriggerError("IDEMPOTENCY_CONFLICT")

            rev_row = conn.execute(
                "SELECT cutoff_at, policy_version FROM risk_enrollment_revisions WHERE enrollment_id = ? AND evidence_revision = ?",
                (enrollment_id, evidence_revision),
            ).fetchone()
            if rev_row is not None:
                if (rev_row["cutoff_at"], rev_row["policy_version"]) != (cutoff_text, policy_version):
                    raise TriggerError("IDEMPOTENCY_CONFLICT")
                if evidence_revision == existing["current_evidence_revision"] and (
                    existing["lesson_context_json"] != lesson_json
                    or existing["recipient_id"] != recipient_id
                    or existing["recipient_kind"] != recipient_kind
                ):
                    raise TriggerError("IDEMPOTENCY_CONFLICT")
                return

            if evidence_revision < existing["current_evidence_revision"]:
                raise TriggerError("IDEMPOTENCY_CONFLICT")

            conn.execute(
                """
                UPDATE risk_enrollments
                SET current_evidence_revision = ?, cutoff_at = ?, policy_version = ?,
                    lesson_context_json = ?, recipient_id = ?, recipient_kind = ?
                WHERE enrollment_id = ?
                """,
                (
                    evidence_revision, cutoff_text, policy_version,
                    lesson_json, recipient_id, recipient_kind, enrollment_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO risk_enrollment_revisions
                  (enrollment_id, evidence_revision, cutoff_at, policy_version, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (enrollment_id, evidence_revision, cutoff_text, policy_version, datetime.now(UTC).isoformat()),
            )
    except sqlite3.IntegrityError:
        raise TriggerError("IDEMPOTENCY_CONFLICT") from None
    except sqlite3.Error:
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None


def seed_course_session(
    db_path: DatabasePath,
    *,
    course_id: str,
    session_id: str,
    session_sequence: int,
    held_at: datetime | str,
) -> None:
    course_id = _validate_id(course_id)
    session_id = _validate_id(session_id)
    session_sequence = _validate_rev(session_sequence)
    held_text = _normalize_timestamp(held_at)
    try:
        with closing(_open_write(db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT session_sequence, held_at FROM risk_course_sessions WHERE course_id = ? AND session_id = ?",
                (course_id, session_id),
            ).fetchone()
            if existing is not None:
                if (existing["session_sequence"], existing["held_at"]) != (session_sequence, held_text):
                    raise TriggerError("IDEMPOTENCY_CONFLICT")
                return
            conn.execute(
                "INSERT INTO risk_course_sessions (course_id, session_id, session_sequence, held_at) VALUES (?, ?, ?, ?)",
                (course_id, session_id, session_sequence, held_text),
            )
    except sqlite3.IntegrityError:
        raise TriggerError("IDEMPOTENCY_CONFLICT") from None
    except sqlite3.Error:
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None


def seed_attendance_record(
    db_path: DatabasePath,
    *,
    enrollment_id: str,
    session_id: str,
    record_id: str,
    record_revision: int,
    status: AttendanceStatusValue,
    finalized: bool,
    evidence_revision: int,
) -> None:
    enrollment_id = _validate_id(enrollment_id)
    session_id = _validate_id(session_id)
    record_id = _validate_id(record_id)
    record_revision = _validate_rev(record_revision)
    evidence_revision = _validate_rev(evidence_revision)
    if status not in ("ATTENDED", "EXCUSED_ABSENCE", "UNEXCUSED_ABSENCE") or type(finalized) is not bool:
        raise TriggerError("INVALID_EVENT")

    try:
        with closing(_open_write(db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            enr = conn.execute(
                "SELECT course_id FROM risk_enrollments WHERE enrollment_id = ?",
                (enrollment_id,),
            ).fetchone()
            if enr is None:
                raise TriggerError("NOT_FOUND")
            course_id = enr["course_id"]
            if not conn.execute(
                "SELECT 1 FROM risk_course_sessions WHERE course_id = ? AND session_id = ?",
                (course_id, session_id),
            ).fetchone():
                raise TriggerError("NOT_FOUND")
            existing = conn.execute(
                """
                SELECT record_id, status, finalized, evidence_revision
                FROM risk_attendance_records
                WHERE enrollment_id = ? AND session_id = ? AND record_revision = ?
                """,
                (enrollment_id, session_id, record_revision),
            ).fetchone()
            if existing is not None:
                if (existing["record_id"], existing["status"], bool(existing["finalized"]), existing["evidence_revision"]) != (
                    record_id, status, finalized, evidence_revision,
                ):
                    raise TriggerError("IDEMPOTENCY_CONFLICT")
                return
            conn.execute(
                """
                INSERT INTO risk_attendance_records
                  (enrollment_id, course_id, session_id, record_id, record_revision,
                   status, finalized, evidence_revision, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    enrollment_id, course_id, session_id, record_id, record_revision,
                    status, 1 if finalized else 0, evidence_revision, datetime.now(UTC).isoformat(),
                ),
            )
    except sqlite3.IntegrityError:
        raise TriggerError("IDEMPOTENCY_CONFLICT") from None
    except sqlite3.Error:
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None


def seed_assessment_grade(
    db_path: DatabasePath,
    *,
    enrollment_id: str,
    assessment_id: str,
    record_id: str,
    record_revision: int,
    earned: str | int | float | Decimal | None,
    maximum: str | int | float | Decimal | None,
    committed: bool,
    effective_time: datetime | str,
    evidence_revision: int,
) -> None:
    enrollment_id = _validate_id(enrollment_id)
    assessment_id = _validate_id(assessment_id)
    record_id = _validate_id(record_id)
    record_revision = _validate_rev(record_revision)
    evidence_revision = _validate_rev(evidence_revision)
    if type(committed) is not bool:
        raise TriggerError("INVALID_EVENT")
    earned_text = _normalize_numeric_text(earned)
    maximum_text = _normalize_numeric_text(maximum)
    effective_text = _normalize_timestamp(effective_time)

    try:
        with closing(_open_write(db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                "SELECT 1 FROM risk_enrollments WHERE enrollment_id = ?",
                (enrollment_id,),
            ).fetchone():
                raise TriggerError("NOT_FOUND")
            existing = conn.execute(
                """
                SELECT record_id, earned_text, maximum_text, committed, effective_time, evidence_revision
                FROM risk_assessment_grades
                WHERE enrollment_id = ? AND assessment_id = ? AND record_revision = ?
                """,
                (enrollment_id, assessment_id, record_revision),
            ).fetchone()
            if existing is not None:
                if (
                    existing["record_id"], existing["earned_text"], existing["maximum_text"],
                    bool(existing["committed"]), existing["effective_time"], existing["evidence_revision"],
                ) != (record_id, earned_text, maximum_text, committed, effective_text, evidence_revision):
                    raise TriggerError("IDEMPOTENCY_CONFLICT")
                return
            conn.execute(
                """
                INSERT INTO risk_assessment_grades
                  (enrollment_id, assessment_id, record_id, record_revision,
                   earned_text, maximum_text, committed, effective_time, evidence_revision, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    enrollment_id, assessment_id, record_id, record_revision,
                    earned_text, maximum_text, 1 if committed else 0,
                    effective_text, evidence_revision, datetime.now(UTC).isoformat(),
                ),
            )
    except sqlite3.IntegrityError:
        raise TriggerError("IDEMPOTENCY_CONFLICT") from None
    except sqlite3.Error:
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None


def load_risk_policy(conn: sqlite3.Connection, policy_version: str) -> RiskPolicy:
    row = conn.execute(
        """
        SELECT policy_version, absence_streak_required, grade_drop_threshold_num,
               grade_drop_threshold_den, min_valid_grades
        FROM risk_policies WHERE policy_version = ?
        """,
        (policy_version,),
    ).fetchone()
    if row is None:
        raise TriggerError("PERSISTENCE_UNAVAILABLE")
    return RiskPolicy(
        policy_version=row["policy_version"],
        absence_streak_required=row["absence_streak_required"],
        grade_drop_threshold_num=row["grade_drop_threshold_num"],
        grade_drop_threshold_den=row["grade_drop_threshold_den"],
        min_valid_grades=row["min_valid_grades"],
    )


def evaluate_enrollment_risk(
    conn: sqlite3.Connection,
    enrollment_id: str,
    *,
    max_evidence_revision: int | None,
    cutoff_at: str,
    policy_version: str,
) -> RiskEvaluationResult:
    """Evaluate academic risk from committed SQLite rows for an enrollment."""
    enrollment = conn.execute(
        "SELECT student_id, course_id FROM risk_enrollments WHERE enrollment_id = ?",
        (enrollment_id,),
    ).fetchone()
    if enrollment is None:
        raise TriggerError("NOT_FOUND")
    student_id = enrollment["student_id"]
    course_id = enrollment["course_id"]
    policy = load_risk_policy(conn, policy_version)
    cutoff = parse_utc_timestamp(cutoff_at)

    session_rows = conn.execute(
        "SELECT course_id, session_id, session_sequence, held_at FROM risk_course_sessions WHERE course_id = ?",
        (course_id,),
    ).fetchall()
    sessions = [
        HeldSession(
            course_id=row["course_id"],
            session_id=row["session_id"],
            session_sequence=row["session_sequence"],
            held_at=parse_utc_timestamp(row["held_at"]),
        )
        for row in session_rows
    ]

    if max_evidence_revision is None:
        att_rows = conn.execute(
            """
            SELECT a.enrollment_id, a.course_id, a.session_id, a.record_id,
                   a.record_revision, a.status, a.finalized
            FROM risk_attendance_records AS a
            WHERE a.enrollment_id = ?
              AND a.record_revision = (
                  SELECT MAX(a2.record_revision)
                  FROM risk_attendance_records AS a2
                  WHERE a2.enrollment_id = a.enrollment_id AND a2.session_id = a.session_id
              )
            """,
            (enrollment_id,),
        ).fetchall()
        grade_rows = conn.execute(
            """
            SELECT g.enrollment_id, g.assessment_id, g.record_id, g.record_revision,
                   g.earned_text, g.maximum_text, g.committed, g.effective_time
            FROM risk_assessment_grades AS g
            WHERE g.enrollment_id = ?
              AND g.record_revision = (
                  SELECT MAX(g2.record_revision)
                  FROM risk_assessment_grades AS g2
                  WHERE g2.enrollment_id = g.enrollment_id AND g2.assessment_id = g.assessment_id
              )
            """,
            (enrollment_id,),
        ).fetchall()
    else:
        att_rows = conn.execute(
            """
            SELECT a.enrollment_id, a.course_id, a.session_id, a.record_id,
                   a.record_revision, a.status, a.finalized
            FROM risk_attendance_records AS a
            WHERE a.enrollment_id = ? AND a.evidence_revision <= ?
              AND a.record_revision = (
                  SELECT MAX(a2.record_revision)
                  FROM risk_attendance_records AS a2
                  WHERE a2.enrollment_id = a.enrollment_id
                    AND a2.session_id = a.session_id
                    AND a2.evidence_revision <= ?
              )
            """,
            (enrollment_id, max_evidence_revision, max_evidence_revision),
        ).fetchall()
        grade_rows = conn.execute(
            """
            SELECT g.enrollment_id, g.assessment_id, g.record_id, g.record_revision,
                   g.earned_text, g.maximum_text, g.committed, g.effective_time
            FROM risk_assessment_grades AS g
            WHERE g.enrollment_id = ? AND g.evidence_revision <= ?
              AND g.record_revision = (
                  SELECT MAX(g2.record_revision)
                  FROM risk_assessment_grades AS g2
                  WHERE g2.enrollment_id = g.enrollment_id
                    AND g2.assessment_id = g.assessment_id
                    AND g2.evidence_revision <= ?
              )
            """,
            (enrollment_id, max_evidence_revision, max_evidence_revision),
        ).fetchall()

    attendance = [
        AttendanceRecordInput(
            enrollment_id=row["enrollment_id"],
            course_id=row["course_id"],
            session_id=row["session_id"],
            record_id=row["record_id"],
            record_revision=row["record_revision"],
            status=row["status"],
            finalized=bool(row["finalized"]),
        )
        for row in att_rows
    ]
    grades = [
        GradeRecordInput(
            enrollment_id=row["enrollment_id"],
            assessment_id=row["assessment_id"],
            record_id=row["record_id"],
            record_revision=row["record_revision"],
            earned_text=row["earned_text"],
            maximum_text=row["maximum_text"],
            committed=bool(row["committed"]),
            effective_time=parse_utc_timestamp(row["effective_time"]),
        )
        for row in grade_rows
    ]
    return evaluate_academic_risk(
        student_id=student_id,
        course_id=course_id,
        cutoff_at=cutoff,
        policy=policy,
        sessions=sessions,
        attendance_records=attendance,
        grade_records=grades,
    )


def resolve_risk_event_source(conn: sqlite3.Connection, event: RiskTriggerEvent) -> ResolvedRiskSource:
    """Validate enrollment, revision state, and changed_evidence_refs against committed SQLite rows."""
    enrollment = conn.execute(
        """
        SELECT enrollment_id, student_id, course_id, current_evidence_revision,
               cutoff_at, policy_version, lesson_context_json,
               recipient_id, recipient_kind, preferred_case_id
        FROM risk_enrollments
        WHERE enrollment_id = ?
        """,
        (event.entity_id,),
    ).fetchone()
    if enrollment is None:
        raise TriggerError("NOT_FOUND")
    if (
        (enrollment["student_id"], enrollment["course_id"])
        != (event.payload.student_id, event.payload.course_id)
        or event.entity_revision > enrollment["current_evidence_revision"]
    ):
        raise TriggerError("INVALID_EVENT")

    rev_row = conn.execute(
        """
        SELECT cutoff_at, policy_version
        FROM risk_enrollment_revisions
        WHERE enrollment_id = ? AND evidence_revision = ?
        """,
        (event.entity_id, event.entity_revision),
    ).fetchone()
    if rev_row is None:
        raise TriggerError("INVALID_EVENT")

    for ref in event.payload.changed_evidence_refs:
        if ref.kind == "attendance":
            found = conn.execute(
                """
                SELECT 1 FROM risk_attendance_records
                WHERE enrollment_id = ? AND session_id = ? AND record_id = ?
                  AND record_revision = ? AND evidence_revision <= ?
                """,
                (event.entity_id, ref.source_id, ref.record_id, ref.record_revision, event.entity_revision),
            ).fetchone()
        else:
            found = conn.execute(
                """
                SELECT 1 FROM risk_assessment_grades
                WHERE enrollment_id = ? AND assessment_id = ? AND record_id = ?
                  AND record_revision = ? AND evidence_revision <= ?
                """,
                (event.entity_id, ref.source_id, ref.record_id, ref.record_revision, event.entity_revision),
            ).fetchone()
        if found is None:
            raise TriggerError("INVALID_EVENT")

    try:
        lesson_context = LessonContextTemplate.model_validate_json(enrollment["lesson_context_json"])
        recipient = None
        if enrollment["recipient_id"] is not None:
            recipient = MessageTarget(
                student_id=enrollment["student_id"],
                course_id=enrollment["course_id"],
                recipient_id=enrollment["recipient_id"],
                recipient_kind=enrollment["recipient_kind"],
            )
    except (ValidationError, ValueError):
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None

    return ResolvedRiskSource(
        enrollment_id=enrollment["enrollment_id"],
        student_id=enrollment["student_id"],
        course_id=enrollment["course_id"],
        superseded=event.entity_revision < enrollment["current_evidence_revision"],
        cutoff_at=rev_row["cutoff_at"],
        policy_version=rev_row["policy_version"],
        lesson_context=lesson_context,
        recipient=recipient,
        preferred_case_id=enrollment["preferred_case_id"],
    )
