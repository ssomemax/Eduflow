import asyncio
import json
import traceback
from unittest.mock import Mock

import httpx
import pytest
import pytest_asyncio
from eduflow.api.model_client import usage_logger
from eduflow.api.api import app

pytestmark = pytest.mark.asyncio

UPSTREAM_URL = "http://model.invalid"
MODEL_NAME = "fixture-model"
MOCK_ANSWER = "This text came from the mock transport."
PRIVATE_DETAIL = "synthetic-private-upstream-detail"


def model_reply():
    return httpx.Response(200, json={"message": {"content": json.dumps(MOCK_ANSWER)}})

MOCK_ANSWER = "This text came from the mock transport."
PRIVATE_DETAIL = "synthetic-private-upstream-detail"

MOCK_RESULT = {
    "answer": MOCK_ANSWER,
    "key_points": ["This is a synthetic key point."],
    "needs_teacher_review": False,
}

MOCK_RESPONSE = {
    "result": MOCK_RESULT,
    "usage": {"input_tokens": None, "output_tokens": None},
}


def model_reply():
    return httpx.Response(
        200,
        json={"message": {"content": json.dumps(MOCK_RESULT)}},
    )


@pytest.fixture
def upstream(client, monkeypatch):
    """Keep the in-process client, then replace the outbound transport."""
    send = Mock(side_effect=lambda request: model_reply())
    transport = httpx.MockTransport(send)
    real_async_client = httpx.AsyncClient

    def client_with_mock_transport(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_with_mock_transport)
    return send


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setenv("EDUFLOW_OLLAMA_URL", UPSTREAM_URL)
    monkeypatch.setenv("EDUFLOW_MODEL", MODEL_NAME)
    monkeypatch.setenv("EDUFLOW_MODEL_TIMEOUT_SECONDS", "5")

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            yield client


async def test_startup_accepts_configured_model(client):
    response = await client.get("/openapi.json")

    assert response.status_code == 200
    assert "post" in response.json()["paths"]["/chat"]


@pytest.mark.parametrize(
    "model_name", [None, "", " \t"], ids=["missing", "empty", "whitespace"]
)
async def test_startup_rejects_invalid_model_config(
    monkeypatch, caplog, capsys, model_name
):
    if model_name is None:
        monkeypatch.delenv("EDUFLOW_MODEL", raising=False)
    else:
        monkeypatch.setenv("EDUFLOW_MODEL", model_name)

    credential = "synthetic-secret-for-startup-test"
    monkeypatch.setenv("OPENAI_API_KEY", credential)
    caplog.set_level("DEBUG")

    with pytest.raises(RuntimeError) as error:
        async with app.router.lifespan_context(app):
            pytest.fail("Startup accepted an invalid EDUFLOW_MODEL")

    assert str(error.value) == "EDUFLOW_MODEL must be set to a nonblank model name"
    captured = capsys.readouterr()
    diagnostics = "".join(traceback.format_exception(error.value))
    diagnostics += caplog.text + captured.out + captured.err
    assert credential not in diagnostics


# T01 and T10
@pytest.mark.parametrize(
    "message", ["x", "Explain gravity", "x" * 2000], ids=["min", "typical", "max"]
)
async def test_valid_request_returns_answer_and_sends_one_upstream_request(
    client, upstream, message
):
    response = await client.post("/chat", json={"message": message})

    assert response.status_code == 200
    assert response.json() == MOCK_RESPONSE
    upstream.assert_called_once()
    (request,) = upstream.call_args.args
    assert request.method == "POST"
    assert request.url == httpx.URL(f"{UPSTREAM_URL}/api/chat")
    body = json.loads(request.content)
    assert body["model"] == MODEL_NAME
    assert [entry["role"] for entry in body["messages"]] == ["system", "user"]
    assert body["messages"][1] == {"role": "user", "content": message}
    assert "format" not in body
    assert len(body["tools"]) == 2
    assert {tool["function"]["name"] for tool in body["tools"]} == {
        "search_course_notes",
        "get_course_schedule",
    }
    assert body["stream"] is False


