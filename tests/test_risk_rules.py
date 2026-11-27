"""Deterministic boundary and domain tests for Gate C academic-risk rules (B01-B07, B09, DEV-RISK-01)."""

from datetime import UTC, datetime, timedelta
from fractions import Fraction
import json
from pathlib import Path

from eduflow.triggers.risk_rules import (
    AttendanceRecordInput,
    GradeRecordInput,
    HeldSession,
    RiskPolicy,
    evaluate_academic_risk,
    parse_rational,
)

CUTOFF = datetime(2026, 11, 24, 0, 0, 0, tzinfo=UTC)
DEFAULT_POLICY = RiskPolicy(policy_version="p1-risk-defaults-v1")


def _sessions(count: int, *, course_id: str = "course-1") -> list[HeldSession]:
    base = datetime(2026, 11, 1, 9, 0, 0, tzinfo=UTC)
    return [
        HeldSession(
            course_id=course_id,
            session_id=f"session-{i}",
            session_sequence=i,
            held_at=base + timedelta(days=i),
        )
        for i in range(1, count + 1)
    ]


def _att(seq: int, status: str, *, finalized: bool = True, rev: int = 1, course_id: str = "course-1") -> AttendanceRecordInput:
    return AttendanceRecordInput(
        enrollment_id="enr-1",
        course_id=course_id,
        session_id=f"session-{seq}",
        record_id=f"att-{seq}",
        record_revision=rev,
        status=status,
        finalized=finalized,
    )


def _grade(
    idx: int,
    earned: str | None,
    maximum: str | None,
    *,
    day: int | None = None,
    committed: bool = True,
    rev: int = 1,
    assessment_id: str | None = None,
) -> GradeRecordInput:
    eff_day = day if day is not None else 10 + idx
    return GradeRecordInput(
        enrollment_id="enr-1",
        assessment_id=assessment_id or f"assessment-{idx}",
        record_id=f"grade-{idx}",
        record_revision=rev,
        earned_text=earned,
        maximum_text=maximum,
        committed=committed,
        effective_time=datetime(2026, 11, eff_day, 0, 0, 0, tzinfo=UTC),
    )


def _nonqualifying_attendance(course_id: str = "course-1") -> tuple[list[HeldSession], list[AttendanceRecordInput]]:
    return _sessions(3, course_id=course_id), [_att(i, "ATTENDED", course_id=course_id) for i in (1, 2, 3)]


def _nonqualifying_grades() -> list[GradeRecordInput]:
    return [
        _grade(1, "80", "100"),
        _grade(2, "80", "100"),
        _grade(3, "80", "100"),
        _grade(4, "80", "100"),
    ]


def test_b01_latest_three_finalized_unexcused_absences_qualifies():
    sessions = _sessions(4)
    records = [
        _att(1, "ATTENDED"),
        _att(2, "UNEXCUSED_ABSENCE"),
        _att(3, "UNEXCUSED_ABSENCE"),
        _att(4, "UNEXCUSED_ABSENCE"),
    ]
    res = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=sessions,
        attendance_records=records,
        grade_records=_nonqualifying_grades(),
    )
    assert res.attendance_status == "QUALIFIES"
    assert res.grades_status == "FALSE"
    assert res.qualifies is True
    assert res.reason_codes == ("REPEATED_UNEXCUSED_ABSENCE",)
    assert [(r.kind, r.source_id, r.record_id, r.record_revision) for r in res.evidence_refs] == [
        ("attendance", "session-2", "att-2", 1),
        ("attendance", "session-3", "att-3", 1),
        ("attendance", "session-4", "att-4", 1),
    ]


def test_b02_finalized_excused_or_attended_in_window_makes_attendance_false():
    for status in ("EXCUSED_ABSENCE", "ATTENDED"):
        res = evaluate_academic_risk(
            student_id="stu-1",
            course_id="course-1",
            cutoff_at=CUTOFF,
            policy=DEFAULT_POLICY,
            sessions=_sessions(3),
            attendance_records=[_att(1, "UNEXCUSED_ABSENCE"), _att(2, "UNEXCUSED_ABSENCE"), _att(3, status)],
            grade_records=_nonqualifying_grades(),
        )
        assert res.attendance_status == "FALSE"
        assert res.qualifies is False
        assert res.reason_codes == ()
        assert len(res.evaluation_audit["attendance"]["window"]) == 3

    # Even if another slot in the 3-session window is missing, a finalized EXCUSED_ABSENCE makes it FALSE.
    res_mixed = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=_sessions(3),
        attendance_records=[_att(1, "UNEXCUSED_ABSENCE"), _att(3, "EXCUSED_ABSENCE")],
        grade_records=_nonqualifying_grades(),
    )
    assert res_mixed.attendance_status == "FALSE"


