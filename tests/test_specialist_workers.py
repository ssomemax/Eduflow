"""D7 contracts, specialist budgets, and durable execution records."""
import asyncio
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from eduflow.storage import sqlite_store as store
from eduflow.workers import specialist_runtime as runtime
from eduflow.workers.grading import run_grading, validate_grading_draft
from eduflow.workers.lesson_preparation import _risk_recipient_guidance, run_lesson
from eduflow.workers.specialist_schemas import (
    GradingDraft, GradingRequest, LessonRequest, RuleViolation,
)

@pytest.fixture
def grading_request():
    return GradingRequest.model_validate({
        "student_id": "fictional-learner-1", "course_id": "fictional-oop",
        "assignment_id": "fictional-assignment-1", "submission_id": "submission-1",
        "submission_revision": 1, "submission_evidence": {
            "line-1": "class Counter { private int value; }",
            "line-2": "void increment() { value++; }",
        },
        "rubric": {"rubric_id": "rubric-1", "version": "1",
                   "course_id": "fictional-oop", "assignment_id": "fictional-assignment-1",
                   "criteria": [
                       {"criterion_id": "correctness", "description": "Functional correctness", "maximum": 40.0},
                       {"criterion_id": "design", "description": "OOP design", "maximum": 25.0},
                       {"criterion_id": "errors", "description": "Error handling", "maximum": 20.0},
                       {"criterion_id": "readability", "description": "Readability", "maximum": 15.0},
                   ]},
    })


@pytest.fixture
def lesson_request():
    return LessonRequest.model_validate({
        "operation": "PREPARE",
        "course_id": "fictional-oop", "objectives": ["Explain encapsulation"],
        "audience": "Fictional beginning programmers", "learning_level": "beginner",
        "duration_minutes": 30,
        "context_version": "1", "context": {"note-1": "Encapsulation hides state behind methods."},
    })


def draft():
    return {
        "submission_id": "submission-1", "submission_revision": 1,
        "rubric_id": "rubric-1", "rubric_version": "1",
        "rubric_assessments": [
            {"criterion_id": key, "score": score, "evidence_refs": ["line-1"], "explanation": "Synthetic observation"}
            for key, score in (("correctness", 30.0), ("design", 20.0), ("errors", 10.0), ("readability", 12.0))
        ],
        "feedback_draft": "Add explicit error handling.", "uncertainty": [],
        "needs_teacher_review": True,
    }


def evaluation(passed=True):
    anchors = {
        "correctness": ("Functional correctness", 10.0),
        "design": ("OOP design", 5.0),
        "errors": ("Error handling", 10.0),
        "readability": ("Readability", 3.0),
    }
    return {"passed": passed, "issues": [] if passed else ["Missing justification"],
            "evidence_refs": ["line-1"], "suggested_corrections": [] if passed else ["Explain criterion evidence"],
            "reflection_summary": "The draft needs evidence review.",
            "criterion_judgments": [
                {"criterion_id": item["criterion_id"], "score": item["score"],
                 "evidence": {"kind": "observed", "refs": ["line-1"]}, "deductions": [
                     {"rubric_anchor": anchors[item["criterion_id"]][0],
                      "points": anchors[item["criterion_id"]][1],
                      "evidence": {"kind": "absence", "refs": ["line-1", "line-2"]}},
                 ]}
                for item in draft()["rubric_assessments"]
            ]}


def step(step_id="s1", dependencies=()):
    return {"step_id": step_id, "description": f"Teach {step_id}", "expected_output": "A concise exercise",
            "dependencies": list(dependencies)}


def plan(revision=1, steps=None):
    return {"plan_id": "plan-1", "revision": revision,
            "steps": steps if steps is not None else [step()]}


def step_result(step_id="s1", revision=1, status="succeeded"):
    return {"step_id": step_id, "plan_revision": revision, "status": status,
            "content": "An encapsulation exercise with private state.",
            "evidence_refs": ["note-1"], "issues": [] if status=="succeeded" else ["Needs prerequisite"]}


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    sender = Mock()
    async def invoke(client, **kwargs):
        value = sender(kwargs)
        if isinstance(value, BaseException):
            raise value
        return {"message": {"role": "assistant", "content": json.dumps(value)}}, runtime.TokenUsage(input_tokens=10, output_tokens=3)
    monkeypatch.setattr(runtime, "request_model_turn", invoke)
    return sender


def events(db, run_id):
    return store.get_worker_run(db, run_id)["events"]


