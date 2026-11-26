"""A5 integration uses actual on-disk ledgers and deterministic Worker mocks."""
import asyncio
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
import httpx
from langgraph.types import Command

from eduflow.api.schemas import ChatResponse, TeachingAnswer, TokenUsage
from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import DecisionInput, MessageTarget, ReplaceFeedbackInput
from eduflow.approval.service import ApprovalService, ReviewerPrincipal
from eduflow.orchestration.checkpointing import open_checkpointer
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.graph import build_graph
from eduflow.orchestration.review import ReviewWorkflow
from eduflow.orchestration.schemas import TaskSnapshot, WorkerResult
from eduflow.storage.sqlite_store import initialize_database
from eduflow.workers import grading, qa
from eduflow.workers.evidence_gate import ManifestEvidenceAuthority
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.specialist_schemas import GradingDraft, GradingOutcome, LessonResult


def sql(db, statement, *args):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()


def grade_result(request, run_id, *, text="Synthetic feedback from the Worker."):
    draft = GradingDraft(
        submission_id=request.submission_id, submission_revision=request.submission_revision,
        rubric_id=request.rubric.rubric_id, rubric_version=request.rubric.version,
        rubric_assessments=[
            {"criterion_id": c.criterion_id, "score": c.maximum, "evidence_refs": ["line-1"], "explanation": "Evidence."}
            for c in request.rubric.criteria
        ],
        feedback_draft=text, uncertainty=[], needs_teacher_review=True,
    )
    return GradingOutcome(
        run_id=run_id, status="proposed", termination_reason="EVALUATION_PASSED",
        result=validate_grading_draft(draft, request), usage=TokenUsage(input_tokens=None, output_tokens=None),
    )


@pytest.fixture
def a5(tmp_path):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    fixture = Path(__file__).resolve().parents[1] / "data/synthetic/d7/workflows.json"
    task = TaskSnapshot.model_validate({
        "task_id": "task-fixture", "request_id": "request-fixture", "position": 0,
        "worker_type": "ASSIGNMENT_GRADING",
        "input": json.loads(fixture.read_text(encoding="utf-8"))["grading_request"],
    })
    request = task.input
    target = MessageTarget(student_id=request.student_id, course_id=request.course_id,
                           recipient_id="synthetic-parent", recipient_kind="PARENT")
    sql(db, "INSERT INTO approval_rubric_versions VALUES (?, ?, ?, ?, ?)",
        request.rubric.rubric_id, request.rubric.version, request.course_id, request.assignment_id, 100)
    sql(db, "INSERT INTO approval_current_submissions VALUES (?, ?, ?, ?, ?, ?, ?)",
        request.submission_id, request.student_id, request.course_id, request.assignment_id,
        request.submission_revision, request.rubric.rubric_id, request.rubric.version)
    sql(db, "INSERT INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)",
        target.student_id, target.course_id, target.recipient_id, target.recipient_kind)
    approval = ApprovalService(db, reviewer_id="teacher-a5", reviewer_token="synthetic-in-memory-token")
    ledger = CompletionService(approval)
    ledger.admit_fixture(task, thread_id="thread-fixture", correlation_id="corr-fixture", recipient=target)
    return db, task, approval, ledger


def result_for(task, **updates):
    request = task.input
    return WorkerResult.model_validate({
        "request_id": task.request_id, "task_id": task.task_id, "worker_type": task.worker_type,
        "status": "SUCCEEDED", "output": grade_result(request, task.task_id),
        "assignment_id": request.assignment_id, "submission_id": request.submission_id,
        "submission_revision": request.submission_revision, **updates,
    })


def test_completion_accepts_one_result_and_replays_two_distinct_pending_approvals(a5):
    db, task, _, ledger = a5
    ledger.claim("thread-fixture", task.request_id)
    result = result_for(task)
    committed = ledger.complete(result, thread_id="thread-fixture", correlation_id="corr-fixture")
    assert ledger.complete(result, thread_id="thread-fixture", correlation_id="corr-fixture") == committed
    assert sql(db, "SELECT count(*) FROM application_task_results") == [(1,)]
    assert sql(db, "SELECT status FROM task_completion_audit") == [("SUCCEEDED",)]
    assert sql(db, "SELECT action_type FROM proposed_actions ORDER BY proposal_key") == [
        ("CHANGE_RECORDED_GRADE",), ("RELEASE_MESSAGE",),
    ]
    assert sql(db, "SELECT status FROM approval_requests") == [("PENDING_APPROVAL",)] * 2
    changed = result_for(task, output=grade_result(task.input, task.task_id, text="Conflicting result."))
    with pytest.raises(ApprovalServiceError) as error:
        ledger.complete(changed, thread_id="thread-fixture", correlation_id="corr-fixture")
    assert error.value.code == "IDEMPOTENCY_CONFLICT"


