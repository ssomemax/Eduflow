"""Day 01 contract tests with an in-process API and a mock upstream."""

import json
import traceback
from unittest.mock import Mock

import httpx
import pytest
import pytest_asyncio

from eduflow.api.api import app

pytestmark = pytest.mark.asyncio

UPSTREAM_URL = "http://model.invalid"
MODEL_NAME = "fixture-model"
MOCK_ANSWER = "This text came from the mock transport."
PRIVATE_DETAIL = "synthetic-private-upstream-detail"


def model_reply():
    return httpx.Response(200, json={"message": {"content": MOCK_ANSWER}})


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
    assert response.json() == {"answer": MOCK_ANSWER}
    upstream.assert_called_once()
    (request,) = upstream.call_args.args
    assert request.method == "POST"
    assert request.url == httpx.URL(f"{UPSTREAM_URL}/api/chat")
    body = json.loads(request.content)
    assert body["model"] == MODEL_NAME
    assert body["messages"] == [{"role": "user", "content": message}]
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
    assert recovered.json() == {"answer": MOCK_ANSWER}
    assert upstream.call_count == 2
