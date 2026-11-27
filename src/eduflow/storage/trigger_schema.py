"""Additive assignment authority and Trigger ledger schema."""

TRIGGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS assignment_rubric_details (
    rubric_id TEXT NOT NULL,
    rubric_version TEXT NOT NULL,
    rubric_json TEXT NOT NULL CHECK (json_valid(rubric_json)),
    PRIMARY KEY (rubric_id, rubric_version),
    FOREIGN KEY (rubric_id, rubric_version) REFERENCES approval_rubric_versions(rubric_id, rubric_version),
    CHECK (json_extract(rubric_json, '$.rubric_id') IS rubric_id
       AND json_extract(rubric_json, '$.version') IS rubric_version)
);

CREATE TABLE IF NOT EXISTS assignment_submission_revisions (
    submission_id TEXT NOT NULL REFERENCES approval_current_submissions(submission_id),
    submission_revision INTEGER NOT NULL CHECK (typeof(submission_revision) = 'integer' AND submission_revision > 0),
    content_ref TEXT NOT NULL,
    evidence_json TEXT NOT NULL CHECK (json_valid(evidence_json) AND json_type(evidence_json) = 'object'),
    rubric_id TEXT NOT NULL,
    rubric_version TEXT NOT NULL,
    PRIMARY KEY (submission_id, submission_revision),
    FOREIGN KEY (rubric_id, rubric_version) REFERENCES assignment_rubric_details(rubric_id, rubric_version)
);

CREATE TRIGGER IF NOT EXISTS assignment_submission_head_preserves_lineage
BEFORE UPDATE ON approval_current_submissions
WHEN EXISTS (SELECT 1 FROM assignment_submission_revisions WHERE submission_id=OLD.submission_id)
 AND (NEW.submission_id != OLD.submission_id OR NEW.student_id != OLD.student_id
      OR NEW.course_id != OLD.course_id OR NEW.assignment_id != OLD.assignment_id
      OR NEW.submission_revision < OLD.submission_revision)
BEGIN SELECT RAISE(ABORT, 'Submission history has a stable scope and increasing revisions'); END;

CREATE UNIQUE INDEX IF NOT EXISTS idx_assignment_submission_scope
    ON approval_current_submissions(submission_id, student_id, course_id);

CREATE TABLE IF NOT EXISTS assignment_feedback_recipients (
    submission_id TEXT NOT NULL,
    submission_revision INTEGER NOT NULL,
    student_id TEXT NOT NULL,
    course_id TEXT NOT NULL,
    recipient_id TEXT NOT NULL,
    recipient_kind TEXT NOT NULL,
    PRIMARY KEY (submission_id, submission_revision),
    FOREIGN KEY (submission_id, submission_revision)
        REFERENCES assignment_submission_revisions(submission_id, submission_revision),
    FOREIGN KEY (submission_id, student_id, course_id)
        REFERENCES approval_current_submissions(submission_id, student_id, course_id),
    FOREIGN KEY (student_id, course_id, recipient_id, recipient_kind)
        REFERENCES approved_synthetic_recipients(student_id, course_id, recipient_id, recipient_kind)
);

CREATE TABLE IF NOT EXISTS trigger_events (
    event_id TEXT PRIMARY KEY NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('ASSIGNMENT_SUBMISSION', 'STUDENT_RISK')),
    entity_id TEXT NOT NULL,
    entity_revision INTEGER NOT NULL CHECK (typeof(entity_revision) = 'integer' AND entity_revision > 0),
    business_json TEXT NOT NULL CHECK (json_valid(business_json)
       AND json_extract(business_json, '$.event_type') IS event_type
       AND json_extract(business_json, '$.entity_id') IS entity_id
       AND json_extract(business_json, '$.entity_revision') IS entity_revision),
    correlation_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    disposition TEXT NOT NULL CHECK (disposition IN ('RESERVED', 'SUPERSEDED', 'NO_DISPATCH')),
    UNIQUE (event_type, entity_id, entity_revision),
    UNIQUE (event_id, correlation_id, disposition)
);

CREATE TRIGGER IF NOT EXISTS trigger_events_require_assignment_source
BEFORE INSERT ON trigger_events
WHEN NEW.event_type = 'ASSIGNMENT_SUBMISSION'
 AND NOT EXISTS (
     SELECT 1 FROM assignment_submission_revisions
     WHERE submission_id = NEW.entity_id AND submission_revision = NEW.entity_revision
 )
BEGIN
    SELECT RAISE(ABORT, 'Assignment trigger event requires committed submission revision');
END;

CREATE TRIGGER IF NOT EXISTS trigger_events_require_risk_enrollment_revision
BEFORE INSERT ON trigger_events
WHEN NEW.event_type = 'STUDENT_RISK'
 AND NOT EXISTS (
     SELECT 1 FROM risk_enrollment_revisions
     WHERE enrollment_id = NEW.entity_id AND evidence_revision = NEW.entity_revision
 )
BEGIN
    SELECT RAISE(ABORT, 'Risk trigger event requires committed enrollment revision');
END;

CREATE TABLE IF NOT EXISTS trigger_event_ids (
    event_id TEXT PRIMARY KEY NOT NULL,
    canonical_event_id TEXT NOT NULL REFERENCES trigger_events(event_id)
);

