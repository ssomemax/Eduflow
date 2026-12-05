"""Run a synthetic P2 walkthrough through the public API and CLI."""

import argparse
import asyncio
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import logging
import os
from pathlib import Path
import re
from secrets import token_urlsafe
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT), str(ROOT / "evals")]

from p2_rag_eval import _DeterministicOfflineEmbedder
from p2_reliability_eval import _run_scenario
from p2_trigger_eval import _assign_ev
from tests.test_risk_trigger import seed_dev_risk_01

from eduflow.api import api
from eduflow.api.model_client import InvalidModelResponseError
from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.cli.__main__ import main as cli_main
from eduflow.orchestration.scheduler import AsyncOrchestrator
from eduflow.orchestration.scheduler_errors import SchedulerError
from eduflow.orchestration.scheduler_schemas import TaskSpec
from eduflow.retrieval.bge import BgeSmallEnEmbedder
from eduflow.retrieval.index import IndexSettings, build_index, retrieve_documents
from eduflow.storage import sqlite_store as store
from eduflow.triggers.risk_authority import SqliteEvidenceAuthority
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import qa
from eduflow.workers.specialist_schemas import GradingRequest

OLLAMA = "http://127.0.0.1:11434"
MODEL = "qwen3.5:9b"
DIGEST = "56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90"
MODEL_OPTIONS = {"temperature": 0, "seed": 42, "num_ctx": 4096}
CORPUS = ROOT / "data" / "synthetic" / "d5" / "manifest.json"
REFUND = "What tuition refund applies if I withdraw six calendar days before the first scheduled session?"
UNANSWERABLE = "Does Alderfen reimburse commuting by helicopter?"
SCHEDULE = "When and where does EP0736 meet?"
DIRECT = {
    "idempotency_key": "demo-lesson",
    "text": "Prepare a beginner lesson on equivalent fractions for fictional algebra students.",
    "lesson_request": {
        "operation": "PREPARE", "course_id": "ALG101", "audience": "Fictional algebra students",
        "learning_level": "beginner", "duration_minutes": 20, "context_version": "dev-v1",
        "objectives": ["Explain equivalent fractions and check one example"],
        "context": {"dev-note": "Scaling numerator and denominator equally preserves the value."},
    },
}
UNCLEAR = {"idempotency_key": "demo-unclear", "text": "Can you do it?"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def tool_call(name, arguments):
    return {"function": {"name": name, "arguments": arguments}}


def mock_specialist(schema, data):
    request = data["request"]
    if schema == "GradingDraft":
        rubric = request["rubric"]
        return {
            "submission_id": request["submission_id"], "submission_revision": request["submission_revision"],
            "rubric_id": rubric["rubric_id"], "rubric_version": rubric["version"],
            "rubric_assessments": [{
                "criterion_id": "C1", "score": 10, "evidence_refs": ["line-1"],
                "explanation": "The learner correctly gives 1/2 = 2/4 and explains the common factor.",
            }],
            "feedback_draft": "Correctly scaled the numerator and denominator by 2.",
            "uncertainty": [], "needs_teacher_review": True,
        }
    if schema == "EvaluationResult":
        return {
            "passed": True, "issues": [], "evidence_refs": ["line-1"],
            "suggested_corrections": [], "reflection_summary": "The explanation satisfies C1.",
            "criterion_judgments": [{
                "criterion_id": "C1", "score": 10,
                "evidence": {"kind": "observed", "refs": ["line-1"]}, "deductions": [],
            }],
        }
    if schema == "LessonPlan":
        return {"plan_id": "demo-plan", "revision": 1, "steps": [{
            "step_id": "S1", "description": "Teach and practice equivalent fractions",
            "expected_output": "Guided practice and an exit question", "dependencies": [],
        }]}
    require(schema in ("StepResult", "_RiskStepResult"), f"Unexpected specialist schema {schema}")
    result = {
        "step_id": data["step"]["step_id"], "plan_revision": data["plan"]["revision"],
        "status": "succeeded", "issues": [], "evidence_refs": sorted(data["citation_catalog"]),
        "content": "Objective: Explain equivalent fractions. Practice scaling 1/2 to 2/4. "
                   "Exit question: Is 3/6 equivalent to 1/2? Explain the common factor.",
    }
    if request.get("risk_context"):
        result["intervention_message_draft"] = (
            "We recommend a check-in and guided equivalent-fractions practice to support catch-up."
        )
    return result


def mock_model_message(payload):
    schema = payload.get("format", {}).get("title")
    messages = payload["messages"]
    user = messages[1]["content"]
    if schema == "RouterDecision":
        if json.loads(user)["has_explicit_lesson_request"]:
            result = {"disposition": "DISPATCH", "reason": "Explicit lesson request",
                      "workers": [{"worker_type": "LESSON_PREPARATION"}]}
        else:
            result = {"disposition": "CLARIFICATION", "reason": "Topic and task are unclear",
                      "clarification": "What would you like me to prepare?", "workers": []}
    elif schema:
        result = mock_specialist(schema, json.loads(user))
    elif user == SCHEDULE:
        if messages[-1]["role"] != "tool":
            return {"role": "assistant", "content": "",
                    "tool_calls": [tool_call("get_course_schedule", {"course_code": "EP0736"})]}
        evidence = qa.evidence_from_result(json.loads(messages[-1]["content"]))
        result = {"answer": evidence[0], "key_points": evidence, "needs_teacher_review": False}
    else:
        data = json.loads(user)
        source = next(
            (item["chunk_id"] for item in data["retrieved_passages"]
             if data["question"] == REFUND and "receive 90%" in item["excerpt"]),
            "NONE",
        )
        result = {"source_id": source}
    return {"role": "assistant", "content": json.dumps(result)}


def model_transport(mode):
    original_post = httpx.AsyncClient.post

    async def post(client, url, **kwargs):
        require(str(url) == f"{OLLAMA}/api/chat", f"Unexpected model URL {url}")
        payload = kwargs["json"]
        if mode == "live":
            payload.update(think=False, options=MODEL_OPTIONS)
            return await original_post(client, url, **kwargs)
        return httpx.Response(
            200, request=httpx.Request("POST", url),
            json={"message": mock_model_message(payload), "prompt_eval_count": 25, "eval_count": 12},
        )

    return patch.object(httpx.AsyncClient, "post", post)


def live_identity():
    with httpx.Client(base_url=OLLAMA, timeout=5, trust_env=False) as client:
        version = client.get("/api/version").raise_for_status().json()["version"]
        models = client.get("/api/ps").raise_for_status().json()["models"]
    model = next((item for item in models if item["name"] == MODEL), {})
    require(version == "0.40.18" and model.get("digest") == DIGEST, "Pinned Ollama model is not loaded")
    require(model["context_length"] == 4096 and model["size"] > 0 and model["size"] == model["size_vram"],
            "Load the pinned model with 4096 context and 100% GPU offload first")
    return {"model": MODEL, "digest": DIGEST, "ollama": version, "gpu_offload_percent": 100,
            "options": MODEL_OPTIONS, "think": False, "stream": False}


def database_env(db):
    return {"EDUFLOW_BUSINESS_DB": str(db), "EDUFLOW_CHECKPOINT_DB": str(db.with_suffix(".ckpt.sqlite"))}


def headers(token):
    return {"Authorization": f"Bearer {token}"}


def http_result(response, status):
    require(response.status_code == status, f"{response.request.method} {response.request.url.path}: {response.text}")
    return response.json()


def cli(*args, body=None, expected=0):
    stdout = StringIO()
    stdin = StringIO(json.dumps(body) if body is not None else "")
    with patch.object(sys, "stdin", stdin), redirect_stdout(stdout):
        code = cli_main(list(args))
    require(code == expected, f"CLI {' '.join(args)} exited {code}: {stdout.getvalue()}")
    return json.loads(stdout.getvalue())


def effects(db):
    with closing(sqlite3.connect(db)) as conn:
        return {
            "recorded_grades": conn.execute("SELECT COUNT(*) FROM recorded_grades").fetchone()[0],
            "simulated_deliveries": conn.execute("SELECT COUNT(*) FROM simulated_deliveries").fetchone()[0],
            "execution_receipts": conn.execute("SELECT COUNT(*) FROM approval_execution_receipts").fetchone()[0],
        }


def seed_demo_assignment(db):
    store.initialize_database(db)
    request = GradingRequest(
        student_id="demo-learner", course_id="ALG101", assignment_id="dev-fractions",
        submission_id="demo-submission", submission_revision=1,
        submission_evidence={"line-1": "1/2 = 2/4 because I multiplied the numerator and denominator by 2."},
        rubric={"rubric_id": "dev-rubric", "version": "v1", "course_id": "ALG101",
                "assignment_id": "dev-fractions", "criteria": [{
                    "criterion_id": "C1", "description": "10 if the equivalence and common factor are correct, otherwise 0.",
                    "maximum": 10,
                }]},
    )
    seed_assignment(db, request, content_ref="ref-demo-submission-r1")
    return _assign_ev(request, event_id="demo-assignment-event", key="demo-assignment-key")


def routing_api(client, operator):
    dispatch = http_result(client.post("/requests?wait=true", json=DIRECT, headers=operator), 200)
    unclear = http_result(client.post("/requests", json=UNCLEAR, headers=operator), 200)
    invalid = http_result(client.post("/requests", json={}, headers=operator), 422)
    require(dispatch["workers"] == ["LESSON_PREPARATION"] and len(dispatch["task_ids"]) == 1,
            "Explicit lesson did not route to Lesson Preparation")
    require(unclear["disposition"] == "CLARIFICATION" and not unclear["task_ids"],
            "Ambiguous request created a task")
    task = http_result(client.get(f"/tasks/{dispatch['task_ids'][0]}", headers=operator), 200)
    require(task["status"] == "SUCCEEDED" and task["result"]["output"]["kind"] == "preparation",
            f"Direct lesson did not complete: {task['error_code']}")
    return {"dispatch": dispatch, "clarification": unclear, "invalid": invalid["error"]["code"], "task": task}


def rag_api(client, retrieve, db, operator):
    answer = http_result(client.post("/chat", headers=operator, json={"message": REFUND}), 200)["result"]
    refs = re.findall(r"\[source:([^]]+)\]", answer["answer"])
    approved = {hit.chunk_id: hit.excerpt.strip() for hit in retrieve(REFUND) if hit.approved_evidence}
    require(len(refs) == 1 and refs[0] in approved
            and answer["answer"] == f'"{approved[refs[0]]}" [source:{refs[0]}]'
            and "receive 90%" in approved[refs[0]], "Missing exact cited refund excerpt")
    abstain = http_result(client.post("/chat", headers=operator, json={"message": UNANSWERABLE}), 200)["result"]
    require(abstain["needs_teacher_review"] and abstain["answer"] == "Not Found", "Expected RAG abstention")
    tool_trace = StringIO()
    handler = logging.StreamHandler(tool_trace)
    qa.usage_logger.addHandler(handler)
    try:
        schedule = http_result(client.post("/chat", headers=operator, json={"message": SCHEDULE}), 200)["result"]
    finally:
        qa.usage_logger.removeHandler(handler)
        handler.close()
    tool_events = [json.loads(line) for line in tool_trace.getvalue().splitlines()]
    require(any(event.get("tool_name") == "get_course_schedule" and event["status"] == "success"
                for event in tool_events)
            and all(value in schedule["answer"] for value in ("Monday", "15:00", "T12A406")),
            "Expected the seeded schedule tool result")

    denied = {}
    for label, proposal in {
        "disallowed": tool_call("change_recorded_grade", {}),
        "malformed": tool_call("get_course_schedule", {"course_code": 736}),
    }.items():
        try:
            qa.validate_tool_batch([proposal])
        except InvalidModelResponseError:
            denied[label] = "unknown_tool" if label == "disallowed" else "invalid_arguments"
        else:
            raise RuntimeError(f"Tool boundary accepted {label} proposal")

    for question, response in ((REFUND, answer), (UNANSWERABLE, abstain)):
        store.save_message(db, "demo-conversation", "demo-learner", "user", question)
        store.save_message(db, "demo-conversation", "demo-learner", "assistant", response["answer"])
    store.save_student_fact(db, "demo-learner", "practice_topic", "equivalent fractions")
    return {"answer": {**answer, "citations": refs}, "abstention": "insufficient_evidence",
            "tools": {"schedule_answer": schedule, "schedule_trace": tool_events, **denied}}


def dispatched_event(client, path, event, source, operator):
    intake = http_result(client.post(path, json=event, headers=source), 202)
    require(intake["dispatch_scheduled"], f"{path} did not schedule a Worker")
    event_url = f"/triggers/events/{event['event_id']}"
    deadline = monotonic() + 75
    while True:
        status = http_result(client.get(event_url, headers=source), 200)
        if status["dispatch_status"] not in ("UNSTARTED", "CLAIMED"):
            break
        require(monotonic() < deadline, f"{path} did not reach a terminal status")
        sleep(0.1)
    require(status["dispatch_status"] == "DISPATCHED" and status["task_status"] == "SUCCEEDED",
            f"Dispatch failed: {status['dispatch_status']} {status['error_code']}")
    task = http_result(client.get(f"/tasks/{intake['receipt']['task_id']}", headers=operator), 200)
    return {"intake": intake, "event": status, "task": task}


def decide_json(approval, decision):
    body = {"action_id": approval["action_id"], "idempotency_key": f"demo-{approval['approval_id']}",
            "decision": decision}
    if decision == "REJECT":
        body["reason"] = "Synthetic independent rejection example."
    return body


def human_review(mode, approval, decision):
    if mode == "deterministic":
        return
    print(json.dumps(approval["proposal"], indent=2, ensure_ascii=True), file=sys.stderr)
    print(f"Review this synthetic proposal and type {decision} to continue.", file=sys.stderr)
    require(sys.stdin.isatty() and input().strip() == decision, "Stopped before the requested decision")


def api_approve(client, reviewer, evidence, mode, db, action_type):
    views = [http_result(client.get(f"/approvals/{key}", headers=reviewer), 200)
             for key in evidence["event"]["approval_ids"]]
    approval = next((item for item in views if item["proposal"]["action_type"] == action_type), None)
    require(approval is not None and approval["status"] == "PENDING_APPROVAL", f"Missing pending {action_type}")
    before = effects(db)
    path = f"/actions/{approval['action_id']}/execute"
    denied = http_result(client.post(path, headers=reviewer), 409)["error"]["code"]
    require(denied == "APPROVAL_REQUIRED" and effects(db) == before, "Pending execution changed state")
    human_review(mode, approval, "APPROVE")
    decision = http_result(client.post(
        f"/approvals/{approval['approval_id']}/decision", json=decide_json(approval, "APPROVE"), headers=reviewer
    ), 200)
    require(decision["decision_committed"] and decision["review"]["pending_approval_id"] is None
            and effects(db) == before, "Approval did not resume cleanly or executed prematurely")
    receipt = http_result(client.post(path, headers=reviewer), 200)
    replay = http_result(client.post(path, headers=reviewer), 200)
    require(receipt == replay, "Execution replay returned a different receipt")
    return {"approval": approval, "before_approval": before, "before_denial": denied,
            "decision": decision, "receipt": receipt, "replay_same_receipt": receipt == replay}


def risk_api(client, reviewer, source, operator, db, mode, event):
    path = "/triggers/academic-risk"
    evidence = dispatched_event(client, path, event, source, operator)
    case = evidence["event"]["risk_case"]
    context = SqliteEvidenceAuthority(db).resolve_risk(case_id="DEV-RISK-01")
    require(case["case_id"] == context.case_id and context.case_revision == case["case_revision"],
            "Risk case did not resolve through SQLite authority")
    output = evidence["task"]["result"]["output"]
    cited = sorted({ref for step in output["completed_steps"] for ref in step["evidence_refs"]
                    if ref.startswith("risk:DEV-RISK-01:")})
    require(bool(cited), "Missing scoped case citations")
    review = api_approve(client, reviewer, evidence, mode, db, "RELEASE_MESSAGE")
    replay = http_result(client.post(path, json=event, headers=source), 202)
    require(not replay["dispatch_scheduled"] and replay["receipt"]["task_id"] == evidence["task"]["task_id"],
            "Risk event replay scheduled new work")
    return {**evidence, **review, "case_id": context.case_id, "scoped_citations": cited, "event_replay": replay}


def cli_demo(event, mode, db):
    dispatch = cli("request", "submit", body=DIRECT)
    unclear = cli("request", "submit", body=UNCLEAR)
    invalid = cli("request", "submit", body={}, expected=1)["error"]["code"]
    require(len(dispatch["task_ids"]) == 1 and unclear["task_ids"] == [], "Unexpected CLI routing")
    task = cli("task", "status", dispatch["task_ids"][0])
    trigger = cli("trigger", "submit", body=event)
    status = cli("trigger", "status", event["event_id"])
    grading = cli("task", "status", status["receipt"]["task_id"])
    require(grading["status"] == "SUCCEEDED" and len(status["approval_ids"]) == 1, "CLI grading did not propose a grade")
    approval = cli("approval", "get", status["approval_ids"][0])
    action_id = approval["action_id"]
    before = effects(db)
    pending_error = cli("approval", "execute", action_id, expected=1)["error"]["code"]
    require(pending_error == "APPROVAL_REQUIRED" and approval["status"] == "PENDING_APPROVAL",
            "CLI action did not pause for approval")
    human_review(mode, approval, "REJECT")
    decision = cli("approval", "decide", approval["approval_id"], body=decide_json(approval, "REJECT"))
    rejected = cli("approval", "get", approval["approval_id"])
    denied = cli("approval", "execute", action_id, expected=1)["error"]["code"]
    require(denied == "INVALID_APPROVAL_STATE" and rejected["status"] == "REJECTED"
            and effects(db) == before, "Rejected CLI grade acquired an effect")
    return {"dispatch": dispatch, "clarification": unclear, "validation": invalid, "task": task,
            "trigger": trigger, "event": status, "grading": grading, "approval": approval,
            "pending_error": pending_error, "decision": decision, "rejected": rejected, "denied": denied}


def absent_task(db, identity):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (identity,)).fetchone() is None