@pytest.mark.asyncio
async def test_grading_valid_proposal_and_computed_total(tmp_path, model, grading_request):
    model.side_effect = [draft(), evaluation()]
    db=tmp_path/"worker.db"
    outcome=await run_grading(grading_request, db_path=db)
    assert outcome.status=="proposed"
    assert outcome.result.proposed_score==72
    assert outcome.result.maximum_score==100
    assert outcome.result.needs_teacher_review
    assert model.call_count==2
    run=store.get_worker_run(db, outcome.run_id)
    assert run["status"]=="SUCCEEDED"
    assert [e["kind"] for e in run["events"] if e["kind"] in ("GRADING_DRAFT","EVALUATION")] == ["GRADING_DRAFT","EVALUATION"]
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT count(*) FROM student_facts").fetchone()[0]==0
    assert outcome.usage.input_tokens==20


@pytest.mark.parametrize("mutation", ["missing","duplicate","unknown","range","evidence","identity"])
def test_rule_checks_cannot_be_overridden(grading_request, mutation):
    value=draft()
    if mutation=="missing": value["rubric_assessments"].pop()
    elif mutation=="duplicate": value["rubric_assessments"][1]["criterion_id"]="correctness"
    elif mutation=="unknown": value["rubric_assessments"][0]["criterion_id"]="other"
    elif mutation=="range": value["rubric_assessments"][0]["score"]=41.0
    elif mutation=="evidence": value["rubric_assessments"][0]["evidence_refs"]=["other-submission"]
    else: value["submission_revision"]=2
    with pytest.raises(RuleViolation):
        validate_grading_draft(GradingDraft.model_validate(value), grading_request)


@pytest.mark.asyncio
async def test_grading_reflection_revision_and_exhaustion(tmp_path, model, grading_request):
    model.side_effect=[draft(),evaluation(False),draft(),evaluation()]
    result=await run_grading(grading_request,db_path=tmp_path/"revision.db")
    assert result.termination_reason=="EVALUATION_PASSED" and model.call_count==4
    assert any(e["kind"]=="REFLECTION" for e in events(tmp_path/"revision.db",result.run_id))
    correction=json.loads(model.call_args_list[2].args[0]["messages"][1]["content"])
    assert correction["corrections"]
    model.reset_mock()
    model.side_effect=[draft(),evaluation(False)]*3
    result=await run_grading(grading_request,db_path=tmp_path/"exhausted.db")
    assert result.status=="review_required" and result.result.proposed_score==72
    assert result.termination_reason=="NON_PROGRESS" and model.call_count==4


@pytest.mark.asyncio
async def test_invalid_scores_skip_evaluator_and_never_fabricate_total(tmp_path, model, grading_request):
    bad=draft()
    bad["rubric_assessments"][0]["score"]=1000.0
    model.side_effect=[bad]*3
    outcome=await run_grading(grading_request,db_path=tmp_path/"rules.db")
    assert model.call_count==3
    assert outcome.status=="incomplete" and outcome.result is None


@pytest.mark.asyncio
async def test_evaluator_contradiction_requires_review(tmp_path, model, grading_request):
    contradicted=evaluation()
    contradicted["issues"]=["Incorrect evidence"]
    model.side_effect=[draft(),contradicted]*3
    result=await run_grading(grading_request,db_path=tmp_path/"contradiction.db")
    assert result.status=="review_required" and result.result.needs_teacher_review


@pytest.mark.asyncio
async def test_malformed_evaluator_is_explicit_failure(tmp_path, model, grading_request):
    from eduflow.api.model_client import InvalidModelResponseError
    model.side_effect=[draft(),{"passed":"true"}]
    db=tmp_path/"invalid.db"
    with pytest.raises(InvalidModelResponseError):
        await run_grading(grading_request,db_path=db,run_id="invalid-eval")
    run=store.get_worker_run(db,"invalid-eval")
    assert run["status"]=="FAILED" and run["termination_reason"]=="INVALID_MODEL_OUTPUT"
    assert any(e["kind"]=="GRADING_DRAFT" for e in run["events"])


@pytest.mark.asyncio
async def test_lesson_plan_persisted_and_steps_ordered(tmp_path, model, lesson_request):
    db=tmp_path/"lesson.db"
    sequence=[plan(steps=[step("s1"),step("s2",["s1"])]),step_result(),step_result("s2")]
    def respond(kwargs):
        if model.call_count>1:
            run=store.get_worker_run(db,"lesson-1")
            assert run["plans"]
            assert run["events"][-1]["kind"]=="MODEL_CALL_STARTED"
        return sequence.pop(0)
    model.side_effect=respond
    result=await run_lesson(lesson_request,db_path=db,run_id="lesson-1")
    assert result.complete and [s.step_id for s in result.completed_steps]==["s1","s2"]
    assert model.call_count==3
    data=json.loads(model.call_args_list[2].args[0]["messages"][1]["content"])
    assert data["completed_results"][0]["step_id"]=="s1"


