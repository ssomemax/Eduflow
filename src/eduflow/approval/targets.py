"""Check authoritative synthetic targets and apply effects in the caller's transaction."""
from sqlite3 import Connection
from uuid import uuid4

from eduflow.triggers.errors import TriggerError
from eduflow.triggers.risk_sources import evaluate_enrollment_risk

from .errors import ApprovalServiceError
from .schemas import (
    GradeEffect, GradePreconditions, LessonMessagePreconditions,
    MessageEffect, MessageTarget, ProposedAction, RiskMessagePreconditions,
    SubmissionVersion,
)


def _submission(conn: Connection, proposal: ProposedAction, pre: SubmissionVersion):
    row = conn.execute("""
        SELECT s.*, r.maximum_score FROM approval_current_submissions AS s
        JOIN approval_rubric_versions AS r
          ON (r.rubric_id, r.rubric_version, r.course_id, r.assignment_id)
           = (s.rubric_id, s.rubric_version, s.course_id, s.assignment_id)
        WHERE s.submission_id = ?
    """, (pre.submission_id,)).fetchone()
    target = proposal.target
    if row is None or (
        row["student_id"], row["course_id"], row["submission_revision"],
        row["rubric_id"], row["rubric_version"]
    ) != (
        target.student_id, target.course_id, pre.submission_revision, pre.rubric_id, pre.rubric_version
    ):
        raise ApprovalServiceError("STALE_TARGET")
    return row


def _recipient_scope(target: MessageTarget):
    return target.student_id, target.course_id, target.recipient_id, target.recipient_kind


def _validate_risk_message(conn: Connection, target: MessageTarget, pre: RiskMessagePreconditions) -> None:
    row = conn.execute(
        """
        SELECT c.case_id, c.enrollment_id, c.student_id, c.course_id, c.current_case_revision,
               r.qualifies, r.policy_version, r.evidence_fingerprint,
               e.cutoff_at AS enrollment_cutoff_at, e.policy_version AS enrollment_policy_version
        FROM risk_cases AS c
        JOIN risk_case_revisions AS r
          ON r.case_id = c.case_id AND r.case_revision = c.current_case_revision
        JOIN risk_enrollments AS e ON e.enrollment_id = c.enrollment_id
        WHERE c.case_id = ?
        """,
        (pre.case_id,),
    ).fetchone()
    if row is None:
        raise ApprovalServiceError("RISK_AUTHORITY_UNAVAILABLE")
    if not conn.execute(
        """
        SELECT 1 FROM approved_synthetic_recipients
        WHERE (student_id, course_id, recipient_id, recipient_kind) = (?, ?, ?, ?)
        """,
        _recipient_scope(target),
    ).fetchone():
        raise ApprovalServiceError("STALE_TARGET")
    if (
        (row["student_id"], row["course_id"]) != (target.student_id, target.course_id)
        or row["current_case_revision"] != pre.case_revision
        or row["qualifies"] != 1
        or row["policy_version"] != pre.policy_version
        or row["evidence_fingerprint"] != pre.evidence_fingerprint
    ):
        raise ApprovalServiceError("STALE_TARGET")
    try:
        live = evaluate_enrollment_risk(
            conn,
            row["enrollment_id"],
            max_evidence_revision=None,
            cutoff_at=row["enrollment_cutoff_at"],
            policy_version=row["enrollment_policy_version"],
        )
    except TriggerError:
        raise ApprovalServiceError("RISK_AUTHORITY_UNAVAILABLE") from None
    if (
        not live.qualifies
        or live.policy_version != pre.policy_version
        or live.evidence_fingerprint != pre.evidence_fingerprint
    ):
        raise ApprovalServiceError("STALE_TARGET")


def _validate_message(conn, proposal):
    target = proposal.target
    pre = proposal.preconditions
    if isinstance(pre, RiskMessagePreconditions):
        _validate_risk_message(conn, target, pre)
        return
    if not conn.execute("""
        SELECT 1 FROM approved_synthetic_recipients
        WHERE (student_id, course_id, recipient_id, recipient_kind) = (?, ?, ?, ?)
    """, _recipient_scope(target)).fetchone():
        raise ApprovalServiceError("STALE_TARGET")
    if isinstance(pre, SubmissionVersion):
        _submission(conn, proposal, pre)
    elif isinstance(pre, LessonMessagePreconditions):
        if not conn.execute("""
            SELECT 1 FROM approval_reviewed_lesson_drafts WHERE draft_id = ? AND draft_revision = ?
            AND (student_id, course_id, recipient_id, recipient_kind) = (?, ?, ?, ?) AND body = ?
        """, (pre.draft_id, pre.draft_revision, *_recipient_scope(target), proposal.payload.body)).fetchone():
            raise ApprovalServiceError("STALE_TARGET")


def _grade_scope(proposal):
    target = proposal.target
    return target.student_id, target.course_id, target.assignment_id


def validate_target(conn: Connection, proposal: ProposedAction) -> None:
    pre = proposal.preconditions
    if not isinstance(pre, GradePreconditions):
        _validate_message(conn, proposal)
        return
    source = _submission(conn, proposal, pre)
    if source["assignment_id"] != proposal.target.assignment_id:
        raise ApprovalServiceError("STALE_TARGET")
    if source["maximum_score"] != proposal.payload.maximum_score:
        raise ApprovalServiceError("INVALID_PROPOSAL")
    current = conn.execute("""
        SELECT grade_revision FROM recorded_grades
        WHERE (student_id, course_id, assignment_id) = (?, ?, ?)
    """, _grade_scope(proposal)).fetchone()
    if (current["grade_revision"] if current else None) != pre.expected_grade_revision:
        raise ApprovalServiceError("STALE_TARGET")


def apply_effect(conn: Connection, proposal: ProposedAction, now: str) -> GradeEffect | MessageEffect:
    """Apply a validated target. The transaction still holds the SQLite write lock."""
    pre = proposal.preconditions
    if isinstance(pre, GradePreconditions):
        revision = (pre.expected_grade_revision or 0) + 1
        conn.execute("""
            INSERT INTO recorded_grades (student_id, course_id, assignment_id, grade_revision, score, maximum_score)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (student_id, course_id, assignment_id) DO UPDATE SET
              grade_revision=excluded.grade_revision, score=excluded.score, maximum_score=excluded.maximum_score
        """, (*_grade_scope(proposal), revision, proposal.payload.proposed_score, proposal.payload.maximum_score))
        return GradeEffect(action_type="CHANGE_RECORDED_GRADE", grade_revision=revision)

    delivery_id = str(uuid4())
    conn.execute("""
        INSERT INTO simulated_deliveries
          (delivery_id, action_id, student_id, course_id, recipient_id, recipient_kind, body, delivered_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (delivery_id, proposal.action_id, *_recipient_scope(proposal.target), proposal.payload.body, now))
    return MessageEffect(action_type="RELEASE_MESSAGE", delivery_id=delivery_id)
