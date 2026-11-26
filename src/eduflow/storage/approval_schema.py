"""Additive Gate A2 schema for the existing SQLite business ledger."""

APPROVAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposed_actions (
    action_id TEXT PRIMARY KEY NOT NULL,
    correlation_id TEXT NOT NULL,
    origin_type TEXT NOT NULL CHECK (origin_type = 'TASK'),
    origin_id TEXT NOT NULL,
    proposal_key TEXT NOT NULL,
    action_type TEXT NOT NULL CHECK (action_type IN ('CHANGE_RECORDED_GRADE', 'RELEASE_MESSAGE')),
    proposal_json TEXT NOT NULL CHECK (json_valid(proposal_json)),
    CHECK (
        json_extract(proposal_json, '$.action_id') IS action_id
        AND json_extract(proposal_json, '$.correlation_id') IS correlation_id
        AND json_extract(proposal_json, '$.origin_type') IS origin_type
        AND json_extract(proposal_json, '$.origin_id') IS origin_id
        AND json_extract(proposal_json, '$.proposal_key') IS proposal_key
        AND json_extract(proposal_json, '$.action_type') IS action_type
    ),
    UNIQUE (origin_type, origin_id, proposal_key),
    UNIQUE (action_id, correlation_id)
);

CREATE TABLE IF NOT EXISTS approval_requests (
    approval_id TEXT PRIMARY KEY NOT NULL,
    action_id TEXT NOT NULL UNIQUE,
    correlation_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING_APPROVAL', 'APPROVED', 'EXECUTED', 'REJECTED')),
    decision_id TEXT,
    executed_at TEXT,
    CHECK ((status = 'PENDING_APPROVAL') = (decision_id IS NULL)),
    CHECK ((status = 'EXECUTED') = (executed_at IS NOT NULL)),
    UNIQUE (approval_id, action_id, correlation_id),
    FOREIGN KEY (action_id, correlation_id) REFERENCES proposed_actions (action_id, correlation_id),
    FOREIGN KEY (decision_id, approval_id) REFERENCES approval_decisions (decision_id, approval_id)
);

CREATE INDEX IF NOT EXISTS idx_approval_requests_thread ON approval_requests (thread_id);

CREATE TRIGGER IF NOT EXISTS approval_requests_immutable_identity
BEFORE UPDATE OF approval_id, action_id, correlation_id, thread_id, created_at ON approval_requests
BEGIN
    SELECT RAISE(ABORT, 'Approval identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS approval_requests_no_delete
BEFORE DELETE ON approval_requests
BEGIN
    SELECT RAISE(ABORT, 'Approval history is immutable');
END;

CREATE TABLE IF NOT EXISTS approval_decisions (
    decision_id TEXT PRIMARY KEY NOT NULL,
    approval_id TEXT NOT NULL UNIQUE,
    action_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    reviewer_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('APPROVE', 'REJECT')),
    decided_at TEXT NOT NULL,
    reason TEXT,
    comment TEXT,
    CHECK (decision != 'REJECT' OR (reason IS NOT NULL AND length(trim(reason)) > 0)),
    UNIQUE (reviewer_id, idempotency_key),
    UNIQUE (decision_id, approval_id),
    UNIQUE (decision_id, approval_id, action_id, correlation_id),
    FOREIGN KEY (approval_id, action_id, correlation_id)
        REFERENCES approval_requests (approval_id, action_id, correlation_id)
);

CREATE TABLE IF NOT EXISTS approval_execution_receipts (
    action_id TEXT PRIMARY KEY NOT NULL,
    approval_id TEXT NOT NULL UNIQUE,
    decision_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    executed_at TEXT NOT NULL,
    effect_json TEXT NOT NULL CHECK (json_valid(effect_json)),
    FOREIGN KEY (decision_id, approval_id, action_id, correlation_id)
        REFERENCES approval_decisions (decision_id, approval_id, action_id, correlation_id)
);

CREATE TABLE IF NOT EXISTS approval_audit (
    audit_id INTEGER PRIMARY KEY,
    approval_id TEXT NOT NULL,
    action_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    error_code TEXT,
    FOREIGN KEY (approval_id, action_id, correlation_id)
        REFERENCES approval_requests (approval_id, action_id, correlation_id)
);

CREATE TABLE IF NOT EXISTS approval_feedback_replacements (
    original_action_id TEXT PRIMARY KEY NOT NULL,
    original_approval_id TEXT NOT NULL,
    replacement_action_id TEXT NOT NULL UNIQUE,
    replacement_approval_id TEXT NOT NULL UNIQUE,
    supersession_decision_id TEXT NOT NULL UNIQUE,
    correlation_id TEXT NOT NULL,
    CHECK (original_action_id != replacement_action_id),
    FOREIGN KEY (supersession_decision_id, original_approval_id, original_action_id, correlation_id)
        REFERENCES approval_decisions (decision_id, approval_id, action_id, correlation_id),
    FOREIGN KEY (replacement_approval_id, replacement_action_id, correlation_id)
        REFERENCES approval_requests (approval_id, action_id, correlation_id)
);
"""

# Only source-code constants enter these DDL identifiers.
for table in (
    "proposed_actions", "approval_decisions", "approval_execution_receipts", "approval_audit",
    "approval_feedback_replacements",
):
    for operation in ("UPDATE", "DELETE"):
        APPROVAL_SCHEMA += f"""
CREATE TRIGGER IF NOT EXISTS {table}_no_{operation.lower()}
BEFORE {operation} ON {table}
BEGIN
    SELECT RAISE(ABORT, 'Approval history is immutable');
END;
"""