@pytest.mark.asyncio
async def test_replan_preserves_compatible_success_and_global_counter(tmp_path, model, lesson_request):
    original=plan(steps=[step("s1"),step("s2",["s1"])])
    revised=plan(2,[step("s1"),step("s3",["s1"])])
    model.side_effect=[original,step_result(),step_result("s2",status="recoverable_failure"),
                       revised,step_result("s3",revision=2)]
    db=tmp_path/"replan.db"
    outcome=await run_lesson(lesson_request,db_path=db)
    assert outcome.complete and model.call_count==5
    assert [s.step_id for s in outcome.completed_steps]==["s1","s3"]
    assert outcome.step_attempts==3 and outcome.replans==1
    assert len(store.get_worker_run(db,outcome.run_id)["plans"])==2


@pytest.mark.asyncio
async def test_replan_budget_and_incomplete_result(tmp_path, model, lesson_request):
    model.side_effect=[plan(),step_result(status="recoverable_failure"),
                       plan(2),step_result(revision=2,status="recoverable_failure")]
    result=await run_lesson(lesson_request,db_path=tmp_path/"budget.db")
    assert not result.complete and result.needs_teacher_review
    assert result.termination_reason=="NON_PROGRESS" and model.call_count==3


@pytest.mark.asyncio
async def test_step_budget_does_not_reset_during_replan(tmp_path, model, lesson_request):
    model.side_effect=[plan(),step_result(status="recoverable_failure")]
    result=await run_lesson(lesson_request,db_path=tmp_path/"step-budget.db",max_step_attempts=1)
    assert model.call_count==2 and result.step_attempts==1 and not result.complete


@pytest.mark.parametrize("steps", [
    [step("same"),step("same")], [step("s1",["future"]),step("future")],
    [step(str(n)) for n in range(5)],
    [step("")],
    [step("   ")],
    [{key: value for key, value in step().items() if key != "step_id"}],
    [step("s1", [""])],
    [step("s1", ["   "])],
    [step("s1", ["unknown"])],
    [step("s1", ["s1"])],
])
@pytest.mark.asyncio
async def test_invalid_plan_stops_before_step(tmp_path, model, lesson_request, steps):
    from eduflow.api.model_client import InvalidModelResponseError
    model.side_effect=[plan(steps=steps)]
    with pytest.raises(InvalidModelResponseError):
        await run_lesson(lesson_request,db_path=tmp_path/"bad-plan.db",run_id="bad-plan")
    assert model.call_count==1
    run = store.get_worker_run(tmp_path/"bad-plan.db", "bad-plan")
    assert run["plans"] == []
    assert not any(event["kind"] == "STEP_RUNNING" for event in run["events"])
    assert run["termination_reason"] == "INVALID_MODEL_OUTPUT"


@pytest.mark.asyncio
async def test_planner_prompt_explains_step_identity_and_dependencies(tmp_path, model, lesson_request):
    model.side_effect = [plan(), step_result()]
    outcome = await run_lesson(lesson_request, db_path=tmp_path/"prompt.db")
    assert outcome.complete
    planner_call = model.call_args_list[0].args[0]
    data = json.loads(planner_call["messages"][1]["content"])
    instructions = data["planning_requirements"]
    for requirement in (
        "non-empty, non-whitespace, unique step_id",
        "empty dependencies list [] for root steps",
        "Every dependency reference must be a non-empty, non-whitespace ID",
        "existing earlier step",
        "No self-dependencies, forward dependencies, or unknown references",
        'S2 can have dependencies ["S1"]',
        "choose steps for the supplied lesson objectives",
        "independent student practice",
        "separate formative assessment aligned with the lesson objectives",
        "If only one step is available, include all three sections",
        "section to exactly one step",
    ):
        assert requirement in instructions
    assert data["request"] == lesson_request.model_dump(mode="json")
    assert data["maximum_steps"] == 4
    assert data["required_revision"] == 1
    writer_call = model.call_args_list[1].args[0]
    writer_data = json.loads(writer_call["messages"][1]["content"])
    writing = writer_data["execution_requirements"]
    for requirement in (
        "Worked example:",
        "Practice:",
        "Leave the solution for the learner to work out",
        "Assessment: or Exit ticket:",
        "give the teacher brief success criteria",
        "write the complete learner-facing task or question on the same line as the label and colon",
        "A standalone marker such as [Illustrative] does not count as a task",
        "If practice or assessment belongs to another step, omit it here",
        "concepts already taught in this lesson and supported by the supplied materials",
    ):
        assert requirement in writing
    assert "exact citation_catalog keys" in writer_data["citation_requirements"]
    assert "risk_guidance" not in writer_data
    assert data["required_plan_id"] is None
    schema = planner_call["response_schema"]
    assert schema["$defs"]["PlanStep"]["properties"]["step_id"]["minLength"] == 1
    assert "planning_requirements" not in writer_data


