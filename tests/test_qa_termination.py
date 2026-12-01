"""D6 tool-loop termination contracts."""
import asyncio
import json
from unittest.mock import Mock

import httpx
import pytest
from pydantic import BaseModel

from eduflow.api.model_client import InvalidModelResponseError, usage_logger
from eduflow.api.schemas import TokenUsage
from eduflow.workers import qa

pytestmark = pytest.mark.asyncio
FINAL = {"answer": "Synthetic answer", "key_points": ["Synthetic point"], "needs_teacher_review": False}


def tool(code="EP0736", name="get_course_schedule"):
    key = "course_code" if name == "get_course_schedule" else "keyword"
    return {"function": {"name": name, "arguments": {key: code}}}


def reply(calls=None, final=FINAL):
    return {"message": {"role": "assistant", "content": json.dumps(final),
                        "tool_calls": calls or []}}, TokenUsage(input_tokens=10, output_tokens=2)


@pytest.fixture
def turns(monkeypatch, caplog):
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    sender = Mock()
    async def invoke(*args, **kwargs):
        result = sender()
        if isinstance(result, BaseException):
            raise result
        return result
    monkeypatch.setattr(qa, "request_model_turn", invoke)
    caplog.set_level("INFO", logger=usage_logger.name)
    return sender


def summary(caplog):
    records = [json.loads(r.getMessage()) for r in caplog.records if r.name == usage_logger.name]
    return records[-1]


async def test_final_first_and_final_last_stop(turns, caplog):
    turns.side_effect = [reply()]
    result, _ = await qa.run_qa("Explain this", max_turns=1)
    assert result.answer == FINAL["answer"]
    assert turns.call_count == 1
    assert summary(caplog)["termination_reason"] == "FINAL_ANSWER"
    turns.reset_mock()
    turns.side_effect = [reply([tool("ZZ1001")]), reply([tool("ZZ1002")]),
                         reply([tool("ZZ1003")]), reply()]
    result, usage = await qa.run_qa("Explain this")
    assert turns.call_count == 4
    assert usage.input_tokens == 40
    assert not result.needs_teacher_review


async def test_repeated_batch_stops_before_any_duplicate_execution(turns, caplog, monkeypatch):
    execute = Mock(wraps=qa.execute_tool_call)
    monkeypatch.setattr(qa, "execute_tool_call", execute)
    turns.side_effect = [reply([tool("EP0736")]),
                         reply([tool(" ep0736 "), tool("ZZ1002")])]
    result, usage = await qa.run_qa("When does EP0736 meet?")
    assert turns.call_count == 2
    assert execute.call_count == 1
    assert result.needs_teacher_review
    assert "Monday" in result.answer
    assert "repeated" in result.answer.lower()
    assert usage.input_tokens == 20
    event = summary(caplog)
    assert event["termination_reason"] == "REPEATED_TOOL_CALL"
    assert event["model_call_count"] == 2
    assert event["tool_execution_count"] == 1


async def test_exhaustion_and_separate_requests(turns, caplog):
    turns.side_effect = [reply([tool("EP0736")])]
    result, _ = await qa.run_qa("When does EP0736 meet?", max_turns=1)
    assert result.needs_teacher_review and "limit" in result.answer.lower()
    assert summary(caplog)["termination_reason"] == "MAX_TURNS_REACHED"
    turns.side_effect = [reply([tool("EP0736")]), reply()]
    result, _ = await qa.run_qa("When does EP0736 meet?", max_turns=2)
    assert not result.needs_teacher_review


async def test_document_budget_is_independent(turns):
    turns.side_effect = [reply([tool("EP0736")]),
                        reply(final={"source_id": "NONE"})]
    result, _ = await qa.run_qa("Course information", retrieve=lambda _: [], max_turns=1)
    assert turns.call_count == 2
    assert "Monday" in result.answer


@pytest.mark.parametrize("budget", [True, 0, -1, 1.5, "4", 5])
async def test_invalid_budget_rejected_before_model(turns, budget):
    with pytest.raises(ValueError):
        await qa.run_qa("Question", max_turns=budget)
    turns.assert_not_called()


async def test_invalid_final_timeout_and_cancellation_preserved(turns, caplog):
    turns.side_effect = [reply(final={"answer": "missing fields"})]
    with pytest.raises(InvalidModelResponseError):
        await qa.run_qa("Question")
    assert summary(caplog)["termination_reason"] == "INVALID_OUTPUT"
    for error in (httpx.ReadTimeout("fixture"), asyncio.CancelledError()):
        turns.side_effect = [error]
        with pytest.raises(type(error)):
            await qa.run_qa("Question")


async def test_signature_ignores_key_order_and_call_identity():
    class Arguments(BaseModel):
        first: str
        second: str
    call = qa.ProposedToolCall.model_validate(tool())
    one = Arguments.model_validate({"first":"a", "second":"b"})
    two = Arguments.model_validate({"second":"b", "first":"a"})
    assert qa.canonical_tool_signature(call, one) == qa.canonical_tool_signature(call, two)



async def test_repeat_without_evidence_requires_review(turns, caplog):
    turns.side_effect = [reply([tool("ZZ1001")]), reply([tool("ZZ1001")])]
    answer, _ = await qa.run_qa("Question")
    assert answer.needs_teacher_review and "Not Found" in answer.answer
    assert summary(caplog)["tool_execution_count"] == 1


async def test_nonconsecutive_reuse_requires_review(turns, caplog):
    turns.side_effect = [reply([tool("ZZ1001")]), reply([tool("ZZ1002")]),
                         reply([tool("ZZ1001")]), reply()]
    answer, _ = await qa.run_qa("Question")
    assert answer.needs_teacher_review
    assert summary(caplog)["tool_execution_count"] == 2
    assert turns.call_count == 3


async def test_repeat_detected_in_multitool_previous_batch(turns, monkeypatch):
    execute = Mock(wraps=qa.execute_tool_call)
    monkeypatch.setattr(qa, "execute_tool_call", execute)
    turns.side_effect = [reply([tool("ZZ1001"), tool("ZZ1002")]),
                         reply([tool("ZZ1003"), tool("zz1002")])]
    answer, _ = await qa.run_qa("Question")
    assert answer.needs_teacher_review
    assert execute.call_count == 2
    assert turns.call_count == 2