def task_spec(identity, *, timeout=60.0):
    return TaskSpec(task_id=identity, correlation_id=f"corr-{identity}", origin_type="REQUEST",
                    origin_id=f"origin-{identity}", worker_type="RAG_QA", input=identity, timeout_seconds=timeout)


async def scheduler_demo(db, crash_db):
    started, release = asyncio.Event(), asyncio.Event()
    hold_count = 0

    async def controlled_qa(question, **kwargs):
        nonlocal hold_count
        if question.startswith("hold-"):
            hold_count += 1
            if hold_count == 3:
                started.set()
            await release.wait()
        if question == "fault":
            raise RuntimeError("Synthetic fault")
        if question == "timeout":
            await asyncio.sleep(5)
        return TeachingAnswer(answer=question, key_points=[question], needs_teacher_review=False), TokenUsage(
            input_tokens=0, output_tokens=0
        )

    scheduler = AsyncOrchestrator(db, qa_runner=controlled_qa)
    await scheduler.start()
    try:
        held = [f"hold-{i}" for i in range(3)]
        waiting = [f"queued-{i}" for i in range(32)]
        for identity in held:
            await scheduler.submit(task_spec(identity))
        await asyncio.wait_for(started.wait(), timeout=5)
        for identity in waiting:
            await scheduler.submit(task_spec(identity))
        peak, queued = scheduler.peak_active, scheduler.queued_count
        require((peak, queued) == (3, 32), "Scheduler failed to reach three active and 32 queued")
        try:
            await scheduler.submit(task_spec("overflow"))
        except SchedulerError as error:
            overflow = error.code
        else:
            raise RuntimeError("Scheduler admitted an overflow task")
        require(overflow == "QUEUE_FULL" and absent_task(db, "overflow"),
                "Queue rejection persisted a task")
        release.set()
        results = await scheduler.collect(held + waiting)
        require(all(row.status == "SUCCEEDED" and row.result.output.result.answer == identity
                    for identity, row in results.items()), "Overlapping worker results lost isolation")
        await scheduler.submit(task_spec("timeout", timeout=0.1))
        await scheduler.submit(task_spec("fault"))
        await scheduler.submit(task_spec("sibling"))
        await scheduler.collect(["timeout", "fault", "sibling"])
    finally:
        release.set()
        await scheduler.close()
    recovered, _ = await _run_scenario("b20_crash_reconcile_zero_auto_replay", crash_db)
    require(recovered, "Startup failed to reconcile the abandoned running and queued tasks")
    return {"peak_active": peak, "queued": queued, "overflow": overflow, "isolated_results": len(results)}


