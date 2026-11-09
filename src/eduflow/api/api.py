"""FastAPI entry point for the Day 01 chat exercise."""
from contextlib import asynccontextmanager
import httpx
from .model_client import generate_answer, InvalidModelResponseError, validate_model_config
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_model_config()
    yield


app = FastAPI(title="EduFlow", lifespan=lifespan)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


@app.post("/chat")
async def chat(request: ChatRequest) -> dict[str, str]:
    try:
        answer = await generate_answer(request.message)
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Model request timed out") from None
    except (httpx.RequestError, httpx.HTTPStatusError, InvalidModelResponseError):
        raise HTTPException(status_code=502, detail="Model request failed") from None

    return {"answer": answer}