CREATE TRIGGER IF NOT EXISTS trigger_event_ids_preserve_canonical_namespace
BEFORE INSERT ON trigger_event_ids
WHEN NEW.event_id != NEW.canonical_event_id
 AND EXISTS (SELECT 1 FROM trigger_events WHERE event_id=NEW.event_id)
BEGIN SELECT RAISE(ABORT, 'An event ID already names another canonical event'); END;

CREATE TRIGGER IF NOT EXISTS trigger_events_preserve_alias_namespace
BEFORE INSERT ON trigger_events
WHEN EXISTS (SELECT 1 FROM trigger_event_ids WHERE event_id=NEW.event_id)
BEGIN SELECT RAISE(ABORT, 'An event ID already names an alias'); END;

CREATE TABLE IF NOT EXISTS trigger_idempotency_keys (
    idempotency_key TEXT PRIMARY KEY NOT NULL,
    canonical_event_id TEXT NOT NULL REFERENCES trigger_events(event_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_completion_dispatch_binding
    ON admitted_completion_tasks(task_id, thread_id, correlation_id);

CREATE TABLE IF NOT EXISTS trigger_dispatch_reservations (
    event_id TEXT PRIMARY KEY NOT NULL,
    dispatch_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL UNIQUE,
    correlation_id TEXT NOT NULL,
    disposition TEXT NOT NULL DEFAULT 'RESERVED' CHECK (disposition = 'RESERVED'),
    owner_attempt_id TEXT NOT NULL UNIQUE,
    FOREIGN KEY (event_id, correlation_id, disposition)
        REFERENCES trigger_events(event_id, correlation_id, disposition),
    FOREIGN KEY (task_id, thread_id, correlation_id)
        REFERENCES admitted_completion_tasks(task_id, thread_id, correlation_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_trigger_dispatch_reservation_binding
    ON trigger_dispatch_reservations(event_id, dispatch_id, task_id, thread_id, correlation_id);

CREATE TABLE IF NOT EXISTS trigger_dispatch_claims (
    event_id TEXT PRIMARY KEY NOT NULL,
    dispatch_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL UNIQUE,
    correlation_id TEXT NOT NULL,
    claim_kind TEXT NOT NULL CHECK (claim_kind IN ('PRIMARY', 'MANUAL_RECOVERY')),
    claimed_by_attempt_id TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    FOREIGN KEY (event_id, dispatch_id, task_id, thread_id, correlation_id)
        REFERENCES trigger_dispatch_reservations(event_id, dispatch_id, task_id, thread_id, correlation_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_trigger_dispatch_claim_binding
    ON trigger_dispatch_claims(event_id, dispatch_id, task_id, thread_id, correlation_id);

CREATE TRIGGER IF NOT EXISTS trigger_dispatch_claims_match_primary_attempt
BEFORE INSERT ON trigger_dispatch_claims
WHEN NEW.claim_kind = 'PRIMARY'
 AND NOT EXISTS (
     SELECT 1 FROM trigger_dispatch_reservations
     WHERE event_id = NEW.event_id AND owner_attempt_id = NEW.claimed_by_attempt_id
 )
BEGIN SELECT RAISE(ABORT, 'Primary dispatch claim must match reservation owner_attempt_id'); END;

CREATE TABLE IF NOT EXISTS trigger_dispatch_outcomes (
    event_id TEXT PRIMARY KEY NOT NULL,
    dispatch_id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL UNIQUE,
    correlation_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('DISPATCHED', 'FAILED')),
    error_code TEXT,
    completed_at TEXT NOT NULL,
    CHECK ((status = 'DISPATCHED') = (error_code IS NULL)),
    FOREIGN KEY (event_id, dispatch_id, task_id, thread_id, correlation_id)
        REFERENCES trigger_dispatch_claims(event_id, dispatch_id, task_id, thread_id, correlation_id)
);

CREATE TABLE IF NOT EXISTS trigger_event_audit (
    audit_id INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL REFERENCES trigger_events(event_id),
    kind TEXT NOT NULL CHECK (kind IN ('EVENT_RECEIVED', 'ALIASES_REGISTERED',
        'DISPATCH_RESERVED', 'SUPERSEDED', 'DISPATCH_CLAIMED',
        'MANUAL_RECOVERY_CLAIMED', 'DISPATCH_COMPLETED', 'DISPATCH_FAILED',
        'RISK_EVALUATED', 'RISK_CASE_REUSED', 'RISK_CASE_SUPERSEDED', 'RISK_NO_DISPATCH')),
    occurred_at TEXT NOT NULL
);
"""

for table in (
    "assignment_rubric_details", "assignment_submission_revisions", "assignment_feedback_recipients",
    "trigger_events", "trigger_event_ids", "trigger_idempotency_keys",
    "trigger_dispatch_reservations", "trigger_dispatch_claims",
    "trigger_dispatch_outcomes", "trigger_event_audit",
):
    for operation in ("UPDATE", "DELETE"):
        TRIGGER_SCHEMA += f"""
CREATE TRIGGER IF NOT EXISTS {table}_no_{operation.lower()}
BEFORE {operation} ON {table}
BEGIN SELECT RAISE(ABORT, 'Assignment event history is immutable'); END;
"""