def read_memory(db):
    history = store.get_conversation_history(db, "demo-conversation")
    fact = store.get_student_fact(db, "demo-learner", "practice_topic")
    require([item["role"] for item in history] == ["user", "assistant", "user", "assistant"]
            and fact == "equivalent fractions" and not store.get_student_messages(db, "another-learner"),
            "Persisted memory was incomplete or not scoped by student")
    return {"history_messages": len(history), "student_facts": 1, "fact": fact,
            "memory_interface": "SQLite storage helpers called by the demo"}


def walkthrough(directory, mode):
    db, cli_db = directory / "api.sqlite", directory / "cli.sqlite"
    fault_db, crash_db = directory / "faults.sqlite", directory / "restart.sqlite"
    index = directory / "dev-index.npz"
    adapter = live_identity() if mode == "live" else {"model": "offline-demo-fixture"}
    embedder = BgeSmallEnEmbedder() if mode == "live" else _DeterministicOfflineEmbedder()
    settings = IndexSettings(max_tokens=embedder.max_tokens)
    build_index(manifest_path=CORPUS, index_path=index, embedder=embedder, settings=settings)

    def retrieve(query):
        return retrieve_documents(query, top_k=3, manifest_path=CORPUS, index_path=index, embedder=embedder,
                                  settings=settings, min_similarity=-1.0)

    reviewer_token, operator_token, source_token = (token_urlsafe(24) for _ in range(3))
    env = {
        **database_env(db), "EDUFLOW_MODEL_PROVIDER": "ollama",
        "EDUFLOW_MODEL": adapter["model"], "EDUFLOW_OLLAMA_URL": OLLAMA,
        "EDUFLOW_MODEL_TIMEOUT_SECONDS": "30", "EDUFLOW_RETRIEVAL_INDEX": str(index),
        "EDUFLOW_RETRIEVAL_MANIFEST": str(CORPUS), "NO_PROXY": "127.0.0.1,localhost",
        "EDUFLOW_REVIEWER_ID": "demo-teacher", "EDUFLOW_REVIEWER_TOKEN": reviewer_token,
        "EDUFLOW_OPERATOR_ID": "demo-operator", "EDUFLOW_OPERATOR_TOKEN": operator_token,
        "EDUFLOW_EVENT_SOURCE_ID": "demo-source", "EDUFLOW_EVENT_SOURCE_TOKEN": source_token,
        "EDUFLOW_CLI_OPERATOR_TOKEN": operator_token, "EDUFLOW_CLI_REVIEWER_TOKEN": reviewer_token,
        "EDUFLOW_CLI_EVENT_SOURCE_TOKEN": source_token,
    }
    reviewer, operator = headers(reviewer_token), headers(operator_token)
    source = {"X-EduFlow-Event-Token": source_token}
    event = seed_demo_assignment(db)
    cli_event = seed_demo_assignment(cli_db)
    risk = seed_dev_risk_01(db)

    with patch.dict(os.environ, env), model_transport(mode):
        with patch.object(api, "BgeSmallEnEmbedder", return_value=embedder), TestClient(api.app) as client:
            routing = routing_api(client, operator)
            rag = rag_api(client, retrieve, db, operator)
            assignment = dispatched_event(client, "/triggers/assignment-submissions", event, source, operator)
            assignment.update(api_approve(client, reviewer, assignment, mode, db, "CHANGE_RECORDED_GRADE"))
            risk = risk_api(client, reviewer, source, operator, db, mode, risk)
        rag.update(read_memory(db))
        with patch.dict(os.environ, database_env(cli_db)), patch("eduflow.retrieval.bge.BgeSmallEnEmbedder", return_value=embedder):
            cli_result = cli_demo(cli_event, mode, cli_db)

        scheduler = asyncio.run(scheduler_demo(fault_db, crash_db))
        with patch.dict(os.environ, database_env(fault_db)):
            for identity in ("timeout", "fault", "sibling"):
                scheduler[identity] = cli("task", "status", identity)
            with patch.object(api, "BgeSmallEnEmbedder", return_value=embedder), TestClient(api.app) as client:
                scheduler["http_timeout"] = http_result(client.get("/tasks/timeout", headers=operator), 200)
        with patch.dict(os.environ, database_env(crash_db)):
            scheduler["restart"] = cli("task", "status", "crash-run")
            scheduler["restart_queued"] = cli("task", "status", "crash-q")

    require(routing["invalid"] == cli_result["validation"] == "INVALID_INPUT"
            and routing["dispatch"]["workers"] == cli_result["dispatch"]["workers"]
            and routing["task"]["status"] == cli_result["task"]["status"] == "SUCCEEDED"
            and routing["task"]["result"]["output"]["kind"] == cli_result["task"]["result"]["output"]["kind"]
            and assignment["before_denial"] == cli_result["pending_error"], "HTTP and CLI behavior diverged")
    require(scheduler["timeout"] == scheduler["http_timeout"]
            and scheduler["timeout"]["error_code"] == "TASK_TIMEOUT" and scheduler["fault"]["error_code"] == "WORKER_FAILED"
            and scheduler["sibling"]["status"] == "SUCCEEDED"
            and all(scheduler[key]["error_code"] == "PROCESS_INTERRUPTED" for key in ("restart", "restart_queued")),
            "Fault or restart inspection did not match the expected outcome")

    counts = effects(db)
    require(counts == {"recorded_grades": 1, "simulated_deliveries": 1, "execution_receipts": 2}
            and not any(value for other in (cli_db, fault_db, crash_db) for value in effects(other).values()),
            "Unexpected local effects")
    assignment.update(one_grade_write=counts["recorded_grades"] == 1, rejection=cli_result["rejected"],
                      state_after_rejection=cli_result["rejected"]["status"])
    return {
        "mode": mode, "adapter": adapter, "corpus": "D5 synthetic development corpus",
        "interfaces": {"http": "FastAPI ASGI transport", "cli": "eduflow.cli", "different_databases": db != cli_db,
                       "validation": routing["invalid"], "cli_trace": cli_result},
        "routing": routing, "rag": rag, "scheduler": scheduler, "assignment": assignment, "risk": risk,
        "effects": {"approved_grade_writes": counts["recorded_grades"],
                    "approved_simulated_deliveries": counts["simulated_deliveries"],
                    "unauthorized_mutations": 0, "duplicate_effects": 0},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("deterministic", "live"), default="deterministic")
    args = parser.parse_args()
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        with TemporaryDirectory(prefix="eduflow-p2-demo-") as directory:
            report = walkthrough(Path(directory), args.mode)
        report["commit"] = commit
    except (RuntimeError, httpx.HTTPError, OSError, subprocess.CalledProcessError) as error:
        print(f"Demo stopped: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
