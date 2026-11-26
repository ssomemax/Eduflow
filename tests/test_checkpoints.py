"""Exercise persistent graph state without model calls or approval effects."""
import asyncio
import json
import os
import sys

import pytest

from eduflow.api.api import app
from eduflow.api.schemas import TokenUsage
from eduflow.orchestration.checkpointing import open_checkpointer
from eduflow.orchestration.graph import build_graph, invoke_graph
from eduflow.workers import grading
from eduflow.workers.specialist_schemas import GradingOutcome


@pytest.mark.asyncio
async def test_lifespan_rejects_shared_business_and_checkpoint_path(tmp_path, monkeypatch):
    monkeypatch.setenv("EDUFLOW_MODEL", "test-model")
    db = tmp_path / "same.sqlite"
    monkeypatch.setenv("EDUFLOW_BUSINESS_DB", str(db))
    monkeypatch.setenv("EDUFLOW_CHECKPOINT_DB", str(db))
    with pytest.raises(ValueError, match="separate"):
        async with app.router.lifespan_context(app):
            pytest.fail("A shared database reached application startup")
    assert not db.exists()


@pytest.mark.asyncio
async def test_checkpointed_grading_retains_fanout_and_typed_results(tmp_path, monkeypatch):
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "data/synthetic/d7/workflows.json"
    grade = json.loads(source.read_text(encoding="utf-8"))["grading_request"]
    grades = [grade, {**grade, "submission_id": "second-synthetic-submission"}]

    async def incomplete(request, *, db_path, run_id):
        return GradingOutcome(
            run_id=run_id, status="incomplete", termination_reason="MAX_ATTEMPTS_REACHED",
            result=None, usage=TokenUsage(input_tokens=None, output_tokens=None),
        )

    monkeypatch.setattr(grading, "run_grading", incomplete)
    business = tmp_path / "business.sqlite"
    config = {"configurable": {"thread_id": "grading-thread"}}
    async with open_checkpointer(tmp_path / "checkpoint.sqlite", business_path=business) as saver:
        graph = build_graph(db_path=business, checkpointer=saver)
        result = await invoke_graph(graph, {
            "request_id": "grading-request", "intent": "GRADING", "grading_requests": grades,
        }, thread_id="grading-thread")
        checkpoints = [state async for state in graph.aget_state_history(config)]
        assert checkpoints[0].values["ordered_results"] == result.results
        assert [item.submission_id for item in result.results] == [g["submission_id"] for g in grades]
        assert any(len(state.tasks) == 2 for state in checkpoints)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["completed_graph", "interrupt_probe"])
async def test_checkpoint_reopens_in_a_second_process(tmp_path, mode):
    worker = """
import asyncio, json, sys
from typing import TypedDict
from eduflow.api.api import app
from eduflow.orchestration.graph import invoke_graph
from langgraph.graph import START, END, StateGraph
from langgraph.types import Command, interrupt

class ProbeState(TypedDict, total=False):
    marker: str
    acknowledgement: str

def pause(state):
    return {"acknowledgement": interrupt({"marker": state["marker"]})}

async def main():
    mode, phase = sys.argv[1:]
    config = {"configurable": {"thread_id": "d9-test-thread"}}
    async with app.router.lifespan_context(app):
        if mode == "completed_graph":
            graph = app.state.worker_graph
            if phase == "start":
                await invoke_graph(graph, {"request_id": "recover-request", "intent": "UNKNOWN"},
                                   thread_id="d9-test-thread")
            saved = await graph.aget_state(config)
            result = saved.values["ordered_results"][0]
            print(json.dumps([result.request_id, result.task_id, result.status]))
        else:
            builder = StateGraph(ProbeState)
            builder.add_node("pause", pause)
            builder.add_edge(START, "pause")
            builder.add_edge("pause", END)
            graph = builder.compile(checkpointer=app.state.worker_graph.checkpointer)
            if phase == "start":
                result = await graph.ainvoke({"marker": "synthetic"}, config=config)
                assert result["__interrupt__"][0].value == {"marker": "synthetic"}
                print(json.dumps(result["marker"]))
            else:
                saved = await graph.aget_state(config)
                assert saved.next == ("pause",)
                result = await graph.ainvoke(Command(resume="resumed"), config=config)
                print(json.dumps([result["marker"], result["acknowledgement"]]))

asyncio.run(main())
"""
    checkpoint = tmp_path / "checkpoints.sqlite"
    business = tmp_path / "business.sqlite"
    env = dict(os.environ, EDUFLOW_MODEL="test-model",
               EDUFLOW_CHECKPOINT_DB=str(checkpoint), EDUFLOW_BUSINESS_DB=str(business))
    env.pop("EDUFLOW_RETRIEVAL_INDEX", None)

    async def run(phase):
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c", worker, mode, phase, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode == 0, stderr.decode()
        return json.loads(stdout)

    first = await run("start")
    assert checkpoint.is_file() and not business.exists()
    second = await run("reopen")
    if mode == "completed_graph":
        assert first == second
        assert first[0] == "recover-request" and first[2] == "CLARIFICATION_REQUIRED"
    else:
        assert first == "synthetic" and second == ["synthetic", "resumed"]
