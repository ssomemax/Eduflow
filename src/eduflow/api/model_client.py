"""Async client scaffold for an Ollama-compatible chat endpoint."""
import os
import httpx

class InvalidModelResponseError(Exception):
    """The upstream response did not contain a usable answer."""

def validate_model_config() -> None:
    model_name = os.environ.get("EDUFLOW_MODEL", "")
    if not model_name.strip():
        raise RuntimeError("EDUFLOW_MODEL must be set to a nonblank model name")
async def generate_answer(message: str) -> str:
    """Return the generated text for one user message."""
    base_url = os.environ.get("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:11434")
    model = os.environ["EDUFLOW_MODEL"]
    timeout = float(os.environ.get("EDUFLOW_MODEL_TIMEOUT_SECONDS", "30"))

    payload = {"model": model, "messages": [{"role": "user", "content": message}], "stream": False}

    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(f"{base_url.rstrip('/')}/api/chat", json=payload)

    response.raise_for_status()
    try:
        answer = response.json()["message"]["content"]
    except (ValueError, KeyError, TypeError):
        raise InvalidModelResponseError("Model response has an invalid format") from None

    if not isinstance(answer, str) or not answer.strip():
        raise InvalidModelResponseError("Model response has no usable answer")

    return answer
