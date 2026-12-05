"""Shared async model boundary for Ollama and Gemini."""
import os
import httpx
import json
import asyncio
from functools import partial
from time import monotonic
from pydantic import ValidationError
from .schemas import TeachingAnswer, TokenUsage
from collections.abc import Mapping

from eduflow.orchestration.model_budget import ModelLimits
from eduflow.orchestration.trace import TASK_TRACE, emit_usage, usage_logger as usage_logger

class InvalidModelResponseError(Exception):
    """The upstream response did not contain a usable answer."""


GEMINI_CHAT_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
_GEMINI_EXTRA = "_gemini_tool_metadata"


def _model_provider() -> str:
    provider = os.environ.get("EDUFLOW_MODEL_PROVIDER", "").strip() or "ollama"
    if provider not in ("ollama", "gemini"):
        raise InvalidModelResponseError("Unknown EDUFLOW_MODEL_PROVIDER")
    return provider


def _gemini_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is required when EDUFLOW_MODEL_PROVIDER=gemini")
    return key


def _gemini_history(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    history = []
    for message in messages:
        outgoing = {**message}
        extra = outgoing.pop(_GEMINI_EXTRA, {})
        if outgoing.get("role") == "tool":
            outgoing.pop("tool_name", None)
            if not outgoing.get("tool_call_id"):
                raise InvalidModelResponseError("Gemini tool result is missing its call ID")
        if outgoing.get("tool_calls"):
            calls = []
            for call in outgoing["tool_calls"]:
                function = call["function"]
                wire = {
                    "id": call["id"], "type": "function",
                    "function": {"name": function["name"], "arguments": json.dumps(function["arguments"], separators=(",", ":"))},
                }
                if call["id"] in extra:
                    wire["extra_content"] = extra[call["id"]]
                calls.append(wire)
            outgoing["tool_calls"] = calls
        history.append(outgoing)
    return history


def _gemini_response(response_payload: dict) -> tuple[dict[str, object], TokenUsage]:
    error = "Gemini returned an invalid or incomplete message"
    choices = response_payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise InvalidModelResponseError(error)
    choice = choices[0]
    reason = choice.get("finish_reason")
    message = choice.get("message")
    if (reason not in ("stop", "tool_calls") or not isinstance(message, dict)
            or message.get("role") != "assistant" or message.get("refusal")):
        raise InvalidModelResponseError(error)

    content = message.get("content")
    raw_calls = message.get("tool_calls")
    assistant = {"role": "assistant", "content": content}
    if raw_calls:
        if not isinstance(raw_calls, list):
            raise InvalidModelResponseError(error)
        calls, signatures = [], {}
        for call in raw_calls:
            try:
                call_id = call["id"]
                name = call["function"]["name"]
                arguments = json.loads(call["function"]["arguments"])
                if (call["type"] != "function" or not isinstance(call_id, str)
                        or not call_id or not isinstance(name, str) or not isinstance(arguments, dict)):
                    raise ValueError
            except (KeyError, TypeError, ValueError, RecursionError):
                raise InvalidModelResponseError(error) from None
            calls.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}})
            extra = call.get("extra_content")
            google = extra.get("google") if isinstance(extra, dict) else None
            signature = google.get("thought_signature") if isinstance(google, dict) else None
            if isinstance(signature, str) and signature:
                signatures[call_id] = {"google": {"thought_signature": signature}}
        assistant["tool_calls"] = calls
        if signatures:
            assistant[_GEMINI_EXTRA] = signatures
    elif reason != "stop" or not isinstance(content, str) or not content.strip():
        raise InvalidModelResponseError(error)

    counters = response_payload.get("usage")
    if not isinstance(counters, dict):
        counters = {}
    usage = TokenUsage(
        input_tokens=_token_count(counters.get("prompt_tokens")),
        output_tokens=_token_count(counters.get("completion_tokens")),
    )
    return {"message": assistant, "done_reason": reason}, usage


