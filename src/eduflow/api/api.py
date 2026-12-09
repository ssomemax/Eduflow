"""FastAPI entry point for the Day 01 chat exercise."""
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
import logging
import os
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
import httpx
from pydantic import BaseModel, Field

from eduflow.approval.application import ErrorDetail, open_approval_application, reviewer_config
from eduflow.credentials import role_credentials_are_distinct
from eduflow.orchestration.checkpointing import open_checkpointer
from eduflow.orchestration.graph import build_graph
from eduflow.orchestration.scheduler import AsyncOrchestrator
from eduflow.orchestration.scheduler_errors import SchedulerError
from eduflow.orchestration.scheduler_schemas import TaskSpec
from eduflow.retrieval.bge import BgeSmallEnEmbedder
from eduflow.retrieval.index import IndexSettings, RetrievalError, retrieve_documents
from eduflow.router.application import InteractiveApplication, operator_config
from eduflow.router.errors import RouterError, router_error_detail
from eduflow.triggers.application import event_source_config, open_trigger_application
from eduflow.triggers.errors import TriggerError
from eduflow.workers.qa import ToolExecutionError, run_qa

from .approvals import router as approvals_router
from .model_client import InvalidModelResponseError, usage_logger, uses_cloud_model, validate_model_config
from .requests import OperatorCredentials, interactive_error_response, router as requests_router
from .schemas import ChatResponse
from .triggers import router as triggers_router
from .workspace import router as workspace_router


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
    retrieve = getattr(_app.state, "document_retriever", None)

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    usage_logger.setLevel(logging.INFO)
    usage_logger.propagate = False
    usage_logger.addHandler(handler)

    try:
        async with AsyncExitStack() as resources:

            def expose(name: str, value: object) -> None:
                setattr(_app.state, name, value)
                resources.callback(delattr, _app.state, name)

            checkpoint_path = os.environ.get("EDUFLOW_CHECKPOINT_DB")
            business_path = Path(os.environ.get("EDUFLOW_BUSINESS_DB", "data/eduflow.db"))
            reviewer = reviewer_config()
            event_source = event_source_config()
            operator = operator_config()
            if not role_credentials_are_distinct(reviewer, operator, event_source):
                raise TriggerError("PERSISTENCE_UNAVAILABLE")
            if reviewer is not None:
                orchestrator = AsyncOrchestrator(business_path, retrieve=retrieve)
                resources.callback(orchestrator.release_owner_lock)
                application = await resources.enter_async_context(open_approval_application(
                    business_path=business_path, checkpoint_path=checkpoint_path, reviewer=reviewer,
                    retrieve=retrieve, orchestrator=orchestrator,
                ))
                orchestrator.completion = application.workflow.completion
                orchestrator.evidence_authority = application.workflow.completion.evidence_authority
                expose("approval_application", application)
                expose("worker_graph", application.workflow.graph)
                if event_source is not None:
                    expose("trigger_application", await resources.enter_async_context(open_trigger_application(
                        business_path=business_path, checkpoint_path=checkpoint_path,
                        event_source=event_source, workflow=application.workflow,
                        orchestrator=orchestrator,
                    )))
                if operator is not None:
                    expose("interactive_application", InteractiveApplication(
                        business_path,
                        orchestrator=orchestrator,
                        operator=operator,
                        completion=application.workflow.completion,
                        workflow=application.workflow,
                    ))
                await orchestrator.start()
                expose("orchestrator", orchestrator)
                resources.push_async_callback(orchestrator.shutdown)
            elif operator is not None:
                orchestrator = AsyncOrchestrator(business_path, retrieve=retrieve)
                resources.callback(orchestrator.release_owner_lock)
                if event_source is not None:
                    trigger_app = await resources.enter_async_context(open_trigger_application(
                        business_path=business_path, checkpoint_path=checkpoint_path,
                        event_source=event_source, retrieve=retrieve,
                        orchestrator=orchestrator,
                    ))
                    orchestrator.completion = trigger_app.dispatcher.workflow.completion
                    orchestrator.evidence_authority = trigger_app.dispatcher.workflow.completion.evidence_authority
                    expose("trigger_application", trigger_app)
                    expose("worker_graph", trigger_app.dispatcher.workflow.graph)
                elif checkpoint_path:
                    saver = await resources.enter_async_context(
                        open_checkpointer(checkpoint_path, business_path=business_path)
                    )
                    expose("worker_graph", build_graph(
                        db_path=business_path, retrieve=retrieve, checkpointer=saver, orchestrator=orchestrator,
                    ))
                else:
                    expose("worker_graph", build_graph(
                        db_path=business_path, retrieve=retrieve, orchestrator=orchestrator,
                    ))
                expose("interactive_application", InteractiveApplication(
                    business_path,
                    orchestrator=orchestrator,
                    operator=operator,
                ))
                await orchestrator.start()
                expose("orchestrator", orchestrator)
                resources.push_async_callback(orchestrator.shutdown)
            elif event_source is not None:
                orchestrator = AsyncOrchestrator(business_path, retrieve=retrieve)
                resources.callback(orchestrator.release_owner_lock)
                trigger_app = await resources.enter_async_context(open_trigger_application(
                    business_path=business_path, checkpoint_path=checkpoint_path,
                    event_source=event_source, retrieve=retrieve,
                    orchestrator=orchestrator,
                ))
                orchestrator.completion = trigger_app.dispatcher.workflow.completion
                orchestrator.evidence_authority = trigger_app.dispatcher.workflow.completion.evidence_authority
                await orchestrator.start()
                expose("orchestrator", orchestrator)
                expose("trigger_application", trigger_app)
                expose("worker_graph", trigger_app.dispatcher.workflow.graph)
                resources.push_async_callback(orchestrator.shutdown)
            elif checkpoint_path:
                saver = await resources.enter_async_context(
                    open_checkpointer(checkpoint_path, business_path=business_path)
                )
                orchestrator = AsyncOrchestrator(business_path, retrieve=retrieve, lazy_start=True)
                resources.callback(orchestrator.release_owner_lock)
                expose("orchestrator", orchestrator)
                expose("worker_graph", build_graph(
                    db_path=business_path, retrieve=retrieve, checkpointer=saver, orchestrator=orchestrator,
                ))
                resources.push_async_callback(orchestrator.shutdown)
            yield
    finally:
        if index_path:
            del _app.state.document_retriever
        usage_logger.removeHandler(handler)
        handler.close()


