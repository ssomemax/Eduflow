"""Offline contract tests for budget escalation and correlated model activity."""

from contextlib import closing
import json
import logging
import sqlite3

import httpx
import pytest

from eduflow.api.model_client import request_model_turn, usage_logger
from eduflow.orchestration.scheduler import open_orchestrator
from eduflow.orchestration.scheduler_schemas import TaskSpec
from eduflow.router.application import read_task_status_from_db
from eduflow.storage.sqlite_store import get_worker_run
from eduflow.workers.specialist_schemas import GradingRequest, LessonRequest


def lesson_request():
    return LessonRequest(
        operation="PREPARE", course_id="SYN101", objectives=["Practice reasoning"],
        audience="Synthetic learners", learning_level="beginner", duration_minutes=20,
        context_version="v1", context={"note": "Use the synthetic example."},
    )


def grading_request():
    return GradingRequest.model_validate({
        "student_id": "student", "course_id": "SYN101", "assignment_id": "work",
        "submission_id": "submission", "submission_revision": 1, "submission_evidence": {"line-1": "A synthetic answer"},
        "rubric": {"rubric_id": "rubric", "version": "v1", "course_id": "SYN101",
                   "assignment_id": "work", "criteria": [
                       {"criterion_id": "C1", "description": "Explain the method", "maximum": 10.0},
                   ]},
    })


def grading_draft():
    return {
        "submission_id": "submission", "submission_revision": 1, "rubric_id": "rubric", "rubric_version": "v1",
        "rubric_assessments": [{
            "criterion_id": "C1", "score": 10.0, "evidence_refs": ["line-1"], "explanation": "The method is clear.",
        }],
        "feedback_draft": "The method is clear.", "uncertainty": [], "needs_teacher_review": True,
    }


def plan():
    return {"plan_id": "plan", "revision": 1, "steps": [
        {"step_id": "S1", "description": "Present an example", "expected_output": "An example", "dependencies": []},
    ]}


def tool_message(code="EP0736"):
    return {"role": "assistant", "tool_calls": [
        {"function": {"name": "get_course_schedule", "arguments": {"course_code": code}}},
    ]}


def answer_message():
    return {"role": "assistant", "content": json.dumps({
        "answer": "A grounded answer", "key_points": ["A useful point"], "needs_teacher_review": False,
    })}


def mock_model(monkeypatch, replies, *, usage=None):
    sent = []
    provider_url = "http://127.0.0.1:1"
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    monkeypatch.setenv("EDUFLOW_OLLAMA_URL", provider_url)

    async def fake_post(self_client, url, **kwargs):
        assert url == f"{provider_url}/api/chat"
        sent.append(kwargs["json"])
        message = replies[min(len(sent), len(replies)) - 1]
        return httpx.Response(
            200, request=httpx.Request("POST", url),
            json={"message": message, **(usage if usage is not None else {"prompt_eval_count": 12, "eval_count": 4})},
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return sent


def configure_small_budget(monkeypatch):
    monkeypatch.setenv("EDUFLOW_MODEL_CONTEXT_TOKENS", "512")
    monkeypatch.setenv("EDUFLOW_MODEL_OUTPUT_TOKENS", "128")
    monkeypatch.setenv("EDUFLOW_RUN_TOKEN_BUDGET", "650")


def spec(kind, value):
    return TaskSpec(
        task_id="task", request_id="request", correlation_id="trace", origin_type="REQUEST",
        origin_id="origin", worker_type=kind, input=value,
    )


@pytest.mark.asyncio
async def test_model_client_wires_generation_and_context_limits(monkeypatch):
    configure_small_budget(monkeypatch)
    sent = mock_model(monkeypatch, [answer_message()])
    async with httpx.AsyncClient() as client:
        await request_model_turn(client, base_url="http://127.0.0.1:1", model="fixture-model", messages=[])
    assert sent[0].get("options") == {"num_predict": 128, "num_ctx": 512}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["RAG_QA", "ASSIGNMENT_GRADING", "LESSON_PREPARATION"])
async def test_workers_stop_before_a_call_that_cannot_fit_the_run_budget(tmp_path, monkeypatch, kind):
    configure_small_budget(monkeypatch)
    if kind == "RAG_QA":
        value, first = "When does EP0736 meet?", tool_message()
    elif kind == "ASSIGNMENT_GRADING":
        value = grading_request()
        first = {"role": "assistant", "content": json.dumps(grading_draft())}
    else:
        value, first = lesson_request(), {"role": "assistant", "content": json.dumps(plan())}
    sent = mock_model(monkeypatch, [first, answer_message()], usage={"prompt_eval_count": 480, "eval_count": 100})
    db = tmp_path / "worker.sqlite"
    async with open_orchestrator(db) as orchestrator:
        await orchestrator.submit(spec(kind, value))
        record = await orchestrator.wait_for_task("task")
        assert (record.status, len(sent), record.error.code if record.error else None) == (
            "FAILED", 1, "TOKEN_BUDGET_EXHAUSTED",
        )
        assert record.result.output is None
        assert orchestrator.get_audit_events("task")[-1].error_code == "TOKEN_BUDGET_EXHAUSTED"
    with closing(sqlite3.connect(db)) as conn:
        for table in ("approval_requests", "approval_execution_receipts"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)