def test_b03_missing_or_unfinalized_record_is_insufficient_without_gap_bridging():
    # Missing session-3 even though sessions 1, 2, and 4 exist -> cannot bridge gap.
    res_missing = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=_sessions(4),
        attendance_records=[_att(1, "UNEXCUSED_ABSENCE"), _att(2, "UNEXCUSED_ABSENCE"), _att(4, "UNEXCUSED_ABSENCE")],
        grade_records=_nonqualifying_grades(),
    )
    assert res_missing.attendance_status == "INSUFFICIENT"
    assert res_missing.qualifies is False
    assert "MISSING:session-3" in res_missing.evaluation_audit["attendance"]["markers"]

    # Unfinalized record in window -> INSUFFICIENT.
    res_unfinalized = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=_sessions(3),
        attendance_records=[
            _att(1, "UNEXCUSED_ABSENCE"),
            _att(2, "UNEXCUSED_ABSENCE"),
            _att(3, "UNEXCUSED_ABSENCE", finalized=False),
        ],
        grade_records=_nonqualifying_grades(),
    )
    assert res_unfinalized.attendance_status == "INSUFFICIENT"
    assert any(m.startswith("UNFINALIZED:session-3:") for m in res_unfinalized.evaluation_audit["attendance"]["markers"])

    # Fewer than 3 held sessions before cutoff -> INSUFFICIENT.
    res_short = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=_sessions(2),
        attendance_records=[_att(1, "UNEXCUSED_ABSENCE"), _att(2, "UNEXCUSED_ABSENCE")],
        grade_records=_nonqualifying_grades(),
    )
    assert res_short.attendance_status == "INSUFFICIENT"


def test_b04_and_b05_exact_rational_grade_drop_thresholds():
    sessions, att = _nonqualifying_attendance()
    b04 = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=sessions,
        attendance_records=att,
        grade_records=[_grade(1, "90", "100"), _grade(2, "80", "100"), _grade(3, "70", "100"), _grade(4, "70", "100")],
    )
    assert b04.grades_status == "QUALIFIES"
    assert b04.qualifies is True
    assert b04.reason_codes == ("DECLINING_GRADES",)
    assert b04.evaluation_audit["grades"]["drop_points_rational"] == [15, 1]

    b05 = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=sessions,
        attendance_records=att,
        grade_records=[
            _grade(1, "90", "100"),
            _grade(2, "80", "100"),
            _grade(3, "70", "100"),
            _grade(4, "70.02", "100"),
        ],
    )
    assert b05.grades_status == "FALSE"
    assert b05.qualifies is False
    assert b05.reason_codes == ()
    assert b05.evaluation_audit["grades"]["drop_points_rational"] == [1499, 100]


def test_repeating_fractions_evaluated_with_exact_rational_arithmetic():
    sessions, att = _nonqualifying_attendance()
    # Preceding: (1/3 + 2/3)*100 / 2 = 50. Latest: (1/3 + 1/3)*100 / 2 = 100/3. Drop = 50/3 > 15.
    res = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=sessions,
        attendance_records=att,
        grade_records=[
            _grade(1, "1", "3"),
            _grade(2, "2", "3"),
            _grade(3, "1", "3"),
            _grade(4, "1", "3"),
        ],
    )
    assert res.grades_status == "QUALIFIES"
    assert res.evaluation_audit["grades"]["drop_points_rational"] == [50, 3]
    assert parse_rational("NaN") is None
    assert parse_rational("Infinity") is None
    assert parse_rational("") is None
    assert parse_rational("70.02") == Fraction(7002, 100)


def test_b06_invalid_or_uncommitted_grades_excluded_and_audited():
    sessions, att = _nonqualifying_attendance()
    for bad_earned, bad_max, committed, expected_reason in (
        ("10", "0", True, "INVALID_MAXIMUM"),
        ("10", None, True, "INVALID_MAXIMUM"),
        ("10", "NaN", True, "INVALID_MAXIMUM"),
        ("10", "Infinity", True, "INVALID_MAXIMUM"),
        ("NaN", "100", True, "INVALID_SCORE"),
        ("-1", "100", True, "INVALID_SCORE"),
        ("105", "100", True, "INVALID_SCORE"),
        ("70", "100", False, "UNCOMMITTED"),
    ):
        res = evaluate_academic_risk(
            student_id="stu-1",
            course_id="course-1",
            cutoff_at=CUTOFF,
            policy=DEFAULT_POLICY,
            sessions=sessions,
            attendance_records=att,
            grade_records=[
                _grade(1, "90", "100"),
                _grade(2, "80", "100"),
                _grade(3, "70", "100"),
                _grade(4, bad_earned, bad_max, committed=committed),
            ],
        )
        assert res.grades_status == "INSUFFICIENT"
        assert res.qualifies is False
        excluded = res.evaluation_audit["grades"]["excluded"]
        assert len(excluded) == 1
        assert excluded[0]["assessment_id"] == "assessment-4"
        assert excluded[0]["reason"] == expected_reason