# T02–T05, plus non-string and non-object inputs
@pytest.mark.parametrize(
    "payload",
    [{}, {"message": ""}, {"message": "x" * 2001}, {"message": 123}, {"message": None}, []],
    ids=["missing", "empty", "too-long", "number", "null", "non-object"],
)
async def test_invalid_request_returns_422_without_contacting_model(client, upstream, payload):
    response = await client.post("/chat", json=payload)

    assert response.status_code == 422
    upstream.assert_not_called()


# T06 and T07
@pytest.mark.parametrize(
    ("error_type", "expected_status"),
    [(httpx.ReadTimeout, 504), (httpx.ConnectError, 502)],
)
async def test_transport_failure_returns_safe_error(client, upstream, error_type, expected_status):
    upstream.side_effect = error_type(PRIVATE_DETAIL)

    response = await client.post("/chat", json={"message": "Explain gravity"})

    assert response.status_code == expected_status
    assert PRIVATE_DETAIL not in response.text
    upstream.assert_called_once()


# T08
async def test_upstream_http_failure_returns_safe_502(client, upstream):
    upstream.side_effect = [httpx.Response(503, text=PRIVATE_DETAIL)]

    response = await client.post("/chat", json={"message": "Explain gravity"})

    assert response.status_code == 502
    assert PRIVATE_DETAIL not in response.text
    assert "model.invalid" not in response.text
    upstream.assert_called_once()


@pytest.mark.parametrize(
    "body",
    [
        PRIVATE_DETAIL,
        "[]",
        '{"message": {}}',
        '{"message": {"content": 123}}',
        '{"message": {"content": " "}}',
    ],
    ids=["invalid-json", "non-object", "missing-content", "non-string", "blank"],
)
async def test_invalid_upstream_body_returns_safe_502(client, upstream, body):
    upstream.side_effect = [httpx.Response(200, text=body)]

    response = await client.post("/chat", json={"message": "Explain gravity"})

    assert response.status_code == 502
    assert PRIVATE_DETAIL not in response.text
    upstream.assert_called_once()


# T09
async def test_request_succeeds_after_prior_failure(client, upstream):
    upstream.side_effect = [httpx.ConnectError(PRIVATE_DETAIL), model_reply()]
    payload = {"message": "Explain gravity"}

    failed = await client.post("/chat", json=payload)
    recovered = await client.post("/chat", json=payload)

    assert failed.status_code == 502
    assert recovered.status_code == 200
    assert recovered.json() == MOCK_RESPONSE
    assert upstream.call_count == 2

@pytest.mark.parametrize(
    "content",
    [
        pytest.param(
            json.dumps({**MOCK_RESULT, "key_points": ["   "]}),
            id="blank-key-point",
        ),
        pytest.param("[" * 10_000, id="deep-json"),
    ],
)
async def test_invalid_answer_preserves_usage_in_log(client, upstream, caplog, content):
    upstream.side_effect = [
        httpx.Response(
            200,
            json={
                "prompt_eval_count": 42,
                "eval_count": 18,
                "message": {"content": content},
            },
        )
    ]

    usage_logger.addHandler(caplog.handler)
    try:
        response = await client.post("/chat", json={"message": "Explain gravity"})
    finally:
        usage_logger.removeHandler(caplog.handler)

    assert response.status_code == 502
    assert response.json() == {"detail": "Model request failed"}
    upstream.assert_called_once()

    records = [record for record in caplog.records if record.name == usage_logger.name]
    assert len(records) == 1

    usage_log = json.loads(records[0].getMessage())
    assert usage_log["status"] == "invalid_output"
    assert usage_log["input_tokens"] == 42
    assert usage_log["output_tokens"] == 18
    assert usage_log["estimated_cost"] is None
    assert usage_log["currency"] is None