@pytest.mark.asyncio
async def test_scheduled_budget_reserves_usage_when_provider_counts_are_missing(tmp_path, monkeypatch):
    configure_small_budget(monkeypatch)
    sent = mock_model(monkeypatch, [tool_message(), answer_message()], usage={})
    async with open_orchestrator(tmp_path / "worker.sqlite") as orchestrator:
        await orchestrator.submit(spec("RAG_QA", "When does EP0736 meet?"))
        result = await orchestrator.wait_for_task("task")
    assert len(sent) == 1
    assert result.error.code == "TOKEN_BUDGET_EXHAUSTED"


@pytest.mark.asyncio
@pytest.mark.parametrize(("cost_limit", "expected_calls"), [(100, 0), (650, 1)])
async def test_scheduled_cost_limit_rejects_an_unaffordable_turn(tmp_path, monkeypatch, cost_limit, expected_calls):
    configure_small_budget(monkeypatch)
    monkeypatch.setenv("EDUFLOW_RUN_TOKEN_BUDGET", "2000")
    monkeypatch.setenv("EDUFLOW_RUN_COST_LIMIT_MICROS", str(cost_limit))
    monkeypatch.setenv("EDUFLOW_INPUT_COST_MICROS_PER_TOKEN", "1")
    monkeypatch.setenv("EDUFLOW_OUTPUT_COST_MICROS_PER_TOKEN", "1")
    sent = mock_model(monkeypatch, [tool_message(), answer_message()])
    async with open_orchestrator(tmp_path / "worker.sqlite") as orchestrator:
        await orchestrator.submit(spec("RAG_QA", "When does EP0736 meet?"))
        result = await orchestrator.wait_for_task("task")
    assert len(sent) == expected_calls
    assert result.error.code == "COST_BUDGET_EXHAUSTED"


@pytest.mark.asyncio
async def test_usage_beyond_the_provider_cap_is_rejected_before_tool_execution(tmp_path, monkeypatch, caplog):
    configure_small_budget(monkeypatch)
    sent = mock_model(monkeypatch, [tool_message()], usage={"prompt_eval_count": 12, "eval_count": 129})
    caplog.set_level(logging.INFO, logger=usage_logger.name)
    async with open_orchestrator(tmp_path / "worker.sqlite") as orchestrator:
        await orchestrator.submit(spec("RAG_QA", "When does EP0736 meet?"))
        result = await orchestrator.wait_for_task("task")
    rows = [json.loads(entry.getMessage()) for entry in caplog.records if entry.name == usage_logger.name]
    assert len(sent) == 1 and result.error.code == "TOKEN_BUDGET_EXHAUSTED"
    assert all(row.get("event") != "tool_completed" for row in rows)


@pytest.mark.asyncio
async def test_repeated_grading_rejection_keeps_its_scheduler_stop_reason(tmp_path, monkeypatch):
    rejection = {
        "passed": False, "issues": ["The explanation is missing a worked check."],
        "evidence_refs": ["line-1"], "suggested_corrections": [],
        "reflection_summary": "The feedback needs revision.",
        "criterion_judgments": [{
            "criterion_id": "C1", "score": 10.0,
            "evidence": {"kind": "observed", "refs": ["line-1"]}, "deductions": [],
        }],
    }
    replies = [{"role": "assistant", "content": json.dumps(item)} for item in (grading_draft(), rejection)]
    sent = mock_model(monkeypatch, replies * 2)
    db = tmp_path / "grade.sqlite"
    async with open_orchestrator(db) as orchestrator:
        await orchestrator.submit(spec("ASSIGNMENT_GRADING", grading_request()))
        result = await orchestrator.wait_for_task("task")
        assert (result.status, result.error.code, len(sent)) == ("FAILED", "NON_PROGRESS", 4)
        assert result.result.output is None
        assert orchestrator.get_audit_events("task")[-1].stop_reason == "NON_PROGRESS"
    assert get_worker_run(db, "task")["termination_reason"] == "NON_PROGRESS"


@pytest.mark.asyncio
@pytest.mark.parametrize("document_mode", [False, True])
async def test_qa_detects_nonconsecutive_duplicates_across_the_run(tmp_path, monkeypatch, document_mode):
    message = "Explain the course." if document_mode else "When does EP0736 meet?"
    last = {"role": "assistant", "content": '{"source_id":"NONE"}'} if document_mode else answer_message()
    sent = mock_model(monkeypatch, [tool_message(), tool_message("UNK100"), tool_message(" ep0736 "), last])
    options = {"retrieve": lambda _: []} if document_mode else {}
    async with open_orchestrator(tmp_path / "worker.sqlite", **options) as orchestrator:
        await orchestrator.submit(spec("RAG_QA", message))
        result = await orchestrator.wait_for_task("task")
        assert result.status == "FAILED" and result.error.code == "REPEATED_TOOL_CALL"
        assert orchestrator.get_audit_events("task")[-1].error_code == "REPEATED_TOOL_CALL"
    assert len(sent) == 3