@pytest.mark.parametrize(("kind", "greeting"), [
    ("PARENT", "Dear parent or guardian,"),
    ("STUDENT", "Dear student,"),
    (None, "neutral greeting"),
])
def test_risk_draft_uses_only_the_admitted_recipient_role(tmp_path, kind, greeting):
    db = tmp_path / "roles.sqlite"
    store.initialize_database(db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            """INSERT INTO admitted_completion_tasks
               (task_id, thread_id, correlation_id, position, task_json, recipient_json)
               VALUES ('admitted', 'thread', 'correlation', 0, '{}', ?)""",
            (json.dumps({"recipient_kind": kind, "recipient_id": "internal-recipient"}) if kind else None,),
        )
    guidance = _risk_recipient_guidance(db, "admitted")
    assert greeting in guidance
    assert "internal-recipient" not in guidance
    assert "neutral greeting" in _risk_recipient_guidance(db, "different-task")


@pytest.mark.parametrize("error", [httpx.ReadTimeout("fixture"),httpx.ConnectError("fixture"),asyncio.CancelledError()])
@pytest.mark.asyncio
async def test_step_failure_is_recorded_and_propagates(tmp_path, model, lesson_request, error):
    model.side_effect=[plan(),error]
    db=tmp_path/"failure.db"
    with pytest.raises(type(error)):
        await run_lesson(lesson_request,db_path=db,run_id="failed")
    assert store.get_worker_run(db,"failed")["status"] in ("FAILED","TIMED_OUT","CANCELLED")
    assert model.call_count==2


@pytest.mark.asyncio
async def test_persistence_failure_stops_before_model(tmp_path, model, grading_request, monkeypatch):
    def fail(*args,**kwargs):
        raise store.WorkerPersistenceError("Ledger unavailable")
    monkeypatch.setattr(store,"start_worker_run",fail)
    with pytest.raises(store.WorkerPersistenceError):
        await run_grading(grading_request,db_path=tmp_path/"failure.db")
    model.assert_not_called()


def test_ledger_restart_order_and_isolation(tmp_path):
    db=tmp_path/"restart.db"
    store.initialize_database(db)
    store.start_worker_run(db,"run-1","ASSIGNMENT_GRADING",{"version":"1"})
    store.start_worker_run(db,"run-2","LESSON_PREPARATION",{"version":"1"})
    store.record_worker_event(db,"run-1","EVALUATION",{"passed":False})
    store.record_worker_event(db,"run-1","REFLECTION",{"summary":"Recheck evidence"})
    reader="import json,sys; from eduflow.storage.sqlite_store import get_worker_run; print(json.dumps(get_worker_run(sys.argv[1],'run-1')))"
    value=subprocess.run([sys.executable,"-B","-c",reader,str(db)],capture_output=True,text=True,check=True,timeout=10)
    events=json.loads(value.stdout)["events"]
    assert [e["event_number"] for e in events]==[1,2]
    assert store.get_worker_run(db,"run-2")["events"]==[]


@pytest.mark.asyncio
async def test_replan_discards_changed_completed_work(tmp_path, model, lesson_request):
    old=plan(steps=[step("s1"),step("s2",["s1"])])
    changed=step("s1")
    changed["expected_output"]="An alternative exercise"
    model.side_effect=[old,step_result(),step_result("s2",status="recoverable_failure"),
                       plan(2,[changed]),step_result(revision=2)]
    result=await run_lesson(lesson_request,db_path=tmp_path/"changed.db")
    assert result.complete and result.step_attempts==3
    assert result.completed_steps[0].plan_revision==2
    assert model.call_count==5


@pytest.mark.asyncio
async def test_maximum_lesson_budgets_are_global(tmp_path, model, lesson_request):
    first=plan(steps=[step(f"old-{n}") for n in range(4)])
    revised=plan(2,[step(f"new-{n}") for n in range(4)])
    model.side_effect=[
        first,step_result("old-0"),step_result("old-1"),
        step_result("old-2",status="recoverable_failure"),revised,
        step_result("new-0",2),step_result("new-1",2),step_result("new-2",2),
    ]
    result=await run_lesson(lesson_request,db_path=tmp_path/"max.db")
    assert not result.complete and result.step_attempts==6 and result.replans==1
    assert model.call_count==8 and len(result.completed_steps)==3
    assert result.termination_reason=="MAX_STEP_ATTEMPTS_REACHED"


