"""Shared application boundary for HTTP and local CLI assignment Trigger operations."""

import asyncio
import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from eduflow.approval.application import ErrorDetail
from eduflow.approval.schemas import Identifier
from eduflow.approval.service import ApprovalService
from eduflow.orchestration.checkpointing import open_checkpointer
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.graph import build_graph
from eduflow.orchestration.review import ReviewWorkflow
from eduflow.orchestration.scheduler import AsyncOrchestrator
from eduflow.orchestration.scheduler_schemas import SchedulerConfig
from eduflow.storage.sqlite_store import DatabasePath, initialize_database
from eduflow.workers.specialist_schemas import StrictRecord

from .dispatch import (
    AssignmentDispatcher,
    ClaimKind,
    DispatchOutcome,
    DispatchStatus,
    LocalAssignmentDispatcher,
    OrchestratorTriggerDispatcher,
    open_dispatch_connection,
)
from .errors import TriggerError
from .intake import AssignmentEventIntake, IntakeResult, RiskIntakeResult, _risk_case_summary
from .risk_authority import SqliteEvidenceAuthority
from .schemas import CanonicalEventReceipt, InternalDispatchReservation, RiskCaseSummary, RiskTriggerEvent, TriggerEvent

_ID = TypeAdapter(Identifier)


@dataclass(frozen=True, repr=False)
class EventSourceConfig:
    source_id: str
    token: str


def event_source_config() -> EventSourceConfig | None:
    source_id = os.environ.get("EDUFLOW_EVENT_SOURCE_ID")
    token = os.environ.get("EDUFLOW_EVENT_SOURCE_TOKEN")
    if source_id is None and token is None:
        return None
    if not source_id or not token or not token.strip():
        raise TriggerError("PERSISTENCE_UNAVAILABLE")
    try:
        validated_id = _ID.validate_python(source_id, strict=True)
    except ValidationError:
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None
    return EventSourceConfig(validated_id, token)


class AssignmentEventReceiptResponse(StrictRecord, frozen=True):
    receipt_scope: Literal["DURABLE_EVENT_RECEIPT"] = "DURABLE_EVENT_RECEIPT"
    receipt: CanonicalEventReceipt
    dispatch_scheduled: bool


class TriggerDispatchSummary(StrictRecord, frozen=True):
    status: DispatchStatus
    event_id: Identifier | None = None
    dispatch_id: Identifier | None = None
    task_id: Identifier | None = None
    thread_id: Identifier | None = None
    correlation_id: Identifier | None = None
    claim_kind: ClaimKind | None = None
    worker_invoked: bool
    error_code: Identifier | None = None
    pending_approval_id: Identifier | None = None
    pending_action_id: Identifier | None = None


class TriggerSubmitResponse(StrictRecord, frozen=True):
    receipt_scope: Literal["DURABLE_EVENT_RECEIPT"] = "DURABLE_EVENT_RECEIPT"
    receipt: CanonicalEventReceipt
    dispatch_scheduled: bool
    dispatch: TriggerDispatchSummary | None = None


class RiskEventReceiptResponse(StrictRecord, frozen=True):
    receipt_scope: Literal["DURABLE_EVENT_RECEIPT"] = "DURABLE_EVENT_RECEIPT"
    receipt: CanonicalEventReceipt
    risk_case: RiskCaseSummary | None = None
    dispatch_scheduled: bool


class RiskTriggerSubmitResponse(StrictRecord, frozen=True):
    receipt_scope: Literal["DURABLE_EVENT_RECEIPT"] = "DURABLE_EVENT_RECEIPT"
    receipt: CanonicalEventReceipt
    risk_case: RiskCaseSummary | None = None
    dispatch_scheduled: bool
    dispatch: TriggerDispatchSummary | None = None


