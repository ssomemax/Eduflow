import json
import sqlite3
from contextlib import closing
from pathlib import Path

from eduflow.orchestration.trace import TASK_TRACE

from .approval_domain import APPROVAL_DOMAIN_SCHEMA
from .approval_schema import APPROVAL_SCHEMA
from .completion_schema import COMPLETION_SCHEMA
from .request_schema import REQUEST_SCHEMA
from .risk_schema import RISK_SCHEMA
from .scheduler_schema import SCHEDULER_SCHEMA
from .trigger_schema import TRIGGER_SCHEMA

DatabasePath = str | Path


def initialize_database(db_path: DatabasePath) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript("""
            BEGIN;

            CREATE TABLE IF NOT EXISTS conversation_messages (
                id INTEGER PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                student_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK (
                    role IN ('system', 'user', 'assistant', 'tool')
                ),
                content TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (
                    strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                )
            );

            CREATE INDEX IF NOT EXISTS idx_messages_conversation
                ON conversation_messages (conversation_id, id);

            CREATE INDEX IF NOT EXISTS idx_messages_student
                ON conversation_messages (student_id, id);

            CREATE TABLE IF NOT EXISTS student_facts (
                student_id TEXT NOT NULL,
                fact_key TEXT NOT NULL,
                fact_value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (
                    strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                ),
                PRIMARY KEY (student_id, fact_key)
            );


            CREATE TABLE IF NOT EXISTS worker_runs (
                run_id TEXT PRIMARY KEY NOT NULL,
                worker_type TEXT NOT NULL CHECK (worker_type IN ('ASSIGNMENT_GRADING', 'LESSON_PREPARATION')),
                input_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('RUNNING', 'SUCCEEDED', 'INCOMPLETE', 'FAILED', 'TIMED_OUT', 'CANCELLED')),
                termination_reason TEXT,
                usage_json TEXT,
                result_json TEXT,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                completed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS worker_plans (
                run_id TEXT NOT NULL,
                revision INTEGER NOT NULL CHECK (revision > 0),
                plan_json TEXT NOT NULL,
                PRIMARY KEY (run_id, revision)
            );

            CREATE TABLE IF NOT EXISTS worker_events (
                run_id TEXT NOT NULL,
                event_number INTEGER NOT NULL CHECK (event_number > 0),
                kind TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                PRIMARY KEY (run_id, event_number)
            );

        """ + APPROVAL_SCHEMA + APPROVAL_DOMAIN_SCHEMA + COMPLETION_SCHEMA + TRIGGER_SCHEMA + RISK_SCHEMA + SCHEDULER_SCHEMA + REQUEST_SCHEMA + "COMMIT;")

def save_message(
    db_path: DatabasePath,
    conversation_id: str,
    student_id: str,
    role: str,
    content: str,
) -> None:
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")

        conflict = connection.execute(
            """
            SELECT 1
            FROM conversation_messages
            WHERE conversation_id = ? AND student_id <> ?
            LIMIT 1
            """,
            (conversation_id, student_id),
        ).fetchone()

        if conflict is not None:
            raise ValueError("Conversation belongs to a different student")

        connection.execute(
            """
            INSERT INTO conversation_messages (
                conversation_id, student_id, role, content
            )
            VALUES (?, ?, ?, ?)
            """,
            (conversation_id, student_id, role, content),
        )


