import json

import httpx
import pytest

from eduflow.api.model_client import InvalidModelResponseError, request_model_turn, validate_model_config
from eduflow.workers.qa import SourceSelection, TOOL_DEFINITIONS, validate_tool_batch


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("EDUFLOW_MODEL_PROVIDER", "gemini")
    monkeypatch.delenv("EDUFLOW_CLOUD_PROVIDER", raising=False)
    monkeypatch.setenv("EDUFLOW_CLOUD_REASONING_EFFORT", "low")
    monkeypatch.delenv("EDUFLOW_CLOUD_API_KEY", raising=False)
    monkeypatch.delenv("EDUFLOW_CLOUD_MODEL", raising=False)
    monkeypatch.delenv("EDUFLOW_CLOUD_BASE_URL", raising=False)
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
    schema = {"title": "Grade response", "type": "object", "properties": {"score": {"type": "number"}}}

    def provider(request):
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        assert request.headers["Authorization"] == "Bearer dummy-key-for-test"
        body = json.loads(request.content)
        assert body["model"] == "gemini-3.5-flash-lite"
        assert body["max_tokens"] == 2048
        assert body["reasoning_effort"] == "low"
        assert body["response_format"] == {
            "type": "json_schema",
            "json_schema": {
                "name": "Grade_response", "strict": True,
                "schema": {**schema, "additionalProperties": False, "required": ["score"]},
            },
        }
        assert json.dumps(schema, separators=(",", ":")) in body["messages"][0]["content"]
        return reply({"content": '{"score":8}'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        result, usage = await turn(client, response_schema=schema)

    assert result["message"]["content"] == '{"score":8}'
    assert result["done_reason"] == "stop"
    assert usage.model_dump() == {"input_tokens": 12, "output_tokens": 8}


@pytest.mark.asyncio
async def test_gemini_cleans_nested_schema_without_mutating_local_contract(gemini):
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "additionalProperties": False,
        "properties": {"pattern": {"$ref": "#/$defs/Entry"}},
        "$defs": {"Entry": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "label": {"minLength": 1, "maxLength": 12, "pattern": r"\S", "type": "string"},
                "state": {"anyOf": [{"const": "OK", "type": "string"}, {"type": "null"}], "default": None},
            },
        }},
    }
    original = json.dumps(schema)

    def provider(request):
        sent = json.loads(request.content)["response_format"]["json_schema"]["schema"]
        assert sent["type"] == "object"
        assert sent["additionalProperties"] is False
        assert "$schema" not in sent
        assert sent["properties"] == {"pattern": {"$ref": "#/$defs/Entry"}}
        entry = sent["$defs"]["Entry"]
        assert entry["additionalProperties"] is False
        assert entry["required"] == ["label", "state"]
        assert entry["properties"] == {
            "label": {"type": "string"},
            "state": {"anyOf": [{"enum": ["OK"], "type": "string"}, {"type": "null"}]},
        }
        return reply({"content": '{"pattern":{"label":"X","state":"OK"}}'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        await turn(client, response_schema=schema)
    assert json.dumps(schema) == original


@pytest.mark.asyncio
async def test_gemini_without_explicit_schema_uses_json_object(gemini):
    def provider(request):
        assert json.loads(request.content)["response_format"] == {"type": "json_object"}
        return reply({"content": "{}"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        await turn(client)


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

@pytest.mark.asyncio
async def test_cloud_custom_base_and_omitted_reasoning(gemini, monkeypatch):
    monkeypatch.delenv("EDUFLOW_MODEL_PROVIDER")  # another host needs a custom provider, never a built-in one
    monkeypatch.setenv("EDUFLOW_CLOUD_PROVIDER", "compatible")
    monkeypatch.setenv("EDUFLOW_CLOUD_MODEL", "custom-model")
    monkeypatch.setenv("EDUFLOW_CLOUD_BASE_URL", "https://example.test/v1/")
    monkeypatch.setenv("EDUFLOW_CLOUD_API_KEY", "dummy-preferred")
    monkeypatch.delenv("EDUFLOW_CLOUD_REASONING_EFFORT")
    def provider(request):
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer dummy-preferred"
        assert "reasoning_effort" not in json.loads(request.content)
        return reply({"content": '{"ok":true}'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        await turn(client)


@pytest.mark.asyncio
async def test_ollama_is_default_even_with_legacy_gemini_key(gemini, monkeypatch):
    monkeypatch.delenv("EDUFLOW_MODEL_PROVIDER")
    monkeypatch.setenv("PACKET_API_KEY", "unused-packet-key")
    def provider(request):
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        assert "Authorization" not in request.headers
        return httpx.Response(200, json={"message": {"content": "{}"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        await turn(client)


@pytest.fixture
def packet(gemini, monkeypatch):
    monkeypatch.delenv("EDUFLOW_MODEL_PROVIDER")
    monkeypatch.setenv("EDUFLOW_CLOUD_PROVIDER", "packet")
    monkeypatch.setenv("PACKET_API_KEY", "dummy-packet-key")
    monkeypatch.delenv("EDUFLOW_CLOUD_REASONING_EFFORT")


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "/", "/chat/completions/"])
async def test_packet_uses_openai_chat_and_omits_unset_reasoning(packet, monkeypatch, suffix):
    monkeypatch.setenv("EDUFLOW_CLOUD_BASE_URL", "https://api.packet.ai/v1" + suffix)

    def provider(request):
        assert str(request.url) == "https://api.packet.ai/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer dummy-packet-key"
        assert "x-goog-api-key" not in request.headers
        body = json.loads(request.content)
        assert body["model"] == "deepseek-ai-deepseek-v4-1-flash-1017"
        assert body["response_format"] == {"type": "json_object"}
        assert not {"reasoning_effort", "think", "options"} & body.keys()
        return reply({"content": '{"source_id":"NONE"}'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        result, usage = await turn(client, response_schema=SourceSelection.model_json_schema())
    assert SourceSelection.model_validate_json(result["message"]["content"]).source_id == "NONE"
    assert usage.model_dump() == {"input_tokens": 12, "output_tokens": 8}


@pytest.mark.asyncio
async def test_custom_cloud_requires_explicit_key_and_model(gemini, monkeypatch):
    monkeypatch.delenv("EDUFLOW_MODEL_PROVIDER")  # a custom provider is selected by EDUFLOW_CLOUD_PROVIDER alone
    monkeypatch.setenv("EDUFLOW_CLOUD_PROVIDER", "compatible")
    monkeypatch.setenv("EDUFLOW_CLOUD_BASE_URL", "https://example.test/proxy/v1")
    with pytest.raises(RuntimeError, match="EDUFLOW_CLOUD_MODEL"):
        validate_model_config()
    monkeypatch.setenv("EDUFLOW_CLOUD_MODEL", "custom-model")
    with pytest.raises(RuntimeError, match="EDUFLOW_CLOUD_API_KEY"):
        validate_model_config()
    monkeypatch.setenv("EDUFLOW_CLOUD_API_KEY", "custom-key")

    def provider(request):
        assert str(request.url) == "https://example.test/proxy/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer custom-key"
        assert json.loads(request.content)["model"] == "custom-model"
        return reply({"content": "{}"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        await turn(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ['Source selected: {"source_id":"NONE"}',
                                    '```json\n{"source_id":"NONE"}\n```'])
async def test_packet_tool_continuation_replays_id_and_normalizes_json(packet, content):
    calls = 0
    messages = [{"role": "user", "content": "Check the schedule for EP0736."}]
    wire_tool = {"id": "call-1", "type": "function",
                 "function": {"name": "get_course_schedule", "arguments": '{"course_code":"EP0736"}'}}

    def provider(request):
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        assert body["tools"] == TOOL_DEFINITIONS
        assert "response_format" not in body
        if calls == 1:
            return reply({"content": None, "reasoning_content": "tool context",
                          "tool_calls": [{**wire_tool, "extra_content": {"google": {"thought_signature": "x"}}}]},
                         "tool_calls")
        assert body["messages"][-2]["tool_calls"] == [wire_tool]
        assert body["messages"][-2]["reasoning_content"] == "tool context"
        assert "_gemini_tool_metadata" not in body["messages"][-2]
        assert body["messages"][-1] == {"role": "tool", "tool_call_id": "call-1", "content": "{}"}
        return reply({"content": content})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        result, _ = await turn(client, messages, tools=TOOL_DEFINITIONS)
        assert validate_tool_batch(result["message"]["tool_calls"])[0][0].id == "call-1"
        messages.extend([result["message"], {"role": "tool", "tool_call_id": "call-1", "content": "{}"}])
        result, _ = await turn(client, messages, tools=TOOL_DEFINITIONS)

    assert SourceSelection.model_validate_json(result["message"]["content"]).source_id == "NONE"


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ['[{"source_id":"NONE"}]', '{"source_id":"NONE"} {"source_id":"other"}'])
async def test_cloud_keeps_ambiguous_json_invalid(packet, content):
    transport = httpx.MockTransport(lambda request: reply({"content": content}))
    async with httpx.AsyncClient(transport=transport) as client:
        result, _ = await turn(client, tools=TOOL_DEFINITIONS)
    assert result["message"]["content"] == content


@pytest.mark.asyncio
@pytest.mark.parametrize("daily", [False, True])
async def test_evaluation_gateway_retries_or_halts_429(tmp_path, monkeypatch, daily):
    import sys
    monkeypatch.syspath_prepend("evals")
    import p2_cloud_eval as evaluation
    gateway = evaluation.Gateway(tmp_path, 8)
    sleeps = []
    now = 0.0

    async def sleep(delay):
        nonlocal now
        sleeps.append(delay)
        now += delay

    monkeypatch.setattr(evaluation, "monotonic", lambda: now)
    monkeypatch.setattr(evaluation.asyncio, "sleep", sleep)
    starts = []

    async def post(client, url, **kwargs):
        starts.append(now)
        if len(starts) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"},
                                  text="GenerateRequestsPerDay" if daily else "rate limited")
        return httpx.Response(200, json={"usage": {"prompt_tokens": 3, "completion_tokens": 2}})

    async with httpx.AsyncClient() as client:
        response = await gateway.post(post, client, evaluation.cloud_settings()[0],
                                      json={"messages": [{"role": "user"}]})
    if daily:
        assert (response.status_code, gateway.halted, starts) == (429, "daily_quota", [0])
    else:
        assert (response.status_code, starts) == (200, [0, 7])
        assert gateway.records[-1]["prompt_tokens"] == 3


def test_leftover_cloud_key_never_selects_a_cloud_provider(monkeypatch):
    from eduflow.api.model_client import _model_provider

    for name in ("EDUFLOW_MODEL_PROVIDER", "EDUFLOW_CLOUD_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EDUFLOW_MODEL", "qwen3.5:9b")
    monkeypatch.setenv("EDUFLOW_CLOUD_API_KEY", "leftover-evaluation-key")
    assert _model_provider() == "ollama", "Only an explicit provider may send prompts to a cloud endpoint"


def test_cloud_workers_do_not_require_the_ollama_model_name(gemini, monkeypatch):
    from eduflow.workers.qa import _QARun

    monkeypatch.delenv("EDUFLOW_MODEL", raising=False)
    validate_model_config()
    assert _QARun("What is the refund rule?", None, 2).model == ""


def test_openai_provider_requires_its_own_endpoint(monkeypatch):
    from eduflow.api.model_client import cloud_provider

    for name in ("EDUFLOW_CLOUD_PROVIDER", "EDUFLOW_CLOUD_BASE_URL", "EDUFLOW_CLOUD_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EDUFLOW_MODEL_PROVIDER", "openai")
    monkeypatch.setenv("EDUFLOW_CLOUD_API_KEY", "openai-key")
    monkeypatch.setenv("GEMINI_API_KEY", "unrelated-gemini-key")
    assert cloud_provider() == "openai", "An OpenAI key must never be routed to the Gemini default endpoint"
    with pytest.raises(RuntimeError, match="EDUFLOW_CLOUD_BASE_URL"):
        validate_model_config()


def test_named_service_provider_ignores_conflicting_evaluation_override(gemini, monkeypatch):
    monkeypatch.setenv("EDUFLOW_CLOUD_PROVIDER", "packet")
    monkeypatch.setenv("PACKET_API_KEY", "inherited-evaluation-key")
    with pytest.raises(RuntimeError, match="conflicts"):
        validate_model_config()


@pytest.mark.parametrize(("service", "inherited"), [
    ("openai", "gemini"), ("openai", "packet"), ("gemini", "packet"), ("openai", "eval-host"), ("gemini", "eval-host"),
])
def test_inherited_cloud_provider_cannot_reroute_a_named_service(monkeypatch, service, inherited):
    for name in ("EDUFLOW_CLOUD_BASE_URL", "EDUFLOW_CLOUD_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EDUFLOW_MODEL_PROVIDER", service)
    monkeypatch.setenv("EDUFLOW_CLOUD_PROVIDER", inherited)
    if inherited == "eval-host":
        # A complete custom evaluation config pointing at another host must not borrow the service's key.
        monkeypatch.setenv("EDUFLOW_CLOUD_BASE_URL", "https://eval.example.test/v1")
        monkeypatch.setenv("EDUFLOW_CLOUD_MODEL", "eval-model")
    monkeypatch.setenv("EDUFLOW_CLOUD_API_KEY", "service-key")
    with pytest.raises(RuntimeError, match="conflicts"):
        validate_model_config()


def test_custom_provider_is_selected_by_cloud_provider_alone(monkeypatch):
    from eduflow.api.model_client import cloud_provider

    monkeypatch.delenv("EDUFLOW_MODEL_PROVIDER", raising=False)
    monkeypatch.setenv("EDUFLOW_CLOUD_PROVIDER", "eval-host")
    monkeypatch.setenv("EDUFLOW_CLOUD_BASE_URL", "https://eval.example.test/v1")
    monkeypatch.setenv("EDUFLOW_CLOUD_MODEL", "eval-model")
    monkeypatch.setenv("EDUFLOW_CLOUD_API_KEY", "eval-key")
    validate_model_config()
    assert cloud_provider() == "eval-host"


@pytest.mark.asyncio
@pytest.mark.parametrize(("service", "own_key"), [("gemini", "GEMINI_API_KEY"), ("packet", "PACKET_API_KEY")])
async def test_default_endpoint_only_receives_its_own_provider_key(monkeypatch, service, own_key):
    for name in ("EDUFLOW_CLOUD_PROVIDER", "EDUFLOW_CLOUD_BASE_URL", "EDUFLOW_CLOUD_MODEL",
                 "GEMINI_API_KEY", "PACKET_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EDUFLOW_MODEL_PROVIDER", service)
    monkeypatch.setenv("EDUFLOW_CLOUD_API_KEY", "inherited-other-provider-key")
    with pytest.raises(RuntimeError, match=own_key):
        validate_model_config()
    monkeypatch.setenv(own_key, "own-key")
    sent = []

    def provider(request):
        sent.append(request.headers["Authorization"])
        return reply({"content": "{}"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        await turn(client)
    assert sent == ["Bearer own-key"], "A generic key must never reach a named provider's default host"


def test_router_resolves_the_cloud_model_without_ollama_name(gemini, monkeypatch):
    from eduflow.router.nl_router import _resolve_router_config

    monkeypatch.delenv("EDUFLOW_MODEL", raising=False)
    validate_model_config()
    assert _resolve_router_config("corr")[1] == "gemini-3.5-flash-lite", "Router and startup must agree"


@pytest.mark.parametrize("service", ["gemini", "packet"])
def test_built_in_provider_never_follows_an_inherited_gateway_url(monkeypatch, service):
    monkeypatch.delenv("EDUFLOW_CLOUD_PROVIDER", raising=False)
    monkeypatch.setenv("EDUFLOW_MODEL_PROVIDER", service)
    monkeypatch.setenv("EDUFLOW_CLOUD_BASE_URL", "https://eval-gateway.example.test/v1")
    monkeypatch.setenv("EDUFLOW_CLOUD_API_KEY", "inherited-eval-key")
    monkeypatch.setenv("GEMINI_API_KEY", "g"); monkeypatch.setenv("PACKET_API_KEY", "p")
    with pytest.raises(RuntimeError, match="built-in provider's host"):
        validate_model_config()


@pytest.mark.asyncio
async def test_cloud_cost_ceiling_is_checked_on_the_full_request_before_sending(gemini, monkeypatch):
    from eduflow.orchestration.model_budget import ReviewReason, ReviewRequired, RunBudget
    monkeypatch.setenv("EDUFLOW_RUN_COST_LIMIT_MICROS", "4096")
    monkeypatch.setenv("EDUFLOW_INPUT_COST_MICROS_PER_TOKEN", "1")
    monkeypatch.setenv("EDUFLOW_OUTPUT_COST_MICROS_PER_TOKEN", "0")
    budget = RunBudget()
    budget.check_next_call()  # the old preflight assumed input fits the 4096-token context and passed
    sent = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: sent.append(r) or reply({}))) as client:
        with pytest.raises(ReviewRequired) as stopped:
            await turn(client, messages=[{"role": "user", "content": "x" * 5000}],
                       before_send=budget.check_cloud_send)
    assert stopped.value.reason is ReviewReason.COST_BUDGET_EXHAUSTED and sent == []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: reply({"content": "{}"}))) as client:
        await turn(client, messages=[{"role": "user", "content": "short"}], before_send=budget.check_cloud_send)


def test_missing_cloud_input_usage_is_charged_at_the_pre_send_bound(monkeypatch):
    from eduflow.api.schemas import TokenUsage
    from eduflow.orchestration.model_budget import ReviewRequired, RunBudget
    monkeypatch.setenv("EDUFLOW_MODEL_CONTEXT_TOKENS", "512")
    monkeypatch.setenv("EDUFLOW_MODEL_OUTPUT_TOKENS", "1")
    monkeypatch.setenv("EDUFLOW_RUN_COST_LIMIT_MICROS", "6500")
    monkeypatch.setenv("EDUFLOW_INPUT_COST_MICROS_PER_TOKEN", "1")
    monkeypatch.setenv("EDUFLOW_OUTPUT_COST_MICROS_PER_TOKEN", "0")
    budget = RunBudget()
    budget.check_cloud_send(5500)
    budget.record(TokenUsage(input_tokens=None, output_tokens=1))
    assert budget.cost_used == 5500
    with pytest.raises(ReviewRequired):
        budget.check_cloud_send(5500)  # 5500 + 5500 would exceed 6500; charging only 512 used to let it through


def test_legacy_ollama_model_name_under_a_cloud_provider_fails_at_startup(gemini, monkeypatch):
    monkeypatch.setenv("EDUFLOW_MODEL", "gemini-2.5-pro")
    with pytest.raises(RuntimeError, match="set EDUFLOW_CLOUD_MODEL"):
        validate_model_config()
    monkeypatch.setenv("EDUFLOW_CLOUD_MODEL", "gemini-2.5-pro")  # the migrated configuration starts
    validate_model_config()


@pytest.mark.asyncio
async def test_cloud_configuration_error_is_not_reported_as_a_model_error(gemini, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: reply({"content": "{}"}))) as client:
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
            await turn(client)
