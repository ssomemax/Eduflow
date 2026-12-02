import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def repository_artifacts():
    commands = (
        ("status", "--porcelain=v1", "--untracked-files=all"),
        ("ls-files", "--others", "--ignored", "--exclude-standard", "--",
         "*.db", "*.db-*", "*.sqlite*", "*.scheduler.lock", "*.jsonl"),
    )
    return tuple(subprocess.check_output(["git", *args], cwd=ROOT) for args in commands)


def test_deterministic_demo_uses_public_interfaces_and_disposable_storage(tmp_path):
    before = repository_artifacts()
    result = subprocess.run(
        [sys.executable, "-B", "scripts/p2_demo.py", "--mode", "deterministic"],
        cwd=ROOT,
        env={**os.environ, **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(tmp_path))},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    report = json.loads(result.stdout)
    assert report["mode"] == "deterministic"
    assert report["interfaces"]["different_databases"] is True
    assert report["interfaces"]["validation"] == "INVALID_INPUT"
    assert report["routing"]["dispatch"]["workers"] == ["LESSON_PREPARATION"]
    assert report["routing"]["clarification"]["task_ids"] == []
    assert report["routing"]["task"]["status"] == "SUCCEEDED"
    assert report["rag"]["answer"]["citations"]
    assert report["rag"]["abstention"] == "insufficient_evidence"
    assert report["rag"]["history_messages"] == 4
    assert report["rag"]["student_facts"] == 1
    assert report["rag"]["tools"]["disallowed"] == "unknown_tool"
    assert report["scheduler"]["peak_active"] == 3
    assert report["scheduler"]["queued"] == 32
    assert report["scheduler"]["overflow"] == "QUEUE_FULL"
    assert report["scheduler"]["timeout"]["error_code"] == "TASK_TIMEOUT"
    assert report["scheduler"]["sibling"]["status"] == "SUCCEEDED"
    assert report["scheduler"]["restart"]["error_code"] == "PROCESS_INTERRUPTED"
    assert report["assignment"]["before_approval"]["recorded_grades"] == 0
    assert report["assignment"]["state_after_rejection"] == "REJECTED"
    assert report["assignment"]["one_grade_write"] is True
    assert report["risk"]["case_id"] == "DEV-RISK-01"
    assert report["risk"]["scoped_citations"]
    assert report["risk"]["replay_same_receipt"] is True
    assert report["effects"] == {
        "approved_grade_writes": 1, "approved_simulated_deliveries": 1,
        "unauthorized_mutations": 0, "duplicate_effects": 0,
    }
    assert not list(tmp_path.iterdir())
    assert repository_artifacts() == before