def _read_messages(
    db_path: DatabasePath,
    query: str,
    value: str,
) -> list[dict[str, object]]:
    with closing(sqlite3.connect(db_path)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(query, (value,)).fetchall()
        return [dict(row) for row in rows]


def get_conversation_history(
    db_path: DatabasePath,
    conversation_id: str,
) -> list[dict[str, object]]:
    return _read_messages(
        db_path,
        """
        SELECT id, conversation_id, student_id, role, content, created_at
        FROM conversation_messages
        WHERE conversation_id = ?
        ORDER BY id
        """,
        conversation_id,
    )


def get_student_messages(
    db_path: DatabasePath,
    student_id: str,
) -> list[dict[str, object]]:
    return _read_messages(
        db_path,
        """
        SELECT id, conversation_id, student_id, role, content, created_at
        FROM conversation_messages
        WHERE student_id = ?
        ORDER BY id
        """,
        student_id,
    )

def save_student_fact(
    db_path: DatabasePath,
    student_id: str,
    fact_key: str,
    fact_value: object,
) -> None:
    value_json = json.dumps(fact_value, allow_nan=False)

    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute(
            """
            INSERT INTO student_facts (
                student_id, fact_key, fact_value_json
            )
            VALUES (?, ?, ?)
            ON CONFLICT (student_id, fact_key) DO UPDATE SET
                fact_value_json = excluded.fact_value_json,
                updated_at = excluded.updated_at
            """,
            (student_id, fact_key, value_json),
        )


def get_student_fact(
    db_path: DatabasePath,
    student_id: str,
    fact_key: str,
) -> object | None:
    with closing(sqlite3.connect(db_path)) as connection:
        row = connection.execute(
            """
            SELECT fact_value_json
            FROM student_facts
            WHERE student_id = ? AND fact_key = ?
            """,
            (student_id, fact_key),
        ).fetchone()

    if row is None:
        return None

    return json.loads(row[0])


class WorkerPersistenceError(RuntimeError):
    """Execution cannot continue with an unavailable or inconsistent ledger."""


def _worker_json(value: object) -> str:
    return json.dumps(value, allow_nan=False, ensure_ascii=True)


def start_worker_run(
    db_path: DatabasePath, run_id: str, worker_type: str, input_snapshot: dict,
) -> None:
    try:
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute(
                "INSERT INTO worker_runs (run_id, worker_type, input_json, status) VALUES (?, ?, ?, ?)",
                (run_id, worker_type, _worker_json(input_snapshot), "RUNNING"),
            )
    except sqlite3.Error:
        raise WorkerPersistenceError("Cannot start the worker ledger") from None


def _insert_worker_event(connection, run_id: str, kind: str, payload: object) -> None:
    trace = TASK_TRACE.get()
    if trace is not None and trace.task_id == run_id and isinstance(payload, dict):
        stop_reason = payload.get("reason") if kind in {"TERMINATED", "REPLAN_REJECTED"} else None
        if kind == "TERMINATED":
            trace.stop_reason = stop_reason
        payload = {**payload, **trace.fields(stop_reason)}
    next_number = connection.execute(
        "SELECT COALESCE(MAX(event_number), 0) + 1 FROM worker_events WHERE run_id = ?",
        (run_id,),
    ).fetchone()[0]
    connection.execute(
        "INSERT INTO worker_events (run_id, event_number, kind, payload_json) VALUES (?, ?, ?, ?)",
        (run_id, next_number, kind, _worker_json(payload)),
    )


def record_worker_event(
    db_path: DatabasePath, run_id: str, kind: str, payload: object,
) -> None:
    try:
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute(
                "SELECT status FROM worker_runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            if run is None or run[0] != "RUNNING":
                raise WorkerPersistenceError("Worker run is absent or already terminated")
            _insert_worker_event(connection, run_id, kind, payload)
    except sqlite3.Error:
        raise WorkerPersistenceError("Cannot append to the worker ledger") from None


def save_worker_plan(
    db_path: DatabasePath, run_id: str, revision: int, plan: dict,
) -> None:
    try:
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            run = connection.execute(
                "SELECT status FROM worker_runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            if run is None or run[0] != "RUNNING":
                raise WorkerPersistenceError("Cannot plan for an inactive worker")
            connection.execute(
                "INSERT INTO worker_plans (run_id, revision, plan_json) VALUES (?, ?, ?)",
                (run_id, revision, _worker_json(plan)),
            )
            _insert_worker_event(connection, run_id, "PLAN_SAVED", {"revision": revision})
    except sqlite3.Error:
        raise WorkerPersistenceError("Cannot persist the worker plan") from None


def finish_worker_run(
    db_path: DatabasePath, run_id: str, status: str, reason: str,
    usage: dict, result: object,
) -> None:
    try:
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """UPDATE worker_runs
                   SET status = ?, termination_reason = ?, usage_json = ?, result_json = ?,
                       completed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                   WHERE run_id = ? AND status = ?""",
                (status, reason, _worker_json(usage), _worker_json(result), run_id, "RUNNING"),
            )
            if cursor.rowcount != 1:
                raise WorkerPersistenceError("Cannot terminate an inactive worker")
            _insert_worker_event(connection, run_id, "TERMINATED", {"status": status, "reason": reason})
    except sqlite3.Error:
        raise WorkerPersistenceError("Cannot persist worker termination") from None


def get_worker_run(db_path: DatabasePath, run_id: str) -> dict | None:
    try:
        with closing(sqlite3.connect(db_path)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute("SELECT * FROM worker_runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            run = dict(row)
            run["events"] = [
                {**dict(event), "payload": json.loads(event["payload_json"])}
                for event in connection.execute(
                    "SELECT * FROM worker_events WHERE run_id = ? ORDER BY event_number", (run_id,),
                )
            ]
            run["plans"] = [
                {**dict(plan), "plan": json.loads(plan["plan_json"])}
                for plan in connection.execute(
                    "SELECT * FROM worker_plans WHERE run_id = ? ORDER BY revision", (run_id,),
                )
            ]
            return run
    except sqlite3.Error:
        raise WorkerPersistenceError("Cannot read the worker ledger") from None