async def test_docs_exposes_structured_chat_response(client):
    docs = await client.get("/docs")
    openapi = (await client.get("/openapi.json")).json()
    response_schema = openapi["paths"]["/chat"]["post"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]

    assert docs.status_code == 200
    assert response_schema["$ref"] == "#/components/schemas/ChatResponse"
    properties = openapi["components"]["schemas"]["ChatResponse"]["properties"]
    assert properties["result"]["$ref"] == "#/components/schemas/TeachingAnswer"
    assert properties["usage"]["$ref"] == "#/components/schemas/TokenUsage"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("answer", None, id="missing-answer"),
        pytest.param("answer", "", id="empty-answer"),
        pytest.param("answer", "  ", id="whitespace-answer"),
        pytest.param("answer", 123, id="non-string-answer"),
        pytest.param("key_points", None, id="missing-key-points"),
        pytest.param("key_points", [], id="empty-key-points"),
        pytest.param("key_points", ["point"] * 6, id="too-many-key-points"),
        pytest.param("key_points", [" "], id="blank-key-point"),
        pytest.param("key_points", [123], id="non-string-key-point"),
        pytest.param("key_points", "point", id="wrong-key-points-type"),
        pytest.param("needs_teacher_review", None, id="missing-review-flag"),
        pytest.param("needs_teacher_review", "false", id="string-review-flag"),
        pytest.param("needs_teacher_review", 0, id="numeric-review-flag"),
        pytest.param("unexpected", True, id="extra-field"),
    ],
)
async def test_invalid_teaching_fields_return_safe_502(client, upstream, field, value):
    result = MOCK_RESULT.copy()
    if value is None:
        del result[field]
    else:
        result[field] = value
    upstream.side_effect = [
        httpx.Response(200, json={"message": {"content": json.dumps(result)}})
    ]

    response = await client.post("/chat", json={"message": "Explain gravity"})

    assert response.status_code == 502
    assert response.json() == {"detail": "Model request failed"}
    upstream.assert_called_once()


@pytest.mark.parametrize(
    "content",
    ["{", "[]", "```json\n" + json.dumps(MOCK_RESULT) + "\n```"],
    ids=["malformed-json", "non-object", "markdown-fence"],
)
async def test_invalid_teaching_json_returns_safe_502(client, upstream, content):
    upstream.side_effect = [httpx.Response(200, json={"message": {"content": content}})]

    response = await client.post("/chat", json={"message": "Explain gravity"})

    assert response.status_code == 502
    assert response.json() == {"detail": "Model request failed"}
    upstream.assert_called_once()


@pytest.mark.parametrize(
    ("input_count", "output_count", "expected_input", "expected_output"),
    [(42, 18, 42, 18), (0, "18", 0, None), (True, -1, None, None)],
)
async def test_usage_log_contains_only_safe_metadata(
    client, upstream, caplog, input_count, output_count, expected_input, expected_output
):
    user_content = "synthetic-private-user-content"
    credential = "synthetic-private-authorization-value"
    upstream.side_effect = [
        httpx.Response(
            200,
            json={
                "prompt_eval_count": input_count,
                "eval_count": output_count,
                "message": {"content": json.dumps(MOCK_RESULT)},
            },
        )
    ]

    usage_logger.addHandler(caplog.handler)
    try:
        response = await client.post(
            "/chat",
            json={"message": user_content},
            headers={"Authorization": f"Bearer {credential}"},
        )
    finally:
        usage_logger.removeHandler(caplog.handler)

    assert response.status_code == 200
    assert response.json()["usage"] == {
        "input_tokens": expected_input,
        "output_tokens": expected_output,
    }
    records = [record for record in caplog.records if record.name == usage_logger.name]
    assert len(records) == 1
    event = json.loads(records[0].getMessage())
    assert event.pop("request_id")
    assert event.pop("duration_ms") >= 0
    assert event == {
        "model": MODEL_NAME,
        "status": "success",
        "input_tokens": expected_input,
        "output_tokens": expected_output,
        "estimated_cost": None,
        "currency": None,
    }
    assert user_content not in caplog.text
    assert credential not in caplog.text
    assert MOCK_ANSWER not in caplog.text
    upstream.assert_called_once()

