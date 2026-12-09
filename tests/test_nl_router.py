"""Offline deterministic tests for the Op 1 natural-language dialogue Router and deduplication."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
from time import monotonic

import httpx
import pytest
from pydantic import ValidationError

from eduflow.api import model_client
from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.approval.schemas import MessageTarget
from eduflow.approval.service import ApprovalService
from eduflow.orchestration.budget import WORKER_DEADLINE_MONOTONIC
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.scheduler import open_orchestrator
from eduflow.router import nl_router
from eduflow.router.application import InteractiveApplication, OperatorConfig, open_interactive_application
from eduflow.router.errors import RouterError
from eduflow.router.nl_router import classify_natural_language_request
from eduflow.router.nl_schemas import (
    InteractiveRequestBody,
    RouterDecision,
    TaskRequest,
    WorkerDispatchItem,
)
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.application import EventSourceConfig, open_trigger_application
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import grading, lesson_preparation, qa, specialist_runtime
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.specialist_schemas import (
    GradingDraft,
    GradingOutcome,
    GradingRequest,
    LessonPlan,
    LessonRequest,
    LessonResult,
    PlanStep,
    StepResult,
)


def sql(db: Path, statement: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()


def forbid_live_network(monkeypatch) -> None:
    async def no_http(*args, **kwargs):
        pytest.fail("Offline NL Router tests must never perform live network/LLM calls")

    monkeypatch.setattr(httpx.AsyncClient, "post", no_http)
    monkeypatch.setattr(model_client, "request_model_turn", no_http)
    monkeypatch.setattr(specialist_runtime, "request_model_turn", no_http)
    monkeypatch.setattr(qa, "request_model_turn", no_http)


def make_task_request(**overrides) -> TaskRequest:
    base = {
        "request_id": "req-router-1",
        "correlation_id": "corr-router-1",
        "actor_id": "instructor-1",
        "idempotency_key": "idem-router-1",
        "text": "When does EP0736 meet?",
        "received_at": "2026-11-28T00:00:00Z",
    }
    base.update(overrides)
    return TaskRequest.model_validate(base)


def make_grading_request(submission_id: str = "sub-nl-1") -> GradingRequest:
    return GradingRequest(
        student_id="stu-nl-1",
        course_id="EP0736",
        assignment_id="assign-nl-1",
        submission_id=submission_id,
        submission_revision=1,
        submission_evidence={"line-1": "Synthetic solution explanation"},
        rubric={
            "rubric_id": "rubric-nl",
            "version": "v1",
            "course_id": "EP0736",
            "assignment_id": "assign-nl-1",
            "criteria": [{"criterion_id": "C1", "description": "Method clarity", "maximum": 10.0}],
        },
    )


def make_grading_outcome(request: GradingRequest, run_id: str) -> GradingOutcome:
    draft = GradingDraft(
        submission_id=request.submission_id,
        submission_revision=request.submission_revision,
        rubric_id=request.rubric.rubric_id,
        rubric_version=request.rubric.version,
        rubric_assessments=[
            {"criterion_id": "C1", "score": 9.0, "evidence_refs": ["line-1"], "explanation": "Clear method."}
        ],
        feedback_draft="Strong explanation.",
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


def make_lesson_outcome(request: LessonRequest, run_id: str) -> LessonResult:
    return LessonResult(
        run_id=run_id,
        complete=True,
        needs_teacher_review=False,
        termination_reason="COMPLETE",
        kind="preparation",
        plan=LessonPlan(
            plan_id=f"plan-{run_id}",
            revision=1,
            steps=[PlanStep(step_id="S1", description="Teach", expected_output="Draft", dependencies=[])],
        ),
        completed_steps=[
            StepResult(
                step_id="S1",
                plan_revision=1,
                status="succeeded",
                content="Lesson draft content.",
                evidence_refs=sorted(request.context.keys()),
                issues=[],
            )
        ],
        step_attempts=1,
        replans=0,
        usage=TokenUsage(input_tokens=None, output_tokens=None),
    )


def test_strict_task_request_and_router_decision_contracts():
    req = make_task_request()
    assert req.actor_id == "instructor-1"

    with pytest.raises(ValidationError):
        InteractiveRequestBody.model_validate({"idempotency_key": "k1", "text": "   "})
    with pytest.raises(ValidationError):
        InteractiveRequestBody.model_validate({"idempotency_key": "k1", "text": "Hi", "extra_field": 1})
    with pytest.raises(ValidationError):
        RouterDecision.model_validate(
            {
                "disposition": "CLARIFICATION",
                "workers": [{"worker_type": "RAG_QA", "query": "Should be empty"}],
                "clarification": "Please clarify.",
                "reason": "Invalid mixed state",
            }
        )
    with pytest.raises(ValidationError):
        RouterDecision.model_validate(
            {
                "disposition": "DISPATCH",
                "workers": [],
                "reason": "Empty dispatch must fail",
            }
        )
    with pytest.raises(ValidationError):
        WorkerDispatchItem.model_validate(
            {"worker_type": "RAG_QA", "query": "Valid", "submission_id": "forbidden-on-qa"}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision_payload,request_overrides,expected_workers",
    [
        (
            {
                "disposition": "DISPATCH",
                "workers": [{"worker_type": "RAG_QA", "query": "When does EP0736 meet?"}],
                "reason": "Single Q&A request.",
            },
            {},
            ["RAG_QA"],
        ),
        (
            {
                "disposition": "DISPATCH",
                "workers": [{"worker_type": "ASSIGNMENT_GRADING", "submission_id": "sub-nl-1"}],
                "reason": "Single grading request.",
            },
            {"text": "Grade sub-nl-1", "submission_refs": [{"submission_id": "sub-nl-1"}]},
            ["ASSIGNMENT_GRADING"],
        ),
        (
            {
                "disposition": "DISPATCH",
                "workers": [
                    {
                        "worker_type": "LESSON_PREPARATION",
                        "lesson_course_id": "EP0736",
                        "lesson_topic": "Equivalent fractions",
                        "lesson_objectives": ["Compare equivalent fractions"],
                        "lesson_audience": "Grade 5 beginners",
                        "lesson_level": "beginner",
                        "lesson_duration_minutes": 45,
                    }
                ],
                "reason": "Single lesson preparation request.",
            },
            {"text": "Prepare a 45 minute beginner lesson on equivalent fractions for Grade 5."},
            ["LESSON_PREPARATION"],
        ),
    ],
)
async def test_classify_natural_language_request_single_worker_and_timeout_budget(
    monkeypatch,
    decision_payload,
    request_overrides,
    expected_workers,
):
    forbid_live_network(monkeypatch)
    monkeypatch.setenv("EDUFLOW_MODEL", "qwen3.5:9b")
    monkeypatch.setenv("EDUFLOW_MODEL_TIMEOUT_SECONDS", "30")

    recorded = {}

    async def fake_turn(client, **kwargs):
        recorded["timeout"] = client.timeout.read
        recorded["tools"] = kwargs.get("tools")
        recorded["think"] = kwargs.get("think")
        recorded["schema"] = kwargs.get("response_schema")
        return (
            {"message": {"role": "assistant", "content": json.dumps(decision_payload)}},
            TokenUsage(input_tokens=15, output_tokens=8),
        )

    monkeypatch.setattr(nl_router, "request_model_turn", fake_turn)

    req = make_task_request(**request_overrides)
    token = WORKER_DEADLINE_MONOTONIC.set(monotonic() + 2.5)
    try:
        decision = await classify_natural_language_request(req)
    finally:
        WORKER_DEADLINE_MONOTONIC.reset(token)

    assert decision.disposition == "DISPATCH"
    assert [item.worker_type for item in decision.workers] == expected_workers
    assert recorded["tools"] is None
    assert recorded["think"] is False
    assert recorded["timeout"] <= 2.5
    assert "workers" in recorded["schema"]["properties"]


@pytest.mark.asyncio
async def test_nl_router_malformed_outputs_and_secret_errors_create_zero_tasks(tmp_path: Path, monkeypatch):
    forbid_live_network(monkeypatch)
    monkeypatch.setenv("EDUFLOW_MODEL", "qwen3.5:9b")
    db = tmp_path / "router_invalid.sqlite"
    operator = OperatorConfig(actor_id="op-1", token="op-token-1")

    for bad_reply in (
        "not-json",
        json.dumps({"disposition": "DISPATCH", "workers": [], "reason": "bad"}),
        json.dumps({"disposition": "CLARIFICATION", "workers": [{"worker_type": "RAG_QA", "query": "x"}], "clarification": "?", "reason": "bad"}),
        json.dumps({"disposition": "DISPATCH", "workers": [{"worker_type": "UNKNOWN_WORKER"}], "reason": "bad"}),
        json.dumps({"disposition": "DISPATCH", "workers": [{"worker_type": "ASSIGNMENT_GRADING"}], "reason": "no ref supplied"}),
    ):
        async def bad_turn(client, **kwargs):
            return (
                {"message": {"role": "assistant", "content": bad_reply}},
                TokenUsage(input_tokens=1, output_tokens=1),
            )

        monkeypatch.setattr(nl_router, "request_model_turn", bad_turn)
        async with open_interactive_application(business_path=db, operator=operator) as app:
            with pytest.raises(RouterError) as err:
                await app.submit_request(
                    {"idempotency_key": f"bad-{hash(bad_reply)}", "text": "Help me with something"},
                    token="op-token-1",
                )
            assert err.value.code == "INVALID_MODEL_OUTPUT"

    async def secret_transport_failure(client, **kwargs):
        raise httpx.ConnectError("SECRET_INTERNAL_ENDPOINT_TOKEN")

    monkeypatch.setattr(nl_router, "request_model_turn", secret_transport_failure)
    async with open_interactive_application(business_path=db, operator=operator) as app:
        with pytest.raises(RouterError) as err:
            await app.submit_request({"idempotency_key": "bad-conn", "text": "Help"}, token="op-token-1")
        assert err.value.code == "MODEL_SERVICE_FAILED"
        assert "SECRET_INTERNAL_ENDPOINT_TOKEN" not in str(err.value)

    async def timeout_failure(client, **kwargs):
        raise httpx.ReadTimeout("SECRET_READ_TIMEOUT")

    monkeypatch.setattr(nl_router, "request_model_turn", timeout_failure)
    async with open_interactive_application(business_path=db, operator=operator) as app:
        with pytest.raises(RouterError) as err:
            await app.submit_request({"idempotency_key": "bad-timeout", "text": "Help"}, token="op-token-1")
        assert err.value.code == "MODEL_TIMEOUT"
        assert "SECRET_READ_TIMEOUT" not in str(err.value)

    assert sql(db, "SELECT COUNT(*) FROM tasks") == [(0,)]
    assert sql(db, "SELECT COUNT(*) FROM interactive_requests") == [(0,)]


@pytest.mark.asyncio
async def test_nl_router_clarification_multi_worker_fanout_and_dedup(tmp_path: Path, monkeypatch):
    forbid_live_network(monkeypatch)
    db = tmp_path / "router_fanout.sqlite"
    initialize_database(db)
    operator = OperatorConfig(actor_id="op-1", token="op-token-1")

    qa_calls = 0
    lesson_calls = 0
    router_calls = 0

    async def fake_qa(query: str, **kwargs):
        nonlocal qa_calls
        qa_calls += 1
        return TeachingAnswer(answer=f"QA:{query}", key_points=["K1"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    async def fake_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs):
        nonlocal lesson_calls
        lesson_calls += 1
        return make_lesson_outcome(request, run_id)

    monkeypatch.setattr(qa, "run_qa", fake_qa)
    monkeypatch.setattr(lesson_preparation, "run_lesson", fake_lesson)

    async def fake_classifier(request: TaskRequest) -> RouterDecision:
        nonlocal router_calls
        router_calls += 1
        if "ambiguous" in request.text:
            return RouterDecision(
                disposition="CLARIFICATION",
                workers=[],
                clarification="Please specify whether you want a policy lookup, assignment grading, or a lesson plan.",
                reason="Missing concrete task target.",
            )
        return RouterDecision(
            disposition="DISPATCH",
            workers=[
                WorkerDispatchItem(worker_type="RAG_QA", query="What are the EP0736 quiz rules?"),
                WorkerDispatchItem(
                    worker_type="LESSON_PREPARATION",
                    lesson_course_id="EP0736",
                    lesson_topic="Equivalent fractions",
                    lesson_objectives=["Identify equivalent fractions"],
                    lesson_audience="Grade 5 beginners",
                ),
            ],
            reason="Two independent subtasks requested.",
        )

    async with open_interactive_application(
        business_path=db,
        operator=operator,
        router_classifier=fake_classifier,
    ) as app:
        clar = await app.submit_request(
            {"idempotency_key": "req-clar", "text": "ambiguous question about grading or lesson"},
            token="op-token-1",
            wait=True,
        )
        assert clar.disposition == "CLARIFICATION"
        assert clar.workers == []
        assert clar.task_ids == []
        assert clar.clarification is not None
        assert qa_calls == 0 and lesson_calls == 0
        assert sql(db, "SELECT COUNT(*) FROM tasks") == [(0,)]

        fanout = await app.submit_request(
            {"idempotency_key": "req-multi", "text": "Check EP0736 quiz rules and prepare a Grade 5 fractions lesson."},
            token="op-token-1",
            wait=True,
        )
        assert fanout.disposition == "DISPATCH"
        assert fanout.replayed is False
        assert fanout.workers == ["RAG_QA", "LESSON_PREPARATION"]
        assert len(fanout.task_ids) == 2
        assert [t.position for t in fanout.tasks] == [0, 1]
        assert all(t.status == "SUCCEEDED" for t in fanout.tasks)
        assert sql(db, "SELECT COUNT(*) FROM tasks") == [(2,)]
        assert router_calls == 2

        # Exact replay returns canonical receipt without re-invoking LLM Router or adding tasks.
        replay = await app.submit_request(
            {"idempotency_key": "req-multi", "text": "Check EP0736 quiz rules and prepare a Grade 5 fractions lesson."},
            token="op-token-1",
            wait=True,
        )
        assert replay.replayed is True
        assert replay.request_id == fanout.request_id
        assert replay.task_ids == fanout.task_ids
        assert router_calls == 2
        assert qa_calls == 1 and lesson_calls == 1
        assert sql(db, "SELECT COUNT(*) FROM tasks") == [(2,)]

        # Reusing key with modified payload raises IDEMPOTENCY_CONFLICT.
        with pytest.raises(RouterError) as conflict:
            await app.submit_request(
                {"idempotency_key": "req-multi", "text": "Different request text under same key"},
                token="op-token-1",
                wait=True,
            )
        assert conflict.value.code == "IDEMPOTENCY_CONFLICT"
        assert sql(db, "SELECT COUNT(*) FROM tasks") == [(2,)]

        # Missing submission ref fails NOT_FOUND before invoking Router LLM.
        with pytest.raises(RouterError) as not_found:
            await app.submit_request(
                {
                    "idempotency_key": "req-missing-sub",
                    "text": "Grade missing submission",
                    "submission_refs": [{"submission_id": "missing-sub"}],
                },
                token="op-token-1",
            )
        assert not_found.value.code == "NOT_FOUND"
        assert router_calls == 2


@pytest.mark.asyncio
async def test_triggers_never_call_nl_router(tmp_path: Path, monkeypatch):
    forbid_live_network(monkeypatch)

    async def fail_if_nl_router(*args, **kwargs):
        pytest.fail("Trigger dispatch must stay 100% deterministic and never call NL Router")

    monkeypatch.setattr(nl_router, "classify_natural_language_request", fail_if_nl_router)

    db = tmp_path / "trig_det.sqlite"
    ckpt = tmp_path / "trig_ckpt.sqlite"
    initialize_database(db)
    req = make_grading_request("sub-trig-det")
    recipient = MessageTarget(student_id=req.student_id, course_id=req.course_id, recipient_id="parent-1", recipient_kind="PARENT")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)", (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind))
    seed_assignment(db, req, content_ref="ref-sub-trig-det", recipient=recipient)

    async def fake_grade(request: GradingRequest, *, db_path, run_id: str):
        return make_grading_outcome(request, run_id)

    monkeypatch.setattr(grading, "run_grading", fake_grade)
    monkeypatch.setenv("EDUFLOW_REVIEWER_ID", "rev-det")
    monkeypatch.setenv("EDUFLOW_REVIEWER_TOKEN", "rev-det-token")
    event_source = EventSourceConfig(source_id="src-det", token="src-det-token")

    async with open_orchestrator(db) as orch:
        async with open_trigger_application(
            business_path=db,
            checkpoint_path=ckpt,
            event_source=event_source,
            orchestrator=orch,
        ) as trig:
            orch.completion = trig.dispatcher.workflow.completion
            orch.evidence_authority = trig.dispatcher.workflow.completion.evidence_authority
            event = {
                "event_id": "ev-det-1",
                "event_type": "ASSIGNMENT_SUBMISSION",
                "entity_id": "sub-trig-det",
                "entity_revision": 1,
                "event_time": "2026-11-28T00:00:00Z",
                "effective_time": "2026-11-28T00:00:00Z",
                "payload": {
                    "student_id": req.student_id,
                    "course_id": req.course_id,
                    "assignment_id": req.assignment_id,
                    "submission_id": req.submission_id,
                    "submission_revision": 1,
                    "submission_content_ref": "ref-sub-trig-det",
                    "rubric_id": req.rubric.rubric_id,
                    "rubric_version": req.rubric.version,
                },
                "correlation_id": "corr-det-1",
                "idempotency_key": "idem-det-1",
            }
            receipt, scheduled, summary = await trig.submit_assignment_event(
                json.dumps(event), token="src-det-token", wait=True,
            )
            assert scheduled is True and summary is not None and summary.status == "DISPATCHED"
            assert receipt.task_id is not None
            assert sql(db, "SELECT status FROM tasks WHERE task_id = ?", receipt.task_id) == [("SUCCEEDED",)]


@pytest.mark.asyncio
async def test_cloud_router_refuses_classification_past_cost_ceiling_before_sending(monkeypatch):
    monkeypatch.setenv("EDUFLOW_MODEL_PROVIDER", "gemini")
    monkeypatch.delenv("EDUFLOW_CLOUD_PROVIDER", raising=False)
    monkeypatch.delenv("EDUFLOW_CLOUD_BASE_URL", raising=False)
    monkeypatch.delenv("EDUFLOW_MODEL", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-for-test")
    # The reserve for a 128-token context and 64 output tokens is 192 micros, inside the 1,000 ceiling, so only
    # the assembled request's byte bound (the long router prompt) can push the estimate past it.
    monkeypatch.setenv("EDUFLOW_MODEL_CONTEXT_TOKENS", "128")
    monkeypatch.setenv("EDUFLOW_MODEL_OUTPUT_TOKENS", "64")
    monkeypatch.setenv("EDUFLOW_RUN_COST_LIMIT_MICROS", "1000")
    monkeypatch.setenv("EDUFLOW_INPUT_COST_MICROS_PER_TOKEN", "1")
    monkeypatch.setenv("EDUFLOW_OUTPUT_COST_MICROS_PER_TOKEN", "1")
    sent = []
    real_async_client = httpx.AsyncClient

    def recording_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda request: sent.append(request) or httpx.Response(500))
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", recording_client)

    with pytest.raises(RouterError) as error:
        await classify_natural_language_request(make_task_request(text="What is the refund policy?"))

    assert error.value.code == "COST_BUDGET_EXHAUSTED"
    assert sent == []