@pytest.mark.asyncio
async def test_lesson_protocol_failure_stops_without_replan(tmp_path, model, lesson_request):
    from eduflow.api.model_client import InvalidModelResponseError
    model.side_effect=[plan(),{"step_id":"s1"}]
    db=tmp_path/"step-invalid.db"
    with pytest.raises(InvalidModelResponseError):
        await run_lesson(lesson_request,db_path=db,run_id="step-invalid")
    assert model.call_count==2
    assert len(store.get_worker_run(db,"step-invalid")["plans"])==1


@pytest.mark.asyncio
async def test_ledger_failure_after_model_blocks_success(tmp_path, model, grading_request, monkeypatch):
    original=store.record_worker_event
    def fail_on_evaluation(db,run,kind,payload):
        if kind=="EVALUATION":
            raise store.WorkerPersistenceError("Injected ledger fault")
        return original(db,run,kind,payload)
    monkeypatch.setattr(store,"record_worker_event",fail_on_evaluation)
    model.side_effect=[draft(),evaluation()]
    db=tmp_path/"mid-failure.db"
    with pytest.raises(store.WorkerPersistenceError):
        await run_grading(grading_request,db_path=db,run_id="interrupted")
    run=store.get_worker_run(db,"interrupted")
    assert run["status"]!="SUCCEEDED"
    assert model.call_count==2


def test_ledger_failed_plan_write_is_atomic(tmp_path):
    db=tmp_path/"atomic.db"
    store.initialize_database(db)
    store.start_worker_run(db,"run","LESSON_PREPARATION",{})
    store.save_worker_plan(db,"run",1,plan())
    with pytest.raises(store.WorkerPersistenceError):
        store.save_worker_plan(db,"run",1,plan())
    run=store.get_worker_run(db,"run")
    assert len(run["plans"])==1
    assert [e["kind"] for e in run["events"]]==["PLAN_SAVED"]


def test_ledger_connections_close_on_success_and_error(tmp_path, monkeypatch):
    connect=sqlite3.connect
    connections=[]
    def tracked(path):
        connection=connect(path)
        connections.append(connection)
        return connection
    monkeypatch.setattr(sqlite3,"connect",tracked)
    db=tmp_path/"connections.db"
    store.initialize_database(db)
    store.start_worker_run(db,"run","LESSON_PREPARATION",{})
    with pytest.raises(store.WorkerPersistenceError):
        store.start_worker_run(db,"run","LESSON_PREPARATION",{})
    store.record_worker_event(db,"run","REFLECTION",{"summary":"Fictional"})
    store.get_worker_run(db,"run")
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError,match="closed"):
            connection.execute("SELECT 1")


def test_both_plan_revisions_survive_new_reader(tmp_path):
    db=tmp_path/"plans.db"
    store.initialize_database(db)
    store.start_worker_run(db,"lesson","LESSON_PREPARATION",{})
    store.save_worker_plan(db,"lesson",1,plan())
    store.save_worker_plan(db,"lesson",2,plan(2))
    reader="import json,sys; from eduflow.storage.sqlite_store import get_worker_run; print(json.dumps([p['revision'] for p in get_worker_run(sys.argv[1],'lesson')['plans']]))"
    result=subprocess.run([sys.executable,"-B","-c",reader,str(db)],capture_output=True,text=True,check=True,timeout=10)
    assert json.loads(result.stdout)==[1,2]


@pytest.mark.parametrize("content", ["not JSON", '[]', '{"passed":"true"}'])
@pytest.mark.asyncio
async def test_model_protocol_rejects_bad_output(tmp_path, monkeypatch, grading_request, content):
    from eduflow.api.model_client import InvalidModelResponseError
    async def bad(*args,**kwargs):
        return {"message":{"role":"assistant","content":content}},runtime.TokenUsage(input_tokens=7,output_tokens=2)
    monkeypatch.setenv("EDUFLOW_MODEL","fixture-model")
    monkeypatch.setattr(runtime,"request_model_turn",bad)
    db=tmp_path/"protocol.db"
    with pytest.raises(InvalidModelResponseError):
        await run_grading(grading_request,db_path=db,run_id="protocol")
    responses=[e for e in events(db,"protocol") if e["kind"]=="MODEL_RESPONSE"]
    assert responses[0]["payload"]["usage"]=={"input_tokens":7,"output_tokens":2}