async def test_chat_returns_schedule_tool_result_to_model(client, upstream, monkeypatch):
    from eduflow.tools import course_tools

    schedule = {
        "course_code": "SCI101",
        "course_name": "Introduction to Motion",
        "day": "Tuesday",
        "time": "10:00",
        "location": "Room B2",
    }
    monkeypatch.setattr(course_tools, "COURSE_SCHEDULES", (schedule,))

    assistant_message = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call-1",
                "function": {
                    "name": "get_course_schedule",
                    "arguments": {"course_code": "SCI101"},
                },
            },
        ],
    }
    answer = {
        "answer": "SCI101 meets Tuesday at 10:00 in Room B2.",
        "key_points": ["Tuesday, 10:00, Room B2"],
        "needs_teacher_review": False,
    }
    upstream.side_effect = [
        httpx.Response(200, json={"message": assistant_message}),
        httpx.Response(200, json={"message": {"content": json.dumps(answer)}}),
    ]

    response = await client.post("/chat", json={"message": "When does SCI101 meet?"})

    assert response.status_code == 200
    assert response.json()["result"] == answer
    assert upstream.call_count == 2

    second_request = upstream.call_args_list[1].args[0]
    messages = json.loads(second_request.content)["messages"]
    assert messages[-2] == assistant_message
    tool_message = messages[-1]
    assert tool_message["role"] == "tool"
    assert tool_message["tool_name"] == "get_course_schedule"
    assert tool_message["tool_call_id"] == "call-1"
    assert json.loads(tool_message["content"]) == {
        "status": "found",
        "schedule": schedule,
    }

async def test_chat_stops_after_four_tool_rounds(client, upstream, monkeypatch, caplog):
    from eduflow.tools import course_tools

    schedule = {
        "course_code": "SCI101",
        "course_name": "Introduction to Motion",
        "day": "Tuesday",
        "time": "10:00",
        "location": "Room B2",
    }
    monkeypatch.setattr(course_tools, "COURSE_SCHEDULES", (schedule,))

    replies = []
    for round_number in range(1, 5):
        calls = []
        for call_number in range(1, 3):
            code = "SCI101" if (round_number, call_number) == (4, 2) else "UNKNOWN"
            calls.append({
                "id": f"call-{round_number}-{call_number}",
                "function": {
                    "name": "get_course_schedule",
                    "arguments": {"course_code": code},
                },
            })

        payload = {
            "prompt_eval_count": 10,
            "message": {"role": "assistant", "content": "", "tool_calls": calls},
        }
        if round_number < 4:
            payload["eval_count"] = 2
        replies.append(httpx.Response(200, json=payload))

    upstream.side_effect = replies

    usage_logger.addHandler(caplog.handler)
    try:
        response = await client.post("/chat", json={"message": "When does SCI101 meet?"})
    finally:
        usage_logger.removeHandler(caplog.handler)

    assert response.status_code == 200
    assert upstream.call_count == 4
    body = response.json()
    assert body["result"]["needs_teacher_review"] is True
    assert body["result"]["key_points"] == ["SCI101 meets Tuesday at 10:00 in Room B2."]
    assert body["usage"] == {"input_tokens": 40, "output_tokens": None}

    records = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == usage_logger.name
    ]
    tool_logs = [record for record in records if "tool_name" in record]
    assert [record["round_number"] for record in tool_logs] == [1, 1, 2, 2, 3, 3, 4, 4]
    assert all(record["status"] == "success" for record in tool_logs)
    assert records[-1]["status"] == "fallback_review"
    assert len({record["request_id"] for record in records}) == 1

async def test_chat_rejects_invalid_batch_before_running_any_tool(
    client, upstream, monkeypatch
):
    from eduflow.workers import qa

    schema, _, description = qa.COURSE_TOOLS["get_course_schedule"]
    schedule_lookup = Mock()
    monkeypatch.setitem(
        qa.COURSE_TOOLS,
        "get_course_schedule",
        (schema, schedule_lookup, description),
    )

    upstream.side_effect = [
        httpx.Response(200, json={
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "function": {
                            "name": "get_course_schedule",
                            "arguments": {"course_code": "SCI101"},
                        },
                    },
                    {
                        "id": "call-2",
                        "function": {
                            "name": "get_course_schedule",
                            "arguments": {"course_code": 101},
                        },
                    },
                ],
            },
        }),
    ]

    response = await client.post("/chat", json={"message": "When does SCI101 meet?"})

    assert response.status_code == 502
    assert response.json() == {"detail": "Model request failed"}
    assert upstream.call_count == 1
    schedule_lookup.assert_not_called()