def test_b07_timestamp_tiebreak_and_reverse_delivery_order_invariance():
    sessions, att = _nonqualifying_attendance()
    # B and C share effective_time between A and D; assessment_id order is A < B < C < D.
    ordered = [
        _grade(1, "90", "100", day=11, assessment_id="assessment-A"),
        _grade(2, "80", "100", day=12, assessment_id="assessment-B"),
        _grade(3, "70", "100", day=12, assessment_id="assessment-C"),
        _grade(4, "70", "100", day=13, assessment_id="assessment-D"),
    ]
    res_fwd = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=sessions,
        attendance_records=att,
        grade_records=ordered,
    )
    res_rev = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=list(reversed(sessions)),
        attendance_records=list(reversed(att)),
        grade_records=list(reversed(ordered)),
    )
    assert res_fwd.grades_status == "QUALIFIES"
    assert res_rev.grades_status == "QUALIFIES"
    assert res_fwd.evidence_fingerprint == res_rev.evidence_fingerprint
    assert [r.source_id for r in res_rev.evidence_refs] == [
        "assessment-A", "assessment-B", "assessment-C", "assessment-D",
    ]


def test_b09_and_dev_risk_01_both_conditions_qualify_in_one_result():
    auth = json.loads(
        (Path(__file__).resolve().parents[1] / "data/synthetic/d8_1/authority.json").read_text(encoding="utf-8")
    )
    entry = auth["risk_cases"][0]
    ctx = entry["context"]
    sessions = [
        HeldSession(
            course_id=ctx["course_id"],
            session_id=row["session_id"],
            session_sequence=row["session_sequence"],
            held_at=datetime(2026, 11, row["session_sequence"], 9, 0, 0, tzinfo=UTC),
        )
        for row in entry["source_records"]["attendance"]
    ]
    att = [
        AttendanceRecordInput(
            enrollment_id="enr-dev-risk-01",
            course_id=ctx["course_id"],
            session_id=row["session_id"],
            record_id=row["record_id"],
            record_revision=row["record_revision"],
            status=row["status"],
            finalized=row["finalized"],
        )
        for row in entry["source_records"]["attendance"]
    ]
    grades = [
        GradeRecordInput(
            enrollment_id="enr-dev-risk-01",
            assessment_id=row["assessment_id"],
            record_id=row["record_id"],
            record_revision=row["record_revision"],
            earned_text=str(row["earned"]),
            maximum_text=str(row["maximum"]),
            committed=row["committed"],
            effective_time=datetime.fromisoformat(row["effective_time"]),
        )
        for row in entry["source_records"]["grades"]
    ]
    res = evaluate_academic_risk(
        student_id=ctx["student_id"],
        course_id=ctx["course_id"],
        cutoff_at=datetime.fromisoformat(ctx["cutoff_at"]),
        policy=RiskPolicy(policy_version=ctx["policy_version"]),
        sessions=sessions,
        attendance_records=att,
        grade_records=grades,
    )
    assert res.attendance_status == "QUALIFIES"
    assert res.grades_status == "QUALIFIES"
    assert res.qualifies is True
    assert list(res.reason_codes) == ctx["reason_codes"]
    assert [r.model_dump() for r in res.evidence_refs] == ctx["evidence_refs"]


def test_fingerprint_ignores_records_outside_active_window_and_tracks_policy_changes():
    sessions_3 = _sessions(3)
    att_3 = [_att(1, "UNEXCUSED_ABSENCE"), _att(2, "UNEXCUSED_ABSENCE"), _att(3, "UNEXCUSED_ABSENCE")]
    base = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=sessions_3,
        attendance_records=att_3,
        grade_records=_nonqualifying_grades(),
    )
    # Adding a 5th older grade outside latest-4 and an attendance session held after cutoff leaves fingerprint identical.
    extra_sessions = sessions_3 + [
        HeldSession(course_id="course-1", session_id="session-future", session_sequence=99, held_at=CUTOFF + timedelta(days=1))
    ]
    older_grade = _grade(0, "100", "100", day=1, assessment_id="assessment-0")
    unchanged = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=DEFAULT_POLICY,
        sessions=extra_sessions,
        attendance_records=att_3,
        grade_records=[older_grade, *_nonqualifying_grades()],
    )
    assert unchanged.evidence_fingerprint == base.evidence_fingerprint

    stricter_policy = RiskPolicy(policy_version="p1-risk-strict-v2", absence_streak_required=4)
    changed = evaluate_academic_risk(
        student_id="stu-1",
        course_id="course-1",
        cutoff_at=CUTOFF,
        policy=stricter_policy,
        sessions=sessions_3,
        attendance_records=att_3,
        grade_records=_nonqualifying_grades(),
    )
    assert changed.attendance_status == "INSUFFICIENT"
    assert changed.evidence_fingerprint != base.evidence_fingerprint