async def _gemini_turn(client, *, model, messages, tools, schema, max_tokens):
    try:
        key = _gemini_key()
    except RuntimeError as error:
        raise InvalidModelResponseError(str(error)) from None
    history = _gemini_history(messages)
    payload = {"model": model, "messages": history, "stream": False,
               "max_tokens": max_tokens, "reasoning_effort": "low"}
    if tools is None:
        instruction = "Return one JSON object matching this schema: " + json.dumps(schema, separators=(",", ":"))
        if history and history[0].get("role") == "system":
            history[0]["content"] = f"{history[0]['content']}\n\n{instruction}"
        else:
            history.insert(0, {"role": "system", "content": instruction})
        payload["response_format"] = {"type": "json_object"}
    else:
        payload["tools"] = tools
    response = await client.post(GEMINI_CHAT_URL, json=payload, headers={"Authorization": f"Bearer {key}"},
                                 follow_redirects=False)
    return _gemini_response(_read_response(response))


def validate_model_config() -> None:
    model_name = os.environ.get("EDUFLOW_MODEL", "")
    if not model_name.strip():
        raise RuntimeError("EDUFLOW_MODEL must be set to a nonblank model name")
    if _model_provider() == "gemini":
        _gemini_key()

def parse_teaching_answer(content: object) -> TeachingAnswer:
    error_message = "Model response has an invalid answer"
    if not isinstance(content,str):
        raise InvalidModelResponseError(error_message)
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        raise InvalidModelResponseError(error_message) from None
    if not isinstance(data, dict):
        raise InvalidModelResponseError(error_message)
    try:
        return TeachingAnswer.model_validate(data)
    except ValidationError:
        raise InvalidModelResponseError(error_message) from None

def _token_count(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def extract_usage(payload: Mapping[str, object]) -> TokenUsage:
    return TokenUsage(
        input_tokens=_token_count(payload.get("prompt_eval_count")),
        output_tokens=_token_count(payload.get("eval_count")),
    )

def log_usage(
    *,
    request_id: str,
    model: str,
    duration_ms: float,
    status: str,
    usage: TokenUsage,
    execution: dict[str, object] | None = None,
) -> None:
    record = {
        "request_id": request_id,
        "model": model,
        "duration_ms": duration_ms,
        "status": status,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "estimated_cost": None,
        "currency": None,
    }
    if execution is not None:
        record.update(execution)
    stop_reason = record.get("termination_reason") or status.upper()
    emit_usage(record, "run_usage", stop_reason=stop_reason)

async def request_model_turn(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    model: str,
    messages: list[dict[str, object]],
    tools: list[dict[str, object]] | None = None,
    think: bool | None = None,
    response_schema: dict[str, object] | None = None,
) -> tuple[dict[str, object], TokenUsage]:
    limits = ModelLimits.from_environment()
    schema = response_schema if response_schema is not None else TeachingAnswer.model_json_schema()
    if _model_provider() == "gemini":
        send = partial(_gemini_turn, client, model=model, messages=messages, tools=tools,
                       schema=schema, max_tokens=limits.output)
    else:
        payload: dict[str, object] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": limits.options(),
        }
        if think is not None:
            payload["think"] = think
        if tools is None:
            payload["format"] = schema
        else:
            payload["tools"] = tools

        url = f"{base_url.rstrip('/')}/api/chat"
        send = partial(_post_turn, client, url, payload)
    trace = TASK_TRACE.get()
    if trace is None:
        return await send()
    trace.model_calls += 1
    trace.model_tag = model
    started_at = monotonic()
    event = {"call_number": trace.model_calls, "input_tokens": None, "output_tokens": None,
             "status": "failure"}
    stop_reason = "MODEL_CALL_FAILED"
    try:
        result, usage = await send()
        event.update(usage.model_dump(), status="success")
        reason = result.get("done_reason")
        stop_reason = reason.upper() if reason in ("stop", "length") else None
        return result, usage
    finally:
        event["duration_ms"] = round((monotonic() - started_at) * 1000, 2)
        emit_usage(event, "model_called", stop_reason=stop_reason)


async def _post_turn(client, url, payload) -> tuple[dict[str, object], TokenUsage]:
    response = await client.post(url, json=payload)
    payload = _read_response(response)
    return payload, extract_usage(payload)


def _read_response(response: httpx.Response) -> dict:
    response.raise_for_status()

    try:
        response_payload = response.json()
    except (ValueError, RecursionError):
        raise InvalidModelResponseError("Model response has an invalid format") from None

    if not isinstance(response_payload, dict):
        raise InvalidModelResponseError("Model response has an invalid format")

    return response_payload
