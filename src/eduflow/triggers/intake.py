"""Authenticate and record assignment and academic-risk events with single-origin dispatch."""

import json
import sqlite3
from datetime import UTC, datetime
from hmac import compare_digest
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import Identifier
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.schemas import TaskSnapshot
from eduflow.workers.specialist_schemas import LessonRequest, RiskPreparationContext

from .errors import TriggerError
from .risk_rules import RiskEvaluationResult
from .risk_sources import ResolvedRiskSource, evaluate_enrollment_risk, resolve_risk_event_source
from .schemas import (
    CanonicalEventReceipt,
    InternalDispatchReservation,
    RiskCaseSummary,
    RiskTriggerEvent,
    TriggerEvent,
)
from .sources import resolve_assignment

_SOURCE_ID = TypeAdapter(Identifier)
IntakeResult = tuple[CanonicalEventReceipt, InternalDispatchReservation | None]
RiskIntakeResult = tuple[CanonicalEventReceipt, InternalDispatchReservation | None, RiskCaseSummary | None]


def _resolve_identities(conn: sqlite3.Connection, event: TriggerEvent | RiskTriggerEvent) -> list[str]:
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
        SELECT e.*,
               COALESCE(d.dispatch_id, rd.dispatch_id) AS dispatch_id,
               COALESCE(d.task_id, rd.task_id) AS task_id,
               COALESCE(d.thread_id, rd.thread_id) AS thread_id,
               d.owner_attempt_id,
               t.started
        FROM trigger_events AS e
        LEFT JOIN trigger_dispatch_reservations AS d ON d.event_id=e.event_id
        LEFT JOIN admitted_completion_tasks AS t ON t.task_id=d.task_id
        LEFT JOIN risk_event_evaluations AS re ON re.event_id=e.event_id
        LEFT JOIN risk_case_dispatches AS rd
          ON rd.case_id=re.case_id AND rd.case_revision=re.case_revision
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


def _risk_case_summary(conn: sqlite3.Connection, event_id: str) -> RiskCaseSummary | None:
    row = conn.execute("""
        SELECT re.case_id, re.case_revision, re.reused_case_revision, re.origin_event_id,
               rc.enrollment_evidence_revision, rc.policy_version, rc.attendance_status,
               rc.grades_status, rc.qualifies, rc.reason_codes_json, rc.evidence_fingerprint
        FROM risk_event_evaluations AS re
        JOIN risk_case_revisions AS rc
          ON rc.case_id = re.case_id AND rc.case_revision = re.case_revision
        WHERE re.event_id = ?
    """, (event_id,)).fetchone()
    if row is None:
        return None
    return RiskCaseSummary(
        case_id=row["case_id"],
        case_revision=row["case_revision"],
        enrollment_evidence_revision=row["enrollment_evidence_revision"],
        policy_version=row["policy_version"],
        attendance_status=row["attendance_status"],
        grades_status=row["grades_status"],
        qualifies=bool(row["qualifies"]),
        reason_codes=json.loads(row["reason_codes_json"]),
        evidence_fingerprint=row["evidence_fingerprint"],
        reused_case_revision=bool(row["reused_case_revision"]),
        origin_event_id=row["origin_event_id"],
    )


