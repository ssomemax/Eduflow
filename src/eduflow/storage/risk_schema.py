"""Additive Gate C academic-risk authority, evidence, and case lineage schema."""

RISK_SCHEMA = """
CREATE TABLE IF NOT EXISTS risk_policies (
    policy_version TEXT PRIMARY KEY NOT NULL,
    absence_streak_required INTEGER NOT NULL CHECK (typeof(absence_streak_required) = 'integer' AND absence_streak_required > 0),
    grade_drop_threshold_num INTEGER NOT NULL CHECK (typeof(grade_drop_threshold_num) = 'integer' AND grade_drop_threshold_num > 0),
    grade_drop_threshold_den INTEGER NOT NULL CHECK (typeof(grade_drop_threshold_den) = 'integer' AND grade_drop_threshold_den > 0),
    min_valid_grades INTEGER NOT NULL CHECK (typeof(min_valid_grades) = 'integer' AND min_valid_grades = 4),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_enrollments (
    enrollment_id TEXT PRIMARY KEY NOT NULL,
    student_id TEXT NOT NULL,
    course_id TEXT NOT NULL,
    current_evidence_revision INTEGER NOT NULL CHECK (typeof(current_evidence_revision) = 'integer' AND current_evidence_revision > 0),
    cutoff_at TEXT NOT NULL,
    policy_version TEXT NOT NULL REFERENCES risk_policies(policy_version),
    lesson_context_json TEXT NOT NULL CHECK (json_valid(lesson_context_json) AND json_type(lesson_context_json) = 'object'),
    recipient_id TEXT,
    recipient_kind TEXT CHECK (recipient_kind IS NULL OR recipient_kind IN ('STUDENT', 'PARENT')),
    preferred_case_id TEXT UNIQUE,
    UNIQUE (student_id, course_id),
    CHECK ((recipient_id IS NULL) = (recipient_kind IS NULL)),
    FOREIGN KEY (student_id, course_id, recipient_id, recipient_kind)
        REFERENCES approved_synthetic_recipients(student_id, course_id, recipient_id, recipient_kind)
);

CREATE TRIGGER IF NOT EXISTS risk_enrollments_preserve_lineage
BEFORE UPDATE ON risk_enrollments
WHEN NEW.enrollment_id != OLD.enrollment_id
  OR NEW.student_id != OLD.student_id
  OR NEW.course_id != OLD.course_id
  OR NEW.preferred_case_id IS NOT OLD.preferred_case_id
  OR NEW.current_evidence_revision < OLD.current_evidence_revision
BEGIN
    SELECT RAISE(ABORT, 'Risk enrollment identity is immutable and revisions cannot decrease');
END;

CREATE TRIGGER IF NOT EXISTS risk_enrollments_no_delete
BEFORE DELETE ON risk_enrollments
BEGIN
    SELECT RAISE(ABORT, 'Risk enrollment history is immutable');
END;

CREATE TABLE IF NOT EXISTS risk_enrollment_revisions (
    enrollment_id TEXT NOT NULL REFERENCES risk_enrollments(enrollment_id),
    evidence_revision INTEGER NOT NULL CHECK (typeof(evidence_revision) = 'integer' AND evidence_revision > 0),
    cutoff_at TEXT NOT NULL,
    policy_version TEXT NOT NULL REFERENCES risk_policies(policy_version),
    created_at TEXT NOT NULL,
    PRIMARY KEY (enrollment_id, evidence_revision)
);

CREATE TABLE IF NOT EXISTS risk_course_sessions (
    course_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    session_sequence INTEGER NOT NULL CHECK (typeof(session_sequence) = 'integer' AND session_sequence > 0),
    held_at TEXT NOT NULL,
    PRIMARY KEY (course_id, session_id),
    UNIQUE (course_id, session_sequence)
);

CREATE TABLE IF NOT EXISTS risk_attendance_records (
    enrollment_id TEXT NOT NULL REFERENCES risk_enrollments(enrollment_id),
    course_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    record_revision INTEGER NOT NULL CHECK (typeof(record_revision) = 'integer' AND record_revision > 0),
    status TEXT NOT NULL CHECK (status IN ('ATTENDED', 'EXCUSED_ABSENCE', 'UNEXCUSED_ABSENCE')),
    finalized INTEGER NOT NULL CHECK (finalized IN (0, 1)),
    evidence_revision INTEGER NOT NULL CHECK (typeof(evidence_revision) = 'integer' AND evidence_revision > 0),
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (enrollment_id, session_id, record_revision),
    UNIQUE (enrollment_id, record_id, record_revision),
    FOREIGN KEY (course_id, session_id) REFERENCES risk_course_sessions(course_id, session_id)
);

CREATE TRIGGER IF NOT EXISTS risk_attendance_match_enrollment_course
BEFORE INSERT ON risk_attendance_records
WHEN NOT EXISTS (
    SELECT 1 FROM risk_enrollments WHERE enrollment_id = NEW.enrollment_id AND course_id = NEW.course_id
)
BEGIN
    SELECT RAISE(ABORT, 'Attendance course must match enrollment course');
END;

CREATE TABLE IF NOT EXISTS risk_assessment_grades (
    enrollment_id TEXT NOT NULL REFERENCES risk_enrollments(enrollment_id),
    assessment_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    record_revision INTEGER NOT NULL CHECK (typeof(record_revision) = 'integer' AND record_revision > 0),
    earned_text TEXT,
    maximum_text TEXT,
    committed INTEGER NOT NULL CHECK (committed IN (0, 1)),
    effective_time TEXT NOT NULL,
    evidence_revision INTEGER NOT NULL CHECK (typeof(evidence_revision) = 'integer' AND evidence_revision > 0),
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (enrollment_id, assessment_id, record_revision),
    UNIQUE (enrollment_id, record_id, record_revision)
);

CREATE TABLE IF NOT EXISTS risk_cases (
    case_id TEXT PRIMARY KEY NOT NULL,
    enrollment_id TEXT NOT NULL UNIQUE REFERENCES risk_enrollments(enrollment_id),
    student_id TEXT NOT NULL,
    course_id TEXT NOT NULL,
    current_case_revision INTEGER NOT NULL CHECK (typeof(current_case_revision) = 'integer' AND current_case_revision > 0),
    UNIQUE (student_id, course_id)
);

CREATE TRIGGER IF NOT EXISTS risk_cases_preserve_identity
BEFORE UPDATE ON risk_cases
WHEN NEW.case_id != OLD.case_id
  OR NEW.enrollment_id != OLD.enrollment_id
  OR NEW.student_id != OLD.student_id
  OR NEW.course_id != OLD.course_id
  OR NEW.current_case_revision < OLD.current_case_revision
BEGIN
    SELECT RAISE(ABORT, 'Risk case identity is immutable and revisions cannot decrease');
END;

CREATE TRIGGER IF NOT EXISTS risk_cases_no_delete
BEFORE DELETE ON risk_cases
BEGIN
    SELECT RAISE(ABORT, 'Risk case history is immutable');
END;

CREATE TABLE IF NOT EXISTS risk_case_revisions (
    case_id TEXT NOT NULL REFERENCES risk_cases(case_id),
    case_revision INTEGER NOT NULL CHECK (typeof(case_revision) = 'integer' AND case_revision > 0),
    enrollment_evidence_revision INTEGER NOT NULL CHECK (typeof(enrollment_evidence_revision) = 'integer' AND enrollment_evidence_revision > 0),
    cutoff_at TEXT NOT NULL,
    policy_version TEXT NOT NULL REFERENCES risk_policies(policy_version),
    attendance_status TEXT NOT NULL CHECK (attendance_status IN ('QUALIFIES', 'FALSE', 'INSUFFICIENT')),
    grades_status TEXT NOT NULL CHECK (grades_status IN ('QUALIFIES', 'FALSE', 'INSUFFICIENT')),
    qualifies INTEGER NOT NULL CHECK (qualifies IN (0, 1)),
    reason_codes_json TEXT NOT NULL CHECK (json_valid(reason_codes_json) AND json_type(reason_codes_json) = 'array'),
    evidence_fingerprint TEXT NOT NULL CHECK (length(evidence_fingerprint) = 64),
    evidence_refs_json TEXT NOT NULL CHECK (json_valid(evidence_refs_json) AND json_type(evidence_refs_json) = 'array'),
    evidence_summary TEXT NOT NULL,
    evaluation_audit_json TEXT NOT NULL CHECK (json_valid(evaluation_audit_json) AND json_type(evaluation_audit_json) = 'object'),
    origin_event_id TEXT NOT NULL REFERENCES trigger_events(event_id),
    superseded_by_revision INTEGER CHECK (superseded_by_revision IS NULL OR superseded_by_revision > case_revision),
    created_at TEXT NOT NULL,
    PRIMARY KEY (case_id, case_revision),
    CHECK (qualifies = (CASE WHEN attendance_status = 'QUALIFIES' OR grades_status = 'QUALIFIES' THEN 1 ELSE 0 END))
);

CREATE TRIGGER IF NOT EXISTS risk_case_revisions_only_supersede
BEFORE UPDATE ON risk_case_revisions
WHEN OLD.superseded_by_revision IS NOT NULL
  OR NEW.superseded_by_revision IS NULL
  OR NEW.superseded_by_revision <= OLD.case_revision
  OR NEW.case_id != OLD.case_id
  OR NEW.case_revision != OLD.case_revision
  OR NEW.enrollment_evidence_revision != OLD.enrollment_evidence_revision
  OR NEW.cutoff_at != OLD.cutoff_at
  OR NEW.policy_version != OLD.policy_version
  OR NEW.attendance_status != OLD.attendance_status
  OR NEW.grades_status != OLD.grades_status
  OR NEW.qualifies != OLD.qualifies
  OR NEW.reason_codes_json != OLD.reason_codes_json
  OR NEW.evidence_fingerprint != OLD.evidence_fingerprint
  OR NEW.evidence_refs_json != OLD.evidence_refs_json
  OR NEW.evidence_summary != OLD.evidence_summary
  OR NEW.evaluation_audit_json != OLD.evaluation_audit_json
  OR NEW.origin_event_id != OLD.origin_event_id
  OR NEW.created_at != OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'Risk case revision content is immutable');
END;

CREATE TRIGGER IF NOT EXISTS risk_case_revisions_no_delete
BEFORE DELETE ON risk_case_revisions
BEGIN
    SELECT RAISE(ABORT, 'Risk case revision history is immutable');
END;

CREATE TABLE IF NOT EXISTS risk_case_dispatches (
    case_id TEXT NOT NULL,
    case_revision INTEGER NOT NULL,
    canonical_origin_event_id TEXT NOT NULL UNIQUE REFERENCES trigger_events(event_id),
    dispatch_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL UNIQUE,
    correlation_id TEXT NOT NULL,
    PRIMARY KEY (case_id, case_revision),
    FOREIGN KEY (case_id, case_revision)
        REFERENCES risk_case_revisions(case_id, case_revision),
    FOREIGN KEY (canonical_origin_event_id, dispatch_id, task_id, thread_id, correlation_id)
        REFERENCES trigger_dispatch_reservations(event_id, dispatch_id, task_id, thread_id, correlation_id)
);

CREATE TABLE IF NOT EXISTS risk_event_evaluations (
    event_id TEXT PRIMARY KEY NOT NULL REFERENCES trigger_events(event_id),
    case_id TEXT NOT NULL,
    case_revision INTEGER NOT NULL,
    reused_case_revision INTEGER NOT NULL CHECK (reused_case_revision IN (0, 1)),
    origin_event_id TEXT NOT NULL REFERENCES trigger_events(event_id),
    FOREIGN KEY (case_id, case_revision)
        REFERENCES risk_case_revisions(case_id, case_revision)
);
"""

for table in (
    "risk_policies",
    "risk_enrollment_revisions",
    "risk_course_sessions",
    "risk_attendance_records",
    "risk_assessment_grades",
    "risk_case_dispatches",
    "risk_event_evaluations",
):
    for operation in ("UPDATE", "DELETE"):
        RISK_SCHEMA += f"""
CREATE TRIGGER IF NOT EXISTS {table}_no_{operation.lower()}
BEFORE {operation} ON {table}
BEGIN
    SELECT RAISE(ABORT, 'Risk evidence and evaluation history is immutable');
END;
"""
