"""Application completion records, separate from Worker telemetry."""

COMPLETION_SCHEMA = """
CREATE TABLE IF NOT EXISTS admitted_completion_tasks (
    task_id TEXT PRIMARY KEY NOT NULL,
    thread_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position BETWEEN 0 AND 9),
    task_json TEXT NOT NULL CHECK (json_valid(task_json)),
    recipient_json TEXT CHECK (recipient_json IS NULL OR json_valid(recipient_json)),
    expected_grade_revision INTEGER CHECK (expected_grade_revision > 0),
    started INTEGER NOT NULL DEFAULT 0 CHECK (started IN (0, 1)),
    UNIQUE (thread_id, position)
);
CREATE TRIGGER IF NOT EXISTS admitted_completion_tasks_immutable_identity
BEFORE UPDATE OF task_id, thread_id, correlation_id, position, task_json, recipient_json, expected_grade_revision
ON admitted_completion_tasks
BEGIN SELECT RAISE(ABORT, 'Admitted task identity is immutable'); END;
CREATE TRIGGER IF NOT EXISTS admitted_completion_tasks_no_reopen
BEFORE UPDATE OF started ON admitted_completion_tasks WHEN OLD.started=1
BEGIN SELECT RAISE(ABORT, 'Worker dispatch cannot be reopened'); END;
CREATE TABLE IF NOT EXISTS application_task_results (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES admitted_completion_tasks(task_id),
    candidate_sha256 TEXT NOT NULL CHECK (length(candidate_sha256) = 64),
    outcome_json TEXT NOT NULL CHECK (json_valid(outcome_json)),
    status TEXT NOT NULL CHECK (status IN ('SUCCEEDED', 'FAILED', 'TIMED_OUT')),
    completed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_completion_audit (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES application_task_results(task_id),
    correlation_id TEXT NOT NULL,
    status TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
"""

for table in ("application_task_results", "task_completion_audit"):
    for operation in ("UPDATE", "DELETE"):
        COMPLETION_SCHEMA += f"""
CREATE TRIGGER IF NOT EXISTS {table}_no_{operation.lower()}
BEFORE {operation} ON {table}
BEGIN SELECT RAISE(ABORT, 'Completion history is immutable'); END;
"""
