import json

import httpx
import pytest

from eduflow.api.model_client import InvalidModelResponseError, request_model_turn, validate_model_config
from eduflow.workers.qa import validate_tool_batch


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("EDUFLOW_MODEL_PROVIDER", "gemini")
    monkeypatch.setenv("EDUFLOW_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("EDUFLOW_MODEL_CONTEXT_TOKENS", "4096")
    monkeypatch.setenv("EDUFLOW_MODEL_OUTPUT_TOKENS", "2048")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key-for-test")


async def turn(client, messages=None, **kwargs):
    return await request_model_turn(
        client, base_url="http://127.0.0.1:11434", model="gemini-3.8-flash",
        messages=messages or [{"role": "system", "content": "Return an object."},
                              {"role": "user", "content": "A synthetic assignment."}],
        **kwargs,
    )


def reply(message, reason="stop"):
    return httpx.Response(200, json={
        "choices": [{"message": {"role": "assistant", **message}, "finish_reason": reason}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8},
    })


@pytest.mark.asyncio
async def test_gemini_sends_explicit_schema_and_normalizes_usage(gemini):
    schema = {"type": "object", "properties": {"score": {"type": "number"}}}

    def provider(request):
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        assert request.headers["Authorization"] == "Bearer dummy-key-for-test"
        body = json.loads(request.content)
        assert body["model"] == "gemini-3.8-flash"
        assert body["max_tokens"] == 2048
        assert body["reasoning_effort"] == "low"
        assert body["response_format"] == {"type": "json_object"}
        assert json.dumps(schema, separators=(",", ":")) in body["messages"][0]["content"]
        return reply({"content": '{"score":8}'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        result, usage = await turn(client, response_schema=schema)

    assert result["message"]["content"] == '{"score":8}'
    assert result["done_reason"] == "stop"
    assert usage.model_dump() == {"input_tokens": 12, "output_tokens": 8}


@pytest.mark.asyncio
async def test_gemini_tool_signature_survives_two_turns_without_relaxing_qa(gemini):
    signature = {"google": {"thought_signature": "opaque-test-value"}}
    tool = {"id": "call-1", "type": "function",
            "function": {"name": "get_course_schedule", "arguments": '{"course_code":"EP0736"}'},
            "extra_content": signature}
    messages = [{"role": "user", "content": "When does EP0736 meet?"}]
    calls = 0

    def provider(request):
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        if calls == 1:
            return reply({"content": None, "tool_calls": [tool]}, "tool_calls")
        assert body["messages"][-2]["tool_calls"] == [tool]
        assert body["messages"][-1] == {
            "role": "tool", "tool_call_id": "call-1", "content": '{"location":"T12A406"}',
        }
        return reply({"content": '{"answer":"T12A406"}'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        result, _ = await turn(client, messages, tools=[])
        assistant = result["message"]
        batch = validate_tool_batch(assistant["tool_calls"])
        assert batch[0][0].id == "call-1"
        assert "extra_content" not in assistant["tool_calls"][0]
        messages.extend([assistant, {"role": "tool", "tool_name": "get_course_schedule",
                                     "tool_call_id": "call-1", "content": '{"location":"T12A406"}'}])
        answer, _ = await turn(client, messages, tools=[])

    assert calls == 2
    assert answer["message"]["content"] == '{"answer":"T12A406"}'


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [402, 429])
async def test_gemini_quota_or_billing_failure_is_not_retried(gemini, status):
    calls = 0

    def provider(request):
        nonlocal calls
        calls += 1
        return httpx.Response(status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        with pytest.raises(httpx.HTTPStatusError) as error:
            await turn(client)
    assert calls == 1
    assert error.value.response.status_code == status


@pytest.mark.asyncio
@pytest.mark.parametrize(("message", "reason"), [
    ({"content": '{"score":8}'}, "length"),
    ({"content": None, "refusal": "blocked"}, "stop"),
])
async def test_gemini_rejects_unsafe_terminal_output(gemini, message, reason):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: reply(message, reason))
    ) as client:
        with pytest.raises(InvalidModelResponseError):
            await turn(client)


def test_gemini_requires_server_key(gemini, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        validate_model_config()
