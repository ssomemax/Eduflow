"""Additive Op 1 SQLite schema for interactive TaskRequest deduplication and task links."""

REQUEST_SCHEMA = """
CREATE TABLE IF NOT EXISTS interactive_requests (
    request_id TEXT PRIMARY KEY NOT NULL,
    correlation_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    conversation_id TEXT,
    payload_sha256 TEXT NOT NULL,
    request_json TEXT NOT NULL CHECK (json_valid(request_json)),
    disposition TEXT NOT NULL CHECK (disposition IN ('DISPATCH', 'CLARIFICATION')),
    workers_json TEXT NOT NULL CHECK (json_valid(workers_json)),
    clarification TEXT,
    reason TEXT NOT NULL,
    received_at TEXT NOT NULL,
    UNIQUE (actor_id, idempotency_key),
    CHECK (
        (disposition = 'CLARIFICATION'
         AND clarification IS NOT NULL
         AND length(trim(clarification)) > 0)
        OR (disposition = 'DISPATCH' AND clarification IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_interactive_requests_actor_key
    ON interactive_requests (actor_id, idempotency_key);

CREATE TABLE IF NOT EXISTS interactive_request_tasks (
    request_id TEXT NOT NULL REFERENCES interactive_requests(request_id),
    position INTEGER NOT NULL CHECK (position >= 0),
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id),
    worker_type TEXT NOT NULL CHECK (
        worker_type IN ('RAG_QA', 'ASSIGNMENT_GRADING', 'LESSON_PREPARATION')
    ),
    thread_id TEXT,
    PRIMARY KEY (request_id, position)
);

CREATE INDEX IF NOT EXISTS idx_interactive_request_tasks_task
    ON interactive_request_tasks (task_id);

CREATE TRIGGER IF NOT EXISTS interactive_requests_immutable
BEFORE UPDATE ON interactive_requests
BEGIN
    SELECT RAISE(ABORT, 'Interactive request records are immutable');
END;

CREATE TRIGGER IF NOT EXISTS interactive_requests_no_delete
BEFORE DELETE ON interactive_requests
BEGIN
    SELECT RAISE(ABORT, 'Interactive request history cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS interactive_request_tasks_immutable
BEFORE UPDATE ON interactive_request_tasks
BEGIN
    SELECT RAISE(ABORT, 'Interactive request task links are immutable');
END;

CREATE TRIGGER IF NOT EXISTS interactive_request_tasks_no_delete
BEFORE DELETE ON interactive_request_tasks
BEGIN
    SELECT RAISE(ABORT, 'Interactive request task links cannot be deleted');
END;
"""
