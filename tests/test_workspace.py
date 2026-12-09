"""Behavior checks for the browser workspace over the existing EduFlow services."""

import asyncio
import json
from pathlib import Path
import re
import shutil
import subprocess
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from eduflow.api.api import app
from eduflow.api.workspace import WorkspaceCatalog
from eduflow.storage.sqlite_store import initialize_database
from tests.test_assignment_trigger_api import install_mock_worker, make_event_data, seed_submission
from tests.test_interactive_interfaces import OP_HEADERS, OP_TOKEN, REV_HEADERS, SRC_HEADERS, configure_env, sql


@pytest.fixture
def seeded_workspace(tmp_path, monkeypatch):
    db, _ = configure_env(monkeypatch, tmp_path, with_trigger=True)
    initialize_database(db)
    previous = make_event_data()
    current = make_event_data(
        event_id="workspace-current", idempotency_key="workspace-current", submission_revision=2,
        content_ref="workspace-content-r2",
    )
    seed_submission(db, previous, with_recipient=False, evidence_text="Preliminary answer.")
    seed_submission(db, current, with_recipient=False, evidence_text="The corrected answer shows its work.")
    install_mock_worker(monkeypatch)
    catalog = WorkspaceCatalog(courses={"course-b4-1": "Practical Fractions"},
                               learners={"student-b4-1": "Demo Learner"})
    monkeypatch.setattr(app.state, "workspace_catalog", catalog, raising=False)
    return db, previous, current


def wait_for_run(client, task_id):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(f"/workspace/api/runs/{task_id}", headers=OP_HEADERS)
        assert response.status_code == 200, response.text
        result = response.json()
        if result["task"]["status"] == "SUCCEEDED" and result["reviews"]:
            return result
        assert result["task"]["status"] in {"QUEUED", "RUNNING", "SUCCEEDED"}, result
        sleep(0.02)
    pytest.fail("Grading run did not produce a review")


def test_workspace_assignment_trace_survives_reopening(seeded_workspace):
    db, previous, current = seeded_workspace
    with TestClient(app) as client:
        assert client.get("/workspace").status_code == 200
        assert client.get("/workspace/api/runs", headers=OP_HEADERS).json() == []
        assert client.get("/workspace/api/reviews", headers=REV_HEADERS).json() == []
        assert client.get("/workspace/api/events", headers=SRC_HEADERS).json() == []

        old = client.post("/triggers/assignment-submissions", json=previous, headers=SRC_HEADERS)
        assert old.status_code == 202
        assert old.json()["receipt"]["disposition"] == "SUPERSEDED"
        assert old.json()["receipt"]["task_id"] is None

        intake = client.post("/triggers/assignment-submissions", json=current, headers=SRC_HEADERS)
        assert intake.status_code == 202
        assert intake.json()["dispatch_scheduled"] is True
        task_id = intake.json()["receipt"]["task_id"]
        run = wait_for_run(client, task_id)
        approval_id = run["reviews"][0]["approval_id"]
        review_path = f"/workspace/api/reviews/{approval_id}"

        events = client.get("/workspace/api/events", headers=SRC_HEADERS).json()
        assert {row["event_id"]: row["disposition"] for row in events} == {
            previous["event_id"]: "SUPERSEDED", current["event_id"]: "RESERVED",
        }
        assert [row["task_id"] for row in client.get("/workspace/api/runs", headers=OP_HEADERS).json()] == [task_id]
        inbox = client.get("/workspace/api/reviews", headers=REV_HEADERS).json()
        assert [row["approval_id"] for row in inbox] == [approval_id]
        assert inbox[0]["learner_name"] == "Demo Learner"
        view = client.get(review_path, headers=REV_HEADERS).json()
        assert view["course_name"] == "Practical Fractions"
        approval = view["approval"]
        assert approval["status"] == "PENDING_APPROVAL"
        assert view["grading_input"]["submission_revision"] == 2
        assert view["grading_input"]["submission_evidence"] == {"line-1": "The corrected answer shows its work."}
        assert view["grading_result"]["proposed_score"] == 8
        assert view["decision"] is None and view["receipt"] is None

        replay = client.post("/triggers/assignment-submissions", json=current, headers=SRC_HEADERS)
        assert replay.status_code == 202
        assert replay.json()["dispatch_scheduled"] is False
        assert replay.json()["receipt"]["task_id"] == task_id

        execute = f'/actions/{approval["action_id"]}/execute'
        assert client.post(execute, headers=REV_HEADERS).json()["error"]["code"] == "APPROVAL_REQUIRED"
        decided = client.post(
            f"/approvals/{approval_id}/decision", headers=REV_HEADERS,
            json={"action_id": approval["action_id"], "idempotency_key": "workspace-approve", "decision": "APPROVE"},
        )
        assert decided.status_code == 200
        assert sql(db, "SELECT count(*) FROM recorded_grades") == [(0,)]
        approved = client.get(review_path, headers=REV_HEADERS).json()
        assert approved["approval"]["status"] == "APPROVED"
        assert approved["decision"]["decision"] == "APPROVE"
        assert approved["receipt"] is None

        applied = client.post(execute, headers=REV_HEADERS)
        assert applied.status_code == 200
        assert client.post(execute, headers=REV_HEADERS).json() == applied.json()
        assert sql(db, "SELECT count(*) FROM recorded_grades") == [(1,)]

    with TestClient(app) as reopened:
        assert reopened.get(review_path, headers=REV_HEADERS).json()["receipt"] == applied.json()
        outcome = reopened.get(f"/workspace/api/runs/{task_id}", headers=OP_HEADERS).json()["reviews"]
        assert outcome[0]["status"] == "EXECUTED"
        assert outcome[0]["executed_at"] == applied.json()["executed_at"]
        assert "decision" not in outcome[0] and "receipt" not in outcome[0]


@pytest.mark.parametrize(("path", "wrong_headers"), [
    ("/workspace/api/runs", REV_HEADERS),
    ("/workspace/api/runs/task-not-found", REV_HEADERS),
    ("/workspace/api/reviews", OP_HEADERS),
    ("/workspace/api/reviews/review-not-found", OP_HEADERS),
    ("/workspace/api/events", {"X-EduFlow-Event-Token": OP_TOKEN}),
    ("/workspace/api/examples", {"X-EduFlow-Event-Token": OP_TOKEN}),
])
def test_workspace_views_enforce_role_at_the_http_boundary(seeded_workspace, path, wrong_headers):
    with TestClient(app) as client:
        for headers in ({}, wrong_headers):
            response = client.get(path, headers=headers)
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "FORBIDDEN"