@pytest.mark.parametrize("failure", ["bad_result", "correlation", "stale_recipient", "audit_write"])
def test_completion_rollback_leaves_no_result_or_approvals(a5, failure):
    db, task, _, ledger = a5
    ledger.claim("thread-fixture", task.request_id)
    result = result_for(task)
    if failure == "bad_result":
        result = result_for(task, request_id="wrong-request")
    if failure == "stale_recipient":
        sql(db, "DELETE FROM approved_synthetic_recipients")
    if failure == "audit_write":
        sql(db, """CREATE TRIGGER fail_completion BEFORE INSERT ON task_completion_audit
                    BEGIN SELECT RAISE(ABORT, 'synthetic fault'); END""")
    with pytest.raises(ApprovalServiceError) as error:
        ledger.complete(result, thread_id="thread-fixture",
                        correlation_id="wrong-correlation" if failure == "correlation" else "corr-fixture")
    assert error.value.code == {
        "bad_result": "INVALID_WORKER_RESULT", "correlation": "INVALID_TASK_SPEC", "stale_recipient": "STALE_TARGET",
        "audit_write": "PERSISTENCE_UNAVAILABLE",
    }[failure]
    for table in ("application_task_results", "accepted_approval_tasks", "proposed_actions",
                  "approval_requests", "approval_audit", "task_completion_audit"):
        assert sql(db, f"SELECT count(*) FROM {table}") == [(0,)]


THREAD = "thread-fixture"
TOKEN = "synthetic-in-memory-token"


def graph_request(task):
    return {"request_id": task.request_id, "intent": "GRADING", "grading_requests": [task.input]}


def decision(progress, value="APPROVE"):
    return DecisionInput(
        approval_id=progress.pending["approval_id"], action_id=progress.pending["action_id"],
        idempotency_key=f"decision:{progress.pending['action_id']}", decision=value,
        reason="Review declined" if value == "REJECT" else None,
    )


def assert_no_effects(db):
    for table in ("recorded_grades", "simulated_deliveries", "approval_execution_receipts"):
        assert sql(db, f"SELECT count(*) FROM {table}") == [(0,)]


def expect_error(code):
    return pytest.raises(ApprovalServiceError, check=lambda error: error.code == code)


def install_worker(monkeypatch, db=None, *, failure=None):
    calls = []

    async def worker(request, *, db_path, run_id):
        calls.append(run_id)
        if db is not None:
            assert sql(db, "SELECT count(*) FROM approval_requests") == [(0,)]
        result = grade_result(request, run_id if failure != "worker" else "forged-run")
        if failure == "proposal":
            result = grade_result(request, run_id, text="x" * 20_001)
        return result

    monkeypatch.setattr(grading, "run_grading", worker)
    return calls


