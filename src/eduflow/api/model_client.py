"""Async client scaffold for an Ollama-compatible chat endpoint."""
import os
import httpx
import json
import asyncio
from time import monotonic
from pydantic import ValidationError
from .schemas import TeachingAnswer, TokenUsage
from collections.abc import Mapping

from eduflow.orchestration.model_budget import ModelLimits
from eduflow.orchestration.trace import TASK_TRACE, emit_usage, usage_logger as usage_logger

class InvalidModelResponseError(Exception):
    """The upstream response did not contain a usable answer."""

def validate_model_config() -> None:
    model_name = os.environ.get("EDUFLOW_MODEL", "")
    if not model_name.strip():
        raise RuntimeError("EDUFLOW_MODEL must be set to a nonblank model name")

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
    payload: dict[str, object] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": ModelLimits.from_environment().options(),
    }
    if think is not None:
        payload["think"] = think
    if tools is None:
        payload["format"] = response_schema if response_schema is not None else TeachingAnswer.model_json_schema()
    else:
        payload["tools"] = tools

    url = f"{base_url.rstrip('/')}/api/chat"
    trace = TASK_TRACE.get()
    if trace is None:
        return await _post_turn(client, url, payload)
    trace.model_calls += 1
    trace.model_tag = model
    started_at = monotonic()
    event = {"call_number": trace.model_calls, "input_tokens": None, "output_tokens": None,
             "status": "failure"}
    stop_reason = "MODEL_CALL_FAILED"
    try:
        result, usage = await _post_turn(client, url, payload)
        event.update(usage.model_dump(), status="success")
        reason = result.get("done_reason")
        stop_reason = reason.upper() if reason in ("stop", "length") else None
        return result, usage
    finally:
        event["duration_ms"] = round((monotonic() - started_at) * 1000, 2)
        emit_usage(event, "model_called", stop_reason=stop_reason)


async def _post_turn(client, url, payload) -> tuple[dict[str, object], TokenUsage]:
    response = await client.post(url, json=payload)
    response.raise_for_status()

    try:
        response_payload = response.json()
    except (ValueError, RecursionError):
        raise InvalidModelResponseError("Model response has an invalid format") from None

    if not isinstance(response_payload, dict):
        raise InvalidModelResponseError("Model response has an invalid format")

    return response_payload, extract_usage(response_payload)