app = FastAPI(title="EduFlow", lifespan=lifespan)
app.include_router(approvals_router)
app.include_router(requests_router)
app.include_router(triggers_router)
app.include_router(workspace_router)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")


async def _scheduled_chat(
    message: str, application: InteractiveApplication, token: str | None, orchestrator: AsyncOrchestrator,
) -> ChatResponse | JSONResponse:
    try:
        application.authorize(token)
        task_id = str(uuid4())
        admission = await orchestrator.submit(TaskSpec(
            task_id=task_id,
            correlation_id=task_id,
            origin_type="REQUEST",
            origin_id=task_id,
            worker_type="RAG_QA",
            input=message,
            timeout_seconds=orchestrator.config.default_worker_timeout_seconds,
        ))
        record = await orchestrator.wait_for_task(admission.task_id)
    except (RouterError, SchedulerError) as error:
        return interactive_error_response(ErrorDetail(code=error.code, message=str(error)))
    if record.result is not None and isinstance(record.result.output, ChatResponse):
        return record.result.output
    if record.error is None:
        return interactive_error_response(
            ErrorDetail(code="INVALID_WORKER_RESULT", message="QA returned no validated answer."), status_code=500,
        )
    status_code = {"TASK_TIMEOUT": 504, "WORKER_FAILED": 500, "INVALID_WORKER_RESULT": 500}.get(record.error.code)
    return interactive_error_response(
        ErrorDetail(code=record.error.code, message=record.error.message, correlation_id=record.correlation_id),
        status_code=status_code,
    )


@app.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest, http_request: Request, credentials: OperatorCredentials) -> ChatResponse | JSONResponse:
    state = http_request.app.state
    interactive = getattr(state, "interactive_application", None)
    if interactive is not None:
        token = credentials.credentials if credentials is not None else None
        return await _scheduled_chat(request.message, interactive, token, state.orchestrator)
    if uses_cloud_model():
        # Without a configured Operator nobody can authenticate, and an anonymous caller must not spend a
        # billed cloud model. The unauthenticated path below stays only for a local Ollama model.
        return interactive_error_response(router_error_detail(RouterError("FORBIDDEN")))
    try:
        teaching_answer, usage = await run_qa(
            request.message, retrieve=getattr(state, "document_retriever", None)
        )
    except httpx.TimeoutException as error:
        raise HTTPException(status_code=504, detail="Model request timed out") from error
    except (httpx.RequestError, httpx.HTTPStatusError, InvalidModelResponseError) as error:
        raise HTTPException(status_code=502, detail="Model request failed") from error
    except RetrievalError as error:
        raise HTTPException(status_code=503, detail="Document retrieval unavailable") from error
    except ToolExecutionError as error:
        raise HTTPException(status_code=500, detail="Course tool failed") from error
    return ChatResponse(result=teaching_answer, usage=usage)


@app.exception_handler(RequestValidationError)
async def safe_chat_validation(request: Request, error: RequestValidationError) -> JSONResponse:
    if request.scope.get("endpoint") is chat:
        return JSONResponse(status_code=422, content={
            "detail": [{"loc": ["body"], "msg": "Invalid chat request", "type": "value_error"}],
        })
    return await request_validation_exception_handler(request, error)
