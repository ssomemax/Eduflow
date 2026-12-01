"""D8 routing, Send, reducers, invocation isolation, and failure boundaries."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from langgraph.graph import StateGraph, START
from langgraph.types import Send
from pydantic import ValidationError

from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.orchestration.graph import (
    build_graph, invoke_graph, GraphExecutionLimitError, GraphIntegrityError, aggregate_results,
)
from eduflow.orchestration.schemas import GraphRequest, GraphState, RoutingDecision
from eduflow.router.routing import classify_request, dispatch
from eduflow.workers import qa, grading, lesson_preparation
from eduflow.workers.specialist_schemas import GradingOutcome, LessonResult

pytestmark=pytest.mark.asyncio


def fixture():
    return json.loads((Path(__file__).resolve().parents[1]/"data/synthetic/d7/workflows.json").read_text(encoding="utf-8"))


def request(intent="QA", count=1, request_id="request-1"):
    value={"request_id":request_id,"intent":intent}
    if intent=="QA":
        value["message"]="When does EP0736 meet?"
    elif intent=="GRADING":
        entries=[]
        for n in range(count):
            entry=fixture()["grading_request"]
            entry["student_id"]=f"fictional-student-{n}"
            entry["submission_id"]=f"fictional-submission-{n}"
            entries.append(entry)
        value["grading_requests"]=entries
    elif intent=="LESSON_PREP":
        value["lesson_request"]={**fixture()["lesson_request"], "operation":"PREPARE"}
    else:
        value["message"]="An unsupported task"
    return value


def grading_output(run_id):
    return GradingOutcome(
        run_id=run_id,status="incomplete",termination_reason="MAX_ATTEMPTS_REACHED",result=None,
        usage=TokenUsage(input_tokens=1,output_tokens=1),
    )


@pytest.fixture
def workers(monkeypatch):
    qa_mock=AsyncMock(return_value=(
        TeachingAnswer(answer="Synthetic answer",key_points=["Synthetic point"],needs_teacher_review=False),
        TokenUsage(input_tokens=4,output_tokens=2),
    ))
    async def grade(input, **kwargs):
        return grading_output(kwargs["run_id"])
    grade_mock=AsyncMock(side_effect=grade)
    lesson_mock=AsyncMock()
    monkeypatch.setattr(qa,"run_qa",qa_mock)
    monkeypatch.setattr(grading,"run_grading",grade_mock)
    monkeypatch.setattr(lesson_preparation,"run_lesson",lesson_mock)
    return qa_mock,grade_mock,lesson_mock


async def test_compile_qa_and_explicit_fallback(tmp_path, workers):
    graph=build_graph(db_path=tmp_path/"graph.db")
    result=await invoke_graph(graph,request())
    assert result.results[0].worker_type=="RAG_QA"
    assert result.results[0].status=="SUCCEEDED"
    assert workers[0].await_count==1
    workers[1].assert_not_awaited()
    result=await invoke_graph(graph,request("UNKNOWN"))
    assert result.results[0].clarification
    assert result.results[0].status=="CLARIFICATION_REQUIRED"


async def test_grading_and_lesson_route_only_selected_worker(tmp_path, workers):
    graph=build_graph(db_path=tmp_path/"graph.db")
    result=await invoke_graph(graph,request("GRADING"))
    assert result.results[0].worker_type=="ASSIGNMENT_GRADING"
    assert result.results[0].status=="INCOMPLETE"
    assert result.results[0].assignment_id=="fictional-counter"
    workers[0].assert_not_awaited()
    lesson_data={
        "run_id":"unused","complete":False,"needs_teacher_review":True,
        "termination_reason":"MAX_REPLANS_REACHED",
        "plan":{"plan_id":"p1","revision":1,"steps":[{"step_id":"s1","description":"Teach",
                  "expected_output":"Exercise","dependencies":[]}]},
        "completed_steps":[],"step_attempts":1,"replans":1,
        "usage":{"input_tokens":1,"output_tokens":1},
    }
    async def lesson(input,**kwargs):
        return LessonResult.model_validate({**lesson_data,"run_id":kwargs["run_id"]})
    workers[2].side_effect=lesson
    result=await invoke_graph(graph,request("LESSON_PREP"))
    assert result.results[0].worker_type=="LESSON_PREPARATION"
    assert workers[1].await_count==1


async def test_dispatch_has_one_scoped_send_per_assignment():
    value=GraphRequest.model_validate(request("GRADING",3))
    state={"request":value,"request_id":value.request_id,"invocation_id":"invocation"}
    from eduflow.router.routing import route_request
    state.update(route_request(state))
    sends=dispatch(state)
    assert len(sends)==3 and all(isinstance(item,Send) for item in sends)
    assert {item.node for item in sends}=={"grading"}
    assert {item.arg["task"].input.submission_id for item in sends}=={
        "fictional-submission-0","fictional-submission-1","fictional-submission-2",
    }
    assert all(set(item.arg)=={"task"} for item in sends)


async def test_send_reducer_parallel_overlap_and_deterministic_order(tmp_path, workers):
    active=0
    peak=0
    all_started=asyncio.Event()
    snapshots=[]
    async def grade(input,**kwargs):
        nonlocal active,peak
        active+=1
        peak=max(peak,active)
        snapshots.append(input)
        if active==3:
            all_started.set()
        await asyncio.wait_for(all_started.wait(),2)
        await asyncio.sleep((2-int(input.student_id.rsplit("-",1)[-1]))*0.005)
        active-=1
        return grading_output(kwargs["run_id"])
    workers[1].side_effect=grade
    result=await invoke_graph(build_graph(db_path=tmp_path/"graph.db"),request("GRADING",3))
    assert peak==3
    assert len(result.results)==3
    assert [r.submission_id for r in result.results]==[
        "fictional-submission-0","fictional-submission-1","fictional-submission-2",
    ]
    assert len({r.task_id for r in result.results})==3
    assert all(len(s.submission_evidence)==5 for s in snapshots)


@pytest.mark.parametrize("count",[0,11])
async def test_batch_bounds_rejected(tmp_path,count):
    with pytest.raises(ValidationError):
        await invoke_graph(build_graph(db_path=tmp_path/"graph.db"),request("GRADING",count))


async def test_duplicate_submission_rejected(tmp_path):
    value=request("GRADING",2)
    value["grading_requests"][1]=value["grading_requests"][0]
    with pytest.raises(ValidationError):
        await invoke_graph(build_graph(db_path=tmp_path/"graph.db"),value)


async def test_expected_failure_does_not_erase_siblings(tmp_path,workers):
    async def grade(input,**kwargs):
        if input.student_id.endswith("1"):
            raise httpx.ReadTimeout("synthetic-private-provider-detail")
        return grading_output(kwargs["run_id"])
    workers[1].side_effect=grade
    result=await invoke_graph(build_graph(db_path=tmp_path/"graph.db"),request("GRADING",3))
    assert len(result.results)==3
    assert [r.status for r in result.results]==["INCOMPLETE","TIMED_OUT","INCOMPLETE"]
    assert result.results[1].error.code=="MODEL_TIMEOUT"
    assert "private-provider" not in result.model_dump_json()


async def test_programming_error_and_cancellation_propagate(tmp_path,workers):
    graph=build_graph(db_path=tmp_path/"graph.db")
    for error in (RuntimeError("programming fault"),asyncio.CancelledError()):
        workers[1].side_effect=error
        with pytest.raises(type(error)):
            await invoke_graph(graph,request("GRADING"))


async def test_reused_compiled_graph_invocations_are_isolated(tmp_path,workers):
    graph=build_graph(db_path=tmp_path/"graph.db")
    first,second=await asyncio.gather(invoke_graph(graph,request(request_id="one")),
                                      invoke_graph(graph,request(request_id="two")))
    assert len(first.results)==len(second.results)==1
    assert first.results[0].request_id=="one" and second.results[0].request_id=="two"
    assert first.results[0].task_id!=second.results[0].task_id


async def test_invalid_router_output_is_not_unknown(tmp_path,workers):
    from eduflow.router.routing import RoutingProtocolError
    graph=build_graph(db_path=tmp_path/"graph.db",router=lambda value:{"intent":"UNRECOGNIZED"})
    with pytest.raises(RoutingProtocolError):
        await invoke_graph(graph,request())
    workers[0].assert_not_awaited()


async def test_router_transport_failure_is_not_unknown(tmp_path,workers):
    def unavailable(value):
        raise httpx.ConnectError("fixture")
    with pytest.raises(httpx.ConnectError):
        await invoke_graph(build_graph(db_path=tmp_path/"graph.db",router=unavailable),request())


async def test_ambiguous_payload_clarifies(tmp_path,workers):
    value=request()
    value["grading_requests"]=request("GRADING")["grading_requests"]
    result=await invoke_graph(build_graph(db_path=tmp_path/"graph.db"),value)
    assert result.results[0].status=="CLARIFICATION_REQUIRED"
    workers[0].assert_not_awaited()
    workers[1].assert_not_awaited()


async def test_recursion_config_and_controlled_failure(tmp_path,workers):
    graph=build_graph(db_path=tmp_path/"graph.db")
    with pytest.raises(GraphExecutionLimitError):
        await invoke_graph(graph,request(),recursion_limit=1)
    cyclic=StateGraph(GraphState)
    cyclic.add_node("again",lambda state:{})
    cyclic.add_edge(START,"again")
    cyclic.add_edge("again","again")
    with pytest.raises(GraphExecutionLimitError):
        await invoke_graph(cyclic.compile(),request(),recursion_limit=3)


async def test_configuration_passed_to_ainvoke():
    class Graph:
        async def ainvoke(self,state,config):
            assert config["recursion_limit"]==16 and config["max_concurrency"]==3
            assert config["callbacks"]==[]
            return {"ordered_results":[]}
    with pytest.raises(GraphIntegrityError):
        await invoke_graph(Graph(),request())


async def test_aggregation_rejects_duplicate_or_missing_results():
    from eduflow.router.routing import route_request
    value=GraphRequest.model_validate(request())
    state={"request":value,"request_id":value.request_id,"invocation_id":"invocation"}
    state.update(route_request(state))
    with pytest.raises(GraphIntegrityError):
        aggregate_results({**state,"results":[]})


async def test_worker_result_identity_must_match_task(tmp_path,workers):
    workers[1].return_value=grading_output("different-run")
    workers[1].side_effect=None
    with pytest.raises(GraphIntegrityError):
        await invoke_graph(build_graph(db_path=tmp_path/"graph.db"),request("GRADING"))


async def test_graph_preserves_real_grading_ledger_and_proposal_boundaries(tmp_path,monkeypatch):
    from eduflow.storage.sqlite_store import get_worker_run
    from eduflow.workers import specialist_runtime as runtime
    import sqlite3

    monkeypatch.setenv("EDUFLOW_MODEL","fixture-model")
    async def provider(client,**kwargs):
        data=json.loads(kwargs["messages"][1]["content"])
        item=data["request"]
        rubric=item["rubric"]
        refs=[next(iter(item["submission_evidence"]))]
        if "draft" in data:
            answer={"passed":True,"issues":[],"evidence_refs":refs,
                    "suggested_corrections":[],"reflection_summary":"Synthetic rubric check passed.",
                    "criterion_judgments":[
                        {"criterion_id": criterion["criterion_id"], "score": criterion["maximum"],
                         "evidence": {"kind": "observed", "refs": refs}, "deductions": []}
                        for criterion in rubric["criteria"]
                    ]}
        else:
            answer={
                "submission_id":item["submission_id"],"submission_revision":item["submission_revision"],
                "rubric_id":rubric["rubric_id"],"rubric_version":rubric["version"],
                "rubric_assessments":[
                    {"criterion_id":criterion["criterion_id"],"score":criterion["maximum"],
                     "evidence_refs":refs,"explanation":"Synthetic evidence observation"}
                    for criterion in rubric["criteria"]
                ],
                "feedback_draft":"Synthetic feedback draft","uncertainty":[],
                "needs_teacher_review":True,
            }
        await asyncio.sleep(0)
        return {"message":{"role":"assistant","content":json.dumps(answer)}},TokenUsage(input_tokens=10,output_tokens=2)
    monkeypatch.setattr(runtime,"request_model_turn",provider)
    db=tmp_path/"ledger.db"
    response=await invoke_graph(build_graph(db_path=db),request("GRADING",3))
    assert response.status=="COMPLETED"
    for result in response.results:
        run=get_worker_run(db,result.task_id)
        assert run["status"]=="SUCCEEDED"
        assert result.output.result.needs_teacher_review
        assert result.output.result.submission_id==result.submission_id
        assert result.output.usage.input_tokens==20
        assert [event["kind"] for event in run["events"]].count("EVALUATION")==1
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT COUNT(*) FROM worker_runs").fetchone()[0]==3
        assert connection.execute("SELECT COUNT(*) FROM student_facts").fetchone()[0]==0


async def test_graph_preserves_qa_repeat_termination(tmp_path,monkeypatch):
    monkeypatch.setenv("EDUFLOW_MODEL","fixture-model")
    sender=AsyncMock(return_value=(
        {"message":{"role":"assistant","content":"","tool_calls":[{"function":{
            "name":"get_course_schedule","arguments":{"course_code":"EP0736"},
        }}]}},
        TokenUsage(input_tokens=8,output_tokens=2),
    ))
    monkeypatch.setattr(qa,"request_model_turn",sender)
    result=await invoke_graph(build_graph(db_path=tmp_path/"unused.db"),request())
    assert sender.await_count==2
    assert result.results[0].output.result.needs_teacher_review
    assert "repeated" in result.results[0].output.result.answer.lower()


async def test_tracing_is_disabled_even_with_environment_enabled(tmp_path,workers,monkeypatch):
    from langsmith.run_helpers import get_tracing_context
    monkeypatch.setenv("LANGSMITH_TRACING","true")
    async def answer(*args,**kwargs):
        assert get_tracing_context()["enabled"] is False
        return TeachingAnswer(answer="Synthetic",key_points=["Synthetic"],needs_teacher_review=False),TokenUsage(
            input_tokens=1,output_tokens=1,
        )
    workers[0].side_effect=answer
    await invoke_graph(build_graph(db_path=tmp_path/"unused.db"),request())


async def test_aggregate_rejects_duplicate_results(tmp_path,workers):
    from eduflow.router.routing import route_request
    value=GraphRequest.model_validate(request())
    state={"request":value,"request_id":value.request_id,"invocation_id":"invocation"}
    state.update(route_request(state))
    response=await invoke_graph(build_graph(db_path=tmp_path/"unused.db"),value)
    result=response.results[0].model_copy(update={"task_id":state["tasks"][0].task_id})
    with pytest.raises(GraphIntegrityError):
        aggregate_results({**state,"results":[result,result]})


@pytest.mark.parametrize("field,value", [
    ("recursion_limit",0),("recursion_limit",True),
    ("max_concurrency",0),("max_concurrency",True),
])
async def test_invalid_graph_config_precedes_execution(tmp_path,workers,field,value):
    with pytest.raises(ValueError):
        await invoke_graph(build_graph(db_path=tmp_path/"unused.db"),request(),**{field:value})
    workers[0].assert_not_awaited()


async def test_router_cannot_change_scoped_worker_type(tmp_path,workers):
    from eduflow.router.routing import RoutingProtocolError
    graph=build_graph(db_path=tmp_path/"unused.db",router=lambda value:RoutingDecision(
        intent="LESSON_PREP",reason="Wrong decision",
    ))
    with pytest.raises(RoutingProtocolError):
        await invoke_graph(graph,request())
    workers[2].assert_not_awaited()


async def test_identity_validator_rejects_mismatched_task_input():
    from eduflow.orchestration.schemas import TaskSnapshot
    with pytest.raises(ValidationError):
        TaskSnapshot(
            request_id="r",task_id="t",position=0,worker_type="ASSIGNMENT_GRADING",
            input="unvalidated assignment",
        )


async def test_proposed_grade_without_a_result_is_integrity_error(tmp_path,workers):
    async def impossible(input,**kwargs):
        return grading_output(kwargs["run_id"]).model_copy(update={"status":"proposed"})
    workers[1].side_effect=impossible
    with pytest.raises(GraphIntegrityError):
        await invoke_graph(build_graph(db_path=tmp_path/"unused.db"),request("GRADING"))
