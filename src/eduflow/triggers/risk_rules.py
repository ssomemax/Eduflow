"""Pure deterministic academic-risk rule evaluation and canonical evidence fingerprinting."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import hashlib
import json
from math import isfinite
from typing import Literal

from eduflow.workers.specialist_schemas import RiskEvidenceRef

ConditionStatus = Literal["QUALIFIES", "FALSE", "INSUFFICIENT"]
AttendanceStatusValue = Literal["ATTENDED", "EXCUSED_ABSENCE", "UNEXCUSED_ABSENCE"]
RiskReasonCode = Literal["REPEATED_UNEXCUSED_ABSENCE", "DECLINING_GRADES"]


@dataclass(frozen=True)
class RiskPolicy:
    policy_version: str
    absence_streak_required: int = 3
    grade_drop_threshold_num: int = 15
    grade_drop_threshold_den: int = 1
    min_valid_grades: int = 4

    @property
    def grade_drop_threshold(self) -> Fraction:
        return Fraction(self.grade_drop_threshold_num, self.grade_drop_threshold_den)


@dataclass(frozen=True)
class HeldSession:
    course_id: str
    session_id: str
    session_sequence: int
    held_at: datetime


@dataclass(frozen=True)
class AttendanceRecordInput:
    enrollment_id: str
    course_id: str
    session_id: str
    record_id: str
    record_revision: int
    status: AttendanceStatusValue
    finalized: bool


@dataclass(frozen=True)
class GradeRecordInput:
    enrollment_id: str
    assessment_id: str
    record_id: str
    record_revision: int
    earned_text: str | None
    maximum_text: str | None
    committed: bool
    effective_time: datetime


@dataclass(frozen=True)
class ExcludedGradeAudit:
    assessment_id: str
    record_id: str
    record_revision: int
    reason: str


@dataclass(frozen=True)
class AttendanceEvaluation:
    status: ConditionStatus
    window_entries: tuple[dict[str, object], ...]
    qualifying_refs: tuple[RiskEvidenceRef, ...]
    missing_markers: tuple[str, ...]


@dataclass(frozen=True)
class GradeEvaluation:
    status: ConditionStatus
    selected_entries: tuple[dict[str, object], ...]
    qualifying_refs: tuple[RiskEvidenceRef, ...]
    excluded: tuple[ExcludedGradeAudit, ...]
    drop_points: Fraction | None


@dataclass(frozen=True)
class RiskEvaluationResult:
    student_id: str
    course_id: str
    policy_version: str
    cutoff_at: datetime
    attendance_status: ConditionStatus
    grades_status: ConditionStatus
    qualifies: bool
    reason_codes: tuple[RiskReasonCode, ...]
    evidence_refs: tuple[RiskEvidenceRef, ...]
    evidence_fingerprint: str
    evidence_summary: str
    evaluation_audit: dict[str, object]


def parse_utc_timestamp(value: datetime | str) -> datetime:
    """Parse an aware UTC timestamp into canonical UTC datetime."""
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise ValueError("Timestamp must be a datetime or ISO string")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Timestamp must be timezone-aware")
    return parsed.astimezone(UTC)


def format_utc_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_rational(value: str | int | float | Decimal | None) -> Fraction | None:
    """Parse a finite numeric value into an exact Fraction, or return None if invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Fraction(value, 1)
    if isinstance(value, float):
        if not isfinite(value):
            return None
        value = str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return Fraction(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            dec = Decimal(stripped)
        except InvalidOperation:
            return None
        if not dec.is_finite():
            return None
        return Fraction(dec)
    return None


def _fraction_pair(value: Fraction) -> list[int]:
    return [value.numerator, value.denominator]


def evaluate_attendance(
    sessions: Sequence[HeldSession],
    attendance_records: Sequence[AttendanceRecordInput],
    *,
    cutoff_at: datetime,
    streak_required: int = 3,
) -> AttendanceEvaluation:
    """Evaluate consecutive finalized unexcused absences over the latest held sessions."""
    if streak_required < 1:
        raise ValueError("streak_required must be positive")
    cutoff = parse_utc_timestamp(cutoff_at)
    eligible = sorted(
        (s for s in sessions if parse_utc_timestamp(s.held_at) <= cutoff),
        key=lambda s: s.session_sequence,
    )
    if len({s.session_id for s in eligible}) != len(eligible) or len({s.session_sequence for s in eligible}) != len(eligible):
        raise ValueError("Held sessions must have unique session IDs and sequences")

    by_session: dict[str, AttendanceRecordInput] = {}
    for rec in attendance_records:
        prev = by_session.get(rec.session_id)
        if prev is not None:
            raise ValueError("Expected at most one current attendance record per session")
        by_session[rec.session_id] = rec

    window = eligible[-streak_required:] if len(eligible) >= streak_required else eligible
    entries: list[dict[str, object]] = []
    markers: list[str] = []
    qualifying_refs: list[RiskEvidenceRef] = []

    has_non_absence_finalized = False
    has_gap_or_unfinalized = len(eligible) < streak_required
    if len(eligible) < streak_required:
        markers.append(f"INSUFFICIENT_SESSIONS:{len(eligible)}/{streak_required}")

    for sess in window:
        rec = by_session.get(sess.session_id)
        if rec is None:
            markers.append(f"MISSING:{sess.session_id}")
            has_gap_or_unfinalized = True
            entries.append({
                "session_id": sess.session_id,
                "session_sequence": sess.session_sequence,
                "present": False,
            })
            continue

        entries.append({
            "session_id": sess.session_id,
            "session_sequence": sess.session_sequence,
            "present": True,
            "record_id": rec.record_id,
            "record_revision": rec.record_revision,
            "status": rec.status,
            "finalized": rec.finalized,
        })
        if rec.finalized and rec.status in ("ATTENDED", "EXCUSED_ABSENCE"):
            has_non_absence_finalized = True
        elif not rec.finalized:
            markers.append(f"UNFINALIZED:{sess.session_id}:{rec.record_id}@{rec.record_revision}")
            has_gap_or_unfinalized = True
        else:
            qualifying_refs.append(
                RiskEvidenceRef(
                    kind="attendance",
                    record_id=rec.record_id,
                    record_revision=rec.record_revision,
                    source_id=sess.session_id,
                )
            )

    if has_non_absence_finalized:
        status: ConditionStatus = "FALSE"
        qualifying_refs = []
    elif has_gap_or_unfinalized:
        status = "INSUFFICIENT"
        qualifying_refs = []
    else:
        status = "QUALIFIES"

    return AttendanceEvaluation(
        status=status,
        window_entries=tuple(entries),
        qualifying_refs=tuple(qualifying_refs),
        missing_markers=tuple(markers),
    )


def _classify_grade_exclusion(rec: GradeRecordInput) -> tuple[str | None, Fraction | None, Fraction | None]:
    if not rec.committed:
        return "UNCOMMITTED", None, None
    maximum = parse_rational(rec.maximum_text)
    if maximum is None or maximum <= 0:
        return "INVALID_MAXIMUM", None, None
    earned = parse_rational(rec.earned_text)
    if earned is None or earned < 0 or earned > maximum:
        return "INVALID_SCORE", None, None
    return None, earned, maximum


def evaluate_grades(
    grade_records: Sequence[GradeRecordInput],
    *,
    cutoff_at: datetime,
    threshold: Fraction,
    min_valid_grades: int = 4,
) -> GradeEvaluation:
    """Evaluate exact rational grade decline over the latest valid committed assessments."""
    if min_valid_grades != 4:
        raise ValueError("P1 grade drop rule requires exactly 4 valid grades")
    cutoff = parse_utc_timestamp(cutoff_at)

    seen_assessments: set[str] = set()
    valid_items: list[tuple[datetime, str, GradeRecordInput, Fraction, Fraction]] = []
    excluded: list[ExcludedGradeAudit] = []

    for rec in grade_records:
        if rec.assessment_id in seen_assessments:
            raise ValueError("Expected at most one current grade record per assessment")
        seen_assessments.add(rec.assessment_id)
        eff = parse_utc_timestamp(rec.effective_time)
        if eff > cutoff:
            continue
        reason, earned, maximum = _classify_grade_exclusion(rec)
        if reason is not None:
            excluded.append(
                ExcludedGradeAudit(
                    assessment_id=rec.assessment_id,
                    record_id=rec.record_id,
                    record_revision=rec.record_revision,
                    reason=reason,
                )
            )
            continue
        assert earned is not None and maximum is not None
        valid_items.append((eff, rec.assessment_id, rec, earned, maximum))

    excluded.sort(key=lambda item: (item.assessment_id, item.record_id, item.record_revision))
    valid_items.sort(key=lambda item: (item[0], item[1]))

    if len(valid_items) < min_valid_grades:
        return GradeEvaluation(
            status="INSUFFICIENT",
            selected_entries=tuple(
                {
                    "assessment_id": rec.assessment_id,
                    "record_id": rec.record_id,
                    "record_revision": rec.record_revision,
                    "effective_time": format_utc_timestamp(eff),
                    "earned": _fraction_pair(earned),
                    "maximum": _fraction_pair(maximum),
                }
                for eff, _, rec, earned, maximum in valid_items
            ),
            qualifying_refs=(),
            excluded=tuple(excluded),
            drop_points=None,
        )

    latest = valid_items[-min_valid_grades:]
    normalized = [Fraction(100, 1) * earned / maximum for _, _, _, earned, maximum in latest]
    preceding_mean = (normalized[0] + normalized[1]) / 2
    latest_mean = (normalized[2] + normalized[3]) / 2
    drop = preceding_mean - latest_mean
    qualifies = drop >= threshold

    selected_entries = tuple(
        {
            "assessment_id": rec.assessment_id,
            "record_id": rec.record_id,
            "record_revision": rec.record_revision,
            "effective_time": format_utc_timestamp(eff),
            "earned": _fraction_pair(earned),
            "maximum": _fraction_pair(maximum),
        }
        for eff, _, rec, earned, maximum in latest
    )
    refs = (
        tuple(
            RiskEvidenceRef(
                kind="grade",
                record_id=rec.record_id,
                record_revision=rec.record_revision,
                source_id=rec.assessment_id,
            )
            for _, _, rec, _, _ in latest
        )
        if qualifies
        else ()
    )
    return GradeEvaluation(
        status="QUALIFIES" if qualifies else "FALSE",
        selected_entries=selected_entries,
        qualifying_refs=refs,
        excluded=tuple(excluded),
        drop_points=drop,
    )


def _format_fraction_points(value: Fraction) -> str:
    return f"{float(value):.4f}".rstrip("0").rstrip(".")


def evaluate_academic_risk(
    *,
    student_id: str,
    course_id: str,
    cutoff_at: datetime,
    policy: RiskPolicy,
    sessions: Sequence[HeldSession],
    attendance_records: Sequence[AttendanceRecordInput],
    grade_records: Sequence[GradeRecordInput],
) -> RiskEvaluationResult:
    """Evaluate attendance and declining-grade rules independently for one snapshot."""
    cutoff = parse_utc_timestamp(cutoff_at)
    attendance = evaluate_attendance(
        sessions,
        attendance_records,
        cutoff_at=cutoff,
        streak_required=policy.absence_streak_required,
    )
    grades = evaluate_grades(
        grade_records,
        cutoff_at=cutoff,
        threshold=policy.grade_drop_threshold,
        min_valid_grades=policy.min_valid_grades,
    )

    reason_codes: list[RiskReasonCode] = []
    evidence_refs: list[RiskEvidenceRef] = []
    if attendance.status == "QUALIFIES":
        reason_codes.append("REPEATED_UNEXCUSED_ABSENCE")
        evidence_refs.extend(attendance.qualifying_refs)
    if grades.status == "QUALIFIES":
        reason_codes.append("DECLINING_GRADES")
        evidence_refs.extend(grades.qualifying_refs)

    excluded_payload = [
        {
            "assessment_id": item.assessment_id,
            "record_id": item.record_id,
            "record_revision": item.record_revision,
            "reason": item.reason,
        }
        for item in grades.excluded
    ]
    fingerprint_payload = {
        "policy_version": policy.policy_version,
        "absence_streak_required": policy.absence_streak_required,
        "grade_drop_threshold": _fraction_pair(policy.grade_drop_threshold),
        "student_id": student_id,
        "course_id": course_id,
        "attendance_status": attendance.status,
        "grades_status": grades.status,
        "reason_codes": reason_codes,
        "attendance_window": list(attendance.window_entries),
        "attendance_markers": list(attendance.missing_markers),
        "selected_grades": list(grades.selected_entries),
        "excluded_grades": excluded_payload,
    }
    canonical_fingerprint_json = json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":"))
    evidence_fingerprint = hashlib.sha256(canonical_fingerprint_json.encode("utf-8")).hexdigest()

    drop_note = (
        f"drop={_format_fraction_points(grades.drop_points)}pp"
        if grades.drop_points is not None
        else "insufficient_valid_grades"
    )
    reasons_text = ", ".join(reason_codes) if reason_codes else "NONE"
    evidence_summary = (
        f"Deterministic risk evaluation under policy {policy.policy_version}: "
        f"attendance={attendance.status}, grades={grades.status} ({drop_note}), "
        f"reason_codes=[{reasons_text}]."
    )
    audit = {
        "policy_version": policy.policy_version,
        "cutoff_at": format_utc_timestamp(cutoff),
        "attendance": {
            "status": attendance.status,
            "window": list(attendance.window_entries),
            "markers": list(attendance.missing_markers),
        },
        "grades": {
            "status": grades.status,
            "selected": list(grades.selected_entries),
            "excluded": excluded_payload,
            "drop_points_rational": _fraction_pair(grades.drop_points) if grades.drop_points is not None else None,
        },
    }
    return RiskEvaluationResult(
        student_id=student_id,
        course_id=course_id,
        policy_version=policy.policy_version,
        cutoff_at=cutoff,
        attendance_status=attendance.status,
        grades_status=grades.status,
        qualifies=bool(reason_codes),
        reason_codes=tuple(reason_codes),
        evidence_refs=tuple(evidence_refs),
        evidence_fingerprint=evidence_fingerprint,
        evidence_summary=evidence_summary,
        evaluation_audit=audit,
    )
