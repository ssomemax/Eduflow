"""SQLite-backed EvidenceAuthority resolving persisted Gate C risk cases."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import sqlite3

from pydantic import ValidationError

from eduflow.storage.sqlite_store import DatabasePath
from eduflow.workers.evidence_gate import EvidenceAuthority, EvidenceAuthorityError
from eduflow.workers.specialist_schemas import CanonicalAssessment, RiskPreparationContext


class SqliteEvidenceAuthority:
    """Resolve current qualifying risk decisions from SQLite without rule recomputation."""

    def __init__(self, db_path: DatabasePath, *, fallback: EvidenceAuthority | None = None):
        self.db_path = db_path
        self.fallback = fallback

    def resolve_attainment(
        self, *, course_id: str, assessment_id: str, criterion_id: str, cohort_id: str,
    ) -> CanonicalAssessment | None:
        if self.fallback is None:
            return None
        return self.fallback.resolve_attainment(
            course_id=course_id,
            assessment_id=assessment_id,
            criterion_id=criterion_id,
            cohort_id=cohort_id,
        )

    def resolve_risk(self, *, case_id: str) -> RiskPreparationContext | None:
        if not isinstance(case_id, str) or not case_id.strip():
            return None
        try:
            with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                row = conn.execute(
                    """
                    SELECT c.case_id, c.current_case_revision, c.student_id, c.course_id,
                           r.origin_event_id, r.enrollment_evidence_revision, r.policy_version,
                           r.cutoff_at, r.qualifies, r.reason_codes_json, r.evidence_refs_json,
                           r.evidence_summary
                    FROM risk_cases AS c
                    JOIN risk_case_revisions AS r
                      ON r.case_id = c.case_id AND r.case_revision = c.current_case_revision
                    WHERE c.case_id = ?
                    """,
                    (case_id,),
                ).fetchone()
        except sqlite3.Error:
            raise EvidenceAuthorityError("Cannot query SQLite risk evidence authority") from None

        if row is None:
            if self.fallback is not None:
                return self.fallback.resolve_risk(case_id=case_id)
            return None
        if row["qualifies"] != 1:
            return None

        try:
            context = RiskPreparationContext(
                case_id=row["case_id"],
                case_revision=row["current_case_revision"],
                student_id=row["student_id"],
                course_id=row["course_id"],
                origin_event_id=row["origin_event_id"],
                enrollment_evidence_revision=row["enrollment_evidence_revision"],
                policy_version=row["policy_version"],
                cutoff_at=datetime.fromisoformat(row["cutoff_at"]),
                reason_codes=json.loads(row["reason_codes_json"]),
                evidence_refs=json.loads(row["evidence_refs_json"]),
                evidence_summary=row["evidence_summary"],
            )
        except (ValidationError, ValueError):
            raise EvidenceAuthorityError("Stored SQLite risk decision is malformed") from None
        return context.model_copy(deep=True)
