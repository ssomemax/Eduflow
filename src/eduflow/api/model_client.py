"""Async client scaffold for an Ollama-compatible chat endpoint."""
import os
import httpx
import json
import asyncio
import logging
from time import monotonic
from uuid import uuid4
from pydantic import ValidationError
from .schemas import TeachingAnswer, TokenUsage
from collections.abc import Mapping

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

usage_logger = logging.getLogger("eduflow.usage")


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
    usage_logger.info("%s", json.dumps(record))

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
    }
    if think is not None:
        payload["think"] = think
    if tools is None:
        payload["format"] = response_schema if response_schema is not None else TeachingAnswer.model_json_schema()
    else:
        payload["tools"] = tools

    response = await client.post(f"{base_url.rstrip('/')}/api/chat", json=payload)
    response.raise_for_status()

    try:
        response_payload = response.json()
    except (ValueError, RecursionError):
        raise InvalidModelResponseError("Model response has an invalid format") from None

    if not isinstance(response_payload, dict):
        raise InvalidModelResponseError("Model response has an invalid format")

    return response_payload, extract_usage(response_payload)