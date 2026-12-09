"""Shared async model boundary for Ollama and OpenAI-compatible providers."""
from collections.abc import Callable, Mapping
from functools import partial
import json
import os
import re
from time import monotonic

import httpx
from pydantic import ValidationError

from eduflow.orchestration.model_budget import ModelLimits
from eduflow.orchestration.trace import TASK_TRACE, emit_usage, usage_logger as usage_logger

from .schemas import TeachingAnswer, TokenUsage


class InvalidModelResponseError(Exception):
    """The upstream response did not contain a usable answer."""


DEFAULT_CLOUD_BASE = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_CLOUD_MODEL = "gemini-3.5-flash-lite"
_CLOUD_DEFAULTS = {
    "gemini": (DEFAULT_CLOUD_BASE, DEFAULT_CLOUD_MODEL, "GEMINI_API_KEY"),
    "packet": ("https://api.packet.ai/v1", "deepseek-ai-deepseek-v4-1-flash-1017", "PACKET_API_KEY"),
}
_GEMINI_EXTRA = "_gemini_tool_metadata"


def cloud_provider() -> str:
    provider = os.environ.get("EDUFLOW_CLOUD_PROVIDER", "").strip()
    named = os.environ.get("EDUFLOW_MODEL_PROVIDER", "").strip()
    # A service that names its provider (including "openai") keeps it: any inherited override naming a different
    # provider, built-in or custom, could carry the service's key and student evidence to another host, so the
    # process refuses to start. A custom provider is chosen with EDUFLOW_CLOUD_PROVIDER alone.
    if named not in ("", "ollama") and provider and provider != named:
        raise RuntimeError("EDUFLOW_CLOUD_PROVIDER conflicts with EDUFLOW_MODEL_PROVIDER")
    if not provider:
        # "openai" has no default endpoint: it must never fall back to Gemini and carry its key to Google.
        provider = named if named in _CLOUD_DEFAULTS or named == "openai" else "gemini"
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", provider) or provider == "ollama":
        raise RuntimeError("Invalid EDUFLOW_CLOUD_PROVIDER")
    return provider


def _model_provider() -> str:
    provider = os.environ.get("EDUFLOW_MODEL_PROVIDER", "").strip()
    if provider == "ollama":
        return "ollama"
    if provider not in ("", "openai", *_CLOUD_DEFAULTS):
        raise InvalidModelResponseError("Unknown EDUFLOW_MODEL_PROVIDER")
    # Only an explicit provider choice sends prompts off the machine; a leftover evaluation key never does.
    if provider or os.environ.get("EDUFLOW_CLOUD_PROVIDER", "").strip():
        return cloud_provider()
    return "ollama"


def cloud_api_key(provider: str, endpoint: str) -> str:
    # Each credential is bound to one host. A named provider's default host only receives that provider's own
    # key, so an inherited generic EDUFLOW_CLOUD_API_KEY can never be sent to Google or Packet; the generic key
    # is used only for an explicitly configured custom endpoint.
    host = httpx.URL(endpoint).netloc
    for base, _, key_name in _CLOUD_DEFAULTS.values():
        if host == httpx.URL(base).netloc:
            key = os.environ.get(key_name, "").strip()
            if key:
                return key
            raise RuntimeError(f"Set {key_name} for this cloud provider (EDUFLOW_CLOUD_API_KEY is not used here)")
    key = os.environ.get("EDUFLOW_CLOUD_API_KEY", "").strip()
    if key:
        return key
    raise RuntimeError("Set EDUFLOW_CLOUD_API_KEY for the configured endpoint")


def cloud_settings() -> tuple[str, str, str | None]:
    default_base, default_model, _ = _CLOUD_DEFAULTS.get(cloud_provider(), ("", "", ""))
    base = os.environ.get("EDUFLOW_CLOUD_BASE_URL", "").strip() or default_base
    try:
        url = httpx.URL(base)
        valid = url.scheme == "https" and url.host and not (url.userinfo or url.query or url.fragment)
    except httpx.InvalidURL:
        valid = False
    if not valid or base.rstrip("/").endswith("/responses"):
        raise RuntimeError("EDUFLOW_CLOUD_BASE_URL must be an HTTPS Chat Completions base URL")
    if default_base and url.netloc != httpx.URL(default_base).netloc:
        # A built-in provider only ever talks to its own host. Otherwise an evaluation gateway URL and key
        # inherited by a service would receive that service's student evidence.
        raise RuntimeError(
            "EDUFLOW_CLOUD_BASE_URL must stay on the built-in provider's host; "
            "select another endpoint with a custom EDUFLOW_CLOUD_PROVIDER instead"
        )
    endpoint = base.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint += "/chat/completions"
    model = os.environ.get("EDUFLOW_CLOUD_MODEL", "").strip() or default_model
    if not model:
        raise RuntimeError("Set EDUFLOW_CLOUD_MODEL for the configured endpoint")
    effort = os.environ.get("EDUFLOW_CLOUD_REASONING_EFFORT", "").strip() or None
    if effort not in (None, "minimal", "low", "medium", "high"):
        raise RuntimeError("Invalid EDUFLOW_CLOUD_REASONING_EFFORT")
    return endpoint, model, effort