@pytest.mark.asyncio
async def test_a5_qa_completes_without_approvals(tmp_path, monkeypatch):
    async def answer(message, **kwargs):
        return TeachingAnswer(answer="Fictional teaching material", key_points=["Example"],
                              needs_teacher_review=False), TokenUsage(input_tokens=None, output_tokens=None)

    monkeypatch.setattr(qa, "run_qa", answer)
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    ledger = CompletionService(ApprovalService(db))
    ledger.admit_fixture(TaskSnapshot(
        task_id="qa-task", request_id="qa-request", worker_type="RAG_QA", position=0, input="Explain a concept."
    ), thread_id="qa-thread", correlation_id="qa-correlation")
    async with open_checkpointer(tmp_path / "checkpoint.sqlite", business_path=db) as saver:
        wf = ReviewWorkflow(build_graph(db_path=db, checkpointer=saver, completion=ledger), ledger)
        progress = await wf.start({"request_id": "qa-request", "intent": "QA", "message": "Explain a concept."},
                                  thread_id="qa-thread")
    assert progress.pending is None and isinstance(progress.outcomes[0].output, ChatResponse)
    assert sql(db, "SELECT status FROM application_task_results") == [("SUCCEEDED",)]
    assert sql(db, "SELECT count(*) FROM approval_requests") == [(0,)]


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id,status", [("supported", "SUCCEEDED"), ("missing_snapshot", "FAILED")])
async def test_a5_attainment_keeps_no_provider_and_never_creates_approvals(tmp_path, monkeypatch, case_id, status):
    root = Path(__file__).resolve().parents[1] / "data/synthetic/d8_1"
    manifest = json.loads((root / "invocations.json").read_text(encoding="utf-8"))
    value = next(case["request"] for case in manifest["cases"] if case["case_id"] == case_id)
    task = TaskSnapshot.model_validate_json(json.dumps({
        "task_id": "attainment-task", "request_id": "attainment-request", "position": 0,
        "worker_type": "LESSON_PREPARATION", "input": value,
    }))
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    authority = ManifestEvidenceAuthority(root / "authority.json")
    ledger = CompletionService(ApprovalService(db), evidence_authority=authority)
    ledger.admit_fixture(task, thread_id=THREAD, correlation_id="attainment-correlation")

    def forbidden_client(*args, **kwargs):
        pytest.fail("Deterministic attainment must not initialize a provider client")

    monkeypatch.delenv("EDUFLOW_MODEL", raising=False)
    monkeypatch.setattr(httpx, "AsyncClient", forbidden_client)
    async with open_checkpointer(tmp_path / "checkpoint.sqlite", business_path=db) as saver:
        wf = ReviewWorkflow(build_graph(db_path=db, checkpointer=saver, completion=ledger), ledger)
        progress = await wf.start({
            "request_id": task.request_id, "intent": "LESSON_PREP", "lesson_request": task.input,
        }, thread_id=THREAD)
    assert progress.pending is None and progress.outcomes[0].status == status
    telemetry, = sql(db, "SELECT result_json FROM worker_runs WHERE run_id=?", task.task_id)[0]
    recorded = LessonResult.model_validate_json(telemetry)
    if case_id == "supported":
        assert progress.outcomes[0].output.attainment_result.met_count == 2
    else:
        assert recorded.termination_reason == "INSUFFICIENT_EVIDENCE"
        assert progress.outcomes[0].output is None  # P1 terminal failure has no accepted output.
    assert recorded.usage.input_tokens is recorded.usage.output_tokens is None
    assert sql(db, "SELECT count(*) FROM worker_events WHERE kind='MODEL_CALL_STARTED'") == [(0,)]
    assert sql(db, "SELECT count(*) FROM approval_requests") == [(0,)]
    assert_no_effects(db)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["worker", "proposal"])
async def test_a5_invalid_worker_and_proposal_do_not_publish_approvals(tmp_path, monkeypatch, a5, failure):
    db, task, _, ledger = a5
    install_worker(monkeypatch, failure=failure)
    async with open_checkpointer(tmp_path / "checkpoint.sqlite", business_path=db) as saver:
        wf = ReviewWorkflow(build_graph(db_path=db, checkpointer=saver, completion=ledger), ledger)
        if failure == "worker":
            from eduflow.orchestration.graph import GraphIntegrityError
            with pytest.raises(GraphIntegrityError):
                await wf.start(graph_request(task), thread_id=THREAD)
            assert sql(db, "SELECT status FROM application_task_results") == []
        else:
            progress = await wf.start(graph_request(task), thread_id=THREAD)
            assert progress.pending is None and progress.outcomes[0].status == "FAILED"
            assert sql(db, "SELECT status FROM application_task_results") == [("FAILED",)]
    for table in ("accepted_approval_tasks", "proposed_actions", "approval_requests"):
        assert sql(db, f"SELECT count(*) FROM {table}") == [(0,)]


