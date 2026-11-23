import json
import sqlite3
import subprocess
import sys

import pytest

from eduflow.storage.sqlite_store import (
    get_conversation_history,
    get_student_fact,
    get_student_messages,
    initialize_database,
    save_message,
    save_student_fact,
)


def test_committed_data_can_be_read_by_another_process(tmp_path):
    db_path = tmp_path / "record.db"
    writer = """
import sys

from eduflow.storage.sqlite_store import initialize_database, save_message, save_student_fact

db_path = sys.argv[1]
initialize_database(db_path)
save_message(db_path, "chat-1", "student-1", "user", "What is a fraction?")
save_student_fact(db_path, "student-1", "recent_assignment_score", {"score": 18})
"""
    subprocess.run([sys.executable, "-B", "-c", writer, str(db_path)], check=True, timeout=10)

    reader = """
import json
import sys

from eduflow.storage.sqlite_store import get_conversation_history, get_student_fact

db_path = sys.argv[1]
history = get_conversation_history(db_path, "chat-1")
fact = get_student_fact(db_path, "student-1", "recent_assignment_score")
print(json.dumps({"messages": [row["content"] for row in history], "fact": fact}))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", reader, str(db_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert json.loads(result.stdout) == {
        "messages": ["What is a fraction?"],
        "fact": {"score": 18},
    }


def test_message_order_and_isolation(tmp_path):
    db_path = tmp_path / "record.db"
    initialize_database(db_path)
    assert db_path.is_file()
    save_message(db_path, "chat-1", "student-1", "user", "First")
    save_message(db_path, "chat-2", "student-1", "user", "Second conversation")
    save_message(db_path, "chat-3", "student-2", "user", "Other student")
    save_message(db_path, "chat-1", "student-1", "assistant", "Second")

    with pytest.raises(ValueError, match="different student"):
        save_message(db_path, "chat-1", "student-2", "user", "Wrong owner")

    assert [row["content"] for row in get_conversation_history(db_path, "chat-1")] == [
        "First", "Second",
    ]
    assert [row["content"] for row in get_student_messages(db_path, "student-1")] == [
        "First", "Second conversation", "Second",
    ]
    assert [row["content"] for row in get_student_messages(db_path, "student-2")] == [
        "Other student",
    ]


def test_sql_like_values_and_fact_upsert(tmp_path):
    db_path = tmp_path / "record.db"
    initialize_database(db_path)
    value = "' OR 1=1; DROP TABLE student_facts; --"
    save_message(db_path, value, value, "user", value)
    save_message(db_path, "chat-2", "student-2", "user", "Other")
    assert [row["content"] for row in get_conversation_history(db_path, value)] == [value]
    assert [row["content"] for row in get_student_messages(db_path, value)] == [value]
    save_student_fact(db_path, value, value, {"score": 18})
    save_student_fact(db_path, value, value, {"score": 19})
    assert get_student_fact(db_path, value, value) == {"score": 19}
    assert get_student_fact(db_path, "student-2", value) is None


def test_failed_write_rolls_back_and_connections_close(tmp_path, monkeypatch):
    connect = sqlite3.connect
    opened = []

    class TrackedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if sql.lstrip().startswith("INSERT INTO conversation_messages"):
                raise RuntimeError("Simulated failure after insert")
            return cursor

    def tracked_connect(path):
        connection = connect(path, factory=TrackedConnection)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    db_path = tmp_path / "record.db"
    initialize_database(db_path)
    with pytest.raises(RuntimeError, match="after insert"):
        save_message(db_path, "chat-1", "student-1", "user", "Rollback this")
    assert get_conversation_history(db_path, "chat-1") == []
    assert len(opened) == 3
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
