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
    usage_logger.info("%s", json.dumps(record))

async def generate_answer(message: str) -> tuple[TeachingAnswer, TokenUsage]:
    """Return the generated text for one user message."""
    base_url = os.environ.get("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:11434")
    model = os.environ["EDUFLOW_MODEL"]
    timeout = float(os.environ.get("EDUFLOW_MODEL_TIMEOUT_SECONDS", "30"))

    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Return one JSON object with exactly three fields: "
                    "answer (nonblank teaching text), key_points (one to five "
                    "nonblank strings), and needs_teacher_review (a JSON boolean)."
                ),
            },
            {"role": "user", "content": message},
        ],
        "stream": False,
        "format": TeachingAnswer.model_json_schema(),
    }

    request_id = str(uuid4())
    started_at = monotonic()
    usage = TokenUsage(input_tokens=None, output_tokens=None)
    status = "internal_error"

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{base_url.rstrip('/')}/api/chat", json=payload
            )

        response.raise_for_status()

        try:
            response_payload = response.json()
        except (ValueError, RecursionError):
            raise InvalidModelResponseError(
                "Model response has an invalid format"
            ) from None

        if not isinstance(response_payload, dict):
            raise InvalidModelResponseError("Model response has an invalid format")

        usage = extract_usage(response_payload)

        try:
            content = response_payload["message"]["content"]
        except (KeyError, TypeError):
            raise InvalidModelResponseError(
                "Model response has an invalid format"
            ) from None

        teaching_answer = parse_teaching_answer(content)
        status = "success"
        return teaching_answer, usage

    except httpx.TimeoutException:
        status = "timeout"
        raise
    except httpx.HTTPStatusError:
        status = "upstream_http_error"
        raise
    except httpx.RequestError:
        status = "transport_error"
        raise
    except InvalidModelResponseError:
        status = "invalid_output"
        raise
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    finally:
        log_usage(
            request_id=request_id,
            model=model,
            duration_ms=round((monotonic() - started_at) * 1000, 2),
            status=status,
            usage=usage,
        )