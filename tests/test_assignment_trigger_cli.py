"""Gate B4 CLI Trigger subcommand tests: submit, status, auth, manual recovery, and Gate A coexistence."""

import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from eduflow.api import model_client
from eduflow.api.schemas import TokenUsage
from eduflow.approval.schemas import MessageTarget
from eduflow.cli.__main__ import main as cli_main
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import grading, specialist_runtime
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.specialist_schemas import GradingDraft, GradingOutcome, GradingRequest

SOURCE_ID = "synthetic-source"
SOURCE_TOKEN = "synthetic-cli-event-token"
REVIEWER_ID = "teacher-cli-b4"
REVIEWER_TOKEN = "synthetic-cli-reviewer-token"


def sql(db: Path, statement: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()


def make_event_data(
    *,
    event_id: str = "event-cli-1",
    idempotency_key: str = "key-cli-1",
    correlation_id: str = "corr-cli-1",
    submission_id: str = "submission-cli-1",
    submission_revision: int = 1,
    content_ref: str = "submission-content-cli-1",
) -> dict:
    return {
        "event_id": event_id,
        "event_type": "ASSIGNMENT_SUBMISSION",
        "entity_id": submission_id,
        "entity_revision": submission_revision,
        "event_time": "2026-11-26T05:30:00Z",
        "effective_time": "2026-11-26T05:00:00Z",
        "correlation_id": correlation_id,
        "idempotency_key": idempotency_key,
        "payload": {
            "student_id": "student-cli-1",
            "course_id": "course-cli-1",
            "assignment_id": "assignment-cli-1",
            "submission_id": submission_id,
            "submission_revision": submission_revision,
            "submission_content_ref": content_ref,
            "rubric_id": "rubric-cli-1",
            "rubric_version": "v1",
        },
    }


def make_grading_outcome(request: GradingRequest, run_id: str) -> GradingOutcome:
    draft = GradingDraft(
        submission_id=request.submission_id,
        submission_revision=request.submission_revision,
        rubric_id=request.rubric.rubric_id,
        rubric_version=request.rubric.version,
        rubric_assessments=[
            {
                "criterion_id": request.rubric.criteria[0].criterion_id,
                "score": 9.0,
                "evidence_refs": ["line-1"],
                "explanation": "Matches rubric expectation.",
            }
        ],
        feedback_draft="Synthetic CLI feedback draft.",
        uncertainty=[],
        needs_teacher_review=True,
    )
    return GradingOutcome(
        run_id=run_id,
        status="proposed",
        termination_reason="EVALUATION_PASSED",
        result=validate_grading_draft(draft, request),
        usage=TokenUsage(input_tokens=None, output_tokens=None),
    )


def seed_submission(db: Path, event_data: dict) -> GradingRequest:
    payload = event_data["payload"]
    request = GradingRequest(
        student_id=payload["student_id"],
        course_id=payload["course_id"],
        assignment_id=payload["assignment_id"],
        submission_id=payload["submission_id"],
        submission_revision=payload["submission_revision"],
        submission_evidence={"line-1": "Synthetic CLI submission evidence"},
        rubric={
            "rubric_id": payload["rubric_id"],
            "version": payload["rubric_version"],
            "course_id": payload["course_id"],
            "assignment_id": payload["assignment_id"],
            "criteria": [{"criterion_id": "C1", "description": "Explains the method", "maximum": 10.0}],
        },
    )
    recipient = MessageTarget(
        student_id=request.student_id,
        course_id=request.course_id,
        recipient_id="synthetic-parent-cli",
        recipient_kind="PARENT",
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO approved_synthetic_recipients
              (student_id, course_id, recipient_id, recipient_kind)
            VALUES (?, ?, ?, ?)
            """,
            (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind),
        )
    seed_assignment(db, request, content_ref=payload["submission_content_ref"], recipient=recipient)
    return request


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    checkpoint = tmp_path / "checkpoint.sqlite"
    initialize_database(db)
    event_data = make_event_data()
    seed_submission(db, event_data)

    monkeypatch.setenv("EDUFLOW_BUSINESS_DB", str(db))
    monkeypatch.setenv("EDUFLOW_CHECKPOINT_DB", str(checkpoint))
    monkeypatch.setenv("EDUFLOW_EVENT_SOURCE_ID", SOURCE_ID)
    monkeypatch.setenv("EDUFLOW_EVENT_SOURCE_TOKEN", SOURCE_TOKEN)
    monkeypatch.setenv("EDUFLOW_CLI_EVENT_SOURCE_TOKEN", SOURCE_TOKEN)
    monkeypatch.setenv("EDUFLOW_REVIEWER_ID", REVIEWER_ID)
    monkeypatch.setenv("EDUFLOW_REVIEWER_TOKEN", REVIEWER_TOKEN)
    monkeypatch.setenv("EDUFLOW_CLI_REVIEWER_TOKEN", REVIEWER_TOKEN)

    async def no_model(*args, **kwargs):
        pytest.fail("CLI Trigger tests must not call request_model_turn")

    monkeypatch.setattr(model_client, "request_model_turn", no_model)
    monkeypatch.setattr(specialist_runtime, "request_model_turn", no_model)
    return db, checkpoint, event_data


def run_cli_inprocess(monkeypatch, capsys, argv: list[str], *, body: dict | None = None) -> tuple[int, dict]:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(body) if body is not None else ""))
    code = cli_main(argv)
    captured = capsys.readouterr()
    assert not captured.err
    assert SOURCE_TOKEN not in captured.out
    assert REVIEWER_TOKEN not in captured.out
    return code, json.loads(captured.out)


def test_cli_trigger_submit_dispatches_and_status_matches_ledger(cli_env, monkeypatch, capsys):
    db, _, event_data = cli_env
    calls: list[str] = []

    async def fake_grading(request: GradingRequest, *, db_path, run_id: str) -> GradingOutcome:
        calls.append(run_id)
        return make_grading_outcome(request, run_id)

    monkeypatch.setattr(grading, "run_grading", fake_grading)

    code, submitted = run_cli_inprocess(monkeypatch, capsys, ["trigger", "submit"], body=event_data)
    assert code == 0
    assert submitted["receipt_scope"] == "DURABLE_EVENT_RECEIPT"
    assert submitted["dispatch_scheduled"] is True
    assert submitted["dispatch"]["status"] == "DISPATCHED"
    assert submitted["dispatch"]["claim_kind"] == "PRIMARY"
    assert submitted["dispatch"]["worker_invoked"] is True
    assert submitted["dispatch"]["pending_approval_id"]
    assert len(calls) == 1

    code, status = run_cli_inprocess(monkeypatch, capsys, ["trigger", "status", event_data["event_id"]])
    assert code == 0
    assert status["dispatch_status"] == "DISPATCHED"
    assert status["task_status"] == "SUCCEEDED"
    assert len(status["approval_ids"]) == 2
    assert status["audit_events"] == ["EVENT_RECEIVED", "DISPATCH_RESERVED", "DISPATCH_CLAIMED", "DISPATCH_COMPLETED"]

    # Replay via CLI does not dispatch again.
    code, replay = run_cli_inprocess(monkeypatch, capsys, ["trigger", "submit"], body=event_data)
    assert code == 0
    assert replay["dispatch_scheduled"] is False
    assert replay["dispatch"] is None
    assert replay["receipt"] == submitted["receipt"]
    assert len(calls) == 1
    assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
    assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]


@pytest.mark.parametrize("token", [None, "", "wrong-cli-token", REVIEWER_TOKEN])
def test_cli_trigger_auth_rejects_missing_wrong_and_reviewer_token(cli_env, token):
    db, checkpoint, event_data = cli_env
    env = {
        **os.environ,
        "EDUFLOW_BUSINESS_DB": str(db),
        "EDUFLOW_CHECKPOINT_DB": str(checkpoint),
        "EDUFLOW_EVENT_SOURCE_ID": SOURCE_ID,
        "EDUFLOW_EVENT_SOURCE_TOKEN": SOURCE_TOKEN,
        "EDUFLOW_REVIEWER_ID": REVIEWER_ID,
        "EDUFLOW_REVIEWER_TOKEN": REVIEWER_TOKEN,
    }
    if token is None:
        env.pop("EDUFLOW_CLI_EVENT_SOURCE_TOKEN", None)
    else:
        env["EDUFLOW_CLI_EVENT_SOURCE_TOKEN"] = token

    for argv, stdin_text in (
        (["trigger", "submit"], json.dumps(event_data)),
        (["trigger", "status", event_data["event_id"]], ""),
        (["trigger", "recover", "--event-id", event_data["event_id"]], ""),
    ):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "eduflow.cli", *argv],
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert proc.returncode == 1
        assert not proc.stderr
        assert SOURCE_TOKEN not in proc.stdout and REVIEWER_TOKEN not in proc.stdout
        assert json.loads(proc.stdout)["error"]["code"] == "FORBIDDEN"

    assert sql(db, "SELECT COUNT(*) FROM trigger_events") == [(0,)]


@pytest.mark.parametrize("flag", ["--event-id", "--dispatch-id"])
def test_cli_separate_process_no_dispatch_reopen_zero_auto_replay_and_manual_recovery(cli_env, tmp_path: Path, flag):
    db, checkpoint, event_data = cli_env
    tally = tmp_path / "worker_tally.txt"
    runner_script = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_assignment_trigger_cli import make_grading_outcome
from eduflow.cli.__main__ import main
from eduflow.workers import grading

tally = Path(sys.argv[2])
argv = json.loads(sys.argv[3])

async def fake_grading(request, *, db_path, run_id):
    with tally.open("a", encoding="utf-8") as handle:
        handle.write(run_id + "\\n")
    return make_grading_outcome(request, run_id)

grading.run_grading = fake_grading
raise SystemExit(main(argv))
"""
    env = {
        **os.environ,
        "EDUFLOW_BUSINESS_DB": str(db),
        "EDUFLOW_CHECKPOINT_DB": str(checkpoint),
        "EDUFLOW_EVENT_SOURCE_ID": SOURCE_ID,
        "EDUFLOW_EVENT_SOURCE_TOKEN": SOURCE_TOKEN,
        "EDUFLOW_CLI_EVENT_SOURCE_TOKEN": SOURCE_TOKEN,
    }

    def run_proc(argv: list[str], stdin_text: str = "") -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", runner_script, str(Path(__file__).parent), str(tally), json.dumps(argv)],
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert not proc.stderr, proc.stderr
        assert SOURCE_TOKEN not in proc.stdout
        return proc.returncode, json.loads(proc.stdout)

    # Process 1: submit with --no-dispatch (simulating pre-dispatch crash after durable intake).
    code, submitted = run_proc(["trigger", "submit", "--no-dispatch"], json.dumps(event_data))
    assert code == 0
    assert submitted["dispatch_scheduled"] is False
    assert submitted["dispatch"] is None
    assert not tally.exists()

    # Process 2: fresh reopen via CLI status must NOT automatically replay unstarted work.
    code, status = run_proc(["trigger", "status", event_data["event_id"]])
    assert code == 0
    assert status["dispatch_status"] == "UNSTARTED"
    assert sql(db, "SELECT started FROM admitted_completion_tasks") == [(0,)]
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_claims") == [(0,)]
    assert not tally.exists()

    # Process 3: explicit manual recovery runs once and persists pending approvals.
    target_id = event_data["event_id"] if flag == "--event-id" else status["dispatch_id"]
    code, recovered = run_proc(["trigger", "recover", flag, target_id])
    assert code == 0
    assert recovered["status"] == "DISPATCHED"
    assert recovered["claim_kind"] == "MANUAL_RECOVERY"
    assert recovered["worker_invoked"] is True
    assert tally.read_text(encoding="utf-8").splitlines() == [submitted["receipt"]["task_id"]]
    assert sql(db, "SELECT COUNT(*) FROM approval_requests WHERE status='PENDING_APPROVAL'") == [(2,)]
    assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
    assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

    # Process 4: repeated manual recovery is a safe no-op with zero extra Worker runs.
    code, second = run_proc(["trigger", "recover", flag, target_id])
    assert code == 0
    assert second["status"] == "ALREADY_CLAIMED"
    assert second["worker_invoked"] is False
    assert tally.read_text(encoding="utf-8").splitlines() == [submitted["receipt"]["task_id"]]


def test_cli_trigger_and_approval_groups_coexist_end_to_end(cli_env, monkeypatch, capsys):
    db, _, event_data = cli_env
    calls: list[str] = []

    async def fake_grading(request: GradingRequest, *, db_path, run_id: str) -> GradingOutcome:
        calls.append(run_id)
        return make_grading_outcome(request, run_id)

    monkeypatch.setattr(grading, "run_grading", fake_grading)

    code, submitted = run_cli_inprocess(monkeypatch, capsys, ["trigger", "submit"], body=event_data)
    assert code == 0 and submitted["dispatch"]["status"] == "DISPATCHED"
    approval_id = submitted["dispatch"]["pending_approval_id"]
    action_id = submitted["dispatch"]["pending_action_id"]

    code, approval_view = run_cli_inprocess(monkeypatch, capsys, ["approval", "get", approval_id])
    assert code == 0 and approval_view["status"] == "PENDING_APPROVAL"

    code, decided = run_cli_inprocess(
        monkeypatch,
        capsys,
        ["approval", "decide", approval_id],
        body={"action_id": action_id, "idempotency_key": "cli-b4-approve", "decision": "APPROVE"},
    )
    assert code == 0 and decided["decision_committed"] is True
    assert decided["review"]["pending_approval_id"] is not None
    assert len(calls) == 1
    assert sql(db, "SELECT COUNT(*) FROM recorded_grades") == [(0,)]
    assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]