def _chat_history(messages: list[dict[str, object]], provider: str) -> list[dict[str, object]]:
    history = []
    for message in messages:
        outgoing = {**message}
        extra = outgoing.pop(_GEMINI_EXTRA, {})
        if provider == "gemini":
            outgoing.pop("reasoning_content", None)
        if outgoing.get("role") == "tool":
            outgoing.pop("tool_name", None)
            if not outgoing.get("tool_call_id"):
                raise InvalidModelResponseError("Tool result is missing its call ID")
        if outgoing.get("tool_calls"):
            calls = []
            for call in outgoing["tool_calls"]:
                function = call["function"]
                wire = {
                    "id": call["id"], "type": "function",
                    "function": {"name": function["name"], "arguments": json.dumps(function["arguments"], separators=(",", ":"))},
                }
                if provider == "gemini" and call["id"] in extra:
                    wire["extra_content"] = extra[call["id"]]
                calls.append(wire)
            outgoing["tool_calls"] = calls
        history.append(outgoing)
    return history


def _unwrap_json_object(content: str) -> str:
    """Accept a single JSON object wrapped in a preamble or Markdown fence."""
    start = content.find("{")
    if start == -1 or content.lstrip().startswith("["):
        return content
    try:
        _, end = json.JSONDecoder().raw_decode(content, start)
    except (ValueError, RecursionError):
        return content
    suffix = content[end:].strip()
    if not suffix or (suffix == "```" and "```" in content[:start]):
        return content[start:end]
    return content


def _chat_response(response_payload: dict, provider: str) -> tuple[dict[str, object], TokenUsage]:
    error = "Chat Completions returned an invalid or incomplete message"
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
            except (KeyError, TypeError, ValueError, RecursionError) as cause:
                raise InvalidModelResponseError(error) from cause
            calls.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}})
            extra = call.get("extra_content") if provider == "gemini" else None
            google = extra.get("google") if isinstance(extra, dict) else None
            signature = google.get("thought_signature") if isinstance(google, dict) else None
            if isinstance(signature, str) and signature:
                signatures[call_id] = {"google": {"thought_signature": signature}}
        assistant["tool_calls"] = calls
        if signatures:
            assistant[_GEMINI_EXTRA] = signatures
        if provider == "packet" and isinstance(message.get("reasoning_content"), str):
            assistant["reasoning_content"] = message["reasoning_content"]
    elif reason != "stop" or not isinstance(content, str) or not content.strip():
        raise InvalidModelResponseError(error)
    else:
        assistant["content"] = _unwrap_json_object(content)

    counters = response_payload.get("usage")
    if not isinstance(counters, dict):
        counters = {}
    usage = TokenUsage(
        input_tokens=_token_count(counters.get("prompt_tokens")),
        output_tokens=_token_count(counters.get("completion_tokens")),
    )
    return {"message": assistant, "done_reason": reason}, usage


def _normalize_response_schema(schema: dict) -> dict:
    # Keep schema keywords separate from property and definition names.
    unsupported = {
        "$schema", "$id", "$comment", "default", "examples", "pattern",
        "minLength", "maxLength", "minProperties", "maxProperties",
        "uniqueItems", "contains", "minContains", "maxContains",
    }
    normalized = {key: value for key, value in schema.items() if key not in unsupported}
    for key in ("properties", "$defs"):
        if key in normalized:
            normalized[key] = {name: _normalize_response_schema(value) for name, value in schema[key].items()}
    for key in ("items", "additionalProperties"):
        if isinstance(normalized.get(key), dict):
            normalized[key] = _normalize_response_schema(schema[key])
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        if key in normalized:
            normalized[key] = [_normalize_response_schema(value) for value in schema[key]]
    if "const" in normalized:
        normalized["enum"] = [normalized.pop("const")]
    if "properties" in normalized:
        normalized.setdefault("type", "object")
        normalized.setdefault("additionalProperties", False)
        normalized["required"] = list(normalized["properties"])
    return normalized


