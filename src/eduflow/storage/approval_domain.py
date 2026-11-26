"""Authoritative synthetic records used by the A3 approval transactions."""

APPROVAL_DOMAIN_SCHEMA = """
CREATE TABLE IF NOT EXISTS accepted_approval_tasks (
    task_id TEXT PRIMARY KEY NOT NULL,
    correlation_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    worker_type TEXT NOT NULL CHECK (worker_type IN ('ASSIGNMENT_GRADING', 'LESSON_PREPARATION')),
    proposals_json TEXT NOT NULL CHECK (json_valid(proposals_json) AND json_type(proposals_json) = 'array')
);
CREATE TRIGGER IF NOT EXISTS accepted_approval_tasks_no_update
BEFORE UPDATE ON accepted_approval_tasks
BEGIN SELECT RAISE(ABORT, 'Accepted task proposals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS accepted_approval_tasks_no_delete
BEFORE DELETE ON accepted_approval_tasks
BEGIN SELECT RAISE(ABORT, 'Accepted task proposals are immutable'); END;

CREATE TABLE IF NOT EXISTS approval_rubric_versions (
    rubric_id TEXT NOT NULL,
    rubric_version TEXT NOT NULL,
    course_id TEXT NOT NULL,
    assignment_id TEXT NOT NULL,
    maximum_score REAL NOT NULL CHECK (maximum_score > 0),
    PRIMARY KEY (rubric_id, rubric_version)
);
CREATE TRIGGER IF NOT EXISTS approval_rubric_versions_no_update
BEFORE UPDATE ON approval_rubric_versions
BEGIN SELECT RAISE(ABORT, 'Create a new rubric version'); END;
CREATE TRIGGER IF NOT EXISTS approval_rubric_versions_no_delete
BEFORE DELETE ON approval_rubric_versions
BEGIN SELECT RAISE(ABORT, 'Rubric versions are immutable'); END;

CREATE TABLE IF NOT EXISTS approval_current_submissions (
    submission_id TEXT PRIMARY KEY NOT NULL,
    student_id TEXT NOT NULL,
    course_id TEXT NOT NULL,
    assignment_id TEXT NOT NULL,
    submission_revision INTEGER NOT NULL CHECK (submission_revision > 0),
    rubric_id TEXT NOT NULL,
    rubric_version TEXT NOT NULL,
    FOREIGN KEY (rubric_id, rubric_version) REFERENCES approval_rubric_versions (rubric_id, rubric_version)
);

CREATE TABLE IF NOT EXISTS recorded_grades (
    student_id TEXT NOT NULL,
    course_id TEXT NOT NULL,
    assignment_id TEXT NOT NULL,
    grade_revision INTEGER NOT NULL CHECK (grade_revision > 0),
    score REAL NOT NULL CHECK (score >= 0),
    maximum_score REAL NOT NULL CHECK (maximum_score > 0 AND score <= maximum_score),
    PRIMARY KEY (student_id, course_id, assignment_id)
);

CREATE TABLE IF NOT EXISTS approved_synthetic_recipients (
    student_id TEXT NOT NULL,
    course_id TEXT NOT NULL,
    recipient_id TEXT NOT NULL,
    recipient_kind TEXT NOT NULL CHECK (recipient_kind IN ('STUDENT', 'PARENT')),
    PRIMARY KEY (student_id, course_id, recipient_id, recipient_kind)
);

CREATE TABLE IF NOT EXISTS approval_reviewed_lesson_drafts (
    draft_id TEXT PRIMARY KEY NOT NULL,
    draft_revision INTEGER NOT NULL CHECK (draft_revision > 0),
    student_id TEXT NOT NULL,
    course_id TEXT NOT NULL,
    recipient_id TEXT NOT NULL,
    recipient_kind TEXT NOT NULL CHECK (recipient_kind IN ('STUDENT', 'PARENT')),
    body TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS simulated_deliveries (
    delivery_id TEXT PRIMARY KEY NOT NULL,
    action_id TEXT NOT NULL UNIQUE REFERENCES proposed_actions(action_id),
    student_id TEXT NOT NULL,
    course_id TEXT NOT NULL,
    recipient_id TEXT NOT NULL,
    recipient_kind TEXT NOT NULL CHECK (recipient_kind IN ('STUDENT', 'PARENT')),
    body TEXT NOT NULL,
    delivered_at TEXT NOT NULL
);
"""
