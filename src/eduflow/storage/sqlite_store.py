import json
import sqlite3
from contextlib import closing
from pathlib import Path

DatabasePath = str | Path


def initialize_database(db_path: DatabasePath) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(path)) as connection, connection:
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

            COMMIT;
        """)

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