def _cloud_response_format(provider: str, schema: dict | None) -> dict:
    if schema is None or provider not in ("gemini", "openai"):
        return {"type": "json_object"}
    normalized = _normalize_response_schema(schema)
    if normalized.setdefault("type", "object") != "object":
        raise InvalidModelResponseError("Structured response schema must describe an object")
    name = re.sub(r"[^A-Za-z0-9_-]", "_", schema.get("title") or "response")[:64]
    return {"type": "json_schema", "json_schema": {"name": name, "schema": normalized, "strict": True}}


def input_token_upper_bound(payload: dict) -> int:
    """UTF-8 size of the serialized request: no tokenizer emits more tokens than input bytes, and the JSON
    framing per message covers the provider's per-message special tokens."""
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _cloud_request(*, provider, messages, tools, schema, max_tokens):
    # Configuration was validated at startup; a RuntimeError here is a configuration error, not a model error.
    endpoint, model, effort = cloud_settings()
    key = cloud_api_key(provider, endpoint)
    history = _chat_history(messages, provider)
    payload = {"model": model, "messages": history, "stream": False, "max_tokens": max_tokens}
    if effort is not None:
        payload["reasoning_effort"] = effort
    if tools is None:
        payload["response_format"] = _cloud_response_format(provider, schema)
        prompt_schema = schema if schema is not None else TeachingAnswer.model_json_schema()
        instruction = "Return one JSON object matching this schema: " + json.dumps(prompt_schema, separators=(",", ":"))
        if history and history[0].get("role") == "system":
            history[0]["content"] = f"{history[0]['content']}\n\n{instruction}"
        else:
            history.insert(0, {"role": "system", "content": instruction})
    else:
        payload["tools"] = tools
    return endpoint, key, payload


async def _cloud_turn(client, endpoint, key, payload, provider):
    response = await client.post(endpoint, json=payload, headers={"Authorization": f"Bearer {key}"},
                                 follow_redirects=False)
    return _chat_response(_read_response(response), provider)


def uses_cloud_model() -> bool:
    """Whether model turns leave the machine for a billed cloud provider rather than local Ollama."""
    return _model_provider() != "ollama"


def configured_model_name() -> str:
    """The model the next turn will use: EDUFLOW_MODEL for Ollama, the resolved cloud model otherwise."""
    if _model_provider() == "ollama":
        return os.environ.get("EDUFLOW_MODEL", "").strip()
    return cloud_settings()[1]


def validate_model_config() -> None:
    model_name = os.environ.get("EDUFLOW_MODEL", "")
    provider = _model_provider()
    if provider != "ollama":
        endpoint, cloud_model, _ = cloud_settings()
        cloud_api_key(provider, endpoint)
        # EDUFLOW_MODEL names the Ollama model only. A different value under a cloud provider is an older
        # configuration that would otherwise silently run the provider's default model instead.
        if model_name.strip() and model_name.strip() != cloud_model:
            raise RuntimeError(
                f"EDUFLOW_MODEL={model_name.strip()!r} does not apply to the {provider} provider, which would use "
                f"{cloud_model!r}; set EDUFLOW_CLOUD_MODEL to choose the cloud model and unset EDUFLOW_MODEL"
            )
    elif not model_name.strip():
        raise RuntimeError("EDUFLOW_MODEL must be set to a nonblank model name")


def parse_teaching_answer(content: object) -> TeachingAnswer:
    error_message = "Model response has an invalid answer"
    if not isinstance(content, str):
        raise InvalidModelResponseError(error_message)
    try:
        data = json.loads(content)
    except (ValueError, RecursionError) as cause:
        raise InvalidModelResponseError(error_message) from cause
    if not isinstance(data, dict):
        raise InvalidModelResponseError(error_message)
    try:
        return TeachingAnswer.model_validate(data)
    except ValidationError as cause:
        raise InvalidModelResponseError(error_message) from cause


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
    before_send: Callable[[int], None] | None = None,
) -> tuple[dict[str, object], TokenUsage]:
    """before_send receives an upper bound on the request's input tokens for a cloud call and may raise to stop
    it before anything is billed. Ollama needs no bound: num_ctx truncates its input to the context limit."""
    limits = ModelLimits.from_environment()
    provider = _model_provider()
    if provider != "ollama":
        endpoint, key, cloud_payload = _cloud_request(
            provider=provider, messages=messages, tools=tools, schema=response_schema, max_tokens=limits.output)
        model = cloud_payload["model"]
        if before_send is not None:
            before_send(input_token_upper_bound(cloud_payload))
        send = partial(_cloud_turn, client, endpoint, key, cloud_payload, provider)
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
            payload["format"] = response_schema if response_schema is not None else TeachingAnswer.model_json_schema()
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
    except (ValueError, RecursionError) as cause:
        raise InvalidModelResponseError("Model response has an invalid format") from cause
    if not isinstance(response_payload, dict):
        raise InvalidModelResponseError("Model response has an invalid format")
    return response_payload