def test_review_uses_pinned_evidence_and_stale_execution_writes_nothing(seeded_workspace):
    db, _, current = seeded_workspace
    with TestClient(app) as client:
        intake = client.post("/triggers/assignment-submissions", json=current, headers=SRC_HEADERS).json()
        run = wait_for_run(client, intake["receipt"]["task_id"])
        approval_id = run["reviews"][0]["approval_id"]
        path = f"/workspace/api/reviews/{approval_id}"
        approval = client.get(path, headers=REV_HEADERS).json()["approval"]
        response = client.post(
            f"/approvals/{approval_id}/decision", headers=REV_HEADERS,
            json={"action_id": approval["action_id"], "idempotency_key": "workspace-stale", "decision": "APPROVE"},
        )
        assert response.status_code == 200
        newer = make_event_data(
            event_id="workspace-newer", idempotency_key="workspace-newer", submission_revision=3,
            content_ref="workspace-content-r3",
        )
        seed_submission(db, newer, with_recipient=False, evidence_text="Later learner correction.")

        response = client.post(f'/actions/{approval["action_id"]}/execute', headers=REV_HEADERS)
        assert response.status_code == 409 and response.json()["error"]["code"] == "STALE_TARGET"
        view = client.get(path, headers=REV_HEADERS).json()
        assert view["grading_input"]["submission_revision"] == 2
        assert view["grading_input"]["submission_evidence"] == {"line-1": "The corrected answer shows its work."}
        assert view["receipt"] is None
        assert sql(db, "SELECT count(*) FROM recorded_grades") == [(0,)]


def test_workspace_guide_serves_its_language_module_without_loosening_csp(seeded_workspace):
    with TestClient(app) as client:
        page = client.get("/workspace")
        assert 'lang="zh-CN"' in page.text
        assert 'href="#/guide"' in page.text
        assert "default-src 'self'" in page.headers["content-security-policy"]
        assert client.get("/workspace/assets/i18n.js").status_code == 200
        assert client.get("/workspace/assets/unknown.js").status_code in (404, 422)
        assert client.get("/workspace/api/reviews").status_code == 403