class TriggerEventStatusResponse(StrictRecord, frozen=True):
    receipt: CanonicalEventReceipt
    dispatch_id: Identifier | None = None
    dispatch_status: Literal["UNSTARTED", "CLAIMED", "DISPATCHED", "FAILED", "SUPERSEDED", "NO_DISPATCH"]
    claim_kind: ClaimKind | None = None
    error_code: Identifier | None = None
    task_status: Literal["QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "TIMED_OUT"] | None = None
    approval_ids: list[Identifier]
    audit_events: list[str]
    risk_case: RiskCaseSummary | None = None


def trigger_error_detail(error: TriggerError, *, correlation_id: str | None = None) -> ErrorDetail:
    return ErrorDetail(code=error.code, message=str(error), correlation_id=correlation_id)


def trigger_status_for(code: str) -> int:
    if code == "FORBIDDEN":
        return 403
    if code in {"INVALID_EVENT", "INVALID_DISPATCH_RESERVATION", "INVALID_TASK_SPEC"}:
        return 422
    if code == "NOT_FOUND":
        return 404
    if code == "IDEMPOTENCY_CONFLICT":
        return 409
    return 503


def _summary(outcome: DispatchOutcome) -> TriggerDispatchSummary:
    pending = outcome.progress.pending if outcome.progress is not None else None
    return TriggerDispatchSummary(
        status=outcome.status,
        event_id=outcome.event_id,
        dispatch_id=outcome.dispatch_id,
        task_id=outcome.task_id,
        thread_id=outcome.thread_id,
        correlation_id=outcome.correlation_id,
        claim_kind=outcome.claim_kind,
        worker_invoked=outcome.worker_invoked,
        error_code=outcome.error_code,
        pending_approval_id=pending["approval_id"] if pending is not None else None,
        pending_action_id=pending["action_id"] if pending is not None else None,
    )


def _read_event_status(db_path: Path, event_id: str) -> TriggerEventStatusResponse:
    with open_dispatch_connection(db_path) as conn:
        alias = conn.execute(
            "SELECT canonical_event_id FROM trigger_event_ids WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        canonical_id = alias["canonical_event_id"] if alias is not None else event_id
        row = conn.execute(
            """
            SELECT e.*,
                   COALESCE(d.dispatch_id, rd.dispatch_id) AS dispatch_id,
                   COALESCE(d.task_id, rd.task_id) AS task_id,
                   COALESCE(d.thread_id, rd.thread_id) AS thread_id,
                   c.claim_kind,
                   o.status AS outcome_status,
                   o.error_code AS outcome_error_code,
                   COALESCE(r.status, tk.status) AS task_status
            FROM trigger_events AS e
            LEFT JOIN risk_event_evaluations AS re ON re.event_id = e.event_id
            LEFT JOIN risk_case_dispatches AS rd
              ON rd.case_id = re.case_id AND rd.case_revision = re.case_revision
            LEFT JOIN trigger_dispatch_reservations AS d
              ON d.event_id = COALESCE(rd.canonical_origin_event_id, e.event_id)
            LEFT JOIN trigger_dispatch_claims AS c
              ON c.event_id = COALESCE(rd.canonical_origin_event_id, e.event_id)
            LEFT JOIN trigger_dispatch_outcomes AS o
              ON o.event_id = COALESCE(rd.canonical_origin_event_id, e.event_id)
            LEFT JOIN application_task_results AS r
              ON r.task_id = COALESCE(d.task_id, rd.task_id)
            LEFT JOIN tasks AS tk
              ON tk.task_id = COALESCE(d.task_id, rd.task_id)
            WHERE e.event_id = ?
            """,
            (canonical_id,),
        ).fetchone()
        if row is None:
            raise TriggerError("NOT_FOUND")
        receipt = CanonicalEventReceipt(
            event_id=row["event_id"],
            event_type=row["event_type"],
            entity_id=row["entity_id"],
            entity_revision=row["entity_revision"],
            correlation_id=row["correlation_id"],
            received_at=datetime.fromisoformat(row["received_at"]),
            disposition=row["disposition"],
            task_id=row["task_id"],
            thread_id=row["thread_id"],
        )
        if receipt.disposition == "SUPERSEDED":
            dispatch_status: Literal["UNSTARTED", "CLAIMED", "DISPATCHED", "FAILED", "SUPERSEDED", "NO_DISPATCH"] = (
                "SUPERSEDED"
            )
        elif receipt.disposition == "NO_DISPATCH":
            dispatch_status = "NO_DISPATCH"
        elif row["outcome_status"] is not None:
            dispatch_status = row["outcome_status"]
        elif row["claim_kind"] is not None:
            dispatch_status = "CLAIMED"
        else:
            dispatch_status = "UNSTARTED"

        approval_ids: list[str] = []
        if row["task_id"] is not None:
            approvals = conn.execute(
                """
                SELECT a.approval_id
                FROM approval_requests AS a
                JOIN proposed_actions AS p ON p.action_id = a.action_id
                WHERE p.origin_type = 'TASK' AND p.origin_id = ?
                ORDER BY p.action_type, a.approval_id
                """,
                (row["task_id"],),
            ).fetchall()
            approval_ids = [item["approval_id"] for item in approvals]

        audit_rows = conn.execute(
            "SELECT kind FROM trigger_event_audit WHERE event_id = ? ORDER BY audit_id",
            (canonical_id,),
        ).fetchall()
        audit_events = [item["kind"] for item in audit_rows]
        risk_case = _risk_case_summary(conn, canonical_id)

    return TriggerEventStatusResponse(
        receipt=receipt,
        dispatch_id=row["dispatch_id"],
        dispatch_status=dispatch_status,
        claim_kind=row["claim_kind"],
        error_code=row["outcome_error_code"],
        task_status=row["task_status"],
        approval_ids=approval_ids,
        audit_events=audit_events,
        risk_case=risk_case,
    )


class TriggerApplication:
    """One owner per process. Drains tracked Trigger operations before closing the checkpointer."""

    def __init__(
        self,
        intake: AssignmentEventIntake,
        dispatcher: AssignmentDispatcher,
        *,
        db_path: DatabasePath,
        orchestrator: AsyncOrchestrator | None = None,
    ):
        self.intake = intake
        self.dispatcher = dispatcher
        self.db_path = Path(db_path)
        self.orchestrator = orchestrator
        self._closing = False
        self._operations: set[asyncio.Task] = set()

    def _done(self, task: asyncio.Task) -> None:
        self._operations.discard(task)
        if not task.cancelled():
            task.exception()  # Background callers may no longer await this task.

    def _track(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._operations.add(task)
        task.add_done_callback(self._done)
        return task

    async def wait_idle(self) -> None:
        while self._operations:
            pending = tuple(self._operations)
            await asyncio.gather(*pending, return_exceptions=True)
        wait_dispatcher = getattr(self.dispatcher, "wait_idle", None)
        if wait_dispatcher is not None:
            await wait_dispatcher()

    async def close(self) -> None:
        self._closing = True
        drain = asyncio.gather(*self._operations, return_exceptions=True)
        interrupted = False
        while not drain.done():
            try:
                await asyncio.shield(drain)
            except asyncio.CancelledError:
                interrupted = True
        wait_dispatcher = getattr(self.dispatcher, "wait_idle", None)
        if wait_dispatcher is not None:
            while True:
                try:
                    await asyncio.shield(wait_dispatcher())
                    break
                except asyncio.CancelledError:
                    interrupted = True
        if interrupted:
            raise asyncio.CancelledError

    async def accept_assignment_event(self, raw_event: str | bytes, *, token: str) -> IntakeResult:
        if self._closing:
            raise TriggerError("PERSISTENCE_UNAVAILABLE")
        task = self._track(asyncio.to_thread(self.intake.accept, raw_event, token=token))
        return await asyncio.shield(task)

    async def accept_risk_event(self, raw_event: str | bytes, *, token: str) -> RiskIntakeResult:
        if self._closing:
            raise TriggerError("PERSISTENCE_UNAVAILABLE")
        task = self._track(asyncio.to_thread(self.intake.accept_risk, raw_event, token=token))
        return await asyncio.shield(task)

    async def submit_assignment_event(
        self, raw_event: str | bytes, *, token: str, wait: bool = False,
    ) -> tuple[CanonicalEventReceipt, bool, TriggerDispatchSummary | None]:
        """Validate, deduplicate, and schedule an ASSIGNMENT_SUBMISSION event via AsyncOrchestrator."""
        self.intake._authorize(token)
        if self._closing:
            raise TriggerError("SCHEDULER_UNAVAILABLE")
        try:
            event = TriggerEvent.model_validate_json(raw_event)
        except ValidationError:
            raise TriggerError("INVALID_EVENT") from None
        if isinstance(self.dispatcher, OrchestratorTriggerDispatcher):
            task = self._track(
                self.dispatcher.admit_and_dispatch_event(self.intake, event, include_risk_summary=False)
            )
            receipt, _, scheduled, outcome_task = await asyncio.shield(task)
            summary = _summary(await asyncio.shield(outcome_task)) if wait and outcome_task is not None else None
            return receipt, scheduled, summary
        receipt, reservation = await self.accept_assignment_event(raw_event, token=token)
        if reservation is None:
            return receipt, False, None
        if wait:
            return receipt, True, await self.dispatch_now(reservation)
        await self.schedule_background_dispatch(reservation)
        return receipt, True, None

    async def submit_risk_event(
        self, raw_event: str | bytes, *, token: str, wait: bool = False,
    ) -> tuple[CanonicalEventReceipt, RiskCaseSummary | None, bool, TriggerDispatchSummary | None]:
        """Validate, evaluate, and schedule a qualifying STUDENT_RISK event via AsyncOrchestrator."""
        self.intake._authorize(token)
        if self._closing:
            raise TriggerError("SCHEDULER_UNAVAILABLE")
        try:
            event = RiskTriggerEvent.model_validate_json(raw_event)
        except ValidationError:
            raise TriggerError("INVALID_EVENT") from None
        if isinstance(self.dispatcher, OrchestratorTriggerDispatcher):
            task = self._track(
                self.dispatcher.admit_and_dispatch_event(self.intake, event, include_risk_summary=True)
            )
            receipt, risk_case, scheduled, outcome_task = await asyncio.shield(task)
            summary = _summary(await asyncio.shield(outcome_task)) if wait and outcome_task is not None else None
            return receipt, risk_case, scheduled, summary
        receipt, reservation, risk_case = await self.accept_risk_event(raw_event, token=token)
        if reservation is None:
            return receipt, risk_case, False, None
        if wait:
            return receipt, risk_case, True, await self.dispatch_now(reservation)
        await self.schedule_background_dispatch(reservation)
        return receipt, risk_case, True, None

    async def schedule_background_dispatch(self, reservation: InternalDispatchReservation) -> asyncio.Task | None:
        """FastAPI BackgroundTasks seam: dispatch only after HTTP 202 receipt commits."""
        if self._closing:
            return None

        async def run():
            try:
                await self.dispatcher.dispatch_reservation(reservation)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Durable failures are already handled inside dispatch_reservation; never crash ASGI teardown.
                return None

        return self._track(run())

    async def dispatch_now(self, reservation: InternalDispatchReservation) -> TriggerDispatchSummary:
        if self._closing:
            raise TriggerError("PERSISTENCE_UNAVAILABLE")
        task = self._track(self.dispatcher.dispatch_reservation(reservation))
        return _summary(await asyncio.shield(task))

    async def recover_unstarted(
        self, *, event_id: str | None = None, dispatch_id: str | None = None, token: str,
    ) -> TriggerDispatchSummary:
        self.intake._authorize(token)
        if self._closing:
            raise TriggerError("PERSISTENCE_UNAVAILABLE")
        task = self._track(self.dispatcher.recover_unstarted_reservation(event_id=event_id, dispatch_id=dispatch_id))
        return _summary(await asyncio.shield(task))

    async def get_event_status(self, event_id: str, *, token: str) -> TriggerEventStatusResponse:
        self.intake._authorize(token)
        if self._closing:
            raise TriggerError("PERSISTENCE_UNAVAILABLE")
        try:
            validated_id = _ID.validate_python(event_id, strict=True)
        except ValidationError:
            raise TriggerError("INVALID_EVENT") from None
        task = self._track(asyncio.to_thread(_read_event_status, self.db_path, validated_id))
        return await asyncio.shield(task)


@asynccontextmanager
async def open_trigger_application(
    *,
    business_path,
    checkpoint_path,
    event_source: EventSourceConfig,
    workflow: ReviewWorkflow | None = None,
    retrieve=None,
    evidence_authority=None,
    orchestrator: AsyncOrchestrator | None = None,
    scheduler_config: SchedulerConfig | None = None,
):
    if not business_path or not checkpoint_path:
        raise TriggerError("PERSISTENCE_UNAVAILABLE")
    owns_orchestrator = orchestrator is None
    async with AsyncExitStack() as resources:
        if orchestrator is None:
            completion_for_orch = workflow.completion if workflow is not None else None
            orchestrator = AsyncOrchestrator(
                business_path,
                config=scheduler_config,
                completion=completion_for_orch,
                retrieve=retrieve,
                evidence_authority=evidence_authority,
            )
            resources.callback(orchestrator.release_owner_lock)
        if workflow is None:
            try:
                saver = await resources.enter_async_context(
                    open_checkpointer(checkpoint_path, business_path=business_path)
                )
                initialize_database(business_path)
            except Exception:
                raise TriggerError("PERSISTENCE_UNAVAILABLE") from None
            approvals = ApprovalService(business_path)
            authority = (
                evidence_authority
                if evidence_authority is not None
                else SqliteEvidenceAuthority(business_path)
            )
            completion = CompletionService(approvals, evidence_authority=authority)
            graph = build_graph(
                db_path=business_path, checkpointer=saver, retrieve=retrieve,
                evidence_authority=authority, completion=completion, orchestrator=orchestrator,
            )
            workflow = ReviewWorkflow(graph, completion)
        if owns_orchestrator:
            if orchestrator.completion is None:
                orchestrator.completion = workflow.completion
            if orchestrator.evidence_authority is None:
                orchestrator.evidence_authority = workflow.completion.evidence_authority
            await orchestrator.start()
        intake = AssignmentEventIntake(
            workflow.completion, source_id=event_source.source_id, source_token=event_source.token,
        )
        dispatcher = OrchestratorTriggerDispatcher(orchestrator, workflow, db_path=business_path)
        application = TriggerApplication(
            intake, dispatcher, db_path=business_path, orchestrator=orchestrator,
        )
        try:
            yield application
        finally:
            if owns_orchestrator:
                await orchestrator.shutdown()
            await application.close()
