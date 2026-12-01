"""Additive D10 durable task and task-audit SQLite schema."""

SCHEDULER_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY NOT NULL,
    correlation_id TEXT NOT NULL,
    origin_type TEXT NOT NULL CHECK (origin_type IN ('REQUEST', 'TRIGGER')),
    origin_id TEXT NOT NULL,
    worker_type TEXT NOT NULL CHECK (worker_type IN ('RAG_QA', 'ASSIGNMENT_GRADING', 'LESSON_PREPARATION')),
    input_json TEXT NOT NULL CHECK (json_valid(input_json)),
    timeout_seconds REAL NOT NULL CHECK (typeof(timeout_seconds) IN ('real', 'integer') AND timeout_seconds > 0),
    status TEXT NOT NULL CHECK (status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'TIMED_OUT')),
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    result_json TEXT CHECK (result_json IS NULL OR json_valid(result_json)),
    error_code TEXT,
    error_message TEXT,
    UNIQUE (origin_type, origin_id),
    CHECK (
        (status = 'QUEUED'
         AND started_at IS NULL
         AND completed_at IS NULL
         AND result_json IS NULL
         AND error_code IS NULL
         AND error_message IS NULL)
        OR (status = 'RUNNING'
            AND started_at IS NOT NULL
            AND completed_at IS NULL
            AND result_json IS NULL
            AND error_code IS NULL
            AND error_message IS NULL)
        OR (status = 'SUCCEEDED'
            AND started_at IS NOT NULL
            AND completed_at IS NOT NULL
            AND result_json IS NOT NULL
            AND error_code IS NULL
            AND error_message IS NULL)
        OR (status = 'FAILED'
            AND completed_at IS NOT NULL
            AND result_json IS NOT NULL
            AND error_code IS NOT NULL
            AND error_message IS NOT NULL)
        OR (status = 'TIMED_OUT'
            AND started_at IS NOT NULL
            AND completed_at IS NOT NULL
            AND result_json IS NOT NULL
            AND error_code IS NOT NULL
            AND error_message IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks (status);
CREATE INDEX IF NOT EXISTS idx_tasks_correlation ON tasks (correlation_id);

CREATE TRIGGER IF NOT EXISTS tasks_immutable_identity
BEFORE UPDATE OF task_id, correlation_id, origin_type, origin_id, worker_type, input_json, timeout_seconds, created_at
ON tasks
BEGIN
    SELECT RAISE(ABORT, 'Task identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS tasks_immutable_started_at
BEFORE UPDATE OF started_at ON tasks
WHEN OLD.started_at IS NOT NULL AND NEW.started_at IS NOT OLD.started_at
BEGIN
    SELECT RAISE(ABORT, 'Task start timestamp is immutable');
END;

CREATE TRIGGER IF NOT EXISTS tasks_immutable_terminal
BEFORE UPDATE ON tasks
WHEN OLD.status IN ('SUCCEEDED', 'FAILED', 'TIMED_OUT')
BEGIN
    SELECT RAISE(ABORT, 'Terminal task state is immutable');
END;

CREATE TRIGGER IF NOT EXISTS tasks_valid_transitions
BEFORE UPDATE OF status ON tasks
WHEN (OLD.status = 'QUEUED' AND NEW.status NOT IN ('RUNNING', 'FAILED'))
  OR (OLD.status = 'RUNNING' AND NEW.status NOT IN ('SUCCEEDED', 'FAILED', 'TIMED_OUT'))
BEGIN
    SELECT RAISE(ABORT, 'Invalid task transition');
END;

CREATE TRIGGER IF NOT EXISTS tasks_queued_failure_unstarted
BEFORE UPDATE ON tasks
WHEN OLD.status = 'QUEUED' AND NEW.status = 'FAILED' AND NEW.started_at IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'Queued task interruption cannot record started_at');
END;

CREATE TRIGGER IF NOT EXISTS tasks_no_delete
BEFORE DELETE ON tasks
BEGIN
    SELECT RAISE(ABORT, 'Task history is immutable');
END;

CREATE TABLE IF NOT EXISTS task_audit_events (
    audit_id INTEGER PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    correlation_id TEXT NOT NULL,
    from_status TEXT CHECK (from_status IS NULL OR from_status IN ('QUEUED', 'RUNNING')),
    to_status TEXT NOT NULL CHECK (to_status IN ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'TIMED_OUT')),
    error_code TEXT,
    occurred_at TEXT NOT NULL,
    CHECK (
        (from_status IS NULL AND to_status = 'QUEUED')
        OR (from_status = 'QUEUED' AND to_status IN ('RUNNING', 'FAILED'))
        OR (from_status = 'RUNNING' AND to_status IN ('SUCCEEDED', 'FAILED', 'TIMED_OUT'))
    )
);

CREATE INDEX IF NOT EXISTS idx_task_audit_events_task ON task_audit_events (task_id, audit_id);

CREATE TRIGGER IF NOT EXISTS task_audit_events_no_update
BEFORE UPDATE ON task_audit_events
BEGIN
    SELECT RAISE(ABORT, 'Task audit history is immutable');
END;

CREATE TRIGGER IF NOT EXISTS task_audit_events_no_delete
BEFORE DELETE ON task_audit_events
BEGIN
    SELECT RAISE(ABORT, 'Task audit history is immutable');
END;

CREATE TABLE IF NOT EXISTS task_audit_trace (
    audit_id INTEGER PRIMARY KEY REFERENCES task_audit_events(audit_id),
    model_tag TEXT,
    prompt_version TEXT,
    schema_version TEXT,
    tool_version TEXT,
    stop_reason TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS task_audit_trace_no_update
BEFORE UPDATE ON task_audit_trace
BEGIN
    SELECT RAISE(ABORT, 'Task audit trace is immutable');
END;

CREATE TRIGGER IF NOT EXISTS task_audit_trace_no_delete
BEFORE DELETE ON task_audit_trace
BEGIN
    SELECT RAISE(ABORT, 'Task audit trace is immutable');
END;
"""