@pytest.mark.asyncio
async def test_model_client_sends_requested_schema_without_changing_default():
    from eduflow.api.model_client import request_model_turn
    sent=[]
    def transport(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200,json={"message":{"role":"assistant","content":"{}"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        for schema in (None,{"type":"object","properties":{"passed":{"type":"boolean"}}}):
            await request_model_turn(
                client,base_url="http://provider.invalid",model="fixture",
                messages=[],response_schema=schema,
            )
    assert set(sent[0]["format"]["required"])=={"answer","key_points","needs_teacher_review"}
    assert sent[1]["format"]["properties"]=={"passed":{"type":"boolean"}}
    assert all(body["stream"] is False for body in sent)


@pytest.mark.asyncio
async def test_input_and_budget_validation_precede_calls(tmp_path, model, grading_request, lesson_request):
    for budget in (True,0,-1,4):
        with pytest.raises(ValueError):
            await run_grading(grading_request,db_path=tmp_path/"never.db",max_attempts=budget)
    with pytest.raises(ValueError):
        await run_lesson(lesson_request,db_path=tmp_path/"never.db",max_replans=2)
    assert not (tmp_path/"never.db").exists()
    model.assert_not_called()



@pytest.mark.asyncio
async def test_no_write_transaction_survives_model_boundary(tmp_path, model, grading_request):
    db=tmp_path/"unlocked.db"
    replies=[draft(),evaluation()]
    def respond(kwargs):
        with sqlite3.connect(db,timeout=0.1) as connection:
            connection.execute("BEGIN IMMEDIATE")
            assert connection.execute("SELECT count(*) FROM worker_runs").fetchone()[0]==1
        return replies.pop(0)
    model.side_effect=respond
    assert (await run_grading(grading_request,db_path=db)).status=="proposed"


@pytest.mark.asyncio
async def test_cancellation_propagates_if_termination_persistence_fails(
    tmp_path, model, lesson_request, monkeypatch
):
    def fail(*args,**kwargs):
        raise store.WorkerPersistenceError("Injected termination failure")
    monkeypatch.setattr(store,"finish_worker_run",fail)
    model.side_effect=[plan(),asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError) as captured:
        await run_lesson(lesson_request,db_path=tmp_path/"cancel.db")
    assert "audit persistence failed" in captured.value.__notes__[0]


@pytest.mark.asyncio
async def test_evaluator_fabricated_evidence_is_protocol_error(tmp_path, model, grading_request):
    from eduflow.api.model_client import InvalidModelResponseError
    invalid=evaluation()
    invalid["evidence_refs"]=["other-submission"]
    model.side_effect=[draft(),invalid]
    with pytest.raises(InvalidModelResponseError):
        await run_grading(grading_request,db_path=tmp_path/"evidence.db")
    assert model.call_count==2


@pytest.fixture
def executor_cases():
    frozen = Path(__file__).resolve().parents[1] / "data/synthetic/d8/executor_validation.json"
    operations = {"A_original": "PREPARE", "B_independent": "PREPARE",
                  "C_synthetic": "FICTIONAL_EXAMPLES"}
    # The historical negative checks the legacy Executor, before gate integration.
    operations["D_negative"] = "PREPARE"
    return {case["case_id"]: LessonRequest.model_validate(
                {**case["request"], "operation": operations[case["case_id"]]})
            for case in json.loads(frozen.read_text(encoding="utf-8"))["cases"]}


@pytest.mark.asyncio
async def test_executor_root_drafting_prompt_and_persistence(tmp_path, model, executor_cases):
    model.side_effect = [plan(), step_result()]
    db = tmp_path / "executor.db"
    result = await run_lesson(executor_cases["A_original"], db_path=db, run_id="executor")
    assert result.complete and result.completed_steps[0].content == step_result()["content"]
    data = json.loads(model.call_args_list[1].args[0]["messages"][1]["content"])
    assert data["completed_results"] == [] and data["step"]["dependencies"] == []
    instructions = data["execution_requirements"]
    for requirement in (
        "Draft the prospective teaching material", "intended goals, not proof of completed learning",
        "Do not require student responses or activity logs merely to draft",
        "label invented examples as fictional or illustrative",
        "factual claims about actual student performance or past events",
        "require supplied supporting evidence", "return recoverable_failure",
        "never fabricate attainment counts", "only after producing the requested material",
    ):
        assert requirement in instructions
    planner_data = json.loads(model.call_args_list[0].args[0]["messages"][1]["content"])
    assert "execution_requirements" not in planner_data
    run = store.get_worker_run(db, "executor")
    assert len(run["plans"]) == 1 and any(e["kind"] == "STEP_RESULT" for e in run["events"])
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT count(*) FROM student_facts").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_executor_preserves_labeled_fictional_draft(tmp_path, model, executor_cases):
    response = {**step_result(), "content": "Fictional example: a learner confuses condensation with evaporation.",
                "evidence_refs": ["water-note-1"]}
    model.side_effect = [plan(), response]
    result = await run_lesson(executor_cases["C_synthetic"], db_path=tmp_path/"fiction.db")
    assert result.complete
    assert result.completed_steps[0].content == response["content"]
    assert result.completed_steps[0].content.startswith("Fictional example:")


@pytest.mark.asyncio
async def test_executor_missing_attainment_evidence_stays_failure(tmp_path, model, executor_cases):
    failed = {**step_result(status="recoverable_failure"),
              "content": "Cannot determine an actual attainment count from concept notes.",
              "issues": ["Missing recorded student responses for the previous lesson."]}
    model.side_effect = [plan(), failed, plan(2), {**failed, "plan_revision": 2}]
    db = tmp_path / "negative.db"
    result = await run_lesson(executor_cases["D_negative"], db_path=db, run_id="negative")
    assert not result.complete and result.needs_teacher_review
    assert result.completed_steps == [] and result.termination_reason == "NON_PROGRESS"
    assert result.replans == 1 and result.step_attempts == 1 and model.call_count == 3
    run = store.get_worker_run(db, "negative")
    assert [p["revision"] for p in run["plans"]] == [1, 2]
    failures = [e["payload"]["result"] for e in run["events"] if e["kind"] == "STEP_RESULT"]
    assert len(failures) == 1
    assert all(r["status"] == "recoverable_failure" and r["content"] == failed["content"] for r in failures)
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT count(*) FROM student_facts").fetchone()[0] == 0


@pytest.mark.parametrize("status", ["succeeded", "recoverable_failure"])
def test_step_failure_code_is_optional_for_existing_results(status):
    from eduflow.workers.specialist_schemas import StepResult
    value = step_result(status=status)
    assert StepResult.model_validate(value).failure_code is None
    assert StepResult.model_validate({**value, "failure_code": None}).failure_code is None


@pytest.mark.parametrize("status,code", [
    ("succeeded", "INSUFFICIENT_EVIDENCE"), ("recoverable_failure", "UNKNOWN"),
])
def test_step_failure_code_rejects_invalid_combinations(status, code):
    from pydantic import ValidationError
    from eduflow.workers.specialist_schemas import StepResult
    with pytest.raises(ValidationError):
        StepResult.model_validate({**step_result(status=status), "failure_code": code})


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.asyncio
async def test_insufficient_evidence_terminates_without_replan(tmp_path, model, lesson_request, partial):
    steps = [step("s1"), step("s2", ["s1"])] if partial else [step("s1")]
    failed = {**step_result("s2" if partial else "s1", status="recoverable_failure"),
              "failure_code": "INSUFFICIENT_EVIDENCE",
              "content": "An actual attainment count cannot be determined.",
              "issues": ["Required student response records are unavailable."]}
    model.side_effect = [plan(steps=steps)] + ([step_result()] if partial else []) + [failed]
    db = tmp_path / "insufficient.db"
    result = await run_lesson(lesson_request, db_path=db, run_id="insufficient",
                              max_step_attempts=2 if partial else 1)
    assert not result.complete and result.needs_teacher_review
    assert result.termination_reason == "INSUFFICIENT_EVIDENCE" and result.replans == 0
    assert [s.step_id for s in result.completed_steps] == (["s1"] if partial else [])
    assert model.call_count == (3 if partial else 2)
    run = store.get_worker_run(db, "insufficient")
    assert run["status"] == "INCOMPLETE" and run["termination_reason"] == "INSUFFICIENT_EVIDENCE"
    assert len(run["plans"]) == 1
    assert not any(e["kind"] == "REPLAN_APPLIED" for e in run["events"])
    original = [e["payload"]["result"] for e in run["events"] if e["kind"] == "STEP_RESULT"][-1]
    assert original == failed
    assert run["events"][-1]["payload"] == {"status": "INCOMPLETE", "reason": "INSUFFICIENT_EVIDENCE"}
    executor_data = json.loads(model.call_args_list[-1].args[0]["messages"][1]["content"])
    assert "failure_code='INSUFFICIENT_EVIDENCE'" in executor_data["execution_requirements"]
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT count(*) FROM student_facts").fetchone()[0] == 0


@pytest.mark.parametrize("invalid", ["plan_id", "revision"])
@pytest.mark.asyncio
async def test_invalid_replan_identity_is_not_persisted(tmp_path, model, lesson_request, invalid):
    from eduflow.api.model_client import InvalidModelResponseError
    revised = plan(2)
    revised[invalid] = "replacement-plan" if invalid == "plan_id" else 3
    model.side_effect = [plan(), step_result(status="recoverable_failure"), revised]
    db = tmp_path / "invalid-replan.db"
    with pytest.raises(InvalidModelResponseError):
        await run_lesson(lesson_request, db_path=db, run_id="invalid-replan")
    run = store.get_worker_run(db, "invalid-replan")
    assert model.call_count == 3
    assert [p["revision"] for p in run["plans"]] == [1]
    assert run["plans"][0]["plan"]["plan_id"] == "plan-1"
    assert run["termination_reason"] == "INVALID_MODEL_OUTPUT"
    assert not any(e["kind"] == "REPLAN_APPLIED" for e in run["events"])
    rejections = [e["payload"] for e in run["events"] if e["kind"] == "MODEL_OUTPUT_REJECTED"]
    assert len(rejections) == 1
    assert rejections[0]["stage"] == "semantic"
    assert rejections[0]["call_number"] == 3
    assert rejections[0]["field_paths"] == [invalid]


def _with_content(text):
    return {**step_result(), "content": text}


@pytest.mark.asyncio
async def test_lesson_residue_gets_one_corrective_reanswer(tmp_path, model, lesson_request):
    leaked = "Revenue goes from $30 to $30 (wait, $3*10=30; let us use $2.50 instead)."
    model.side_effect = [plan(), _with_content(leaked), step_result()]
    db = tmp_path / "quality.db"
    result = await run_lesson(lesson_request, db_path=db, run_id="quality")
    assert result.complete and result.completed_steps[0].content == step_result()["content"]
    retry = json.loads(model.call_args_list[2].args[0]["messages"][1]["content"])
    assert retry["quality_correction"]["problems"] == [
        "content contains self-correction or working notes; give only the final material"]
    kinds = [event["kind"] for event in events(db, "quality")]
    assert "MODEL_OUTPUT_REJECTED" in kinds and "LESSON_QUALITY_RETRY" in kinds


@pytest.mark.asyncio
async def test_second_unreadable_lesson_answer_fails_closed(tmp_path, model, lesson_request):
    from eduflow.workers.lesson_preparation import LessonDraftQualityError
    leaked = "Let us use a smaller example (wait, that was wrong)."
    model.side_effect = [plan(), _with_content(leaked), _with_content(leaked)]
    with pytest.raises(LessonDraftQualityError):
        await run_lesson(lesson_request, db_path=tmp_path / "closed.db", run_id="closed")
    assert model.call_count == 3


def test_draft_quality_flags_what_readers_should_not_see():
    from types import SimpleNamespace
    from eduflow.workers.lesson_preparation import draft_quality_problems
    token = "risk:risk-case%3Aenr-1:1:attendance:att-7:1"
    catalog = {"note-1": {"kind": "teaching"}, token: {"kind": "attendance", "record_id": "att-7"}}
    def problems(content="Worked example: 2 + 2 = 4.", draft=None):
        return draft_quality_problems(content, draft, catalog)
    clean_code = "Lock m, then while (count == 0) { cv.wait(m); }; a condition-variable wait needs a loop."
    assert problems(clean_code, "Dear parent or guardian, please let me know if Tuesday suits you.") == []
    assert problems(f"Learning support: see [{token}].") == [
        "content contains raw citation keys; cite them only in evidence_refs"]
    assert problems("Learning support. Dear parent or guardian, we propose tutoring.") == [
        "content contains a family-facing message; put it only in intervention_message_draft"]
    for draft in ("Dear parent, we noted record att-7.", "Dear parent, reason DECLINING_GRADES applies."):
        assert problems(draft=draft) == [
            "intervention_message_draft contains record IDs or reason codes; describe them in plain words"]


@pytest.mark.asyncio
async def test_worker_calls_pass_the_pre_send_cost_check(tmp_path, model, lesson_request):
    model.side_effect = [plan(), step_result()]
    await run_lesson(lesson_request, db_path=tmp_path / "guard.db", run_id="guard")
    hooks = [call.args[0].get("before_send") for call in model.call_args_list]
    assert all(callable(hook) and hook.__name__ == "check_cloud_send" for hook in hooks)


def test_short_record_ids_match_only_whole_identifiers():
    from types import SimpleNamespace
    from eduflow.workers.lesson_preparation import draft_quality_problems
    catalog = {"risk:x": {"kind": "attendance", "record_id": "a"}}
    practice = "Practice: add 1/2 + 1/4."
    assert draft_quality_problems(practice, "Dear parent, we suggest weekly check-ins.", catalog) == []
    assert draft_quality_problems(practice, "Dear parent, record a (rev 1).", catalog) != []
