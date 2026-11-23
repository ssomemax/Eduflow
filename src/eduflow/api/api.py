"""FastAPI entry point for the Day 01 chat exercise."""
from .schemas import ChatResponse
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
import os
import httpx
import logging
from .model_client import usage_logger
from .model_client import InvalidModelResponseError, validate_model_config
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from eduflow.retrieval.bge import BgeSmallEnEmbedder
from eduflow.retrieval.index import IndexSettings, RetrievalError, retrieve_documents
from eduflow.workers.qa import ToolExecutionError, run_qa

@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_model_config()

    index_path = os.environ.get("EDUFLOW_RETRIEVAL_INDEX")
    if index_path:
        embedder = BgeSmallEnEmbedder()
        _app.state.document_retriever = partial(
            retrieve_documents,
            manifest_path=Path(os.environ.get(
                "EDUFLOW_RETRIEVAL_MANIFEST", "data/synthetic/d5/manifest.json"
            )),
            index_path=Path(index_path),
            embedder=embedder,
            settings=IndexSettings(max_tokens=embedder.max_tokens),
            min_similarity=-1.0,
        )

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    usage_logger.setLevel(logging.INFO)
    usage_logger.propagate = False
    usage_logger.addHandler(handler)

    try:
        yield
    finally:
        if index_path:
            del _app.state.document_retriever
        usage_logger.removeHandler(handler)
        handler.close()


app = FastAPI(title="EduFlow", lifespan=lifespan)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")


@app.post("/chat")
async def chat(request: ChatRequest) -> ChatResponse:
    try:
        teaching_answer, usage = await run_qa(
            request.message, retrieve=getattr(app.state, "document_retriever", None)
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Model request timed out") from None
    except (httpx.RequestError, httpx.HTTPStatusError, InvalidModelResponseError):
        raise HTTPException(status_code=502, detail="Model request failed") from None
    except RetrievalError:
        raise HTTPException(status_code=503, detail="Document retrieval unavailable") from None
    except ToolExecutionError:
        raise HTTPException(status_code=500, detail="Course tool failed") from None
    return ChatResponse(result=teaching_answer, usage=usage)