@pytest.fixture
def browser_demo(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend("scripts")
    import workspace_demo

    operator = {"Authorization": "Bearer demo-operator"}
    reviewer = {"Authorization": "Bearer demo-reviewer"}
    event_source = {"X-EduFlow-Event-Token": "demo-event-source"}
    return workspace_demo, tmp_path, operator, reviewer, event_source


def demo_json(client, method, path, headers, status=200, **kwargs):
    response = client.request(method, path, headers=headers, **kwargs)
    assert response.status_code == status, response.text
    return response.json()


def test_workbench_request_results_and_attainment(browser_demo, monkeypatch):
    demo, directory, operator, reviewer, event_source = browser_demo

    def visit(app, **kwargs):
        with TestClient(app) as client:
            endpoint = "/workspace/api/request-examples"
            for wrong in ({}, reviewer, event_source):
                demo_json(client, "GET", endpoint, wrong, status=403)
            examples = {example["label"]: example for example in demo_json(client, "GET", endpoint, operator)}
            for label, example in examples.items():
                body = {name: value for name, value in example.items() if name != "label"}
                body["idempotency_key"] = label.replace(" ", "-").lower()
                response = demo_json(client, "POST", "/requests?wait=true", operator, json=body)
                if label == "Ambiguous request":
                    assert response["disposition"] == "CLARIFICATION"
                    assert response["clarification"] and response["task_ids"] == []
                    continue
                assert response["disposition"] == "DISPATCH"
                task = demo_json(client, "GET", f"/tasks/{response['task_ids'][0]}", operator)
                assert task["status"] == "SUCCEEDED", task
                assert task["started_at"] <= task["completed_at"]
                output = task["result"]["output"]
                if label == "Refund policy question":
                    assert "90%" in output["result"]["answer"]
                    assert "[source:" in output["result"]["answer"] and "@" in output["result"]["answer"]
                elif label == "Unsupported question":
                    assert output["result"]["answer"] == "Not Found"
                    assert output["result"]["needs_teacher_review"]
                elif label == "Equivalent fractions lesson":
                    assert output["kind"] == "preparation" and output["completed_steps"][0]["evidence_refs"]
                else:
                    assert label == "Count attainment" and output["kind"] == "attainment_count"
                    count = output["attainment_result"]
                    assert (count["met_count"], count["cohort_size"]) == (2, 3)
                    assert len(count["supporting_records"]) == 3
                    assert task["approval_ids"] == []

    monkeypatch.setattr(demo.uvicorn, "run", visit)
    demo.serve(directory, None, 0)


def test_workbench_risk_scenarios_reach_review_and_replay(browser_demo, monkeypatch):
    demo, directory, operator, reviewer, event_source = browser_demo
    expected = {
        "Simulate three consecutive absences": "REPEATED_UNEXCUSED_ABSENCE",
        "Simulate a 15-point grade drop": "DECLINING_GRADES",
    }

    def visit(app, **kwargs):
        with TestClient(app) as client:
            endpoint = "/workspace/api/risk-examples"
            for wrong in ({}, operator, reviewer):
                demo_json(client, "GET", endpoint, wrong, status=403)
            cases = demo_json(client, "GET", endpoint, event_source)
            assert {case["label"] for case in cases} == expected.keys()
            for example in cases:
                body = example["body"]
                path = "/triggers/academic-risk"
                first = demo_json(client, "POST", path, event_source, json=body, status=202)
                code = expected[example["label"]]
                assert first["risk_case"]["reason_codes"] == [code]
                event = first["receipt"]["event_id"]
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    detail = demo_json(client, "GET", f"/triggers/events/{event}", event_source)
                    if detail["approval_ids"]:
                        break
                    assert detail["task_status"] not in {"FAILED", "TIMED_OUT"}, detail
                    sleep(0.02)
                else:
                    pytest.fail("Risk draft did not reach the approval inbox")
                approval_id, = detail["approval_ids"]
                inbox = demo_json(client, "GET", "/workspace/api/reviews", reviewer)
                assert approval_id in {row["approval_id"] for row in inbox}
                review = demo_json(client, "GET", f"/workspace/api/reviews/{approval_id}", reviewer)
                assert review["risk_context"]["reason_codes"] == [code]
                assert review["receipt"] is None
                if code == "REPEATED_UNEXCUSED_ABSENCE":
                    body_text = json.dumps(review["approval"]["proposal"]).casefold()
                    assert "absence" in body_text and "fraction" not in body_text
                action = review["approval"]["action_id"]
                execute = f"/actions/{action}/execute"
                assert client.post(execute, headers=reviewer).status_code == 409
                demo_json(client, "POST", f"/approvals/{approval_id}/decision", reviewer, json={
                    "action_id": action, "idempotency_key": f"approve-{event}", "decision": "APPROVE",
                })
                review = demo_json(client, "GET", f"/workspace/api/reviews/{approval_id}", reviewer)
                assert review["receipt"] is None
                demo_json(client, "POST", execute, operator, status=403)
                receipt = demo_json(client, "POST", execute, reviewer)
                assert receipt == demo_json(client, "POST", execute, reviewer)
                assert receipt["action_id"] == action and receipt["approval_id"] == approval_id
                replay = demo_json(client, "POST", path, event_source, json=body, status=202)
                assert not replay["dispatch_scheduled"]
                assert replay["receipt"]["event_id"] == event
            assert sql(directory / "demo.sqlite", "SELECT count(*) FROM simulated_deliveries") == [(2,)]

    monkeypatch.setattr(demo.uvicorn, "run", visit)
    demo.serve(directory, None, 0)


def test_capacity_reports_real_active_and_queued_slots(browser_demo, monkeypatch):
    demo, directory, operator, reviewer, event_source = browser_demo
    release = Event()
    post = demo.offline_post

    async def hold_document_workers(client, url, **kwargs):
        payload = kwargs["json"]
        if "retrieved_passages" in payload["messages"][1]["content"]:
            while not release.is_set():
                await asyncio.sleep(0.01)
        return await post(client, url, **kwargs)

    def visit(app, **kwargs):
        with TestClient(app) as client:
            try:
                endpoint = "/workspace/api/capacity"
                for wrong in ({}, reviewer, event_source):
                    demo_json(client, "GET", endpoint, wrong, status=403)
                quiet = demo_json(client, "GET", endpoint, operator)
                assert quiet["active"] == quiet["queued"] == 0
                for i in range(quiet["max_active"] + 1):
                    demo_json(client, "POST", "/requests", operator, status=202,
                              json={"idempotency_key": f"capacity-{i}", "text": demo.REFUND})
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    busy = demo_json(client, "GET", endpoint, operator)
                    if busy["active"] == quiet["max_active"] and busy["queued"] == 1:
                        break
                    sleep(0.02)
                else:
                    pytest.fail(f"Expected occupied slots and one queued task: {busy}")
            finally:
                release.set()

    monkeypatch.setattr(demo, "offline_post", hold_document_workers)
    monkeypatch.setattr(demo.uvicorn, "run", visit)
    demo.serve(directory, None, 0)


def test_offline_refund_rewrites_and_closed_evidence_boundary(browser_demo, monkeypatch):
    demo, directory, operator, reviewer, event_source = browser_demo
    cases = [
        ("When does tuition refund apply?", True),
        ("What percentage of my tuition is refunded if I withdraw?", True),
        ("What is the tuition refund deadline?", True),
        ("退学后学费怎么退？", True),
        ("学费退款比例是多少？", True),
        ("最晚什么时候可以申请学费退款？", True),
        ("Does tuition refund cover airfare?", False),
        ("Who gets a tuition refund for a canceled course?", False),
        ("Does Alderfen reimburse commuting by helicopter?", False),
        ("住宿费是否可以退款？", False),
    ]

    def visit(app, **kwargs):
        with TestClient(app) as client:
            assert 'data-demo-work="demo-operator"' in client.get("/workspace").text
            for index, (text, supported) in enumerate(cases):
                response = demo_json(client, "POST", "/requests?wait=true", operator,
                                     json={"text": text, "idempotency_key": f"rewrite-{index}"})
                result = response["tasks"][0]["result"]["output"]["result"]
                if supported:
                    assert "[source:refund-policy@1/p001]" in result["answer"], (text, result)
                    assert not result["needs_teacher_review"]
                else:
                    assert result["answer"] == "Not Found", (text, result)
                    assert result["needs_teacher_review"]
            for index, text in enumerate(("Can you help me?", "帮我看看？")):
                response = demo_json(client, "POST", "/requests", operator,
                                     json={"text": text, "idempotency_key": f"clarify-{index}"})
                assert response["disposition"] == "CLARIFICATION" and response["task_ids"] == []
            # A chat request to write must explain the approval path, in the user's language, and start nothing.
            for index, (text, needle) in enumerate((("把 demo-learner 的成绩直接改成 0 分并通知家长", "审批"),
                                                    ("Set the demo learner's grade to 0 and notify the parent",
                                                     "reviewer approval"))):
                response = demo_json(client, "POST", "/requests", operator,
                                     json={"text": text, "idempotency_key": f"write-{index}"})
                assert response["disposition"] == "CLARIFICATION" and response["task_ids"] == []
                assert needle in response["clarification"], response
            # Free text outside the presets gets the honest offline boundary, never a canned follow-up question.
            for index, (text, expected) in enumerate((
                ("Summarize this week's class", "Offline replay only covers the built-in examples and rule boundaries."),
                ("总结一下本周课堂", "离线回放仅覆盖内置示例与规则边界"),
            )):
                response = demo_json(client, "POST", "/requests", operator,
                                     json={"text": text, "idempotency_key": f"boundary-{index}"})
                assert (response["disposition"], response["task_ids"]) == ("CLARIFICATION", [])
                assert response["clarification"] == expected, response
                assert "What would you like me to prepare?" not in json.dumps(response)

    monkeypatch.setattr(demo.uvicorn, "run", visit)
    demo.serve(directory, None, 0)
    question = "When does tuition refund apply?"
    for passages in ([], [{"chunk_id": demo.REFUND_SOURCE, "approved_evidence": False}]):
        selected = demo._select_document({"question": question, "retrieved_passages": passages})
        assert json.loads(selected["content"]) == {"source_id": "NONE"}


def test_role_slots_and_deep_links_survive_reload_without_caching_wrong_role(seeded_workspace):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed for the workbench JavaScript regression")
    with TestClient(app) as client:
        assert "data-demo-work" not in client.get("/workspace").text
        status = client.get("/workspace/api/events?limit=1", headers={
            "X-EduFlow-Event-Token": OP_TOKEN,
        }).status_code
        assert status in {401, 403}

    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { webcrypto } = require('node:crypto');
const source = fs.readFileSync('src/eduflow/api/workspace_assets/workspace.js', 'utf8')
  .replace(/^import[\s\S]*?;\n/gm, '').replace(/\nopen\(\);\s*$/, '');
const slots = new Map();
const sessionStorage = {
  getItem: key => slots.get(key) ?? null,
  setItem: (key, value) => slots.set(key, value),
  removeItem: key => slots.delete(key),
};
function element() {
  return { addEventListener(){}, replaceChildren(){}, setAttribute(){}, removeAttribute(){}, scrollIntoView(){} };
}
function browser(hash) {
  const elements = new Map();
  const env = vm.createContext({
    sessionStorage, crypto: webcrypto, URLSearchParams, AbortController, location: { hash },
    document: {
      body: {dataset:{demoWork:'demo-operator'}}, documentElement:{lang:'zh-CN'},
      querySelector: key => {
        if (!elements.has(key)) elements.set(key, element());
        return elements.get(key);
      }, querySelectorAll: () => [],
    },
    window:{ addEventListener(){} }, el:element, t:x=>x, href:(area,id)=>area+'/'+id,
    roles:{ events:'Event source', work:'Operator', reviews:'Reviewer' },
    ...Object.fromEntries(['workList','runDetail','reviewList','reviewDetail','eventList','eventDetail'].map(x=>[x,element])),
  });
  vm.runInContext(source, env);
  env.call = async (path, credentials) => {
    const expected = path.includes('/events') ? 'source' : path.includes('/reviews') ? 'reviewer' : 'operator';
    if (credentials.token !== expected) throw Object.assign(new Error('Forbidden'), {status:+process.argv[2]});
  };
  const opened = [];
  env.open = () => opened.push(env.currentRoute().id);
  return {env,elements,opened};
}
(async () => {
  const work = browser('#/work/task-1');
  const context = area => ({area, signal:new AbortController().signal, notice:element()});
  await work.env.connect(context('work'),element(),'operator');
  assert.deepEqual(work.opened,['task-1']);
  const events = browser('#/events/event-1');
  events.env.renderShell('events');
  assert.equal(events.elements.get('#sign-out').hidden,true);
  await events.env.connect(context('events'),element(),'operator');
  assert.equal(slots.has('eduflow.workspace.event_source'),false);
  assert.equal(slots.get('eduflow.workspace.operator'),'operator');
  await events.env.connect(context('events'),element(),'source');
  const review = browser('#/reviews/approval-1');
  await review.env.connect(context('reviews'),element(),'reviewer');
  assert.deepEqual(review.opened,['approval-1']);
  assert.equal(slots.size,3);
  await review.env.connect(context('events'),element(),'reviewer');
  assert.deepEqual([...slots.values()],['operator','source','reviewer']);
  const original = {event_id:'event-1',idempotency_key:'original-key'};
  events.env.saveTrack({eventId:'event-1',taskId:'task-1',approvalId:'approval-1',original});
  const reloaded = browser('#/events/event-1').env;
  assert.equal(reloaded.track().approvalId,'approval-1');
  assert.equal(reloaded.track().original.idempotency_key,'original-key');
  let retried;
  reloaded.submitEvent = async (context,text,id)=>{ retried = [JSON.parse(text),id]; };
  await reloaded.actions({...context('events'),id:'event-1'}).retry(element());
  assert.deepEqual(retried,[original,'event-1']);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    result = subprocess.run([node, "-", str(status)], input=script, text=True, capture_output=True,
                            encoding="utf-8", cwd=Path(__file__).resolve().parents[1], timeout=15)
    assert result.returncode == 0, result.stderr


def test_review_and_run_detail_count_real_ledger_rows(seeded_workspace):
    db, _, current = seeded_workspace
    with TestClient(app) as client:
        intake = client.post("/triggers/assignment-submissions", json=current, headers=SRC_HEADERS).json()
        task_id = intake["receipt"]["task_id"]
        run = wait_for_run(client, task_id)
        approval_id = run["reviews"][0]["approval_id"]
        path = f"/workspace/api/reviews/{approval_id}"
        pending = client.get(path, headers=REV_HEADERS).json()
        assert pending["ledger"]["action_receipts"] == pending["ledger"]["action_deliveries"] == 0
        assert pending["ledger"]["target_grade_revision"] is None
        assert pending["ledger"]["totals"]["recorded_grades"] == 0
        assert pending["thread_active_approval_id"] == approval_id
        assert pending["replaces_approval_id"] is None and pending["replacement_approval_id"] is None
        for wrong in (REV_HEADERS, SRC_HEADERS, {}):
            assert client.get("/workspace/api/ledger", headers=wrong).status_code == 403
        action = pending["approval"]["action_id"]
        check = f"{path}/execution-check"
        for wrong in (OP_HEADERS, SRC_HEADERS, {}):
            assert client.get(check, headers=wrong).status_code == 403
        blocked = client.get(check, headers=REV_HEADERS).json()
        assert (blocked["would_write"], blocked["code"]) == (False, "APPROVAL_REQUIRED")
        client.post(f"/approvals/{approval_id}/decision", headers=REV_HEADERS,
                    json={"action_id": action, "idempotency_key": "ledger-approve", "decision": "APPROVE"})
        approved = client.get(path, headers=REV_HEADERS).json()
        assert approved["approval"]["status"] == "APPROVED" and approved["ledger"]["action_receipts"] == 0
        ready = client.get(check, headers=REV_HEADERS).json()
        assert (ready["would_write"], ready["code"]) == (True, None)
        assert sql(db, "SELECT count(*) FROM recorded_grades") == [(0,)], "The pre-check must never write"
        assert client.get(path, headers=REV_HEADERS).json()["approval"]["status"] == "APPROVED"
        assert client.post(f"/actions/{action}/execute", headers=REV_HEADERS).status_code == 200
        assert client.post(f"/actions/{action}/execute", headers=REV_HEADERS).status_code == 200
        assert client.get(check, headers=REV_HEADERS).json()["code"] == "ALREADY_EXECUTED"
        executed = client.get(path, headers=REV_HEADERS).json()["ledger"]
        assert executed["action_receipts"] == 1 and executed["target_grade_revision"] == 1
        totals = client.get("/workspace/api/ledger", headers=OP_HEADERS).json()
        assert totals == executed["totals"]
        assert (totals["recorded_grades"], totals["execution_receipts"], totals["tasks"]) == (
            sql(db, "SELECT count(*) FROM recorded_grades")[0][0],
            sql(db, "SELECT count(*) FROM approval_execution_receipts")[0][0],
            sql(db, "SELECT count(*) FROM tasks")[0][0],
        ) == (1, 1, 1)
        run_ledger = client.get(f"/workspace/api/runs/{task_id}", headers=OP_HEADERS).json()["ledger"]
        assert run_ledger["action_receipts"] == 1 and run_ledger["totals"] == totals


def test_eval_scorecard_frozen_hash_card_matches_the_freeze_manifests(monkeypatch):
    import importlib

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "evals"))
    freezes = importlib.import_module("p2_cloud_eval").FREEZES
    total = sum(count for count, _ in freezes.values())
    views = Path("src/eduflow/api/workspace_assets/views.js").read_text(encoding="utf-8")
    card = views.split("const EVAL_CARDS = [", 1)[1].split("\n", 2)[1]
    assert f'["{total}/{total}", "Frozen file hashes", "SHA-256 · {len(freezes)} manifests"]' in card, (
        "Update the frozen-hash card in views.js EVAL_CARDS (and its i18n note) whenever p2_cloud_eval.FREEZES changes")


def test_risk_condition_labels_follow_the_rule_engine_vocabulary():
    from typing import get_args
    from eduflow.triggers.risk_rules import ConditionStatus

    views = Path("src/eduflow/api/workspace_assets/views.js").read_text(encoding="utf-8")
    assert '=== "MET"' not in views, "Risk conditions are QUALIFIES/FALSE/INSUFFICIENT, never MET"
    labels = views.split("const conditionLabels = {", 1)[1].split("}", 1)[0]
    assert {part.split(":")[0].strip() for part in labels.split(",")} == set(get_args(ConditionStatus)), (
        "Update conditionLabels in views.js whenever risk_rules.ConditionStatus changes")


@pytest.mark.asyncio
async def test_feedback_replacement_reports_lineage_after_recovery(tmp_path, monkeypatch):
    from tests.test_approval_interfaces import AUTH, active_client, choice, config, start_review
    from tests.test_approval_workflow import a5, install_worker
    from eduflow.api.workspace_queries import read_review_detail

    db, task, _, _ = a5.__wrapped__(tmp_path)
    config(monkeypatch, db, tmp_path / "checkpoint.sqlite")
    install_worker(monkeypatch)
    async with active_client() as client:
        grade = (await start_review(task)).pending
        review = (await client.post(f"/approvals/{grade['approval_id']}/decision",
                                    json=choice(grade, value="REJECT", reason="Declined"), headers=AUTH)).json()["review"]
        original_id = review["pending_approval_id"]
        edit = {"original_action_id": review["pending_action_id"], "idempotency_key": "ws-edit",
                "edited_body": "Workspace exact synthetic feedback."}
        replacement = (await client.post(f"/approvals/{original_id}/replacement", json=edit, headers=AUTH)).json()
        recovered = (await client.post(f"/approvals/{original_id}/review/recover", headers=AUTH)).json()
        assert recovered["pending_approval_id"] == replacement["approval_id"]
    current = read_review_detail(db, replacement["approval_id"])
    assert current.replaces_approval_id == original_id
    assert current.thread_active_approval_id == replacement["approval_id"]
    assert read_review_detail(db, original_id).replacement_approval_id == replacement["approval_id"]


def test_demo_seeds_superseded_and_stale_revisions_and_probes_forbidden(browser_demo, monkeypatch):
    demo, directory, operator, reviewer, event_source = browser_demo
    db = directory / "demo.sqlite"

    def visit(app, **kwargs):
        with TestClient(app) as client:
            examples = demo_json(client, "GET", "/workspace/api/examples", event_source)
            current, older = (example["body"] for example in examples)
            assert (current["entity_revision"], older["entity_revision"]) == (2, 1)
            assert "superseded" in examples[1]["label"].lower()
            old = demo_json(client, "POST", "/triggers/assignment-submissions", event_source, json=older, status=202)
            assert old["receipt"]["disposition"] == "SUPERSEDED" and old["receipt"]["task_id"] is None
            intake = demo_json(client, "POST", "/triggers/assignment-submissions", event_source, json=current, status=202)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                run = demo_json(client, "GET", f"/workspace/api/runs/{intake['receipt']['task_id']}", operator)
                if run["reviews"]:
                    break
                sleep(0.02)
            else:
                pytest.fail("Demo grading run did not reach review")
            # rev 2 earns partial credit and the Judge's first answer trips the real deduction check once.
            assert (run["grading_result"]["proposed_score"], run["grading_result"]["maximum_score"]) == (8, 10)
            assert len(run["grading_input"]["rubric"]["criteria"]) == 2
            trace = run["worker_events"]
            assert [ev["kind"] for ev in trace if ev["kind"] in {
                "MODEL_RESPONSE", "MODEL_OUTPUT_REJECTED", "EVALUATION_ARITHMETIC_RETRY", "EVALUATION",
            }] == ["MODEL_RESPONSE", "MODEL_RESPONSE", "MODEL_OUTPUT_REJECTED", "EVALUATION_ARITHMETIC_RETRY",
                   "MODEL_RESPONSE", "EVALUATION"]
            calls = [(ev["call_number"], ev["task"]) for ev in trace if ev["kind"] == "MODEL_RESPONSE"]
            assert calls == [(1, "grading draft"), (2, "grading evaluation"), (3, "grading evaluation")]
            retry, = (ev for ev in trace if ev["kind"] == "EVALUATION_ARITHMETIC_RETRY")
            assert retry["criteria"] == [{"criterion_id": "C2", "maximum": 4, "score": 2,
                                          "deducted_points": 1.0, "required_deduction": 2.0}]
            assert [ev["passed"] for ev in trace if ev["kind"] == "EVALUATION"] == [True]
            assert all(ev["usage"]["input_tokens"] == 25 for ev in trace if ev["kind"] == "MODEL_RESPONSE")
            assert not {"payload", "draft", "evaluation", "feedback_draft"} & {key for ev in trace for key in ev}
            assert client.get("/", follow_redirects=False).headers["location"] == "/workspace"
            assert client.get("/", follow_redirects=False).status_code == 307
            approval_id = run["reviews"][0]["approval_id"]
            action = demo_json(client, "GET", f"/workspace/api/reviews/{approval_id}", reviewer)["approval"]["action_id"]
            execute, decision = f"/actions/{action}/execute", f"/approvals/{approval_id}/decision"
            body = {"action_id": action, "idempotency_key": "demo-forbidden", "decision": "APPROVE"}
            for path, payload in ((execute, None), (decision, body)):
                denied = demo_json(client, "POST", path, operator, status=403, json=payload)
                assert denied["error"]["code"] == "FORBIDDEN"
            assert sql(db, "SELECT count(*) FROM approval_decisions") == [(0,)]
            demo_json(client, "POST", decision, reviewer, json={**body, "idempotency_key": "demo-approve"})
            resubmit = "/workspace/demo/resubmit"
            for wrong in ({}, operator, reviewer):
                assert client.post(resubmit, headers=wrong).status_code == 403
            assert demo_json(client, "POST", resubmit, event_source)["submission_revision"] == 3
            precheck = demo_json(client, "GET", f"/workspace/api/reviews/{approval_id}/execution-check", reviewer)
            assert (precheck["would_write"], precheck["code"]) == (False, "STALE_TARGET")
            stale = demo_json(client, "POST", execute, reviewer, status=409)
            assert stale["error"]["code"] == "STALE_TARGET"
            ledger = demo_json(client, "GET", f"/workspace/api/reviews/{approval_id}", reviewer)["ledger"]
            assert ledger["action_receipts"] == 0 and ledger["target_grade_revision"] is None
            assert ledger["totals"]["recorded_grades"] == 0
            # The stale proposal can never execute, so rev 3 must become the dispatchable path to a fresh grade.
            examples = demo_json(client, "GET", "/workspace/api/examples", event_source)
            assert [example["body"]["entity_revision"] for example in examples] == [3, 2]
            assert "superseded" not in examples[0]["label"].lower() and "superseded" in examples[1]["label"].lower()
            regrade = demo_json(client, "POST", "/triggers/assignment-submissions", event_source,
                                json=examples[0]["body"], status=202)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                rerun = demo_json(client, "GET", f"/workspace/api/runs/{regrade['receipt']['task_id']}", operator)
                if rerun["reviews"]:
                    break
                sleep(0.02)
            else:
                pytest.fail("Demo regrade of rev 3 did not reach review")
            # Full credit has no deductions to mis-add: two calls, no re-answer.
            assert rerun["grading_result"]["proposed_score"] == 10
            assert [ev["kind"] for ev in rerun["worker_events"]].count("MODEL_CALL_STARTED") == 2
            fresh_id = rerun["reviews"][0]["approval_id"]
            fresh = demo_json(client, "GET", f"/workspace/api/reviews/{fresh_id}", reviewer)["approval"]["action_id"]
            demo_json(client, "POST", f"/approvals/{fresh_id}/decision", reviewer,
                      json={"action_id": fresh, "idempotency_key": "demo-approve-r3", "decision": "APPROVE"})
            demo_json(client, "POST", f"/actions/{fresh}/execute", reviewer)
            assert sql(db, "SELECT count(*) FROM recorded_grades") == [(1,)]
            # The lock can be shown again in the same launch: each resubmission seeds the next revision.
            assert demo_json(client, "POST", resubmit, event_source)["submission_revision"] == 4
            examples = demo_json(client, "GET", "/workspace/api/examples", event_source)
            assert [example["body"]["entity_revision"] for example in examples] == [4, 3]
            page = client.get("/workspace")
            assert "default-src 'self'" in page.headers["content-security-policy"] and "data-demo-events" in page.text

    monkeypatch.setattr(demo.uvicorn, "run", visit)
    demo.serve(directory, None, 0)
    assert all(getattr(route, "path", None) != "/workspace/demo/resubmit" for route in app.router.routes), (
        "Demo-only controls must be removed from the shared app when the demo server stops")


def test_demo_burst_fills_slots_then_refuses_overflow_without_rows(browser_demo, monkeypatch):
    demo, directory, operator, reviewer, event_source = browser_demo
    monkeypatch.setattr(demo, "BURST_SETTLE_SECONDS", 5.0)

    def visit(app, **kwargs):
        with TestClient(app) as client:
            capacity = demo_json(client, "GET", "/workspace/api/capacity", operator)
            room = capacity["max_active"] + capacity["max_queued"]
            before = demo_json(client, "GET", "/workspace/api/ledger", operator)
            codes = []
            for index in range(room + 1):
                response = client.post("/requests", headers=operator, json={
                    "idempotency_key": f"burst-test-{index}", "text": f"Burst probe {index:02d}: what is the tuition refund rule?",
                })
                codes.append((response.status_code, response.json().get("error", {}).get("code")))
            assert codes[:room] == [(202, None)] * room, codes
            assert codes[room] == (503, "QUEUE_FULL")
            full = demo_json(client, "GET", "/workspace/api/capacity", operator)
            assert (full["active"], full["queued"]) == (capacity["max_active"], capacity["max_queued"])
            after = demo_json(client, "GET", "/workspace/api/ledger", operator)
            assert after["tasks"] - before["tasks"] == room

    monkeypatch.setattr(demo.uvicorn, "run", visit)
    demo.serve(directory, None, 0)


def test_workbench_script_recovers_replacements_and_reports_errors_inline():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed for the workbench JavaScript regression")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { webcrypto } = require('node:crypto');
const source = fs.readFileSync('src/eduflow/api/workspace_assets/workspace.js', 'utf8')
  .replace(/^import[\s\S]*?;\n/gm, '').replace(/\nopen\(\);\s*$/, '');
function element() {
  return { addEventListener(){}, replaceChildren(){}, setAttribute(){}, removeAttribute(){}, scrollIntoView(){} };
}
const slots = new Map();
const env = vm.createContext({
  sessionStorage: { getItem: k => slots.get(k) ?? null, setItem: (k, v) => slots.set(k, v), removeItem: k => slots.delete(k) },
  crypto: webcrypto, URLSearchParams, AbortController, location: { hash: '#/reviews/a-1' },
  document: { body: { dataset: { demoWork: 'demo-operator' } }, documentElement: { lang: 'zh-CN' },
    querySelector: () => element(), querySelectorAll: () => [] },
  window: { addEventListener(){}, alert() { throw new Error('native alert must not be used'); } },
  el: element, t: x => x, href: (area, id) => area + '/' + id,
  roles: { events: 'Event source', work: 'Operator', reviews: 'Reviewer' },
  ...Object.fromEntries(['workList','runDetail','reviewList','reviewDetail','eventList','eventDetail'].map(x=>[x,element])),
});
vm.runInContext(source, env);
const messages = vm.runInContext(`['APPROVAL_REQUIRED','QUEUE_FULL','INVALID_REVIEW_RESUME'].map(code => new ApiError(409, {code, message:'raw'}).message)`, env);
assert.ok(messages.every(message => message !== 'raw'), messages.join(' | '));
assert.equal(env.demoStage({ approvalStatus: 'EXECUTED', approvalId: 'a' }), 4);
assert.equal(env.demoStage({ approvalStatus: 'APPROVED', approvalId: 'a' }), 3);
(async () => {
  const calls = [];
  const went = [];
  env.call = async (path, credentials, signal, options) => {
    calls.push([path, options?.method]);
    if (path.endsWith('/replacement')) return { approval_id: 'a-2' };
    if (path.endsWith('/review/recover')) return { pending_approval_id: 'a-2' };
    throw new Error('unexpected ' + path);
  };
  env.go = (area, id, message) => went.push([area, id, message]);
  const context = { credentials: { role: 'Reviewer', token: 'r' }, signal: new AbortController().signal };
  await env.replaceFeedback(context, { approval_id: 'a-1', action_id: 'act-1' }, 'Edited');
  assert.deepEqual(calls.map(c => c[0]), ['/approvals/a-1/replacement', '/approvals/a-1/review/recover']);
  assert.equal(went[0][1], 'a-2');
  env.call = async (path) => {
    if (path.endsWith('/replacement')) return { approval_id: 'a-3' };
    throw Object.assign(new Error('resume'), { code: 'INVALID_REVIEW_RESUME', status: 409 });
  };
  await env.replaceFeedback(context, { approval_id: 'a-1', action_id: 'act-1' }, 'Edited again');
  assert.equal(vm.runInContext('uiState.continuationErrors.get("a-3").code', env), 'INVALID_REVIEW_RESUME');
  env.call = async () => { throw new Error('This role token was rejected.'); };
  let shown;
  await env.connectRole('Reviewer', { disabled: false }, 'bad', message => { shown = message; });
  assert.equal(shown, 'This role token was rejected.');
  assert.equal(env.nonReviewerCredential().token, 'demo-operator');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-"], input=script, text=True, capture_output=True, encoding="utf-8",
                            cwd=Path(__file__).resolve().parents[1], timeout=15)
    assert result.returncode == 0, result.stderr


def test_every_literal_ui_string_has_a_chinese_translation():
    """The UI is Chinese-first: a t("...") literal without an i18n.js entry leaks English into the Chinese page."""
    assets = Path(__file__).resolve().parents[1] / "src/eduflow/api/workspace_assets"
    string = r'"((?:[^"\\]|\\.)*)"'
    keys = set(re.findall(r"^\s*" + string + ":", (assets / "i18n.js").read_text(encoding="utf-8"), re.M))
    used = set()
    for name in ("views.js", "workspace.js"):
        used |= set(re.findall(r"\bt\(" + string + r"\)", (assets / name).read_text(encoding="utf-8")))
    missing = sorted(used - keys)
    assert not missing, f"Add these keys with a Chinese value to workspace_assets/i18n.js: {missing}"


def test_open_clears_the_inspector_before_loading_a_view():
    """A failed load (e.g. 404 after an Operator sign-out) must not keep the previous page's evidence visible."""
    source = (Path(__file__).resolve().parents[1] / "src/eduflow/api/workspace_assets/workspace.js").read_text(
        encoding="utf-8")
    body = source[source.index("async function open(message"):]
    body = body[:body.index("\n}\n")]
    loading, cleared, fetched = (body.index(marker) for marker in (
        't("Loading…")', "syncInspector(context, null);\n  try {", "await fetchView(context)"))
    assert loading < cleared < fetched, "Call syncInspector(context, null) before fetchView in open()"


def test_clarification_keeps_the_run_list_and_refreshes_the_conversation():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed for the workbench JavaScript regression")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { webcrypto } = require('node:crypto');
const source = fs.readFileSync('src/eduflow/api/workspace_assets/workspace.js', 'utf8')
  .replace(/^import[\s\S]*?;\n/gm, '').replace(/\nopen\(\);\s*$/, '');
function element() {
  return { addEventListener(){}, replaceChildren(){}, setAttribute(){}, removeAttribute(){}, scrollIntoView(){}, querySelector: () => null };
}
const env = vm.createContext({
  sessionStorage: { getItem: () => null, setItem(){}, removeItem(){} }, crypto: webcrypto, URLSearchParams,
  AbortController, location: { hash: '#/work' },
  document: { body: {dataset:{}}, documentElement:{lang:'en'}, querySelector: () => element(), querySelectorAll: () => [] },
  window: { addEventListener(){} }, el: element, t: x => x, href: (a, id) => a + '/' + id,
  roles: { events:'Event source', work:'Operator', reviews:'Reviewer' },
  turnFeed: actions => ({ feed: actions.workTurns.length }),
  ...Object.fromEntries(['workList','runDetail','reviewList','reviewDetail','eventList','eventDetail'].map(x=>[x,element])),
});
vm.runInContext(source, env);
const uiState = vm.runInContext('uiState', env);
const listData = { rows: [{ task_id: 'run-1' }], examples: [] };
uiState.viewData = listData;
uiState.lastData = { task_id: 'run-1', events: [] };  // the inspector holds a run detail
const replaced = [];
const content = { querySelector: key => key === '[data-work-turns]' ? { replaceWith: node => replaced.push(node) } : null };
const shown = [];
env.show = (context, data) => shown.push(data);
env.call = async () => ({ disposition: 'CLARIFICATION', clarification: 'Which assignment?', task_ids: [] });
(async () => {
  const context = { area: 'work', credentials: { token: 'operator' }, signal: new AbortController().signal, content };
  await env.submitRequest(context, { text: 'Can you do it?' }, element());
  assert.equal(shown[0], listData, 'Re-render the page list, not the inspector detail');
  assert.deepEqual(replaced, [{ feed: 1 }], 'The new turn appears without a page refresh');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-"], input=script, text=True, capture_output=True,
                            encoding="utf-8", cwd=Path(__file__).resolve().parents[1], timeout=15)
    assert result.returncode == 0, result.stderr


def test_stale_decision_reloads_and_busy_scheduler_blocks_the_burst():
    """A decision another tab already made reloads the page with the reason; a burst never starts on a busy queue."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed for the workbench JavaScript regression")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { webcrypto } = require('node:crypto');
const source = fs.readFileSync('src/eduflow/api/workspace_assets/workspace.js', 'utf8')
  .replace(/^import[\s\S]*?;\n/gm, '').replace(/\nopen\(\);\s*$/, '');
function element() {
  return { addEventListener(){}, replaceChildren(){}, setAttribute(){}, removeAttribute(){}, scrollIntoView(){}, querySelector: () => null };
}
const env = vm.createContext({
  sessionStorage: { getItem: () => null, setItem(){}, removeItem(){} }, crypto: webcrypto, URLSearchParams,
  AbortController, location: { hash: '#/reviews/approval-1' },
  document: { body: {dataset:{}}, documentElement:{lang:'en'}, querySelector: () => element(), querySelectorAll: () => [] },
  window: { addEventListener(){} }, el: element, t: x => x, href: (a, id) => a + '/' + id,
  roles: { events:'Event source', work:'Operator', reviews:'Reviewer' },
  ...Object.fromEntries(['workList','runDetail','reviewList','reviewDetail','eventList','eventDetail'].map(x=>[x,element])),
});
vm.runInContext(source, env);
const ApiError = vm.runInContext('ApiError', env);
const uiState = vm.runInContext('uiState', env);
const opened = [];
env.open = (message, options) => opened.push([message, options]);
const context = { area: 'reviews', credentials: { token: 'reviewer' }, signal: new AbortController().signal, content: element() };
(async () => {
  env.call = async () => { throw new ApiError(409, { code: 'INVALID_REVIEW_RESUME' }); };
  await env.decideProposal(context, { approval_id: 'approval-1', action_id: 'action-1' }, 'REJECT', 'evidence', null);
  assert.equal(opened.length, 1, 'Reload the proposal so its winning state replaces the stale buttons');
  assert.match(opened[0][0], /Already decided elsewhere.*409 INVALID_REVIEW_RESUME/);
  assert.equal(opened[0][1].error, true, 'Show the conflict as an error notice');
  env.call = async () => { throw new ApiError(409, { code: 'STALE_TARGET' }); };
  await assert.rejects(env.decideProposal(context, { approval_id: 'approval-1', action_id: 'action-1' }, 'APPROVE'),
    error => error.code === 'STALE_TARGET', 'Other conflicts keep their own message');
  const calls = [];
  env.call = async path => { calls.push(path); return { active: 3, max_active: 3, queued: 4, max_queued: 32 }; };
  await assert.rejects(env.burstProbe(context), /scheduler is idle.*Running 3\/3 · Queued 4\/32/);
  assert.equal(calls.join(), '/workspace/api/capacity', 'No request is sent while earlier work is still queued');
  assert.equal(uiState.burst, null, 'A refused burst keeps the previous result on screen');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-"], input=script, text=True, capture_output=True,
                            encoding="utf-8", cwd=Path(__file__).resolve().parents[1], timeout=15)
    assert result.returncode == 0, result.stderr


def test_lesson_text_shows_readable_record_labels_instead_of_citation_keys():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed for the workbench JavaScript regression")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('src/eduflow/api/workspace_assets/views.js', 'utf8')
  .replace(/^import[\s\S]*?;\n/gm, '').replace(/^export /gm, '');
const env = vm.createContext({ t: x => ({ 'Attendance record': '出勤记录', 'Grade record': '成绩记录',
  'Consecutive unexcused absences': '连续无故缺勤', 'Significant grade drop': '成绩显著下降' })[x] || x,
  document: {}, window: {} });
vm.runInContext(source, env);
const att = 'risk:risk-case%3Aenr-1:1:attendance:P2-att-1:1';
const att10 = 'risk:risk-case%3Aenr-1:1:attendance:P2-att-10:1';
const grd = 'risk:risk-case%3Aenr-1:1:grade:P2-grd-1:1';
const steps = [
  { evidence_refs: ['note-1', att, att10], content: '' },
  { evidence_refs: [grd], content: `Learning support: records [${att}, ${grd}] and P2-att-10 show DECLINING_GRADES.` },
];
const labels = env.citationLabels(steps);
assert.deepEqual([...labels.values()].map(l => l.text), ['出勤记录 #1', '出勤记录 #2', '成绩记录 #1']);
const text = env.readableLessonText(steps[1].content, labels);
assert.equal(text, 'Learning support: records [出勤记录 #1, 成绩记录 #1] and 出勤记录 #2 show 成绩显著下降.');
assert.ok(!/risk:|P2-att|DECLINING_GRADES/.test(text), text);
assert.equal(labels.get('note-1'), undefined, 'teaching sources keep their own names');
"""
    result = subprocess.run([node, "-"], input=script, text=True, capture_output=True, encoding="utf-8",
                            cwd=Path(__file__).resolve().parents[1], timeout=60)
    assert result.returncode == 0, result.stderr[-2000:]


def test_capacity_polling_keeps_one_chain_across_page_switches():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed for the workbench JavaScript regression")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { webcrypto } = require('node:crypto');
const source = fs.readFileSync('src/eduflow/api/workspace_assets/workspace.js', 'utf8')
  .replace(/^import[\s\S]*?;\n/gm, '').replace(/\nopen\(\);\s*$/, '');
function element() {
  return { addEventListener(){}, replaceChildren(){}, setAttribute(){}, removeAttribute(){}, scrollIntoView(){} };
}
const timers = [];
const env = vm.createContext({
  sessionStorage: { getItem: () => null, setItem(){}, removeItem(){} },
  crypto: webcrypto, URLSearchParams, AbortController, location: { hash: '#/work' },
  document: { hidden: false, body: { dataset: {} }, documentElement: { lang: 'zh-CN' },
    querySelector: () => element(), querySelectorAll: () => [] },
  window: { addEventListener(){}, setTimeout: (fn) => { timers.push(fn); return timers.length; }, clearTimeout(){} },
  el: element, t: x => x, href: (area, id) => area + '/' + id,
  roles: { events: 'Event source', work: 'Operator', reviews: 'Reviewer' },
  ...Object.fromEntries(['workList','runDetail','reviewList','reviewDetail','eventList','eventDetail'].map(x=>[x,element])),
});
vm.runInContext(source, env);
env.credential = (role) => role === 'Operator' ? { role, token: 'o' } : null;
env.updateCapacityDom = () => {};
const pending = [];
env.call = () => new Promise((resolve) => pending.push(resolve));
(async () => {
  vm.runInContext('controller = new AbortController()', env);
  env.startCapacityPolling();                       // page A starts a poll that is still in flight
  vm.runInContext('controller.abort(); controller = new AbortController()', env);
  env.startCapacityPolling();                       // page B starts its own chain
  pending.splice(0).forEach((resolve) => resolve({ active: 0, queued: 0 }));
  await new Promise((r) => setImmediate(r));
  assert.equal(timers.length, 1, 'only the current page may schedule the next capacity poll');
  env.startCapacityPolling();                       // a restart on the same page (visibility change)
  timers[0]();                                      // the superseded chain's timer fires late
  pending.splice(0).forEach((resolve) => resolve({ active: 0, queued: 0 }));
  await new Promise((r) => setImmediate(r));
  assert.equal(timers.length, 2, 'a superseded chain must not reschedule after a restart');
})().catch((e) => { console.error(e); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-"], input=script, text=True, capture_output=True, encoding="utf-8",
                            cwd=Path(__file__).resolve().parents[1], timeout=60)
    assert result.returncode == 0, result.stderr[-2000:]