@pytest.mark.asyncio
async def test_a5_sequential_authorized_review_concurrency_and_exact_replay(tmp_path, monkeypatch, a5):
    db, task, approvals, ledger = a5
    calls = install_worker(monkeypatch, db)
    principal = approvals.authenticate_reviewer(TOKEN)
    async with open_checkpointer(tmp_path / "checkpoint.sqlite", business_path=db) as saver:
        graph = build_graph(db_path=db, checkpointer=saver, completion=ledger)
        wf = ReviewWorkflow(graph, ledger)
        initial = await wf.start(graph_request(task), thread_id=THREAD)
        assert initial.pending["proposal"]["action_type"] == "CHANGE_RECORDED_GRADE"
        assert sql(db, "SELECT status FROM approval_requests") == [("PENDING_APPROVAL",)] * 2
        assert sql(db, "SELECT status FROM application_task_results") == [("SUCCEEDED",)]
        request = decision(initial)
        with expect_error("INVALID_REVIEW_RESUME"):
            await wf.resume("wrong-thread", initial.interrupt_id, request, principal=principal)
        with expect_error("INVALID_REVIEW_RESUME"):
            await wf.resume(THREAD, "wrong-interrupt", request, principal=principal)
        with expect_error("INVALID_REVIEW_RESUME"):
            await wf.resume(THREAD, initial.interrupt_id, request.model_copy(update={"action_id": "wrong"}),
                            principal=principal)
        with expect_error("FORBIDDEN"):
            await wf.resume(THREAD, initial.interrupt_id, request, principal=ReviewerPrincipal(reviewer_id="teacher-a5"))
        assert sql(db, "SELECT count(*) FROM approval_decisions") == [(0,)]
        barrier = asyncio.Barrier(2)

        async def concurrent_resume():
            await barrier.wait()
            return await wf.resume(THREAD, initial.interrupt_id, request, principal=principal)

        one, two = await asyncio.gather(concurrent_resume(), concurrent_resume())
        assert one == two and one.pending["proposal"]["action_type"] == "RELEASE_MESSAGE"
        assert one.interrupt_id != initial.interrupt_id
        assert sql(db, "SELECT decision FROM approval_decisions") == [("APPROVE",)]
        assert_no_effects(db)
        with expect_error("IDEMPOTENCY_CONFLICT"):
            await wf.resume(THREAD, initial.interrupt_id, request.model_copy(update={"comment": "changed"}),
                            principal=principal)
        final = await wf.resume(THREAD, one.interrupt_id, decision(one, "REJECT"), principal=principal)
        assert final.pending is None
        assert sql(db, "SELECT status FROM approval_requests ORDER BY status") == [("APPROVED",), ("REJECTED",)]
        assert_no_effects(db)
        assert await wf.recover(THREAD, principal=principal) == final
        with expect_error("WORKFLOW_INTERRUPTED"):
            await wf.start(graph_request(task), thread_id=THREAD)
        state = await graph.aget_state(wf._config(THREAD))
        encoded = json.dumps(state.values, default=lambda model: model.model_dump(mode="json"))
        assert TOKEN not in encoded
        assert not any(key in encoded for key in ("reviewer_token", "ApprovalService", "AsyncSqliteSaver"))
    assert calls == [task.task_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_decision", [False, True])
async def test_a5_raw_resume_cannot_bypass_the_authenticated_controller(tmp_path, monkeypatch, a5, stored_decision):
    db, task, approvals, ledger = a5
    install_worker(monkeypatch)
    async with open_checkpointer(tmp_path / "checkpoint.sqlite", business_path=db) as saver:
        graph = build_graph(db_path=db, checkpointer=saver, completion=ledger)
        wf = ReviewWorkflow(graph, ledger)
        paused = await wf.start(graph_request(task), thread_id=THREAD)
        decision_id = "forged"
        if stored_decision:
            committed = approvals.record_decision(decision(paused), principal=approvals.authenticate_reviewer(TOKEN))
            decision_id = committed.decision_id
        with expect_error("INVALID_REVIEW_RESUME"):
            await graph.ainvoke(Command(resume={"decision_id": decision_id, "interrupt_id": paused.interrupt_id}),
                                wf._config(THREAD), durability="sync")
    assert sql(db, "SELECT count(*) FROM approval_decisions") == [(int(stored_decision),)]
    assert_no_effects(db)


@pytest.mark.asyncio
async def test_a5_replacement_of_paused_feedback_gets_a_fresh_review(tmp_path, monkeypatch, a5):
    db, task, approvals, ledger = a5
    calls = install_worker(monkeypatch)
    principal = approvals.authenticate_reviewer(TOKEN)
    async with open_checkpointer(tmp_path / "checkpoint.sqlite", business_path=db) as saver:
        wf = ReviewWorkflow(build_graph(db_path=db, checkpointer=saver, completion=ledger), ledger)
        grade = await wf.start(graph_request(task), thread_id=THREAD)
        feedback = await wf.resume(THREAD, grade.interrupt_id, decision(grade, "REJECT"), principal=principal)
        successor = approvals.replace_feedback(ReplaceFeedbackInput(
            original_approval_id=feedback.pending["approval_id"], original_action_id=feedback.pending["action_id"],
            edited_body="  New, exactly reviewed feedback.\n", idempotency_key="edit-paused",
        ), principal=principal)
        replacement = await wf.recover(THREAD, principal=principal)
        assert replacement.pending["proposal"] == successor.proposal.model_dump(mode="json")
        assert replacement.pending["approval_id"] == successor.approval_id
        assert replacement.interrupt_id != feedback.interrupt_id
        assert sql(db, "SELECT count(*) FROM approval_decisions") == [(2,)]
        assert (await wf.resume(THREAD, replacement.interrupt_id, decision(replacement), principal=principal)).pending is None
    assert calls == [task.task_id]
    assert sql(db, "SELECT count(*) FROM proposed_actions") == [(3,)]
    assert_no_effects(db)


@pytest.mark.asyncio
@pytest.mark.parametrize("discard_checkpoint", [False, True])
async def test_a5_recovers_a_committed_completion_after_checkpoint_failure(tmp_path, monkeypatch, a5,
                                                                        discard_checkpoint):
    db, task, approvals, ledger = a5
    calls = install_worker(monkeypatch)
    principal = approvals.authenticate_reviewer(TOKEN)
    async with open_checkpointer(tmp_path / "checkpoint.sqlite", business_path=db) as saver:
        graph = build_graph(db_path=db, checkpointer=saver, completion=ledger)
        wf = ReviewWorkflow(graph, ledger)
        put = saver.aput

        async def fail_after_completion(*args, **kwargs):
            if sql(db, "SELECT count(*) FROM application_task_results") == [(1,)]:
                raise sqlite3.OperationalError("private checkpoint failure")
            return await put(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(saver, "aput", fail_after_completion)
            with expect_error("CHECKPOINT_UNAVAILABLE"):
                await wf.start(graph_request(task), thread_id=THREAD)
        assert sql(db, "SELECT status FROM application_task_results") == [("SUCCEEDED",)]
        canonical_ids = sql(db, "SELECT approval_id FROM approval_requests ORDER BY approval_id")
        assert len(canonical_ids) == 2
        if discard_checkpoint:
            await saver.adelete_thread(THREAD)
        progress = await wf.recover(THREAD, principal=principal)
        assert (progress.pending["approval_id"],) in canonical_ids
        assert progress.pending["proposal"]["action_type"] == "CHANGE_RECORDED_GRADE"
        assert (await wf.recover(THREAD, principal=principal)) == progress
        assert sql(db, "SELECT approval_id FROM approval_requests ORDER BY approval_id") == canonical_ids
    assert calls == [task.task_id]
    assert_no_effects(db)


@pytest.mark.asyncio
async def test_a5_recovers_a_committed_decision_after_checkpoint_failure(tmp_path, monkeypatch, a5):
    db, task, approvals, ledger = a5
    calls = install_worker(monkeypatch)
    principal = approvals.authenticate_reviewer(TOKEN)
    async with open_checkpointer(tmp_path / "checkpoint.sqlite", business_path=db) as saver:
        wf = ReviewWorkflow(build_graph(db_path=db, checkpointer=saver, completion=ledger), ledger)
        paused = await wf.start(graph_request(task), thread_id=THREAD)
        request = decision(paused)
        put = saver.aput

        async def fail_after_decision(*args, **kwargs):
            if sql(db, "SELECT count(*) FROM approval_decisions"):
                raise sqlite3.OperationalError("private checkpoint failure")
            return await put(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(saver, "aput", fail_after_decision)
            with expect_error("CHECKPOINT_UNAVAILABLE"):
                await wf.resume(THREAD, paused.interrupt_id, request, principal=principal)
        committed = sql(db, "SELECT decision_id,decision FROM approval_decisions")
        assert len(committed) == 1 and committed[0][1] == "APPROVE"
        recovered = await wf.recover(THREAD, principal=principal)
        assert recovered.pending["proposal"]["action_type"] == "RELEASE_MESSAGE"
        assert sql(db, "SELECT decision_id,decision FROM approval_decisions") == committed
        assert await wf.recover(THREAD, principal=principal) == recovered
    assert calls == [task.task_id]
    assert_no_effects(db)


@pytest.mark.asyncio
async def test_a5_never_recovers_by_dispatching_an_incomplete_worker(tmp_path, monkeypatch, a5):
    db, task, approvals, ledger = a5
    calls = install_worker(monkeypatch)
    principal = approvals.authenticate_reviewer(TOKEN)
    ledger.claim(THREAD, task.request_id)
    async with open_checkpointer(tmp_path / "checkpoint.sqlite", business_path=db) as saver:
        wf = ReviewWorkflow(build_graph(db_path=db, checkpointer=saver, completion=ledger), ledger)
        with expect_error("WORKFLOW_INTERRUPTED"):
            await wf.recover(THREAD, principal=principal)
        with expect_error("WORKFLOW_INTERRUPTED"):
            await wf.start(graph_request(task), thread_id=THREAD)
    assert calls == []
    assert sql(db, "SELECT count(*) FROM approval_requests") == [(0,)]
    assert_no_effects(db)


def test_a5_actual_business_review_resumes_in_a_separate_process(tmp_path, a5):
    db, task, _, _ = a5
    script = """
from pathlib import Path
import asyncio, json, sys
sys.path.insert(0, sys.argv[1])
from test_approval_workflow import grade_result, graph_request, decision
from eduflow.approval.service import ApprovalService
from eduflow.orchestration.checkpointing import open_checkpointer
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.graph import build_graph
from eduflow.orchestration.review import ReviewWorkflow
from eduflow.orchestration.schemas import TaskSnapshot
from eduflow.workers import grading

db, checkpoint, tally, task_data, phase = sys.argv[2:]
task = TaskSnapshot.model_validate_json(task_data)
async def worker(request, *, db_path, run_id):
    with Path(tally).open("a") as file:
        file.write(run_id + "\\n")
    return grade_result(request, run_id)
grading.run_grading = worker

async def main():
    approvals = ApprovalService(db, reviewer_id="teacher-a5", reviewer_token="synthetic-in-memory-token")
    ledger = CompletionService(approvals)
    principal = approvals.authenticate_reviewer("synthetic-in-memory-token")
    async with open_checkpointer(checkpoint, business_path=db) as saver:
        workflow = ReviewWorkflow(build_graph(db_path=db, checkpointer=saver, completion=ledger), ledger)
        if phase == "start":
            pending = await workflow.start(graph_request(task), thread_id="thread-fixture")
            print(json.dumps([pending.interrupt_id, pending.pending["action_id"]]))
        else:
            pending = await workflow.recover("thread-fixture", principal=principal)
            later = await workflow.resume("thread-fixture", pending.interrupt_id, decision(pending), principal=principal)
            print(json.dumps([pending.interrupt_id, pending.pending["action_id"], later.pending["proposal"]["action_type"]]))
asyncio.run(main())
"""
    tally = tmp_path / "invocations.txt"

    def run(phase):
        process = subprocess.run([
            sys.executable, "-B", "-c", script, str(Path(__file__).parent), str(db),
            str(tmp_path / "checkpoint.sqlite"), str(tally), task.model_dump_json(), phase,
        ], capture_output=True, text=True, timeout=25)
        assert process.returncode == 0, process.stderr
        return json.loads(process.stdout)

    first = run("start")
    assert sql(db, "SELECT status FROM approval_requests") == [("PENDING_APPROVAL",)] * 2
    assert run("resume") == [*first, "RELEASE_MESSAGE"]
    assert tally.read_text().splitlines() == [task.task_id]
    assert sql(db, "SELECT count(*) FROM proposed_actions") == [(2,)]
    assert sql(db, "SELECT decision FROM approval_decisions") == [("APPROVE",)]
    assert_no_effects(db)