async def test_chat_pairs_two_schedule_results_with_their_calls(
    client, upstream, monkeypatch
):
    from eduflow.tools import course_tools

    schedules = (
        {
            "course_code": "SCI101",
            "course_name": "Introduction to Motion",
            "day": "Tuesday",
            "time": "10:00",
            "location": "Room B2",
        },
        {
            "course_code": "MAT101",
            "course_name": "Introduction to Patterns",
            "day": "Thursday",
            "time": "14:00",
            "location": "Room C3",
        },
    )
    monkeypatch.setattr(course_tools, "COURSE_SCHEDULES", schedules)

    calls = [
        {
            "id": f"call-{number}",
            "function": {
                "name": "get_course_schedule",
                "arguments": {"course_code": schedule["course_code"]},
            },
        }
        for number, schedule in enumerate(schedules, start=1)
    ]
    assistant_message = {
        "role": "assistant",
        "content": "",
        "tool_calls": calls,
    }
    upstream.side_effect = [
        httpx.Response(200, json={
            "message": assistant_message,
            "prompt_eval_count": 20,
            "eval_count": 3,
        }),
        httpx.Response(200, json={
            "message": {"content": json.dumps(MOCK_RESULT)},
            "prompt_eval_count": 30,
            "eval_count": 7,
        }),
    ]

    response = await client.post(
        "/chat", json={"message": "When do SCI101 and MAT101 meet?"}
    )

    assert response.status_code == 200
    assert upstream.call_count == 2
    assert response.json()["usage"] == {"input_tokens": 50, "output_tokens": 10}

    second_request = upstream.call_args_list[1].args[0]
    messages = json.loads(second_request.content)["messages"]
    assert messages[-3] == assistant_message

    first_result, second_result = messages[-2:]
    assert [item["role"] for item in (first_result, second_result)] == ["tool", "tool"]
    assert [item["tool_call_id"] for item in (first_result, second_result)] == [
        "call-1", "call-2",
    ]
    assert json.loads(first_result["content"])["schedule"] == schedules[0]
    assert json.loads(second_result["content"])["schedule"] == schedules[1]

async def test_chat_propagates_cancellation_after_tool_call(
    client, upstream, monkeypatch, caplog
):
    from eduflow.tools import course_tools

    monkeypatch.setattr(course_tools, "COURSE_SCHEDULES", ())
    upstream.side_effect = [
        httpx.Response(200, json={
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "function": {
                        "name": "get_course_schedule",
                        "arguments": {"course_code": "SCI101"},
                    },
                }],
            },
        }),
        asyncio.CancelledError(),
    ]

    usage_logger.addHandler(caplog.handler)
    try:
        with pytest.raises(asyncio.CancelledError):
            await client.post("/chat", json={"message": "When does SCI101 meet?"})
    finally:
        usage_logger.removeHandler(caplog.handler)

    assert upstream.call_count == 2
    records = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == usage_logger.name
    ]
    assert [record["status"] for record in records] == ["success", "cancelled"]
    assert records[0]["tool_name"] == "get_course_schedule"
    assert records[0]["request_id"] == records[1]["request_id"]


@pytest.mark.parametrize("role", ["user", "tool", "system", None], ids=["user", "tool", "system", "missing"])
async def test_chat_rejects_tool_proposals_without_assistant_role(
    client, upstream, monkeypatch, caplog, role
):
    from eduflow.workers import qa

    schema, _, description = qa.COURSE_TOOLS["get_course_schedule"]
    lookup = Mock(return_value={"status": "not_found", "message": "Not Found"})
    monkeypatch.setitem(qa.COURSE_TOOLS, "get_course_schedule", (schema, lookup, description))

    message = {
        "content": "",
        "tool_calls": [{
            "function": {
                "name": "get_course_schedule",
                "arguments": {"course_code": "SCI101"},
            },
        }],
    }
    if role is not None:
        message["role"] = role
    upstream.side_effect = [
        httpx.Response(200, json={"message": message, "prompt_eval_count": 20, "eval_count": 3}),
        model_reply(),
    ]

    usage_logger.addHandler(caplog.handler)
    try:
        response = await client.post("/chat", json={"message": "When does SCI101 meet?"})
    finally:
        usage_logger.removeHandler(caplog.handler)

    assert response.status_code == 502
    assert response.json() == {"detail": "Model request failed"}
    lookup.assert_not_called()
    upstream.assert_called_once()

    records = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == usage_logger.name
    ]
    assert len(records) == 1
    assert "tool_name" not in records[0]
    assert records[0]["status"] == "invalid_output"
    assert records[0]["input_tokens"] == 20
    assert records[0]["output_tokens"] == 3
