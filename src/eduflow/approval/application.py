"""Shared application boundary for HTTP and local CLI approval operations."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from functools import partial
import os
import sqlite3
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from eduflow.orchestration.checkpointing import open_checkpointer
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.graph import build_graph
from eduflow.orchestration.review import ReviewProgress, ReviewWorkflow
from eduflow.orchestration.scheduler import AsyncOrchestrator
from eduflow.orchestration.scheduler_schemas import SchedulerConfig
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.risk_authority import SqliteEvidenceAuthority

from .errors import ApprovalServiceError
from .schemas import (
    ApprovalDecision, ApprovalRecord, Content, DecisionInput, Identifier, ReplaceFeedbackInput,
)
from .service import ApprovalService

_ID = TypeAdapter(Identifier)


class DecisionBody(ApprovalRecord):
    action_id: Identifier
    idempotency_key: Identifier
    decision: Literal["APPROVE", "REJECT"]
    reason: Content | None = None
    comment: Content | None = None


class ReplacementBody(ApprovalRecord):
    original_action_id: Identifier
    edited_body: Content
    idempotency_key: Identifier


class ErrorDetail(ApprovalRecord):
    code: str
    message: str
    correlation_id: Identifier | None = None


class ErrorResponse(ApprovalRecord):
    error: ErrorDetail


class ReviewResponse(ApprovalRecord):
    thread_id: Identifier
    pending_approval_id: Identifier | None = None
    pending_action_id: Identifier | None = None


class DecisionResponse(ApprovalRecord):
    decision_committed: Literal[True] = True
    decision: ApprovalDecision
    review: ReviewResponse | None = None
    continuation_error: ErrorDetail | None = None


def safe_error(error: ApprovalServiceError, *, correlation_id=None) -> ErrorDetail:
    return ErrorDetail(code=error.code, message=str(error), correlation_id=correlation_id or error.correlation_id)


def status_for(code: str) -> int:
    if code == "INVALID_INPUT":
        return 422
    if code == "FORBIDDEN":
        return 403
    if code == "NOT_FOUND":
        return 404
    if code in {"PERSISTENCE_UNAVAILABLE", "CHECKPOINT_UNAVAILABLE", "EXECUTION_OUTCOME_UNKNOWN",
                "RISK_AUTHORITY_UNAVAILABLE"}:
        return 503
    return 409


def _identifier(value) -> str:
    try:
        return _ID.validate_python(value, strict=True)
    except ValidationError:
        raise ApprovalServiceError("INVALID_INPUT") from None


def _review(thread_id: str, progress: ReviewProgress) -> ReviewResponse:
    return ReviewResponse(
        thread_id=thread_id, pending_approval_id=progress.pending["approval_id"] if progress.pending else None,
        pending_action_id=progress.pending["action_id"] if progress.pending else None,
    )


class ApprovalApplication:
    """One owner per process. Drain tracked operations before closing the saver."""

    def __init__(self, approvals: ApprovalService, workflow: ReviewWorkflow):
        self.approvals = approvals
        self.workflow = workflow
        self._closing = False
        self._operations: set[asyncio.Task] = set()

    def _done(self, task: asyncio.Task) -> None:
        self._operations.discard(task)
        if not task.cancelled():
            task.exception()  # A disconnected caller may no longer be awaiting it.

    async def close(self) -> None:
        self._closing = True
        drain = asyncio.gather(*self._operations, return_exceptions=True)
        interrupted = False
        while not drain.done():
            try:
                await asyncio.shield(drain)
            except asyncio.CancelledError:
                interrupted = True
        if interrupted:
            raise asyncio.CancelledError

    def _correlation(self, *, approval_id=None, action_id=None):
        try:
            with self.approvals._connection() as conn:
                row = conn.execute(
                    "SELECT correlation_id FROM approval_requests WHERE approval_id=? OR action_id=?",
                    (approval_id, action_id),
                ).fetchone()
                return _identifier(row["correlation_id"]) if row else None
        except (sqlite3.Error, ApprovalServiceError):
            return None

    async def _dispatch(self, token: str | None, operation, *, sync=False, approval_id=None, action_id=None):
        if self._closing:
            raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE")
        principal = self.approvals.authenticate_reviewer(token)

        async def work():
            try:
                if sync:
                    return await asyncio.to_thread(operation, principal=principal)
                return await operation(principal=principal)
            except ApprovalServiceError as error:
                if error.code != "FORBIDDEN" and error.correlation_id is None:
                    error.correlation_id = await asyncio.to_thread(
                        self._correlation, approval_id=approval_id, action_id=action_id,
                    )
                raise

        task = asyncio.create_task(work())
        self._operations.add(task)
        task.add_done_callback(self._done)
        return await asyncio.shield(task)

    async def get(self, approval_id: str, *, token: str | None):
        return await self._dispatch(token, partial(self.approvals.get_approval, _identifier(approval_id)),
                                    sync=True, approval_id=approval_id)

    async def decide(self, approval_id: str, body: DecisionBody, *, token: str | None) -> DecisionResponse:
        async def apply(*, principal):
            try:
                command = DecisionInput(approval_id=_identifier(approval_id), **body.model_dump())
            except ValidationError:
                raise ApprovalServiceError("INVALID_INPUT") from None
            committed = await self.workflow.decide(command, principal=principal)
            if committed.continuation_error is not None:
                return DecisionResponse(
                    decision=committed.decision,
                    continuation_error=safe_error(committed.continuation_error,
                                                  correlation_id=committed.decision.correlation_id),
                )
            return DecisionResponse(
                decision=committed.decision, review=_review(committed.thread_id, committed.progress),
            )

        return await self._dispatch(token, apply, approval_id=approval_id)

    async def replace(self, approval_id: str, body: ReplacementBody, *, token: str | None):
        command = ReplaceFeedbackInput(original_approval_id=_identifier(approval_id), **body.model_dump())
        return await self._dispatch(token, partial(self.approvals.replace_feedback, command),
                                    sync=True, approval_id=approval_id)

    async def execute(self, action_id: str, *, token: str | None):
        return await self._dispatch(token, partial(self.approvals.execute_action, _identifier(action_id)),
                                    sync=True, action_id=action_id)

    async def recover(self, approval_id: str, *, token: str | None) -> ReviewResponse:
        async def recover_review(*, principal):
            approval = self.approvals.get_approval(_identifier(approval_id), principal=principal)
            return _review(approval.thread_id, await self.workflow.recover(approval.thread_id, principal=principal))

        return await self._dispatch(token, recover_review, approval_id=approval_id)


@dataclass(frozen=True, repr=False)
class ReviewerConfig:
    reviewer_id: str
    token: str


def reviewer_config() -> ReviewerConfig | None:
    reviewer_id = os.environ.get("EDUFLOW_REVIEWER_ID")
    token = os.environ.get("EDUFLOW_REVIEWER_TOKEN")
    if reviewer_id is None and token is None:
        return None
    if not reviewer_id or not token:
        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE")
    return ReviewerConfig(reviewer_id, token)


@asynccontextmanager
async def open_approval_application(
    *, business_path, checkpoint_path, reviewer: ReviewerConfig, retrieve=None, evidence_authority=None,
    orchestrator: AsyncOrchestrator | None = None, scheduler_config: SchedulerConfig | None = None,
):
    if not checkpoint_path or not business_path:
        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE")
    try:
        approvals = ApprovalService(business_path, reviewer_id=reviewer.reviewer_id, reviewer_token=reviewer.token)
    except ValueError:
        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE") from None
    owns_orchestrator = orchestrator is None
    async with AsyncExitStack() as resources:
        if orchestrator is None:
            orchestrator = AsyncOrchestrator(
                business_path,
                config=scheduler_config,
                retrieve=retrieve,
                evidence_authority=evidence_authority,
            )
            resources.callback(orchestrator.release_owner_lock)
        try:
            saver = await resources.enter_async_context(open_checkpointer(checkpoint_path, business_path=business_path))
            initialize_database(business_path)
        except (sqlite3.Error, OSError, ValueError):
            raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE") from None
        authority = evidence_authority if evidence_authority is not None else SqliteEvidenceAuthority(business_path)
        completion = CompletionService(approvals, evidence_authority=authority)
        if owns_orchestrator:
            orchestrator.completion = completion
            orchestrator.evidence_authority = authority
            await orchestrator.start()
        graph = build_graph(
            db_path=business_path, checkpointer=saver, retrieve=retrieve,
            evidence_authority=authority, completion=completion, orchestrator=orchestrator,
        )
        application = ApprovalApplication(approvals, ReviewWorkflow(graph, completion))
        try:
            yield application
        finally:
            if owns_orchestrator:
                await orchestrator.shutdown()
            await application.close()