@pytest.mark.asyncio
async def test_identical_lesson_replan_escalates_before_retrying_same_step(tmp_path, monkeypatch):
    failure = {
        "step_id": "S1", "plan_revision": 1, "status": "recoverable_failure",
        "content": "The first step needs a prerequisite.", "evidence_refs": [], "issues": ["Need a prerequisite"],
    }
    responses = [plan(), failure, {**plan(), "revision": 2}, {**failure, "plan_revision": 2}]
    sent = mock_model(monkeypatch, [{"role": "assistant", "content": json.dumps(value)} for value in responses])
    db = tmp_path / "worker.sqlite"
    async with open_orchestrator(db) as orchestrator:
        await orchestrator.submit(spec("LESSON_PREPARATION", lesson_request()))
        result = await orchestrator.wait_for_task("task")
        assert (result.status, result.error.code, len(sent)) == ("FAILED", "NON_PROGRESS", 3)
        assert orchestrator.get_audit_events("task")[-1].error_code == "NON_PROGRESS"
    assert get_worker_run(db, "task")["termination_reason"] == "NON_PROGRESS"


@pytest.mark.asyncio
async def test_scheduled_qa_model_and_tool_logs_join_to_the_task(tmp_path, monkeypatch, caplog):
    mock_model(monkeypatch, [tool_message(), answer_message()])
    caplog.set_level(logging.INFO, logger=usage_logger.name)
    async with open_orchestrator(tmp_path / "worker.sqlite") as orchestrator:
        await orchestrator.submit(spec("RAG_QA", "When does EP0736 meet?"))
        assert (await orchestrator.wait_for_task("task")).status == "SUCCEEDED"

    rows = [json.loads(entry.getMessage()) for entry in caplog.records if entry.name == usage_logger.name]
    calls = [row for row in rows if row.get("event") == "model_called"]
    assert len(calls) == 2 and [row["call_number"] for row in calls] == [1, 2]
    assert any(row.get("event") == "tool_completed" and row["tool_name"] == "get_course_schedule" for row in rows)
    for row in rows:
        assert (row["task_id"], row["correlation_id"], row["model_tag"]) == ("task", "trace", "fixture-model")
        assert row["prompt_version"] and row["schema_version"]
        assert "stop_reason" in row
    assert rows[-1]["stop_reason"] == "FINAL_ANSWER"
    assert next(row for row in rows if "tool_name" in row)["tool_version"]


@pytest.mark.asyncio
async def test_qa_terminal_audit_retains_trace_for_read_only_inspection(tmp_path, monkeypatch):
    mock_model(monkeypatch, [tool_message(), answer_message()])
    db = tmp_path / "worker.sqlite"
    async with open_orchestrator(db) as orchestrator:
        await orchestrator.submit(spec("RAG_QA", "When does EP0736 meet?"))
        await orchestrator.wait_for_task("task")

    inspection = read_task_status_from_db(db, "task")
    queued, running, finished = inspection.audit_events
    assert queued.stop_reason is None and running.stop_reason is None
    assert (
        finished.task_id, finished.correlation_id, finished.model_tag, finished.prompt_version,
        finished.schema_version, finished.tool_version, finished.stop_reason,
    ) == ("task", "trace", "fixture-model", "qa-course-v1", "TeachingAnswer:v1", "course-tools-v1", "FINAL_ANSWER")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP TABLE task_audit_trace")
    legacy = read_task_status_from_db(db, "task").audit_events
    assert [event.to_status for event in legacy] == ["QUEUED", "RUNNING", "SUCCEEDED"]
    assert all(event.model_tag is None for event in legacy)


@pytest.mark.asyncio
async def test_scheduled_specialist_audit_events_carry_version_and_trace(tmp_path, monkeypatch):
    mock_model(monkeypatch, [
        {"role": "assistant", "content": json.dumps(plan())},
        {"role": "assistant", "content": json.dumps({
            "step_id": "S1", "plan_revision": 1, "status": "succeeded",
            "content": "A synthetic example.", "evidence_refs": ["note"], "issues": [],
        })},
    ])
    db = tmp_path / "worker.sqlite"
    async with open_orchestrator(db) as orchestrator:
        await orchestrator.submit(spec("LESSON_PREPARATION", lesson_request()))
        assert (await orchestrator.wait_for_task("task")).status == "SUCCEEDED"

    events = get_worker_run(db, "task")["events"]
    for event in events:
        fields = event["payload"]
        assert (fields["task_id"], fields["correlation_id"], fields["model_tag"]) == ("task", "trace", "fixture-model")
        assert fields["prompt_version"] and fields["schema_version"] and "stop_reason" in fields
    assert events[-1]["kind"] == "TERMINATED" and events[-1]["payload"]["stop_reason"] == "COMPLETE"