def _register_aliases(conn: sqlite3.Connection, event: TriggerEvent | RiskTriggerEvent, event_id: str) -> bool:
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

    def _insert_trigger_row(
        self, conn: sqlite3.Connection, event: TriggerEvent | RiskTriggerEvent,
        content: str, when: str, disposition: str,
    ) -> None:
        conn.execute("""
            INSERT INTO trigger_events
              (event_id, event_type, entity_id, entity_revision, business_json,
               correlation_id, source_id, received_at, disposition)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (event.event_id, event.event_type, event.entity_id, event.entity_revision, content,
              event.correlation_id, self._source_id, when, disposition))
        _register_aliases(conn, event, event.event_id)
        _audit(conn, event.event_id, "EVENT_RECEIVED", when)

    def _insert_event(self, conn, event, content, attempt_id, when):
        resolved = resolve_assignment(conn, event.payload)
        disposition = "SUPERSEDED" if resolved.superseded else "RESERVED"
        self._insert_trigger_row(conn, event, content, when, disposition)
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

    def _stage_risk_dispatch(
        self,
        conn: sqlite3.Connection,
        event: RiskTriggerEvent,
        resolved: ResolvedRiskSource,
        evaluation: RiskEvaluationResult,
        *,
        case_id: str,
        case_revision: int,
        attempt_id: str,
        when: str,
    ) -> None:
        risk_context = RiskPreparationContext(
            case_id=case_id,
            case_revision=case_revision,
            student_id=resolved.student_id,
            course_id=resolved.course_id,
            origin_event_id=event.event_id,
            enrollment_evidence_revision=event.entity_revision,
            policy_version=evaluation.policy_version,
            cutoff_at=evaluation.cutoff_at,
            reason_codes=list(evaluation.reason_codes),
            evidence_refs=list(evaluation.evidence_refs),
            evidence_summary=evaluation.evidence_summary,
        )
        lesson_request = LessonRequest(
            operation="PREPARE",
            course_id=resolved.course_id,
            objectives=list(resolved.lesson_context.objectives),
            audience=resolved.lesson_context.audience,
            learning_level=resolved.lesson_context.learning_level,
            duration_minutes=resolved.lesson_context.duration_minutes,
            context_version=resolved.lesson_context.context_version,
            context=dict(resolved.lesson_context.context),
            risk_context=risk_context,
        )
        task = TaskSnapshot(
            task_id=str(uuid4()),
            request_id=event.event_id,
            position=0,
            worker_type="LESSON_PREPARATION",
            input=lesson_request,
        )
        thread_id = str(uuid4())
        dispatch_id = str(uuid4())
        self.completion.stage_task_snapshot(
            conn, task, thread_id=thread_id, correlation_id=event.correlation_id, recipient=resolved.recipient,
        )
        conn.execute("""
            INSERT INTO trigger_dispatch_reservations
              (event_id, dispatch_id, task_id, thread_id, correlation_id, owner_attempt_id)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (event.event_id, dispatch_id, task.task_id, thread_id, event.correlation_id, attempt_id))
        conn.execute("""
            INSERT INTO risk_case_dispatches
              (case_id, case_revision, canonical_origin_event_id, dispatch_id, task_id, thread_id, correlation_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (case_id, case_revision, event.event_id, dispatch_id, task.task_id, thread_id, event.correlation_id))
        _audit(conn, event.event_id, "DISPATCH_RESERVED", when)

    def _insert_risk_event(
        self, conn: sqlite3.Connection, event: RiskTriggerEvent, content: str, attempt_id: str, when: str,
    ) -> None:
        resolved = resolve_risk_event_source(conn, event)
        if resolved.superseded:
            self._insert_trigger_row(conn, event, content, when, "SUPERSEDED")
            _audit(conn, event.event_id, "SUPERSEDED", when)
            return

        evaluation = evaluate_enrollment_risk(
            conn,
            resolved.enrollment_id,
            max_evidence_revision=event.entity_revision,
            cutoff_at=resolved.cutoff_at,
            policy_version=resolved.policy_version,
        )
        existing_case = conn.execute(
            "SELECT case_id, current_case_revision FROM risk_cases WHERE enrollment_id = ?",
            (resolved.enrollment_id,),
        ).fetchone()
        if existing_case is not None:
            current_rev = conn.execute(
                """
                SELECT policy_version, evidence_fingerprint, origin_event_id
                FROM risk_case_revisions
                WHERE case_id = ? AND case_revision = ?
                """,
                (existing_case["case_id"], existing_case["current_case_revision"]),
            ).fetchone()
            if (
                current_rev is not None
                and current_rev["evidence_fingerprint"] == evaluation.evidence_fingerprint
                and current_rev["policy_version"] == evaluation.policy_version
            ):
                self._insert_trigger_row(conn, event, content, when, "NO_DISPATCH")
                conn.execute("""
                    INSERT INTO risk_event_evaluations
                      (event_id, case_id, case_revision, reused_case_revision, origin_event_id)
                    VALUES (?, ?, ?, 1, ?)
                """, (event.event_id, existing_case["case_id"], existing_case["current_case_revision"],
                      current_rev["origin_event_id"]))
                _audit(conn, event.event_id, "RISK_EVALUATED", when)
                _audit(conn, event.event_id, "RISK_CASE_REUSED", when)
                _audit(conn, event.event_id, "RISK_NO_DISPATCH", when)
                return

        case_id = (
            existing_case["case_id"]
            if existing_case is not None
            else (resolved.preferred_case_id or f"risk-case:{resolved.enrollment_id}")
        )
        case_revision = existing_case["current_case_revision"] + 1 if existing_case is not None else 1
        disposition = "RESERVED" if evaluation.qualifies else "NO_DISPATCH"
        self._insert_trigger_row(conn, event, content, when, disposition)
        _audit(conn, event.event_id, "RISK_EVALUATED", when)

        if existing_case is None:
            conn.execute("""
                INSERT INTO risk_cases (case_id, enrollment_id, student_id, course_id, current_case_revision)
                VALUES (?, ?, ?, ?, ?)
            """, (case_id, resolved.enrollment_id, resolved.student_id, resolved.course_id, case_revision))
        else:
            conn.execute(
                "UPDATE risk_cases SET current_case_revision = ? WHERE case_id = ?",
                (case_revision, case_id),
            )
            conn.execute(
                "UPDATE risk_case_revisions SET superseded_by_revision = ? WHERE case_id = ? AND case_revision = ?",
                (case_revision, case_id, existing_case["current_case_revision"]),
            )
            _audit(conn, event.event_id, "RISK_CASE_SUPERSEDED", when)

        conn.execute("""
            INSERT INTO risk_case_revisions
              (case_id, case_revision, enrollment_evidence_revision, cutoff_at, policy_version,
               attendance_status, grades_status, qualifies, reason_codes_json, evidence_fingerprint,
               evidence_refs_json, evidence_summary, evaluation_audit_json, origin_event_id,
               superseded_by_revision, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
        """, (
            case_id,
            case_revision,
            event.entity_revision,
            resolved.cutoff_at,
            evaluation.policy_version,
            evaluation.attendance_status,
            evaluation.grades_status,
            1 if evaluation.qualifies else 0,
            json.dumps(list(evaluation.reason_codes)),
            evaluation.evidence_fingerprint,
            json.dumps([ref.model_dump(mode="json") for ref in evaluation.evidence_refs]),
            evaluation.evidence_summary,
            json.dumps(evaluation.evaluation_audit, sort_keys=True, separators=(",", ":")),
            event.event_id,
            when,
        ))
        conn.execute("""
            INSERT INTO risk_event_evaluations
              (event_id, case_id, case_revision, reused_case_revision, origin_event_id)
            VALUES (?, ?, ?, 0, ?)
        """, (event.event_id, case_id, case_revision, event.event_id))

        if not evaluation.qualifies:
            _audit(conn, event.event_id, "RISK_NO_DISPATCH", when)
            return

        self._stage_risk_dispatch(
            conn, event, resolved, evaluation,
            case_id=case_id, case_revision=case_revision, attempt_id=attempt_id, when=when,
        )

    def _recover_commit(
        self, event: TriggerEvent | RiskTriggerEvent, content: str, attempt_id: str,
        *, include_risk_summary: bool = False,
    ) -> tuple[IntakeResult, RiskCaseSummary | None]:
        try:
            with self.completion.approvals._connection() as conn:
                conn.execute("BEGIN")
                identities = _resolve_identities(conn, event)
                if len(identities) == 3 and len(set(identities)) == 1:
                    row = _event_record(conn, identities[0])
                    if row["business_json"] == content:
                        summary = _risk_case_summary(conn, row["event_id"]) if include_risk_summary else None
                        return _intake_result(row, attempt_id), summary
        except (sqlite3.Error, TriggerError, ValueError):
            raise TriggerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=True) from None
        raise TriggerError("PERSISTENCE_UNAVAILABLE")

    def accept_in_transaction(
        self,
        conn: sqlite3.Connection,
        event: TriggerEvent | RiskTriggerEvent,
        *,
        include_risk_summary: bool = False,
        attempt_id: str | None = None,
    ) -> tuple[IntakeResult, RiskCaseSummary | None]:
        """Accept or deduplicate an event inside the caller's open BEGIN IMMEDIATE transaction."""
        if not conn.in_transaction:
            raise RuntimeError("Trigger intake requires an active write transaction")
        active_attempt_id = attempt_id if attempt_id is not None else str(uuid4())
        content = event.canonical_content()
        when = datetime.now(UTC).isoformat()
        insert_fn = self._insert_risk_event if isinstance(event, RiskTriggerEvent) else self._insert_event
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
            insert_fn(conn, event, content, active_attempt_id, when)
            row = _event_record(conn, event.event_id)
        result = _intake_result(row, active_attempt_id)
        summary = _risk_case_summary(conn, row["event_id"]) if include_risk_summary else None
        return result, summary

    def _accept_validated(
        self,
        event: TriggerEvent | RiskTriggerEvent,
        insert_fn,
        *,
        include_risk_summary: bool = False,
    ) -> tuple[IntakeResult, RiskCaseSummary | None]:
        content = event.canonical_content()
        attempt_id = str(uuid4())
        commit_attempted = False
        try:
            with self.completion.approvals._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                result, summary = self.accept_in_transaction(
                    conn, event, include_risk_summary=include_risk_summary, attempt_id=attempt_id,
                )
                commit_attempted = True
                self._commit(conn)
                return result, summary
        except sqlite3.Error:
            if commit_attempted:
                return self._recover_commit(event, content, attempt_id, include_risk_summary=include_risk_summary)
            raise TriggerError("PERSISTENCE_UNAVAILABLE") from None
        except (ApprovalServiceError, ValueError):
            raise TriggerError("PERSISTENCE_UNAVAILABLE") from None

    def accept(self, raw_event: str | bytes, *, token: str) -> IntakeResult:
        """Return the durable receipt and the live attempt's optional ownership grant."""
        self._authorize(token)
        try:
            event = TriggerEvent.model_validate_json(raw_event)
        except ValidationError:
            raise TriggerError("INVALID_EVENT") from None
        result, _ = self._accept_validated(event, self._insert_event, include_risk_summary=False)
        return result

    def accept_risk(self, raw_event: str | bytes, *, token: str) -> RiskIntakeResult:
        """Accept a STUDENT_RISK event, evaluate deterministic rules, and reserve dispatch if qualifying."""
        self._authorize(token)
        try:
            event = RiskTriggerEvent.model_validate_json(raw_event)
        except ValidationError:
            raise TriggerError("INVALID_EVENT") from None
        (receipt, grant), summary = self._accept_validated(
            event, self._insert_risk_event, include_risk_summary=True,
        )
        return receipt, grant, summary
