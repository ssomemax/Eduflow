"""Local assignment dispatch seam and reservation claim contracts for Gate B3."""

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hmac import compare_digest
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import Identifier
from eduflow.orchestration.review import ReviewProgress, ReviewWorkflow
from eduflow.orchestration.scheduler import AsyncOrchestrator, CompletionContext
from eduflow.orchestration.scheduler_errors import SchedulerError
from eduflow.orchestration.scheduler_schemas import ScheduledTaskRecord, TaskSpec
from eduflow.orchestration.schemas import GraphRequest, TaskSnapshot
from eduflow.router.routing import classify_request
from eduflow.storage.sqlite_store import DatabasePath
from eduflow.workers.specialist_schemas import GradingRequest, LessonRequest

from .errors import TriggerError
from .schemas import CanonicalEventReceipt, InternalDispatchReservation, RiskCaseSummary, RiskTriggerEvent, TriggerEvent

_IDENTIFIER = TypeAdapter(Identifier)

ClaimKind = Literal["PRIMARY", "MANUAL_RECOVERY"]
ClaimStatus = Literal["CLAIMED", "ALREADY_CLAIMED", "OWNER_MISMATCH", "NOT_FOUND"]
DispatchStatus = Literal["DISPATCHED", "ALREADY_CLAIMED", "OWNER_MISMATCH", "NOT_FOUND", "FAILED"]


def _is_valid_trigger_task(task: TaskSnapshot) -> bool:
    if task.worker_type == "ASSIGNMENT_GRADING":
        return isinstance(task.input, GradingRequest)
    if task.worker_type == "LESSON_PREPARATION":
        return isinstance(task.input, LessonRequest) and task.input.risk_context is not None
    return False


@dataclass(frozen=True)
class ClaimResult:
    """Atomic SQLite reservation claim outcome before Worker invocation."""

    status: ClaimStatus
    reservation: InternalDispatchReservation | None = None
    task: TaskSnapshot | None = None
    claim_kind: ClaimKind | None = None

    def __post_init__(self) -> None:
        if self.status == "CLAIMED":
            if (
                self.reservation is None
                or self.task is None
                or not _is_valid_trigger_task(self.task)
                or self.claim_kind not in ("PRIMARY", "MANUAL_RECOVERY")
            ):
                raise ValueError("Claimed result requires a reservation, trigger TaskSnapshot, and claim_kind")
        elif self.task is not None or self.claim_kind is not None:
            raise ValueError("Non-claimed result cannot carry a task snapshot or claim_kind")

    @property
    def claimed(self) -> bool:
        return self.status == "CLAIMED"


@dataclass(frozen=True)
class DispatchOutcome:
    """Local or orchestrator-backed outcome for a single assignment reservation dispatch."""

    status: DispatchStatus
    event_id: str | None = None
    dispatch_id: str | None = None
    task_id: str | None = None
    thread_id: str | None = None
    correlation_id: str | None = None
    claim_kind: ClaimKind | None = None
    worker_invoked: bool = False
    progress: ReviewProgress | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        ids = (self.event_id, self.dispatch_id, self.task_id, self.thread_id, self.correlation_id)
        if self.status == "DISPATCHED":
            if (
                any(not isinstance(value, str) or not value.strip() for value in ids)
                or not self.worker_invoked
                or self.progress is None
                or self.error_code is not None
                or self.claim_kind not in ("PRIMARY", "MANUAL_RECOVERY")
            ):
                raise ValueError("Dispatched outcome requires all identifiers, claim_kind, worker_invoked=True, and progress")
        elif self.status == "FAILED":
            if not isinstance(self.error_code, str) or not self.error_code.strip() or self.progress is not None:
                raise ValueError("Failed dispatch outcome requires a nonblank error_code and no progress")
        elif self.worker_invoked or self.progress is not None or self.error_code is not None or self.claim_kind is not None:
            raise ValueError("Non-dispatched outcome cannot claim worker invocation, progress, claim_kind, or error_code")


@runtime_checkable
class AssignmentDispatcher(Protocol):
    """D10-ready seam allowing AsyncOrchestrator to replace local dispatch without changing intake or callers."""

    async def dispatch_reservation(self, reservation: InternalDispatchReservation) -> DispatchOutcome:
        """Attempt to claim and dispatch a freshly granted B2 reservation."""
        ...

    async def recover_unstarted_reservation(
        self, *, event_id: str | None = None, dispatch_id: str | None = None,
    ) -> DispatchOutcome:
        """Explicitly recover and dispatch an unstarted B2 reservation by event_id or dispatch_id."""
        ...


@contextmanager
def open_dispatch_connection(db_path: DatabasePath) -> Iterator[sqlite3.Connection]:
    """Open an independent on-disk SQLite connection with foreign keys and busy timeout enabled."""
    with closing(sqlite3.connect(db_path, timeout=5.0, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        yield conn


def build_grading_graph_request(task: TaskSnapshot) -> GraphRequest:
    """Build a typed GraphRequest directly from the trusted grading TaskSnapshot without LLM routing."""
    if task.worker_type != "ASSIGNMENT_GRADING" or not isinstance(task.input, GradingRequest):
        raise TriggerError("INVALID_DISPATCH_RESERVATION")
    return GraphRequest(
        request_id=task.request_id,
        intent="GRADING",
        grading_requests=[task.input.model_copy(deep=True)],
    )


def build_trigger_graph_request(task: TaskSnapshot) -> GraphRequest:
    """Build a typed GraphRequest directly from a trusted grading or risk-lesson TaskSnapshot."""
    if task.worker_type == "ASSIGNMENT_GRADING":
        return build_grading_graph_request(task)
    if task.worker_type == "LESSON_PREPARATION" and isinstance(task.input, LessonRequest) and task.input.risk_context is not None:
        return GraphRequest(
            request_id=task.request_id,
            intent="LESSON_PREP",
            lesson_request=task.input.model_copy(deep=True),
        )
    raise TriggerError("INVALID_DISPATCH_RESERVATION")


def record_dispatch_outcome(
    conn: sqlite3.Connection,
    *,
    reservation: InternalDispatchReservation,
    status: Literal["DISPATCHED", "FAILED"],
    error_code: str | None = None,
    completed_at: str | None = None,
) -> None:
    """Persist immutable dispatch completion/failure state and audit inside an active write transaction."""
    if not conn.in_transaction:
        raise RuntimeError("Recording a dispatch outcome requires an active SQLite write transaction")
    if status not in ("DISPATCHED", "FAILED"):
        raise ValueError("Dispatch outcome status must be DISPATCHED or FAILED")
    if (status == "DISPATCHED") != (error_code is None):
        raise ValueError("error_code must be None for DISPATCHED and non-empty for FAILED")
    if error_code is not None and (not isinstance(error_code, str) or not error_code.strip()):
        raise ValueError("error_code must be a nonblank string")
    when = completed_at if completed_at is not None else datetime.now(UTC).isoformat()
    audit_kind = "DISPATCH_COMPLETED" if status == "DISPATCHED" else "DISPATCH_FAILED"
    conn.execute(
        """
        INSERT INTO trigger_dispatch_outcomes
          (event_id, dispatch_id, task_id, thread_id, correlation_id, status, error_code, completed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            reservation.event_id,
            reservation.dispatch_id,
            reservation.task_id,
            reservation.thread_id,
            reservation.correlation_id,
            status,
            error_code,
            when,
        ),
    )
    conn.execute(
        "INSERT INTO trigger_event_audit (event_id, kind, occurred_at) VALUES (?, ?, ?)",
        (reservation.event_id, audit_kind, when),
    )


def _unclaimed_outcome(claim: ClaimResult) -> DispatchOutcome:
    reservation = claim.reservation
    return DispatchOutcome(
        status=claim.status,
        event_id=reservation.event_id if reservation is not None else None,
        dispatch_id=reservation.dispatch_id if reservation is not None else None,
        task_id=reservation.task_id if reservation is not None else None,
        thread_id=reservation.thread_id if reservation is not None else None,
        correlation_id=reservation.correlation_id if reservation is not None else None,
        worker_invoked=False,
    )


def _safe_error_code(code: str | None) -> str:
    if (
        isinstance(code, str)
        and code
        and len(code) <= 64
        and code.isascii()
        and all(ch.isupper() or ch.isdigit() or ch == "_" for ch in code)
    ):
        return code
    return "DISPATCH_FAILED"


def _persist_outcome(
    db_path: DatabasePath,
    *,
    reservation: InternalDispatchReservation,
    status: Literal["DISPATCHED", "FAILED"],
    error_code: str | None = None,
) -> None:
    try:
        with open_dispatch_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                record_dispatch_outcome(conn, reservation=reservation, status=status, error_code=error_code)
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
    except sqlite3.Error:
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None


def _validated_reservation(reservation: InternalDispatchReservation) -> InternalDispatchReservation:
    if not isinstance(reservation, InternalDispatchReservation):
        raise TriggerError("INVALID_DISPATCH_RESERVATION")
    try:
        return InternalDispatchReservation.model_validate(reservation.model_dump())
    except ValidationError:
        raise TriggerError("INVALID_DISPATCH_RESERVATION") from None


def _load_trusted_task(conn: sqlite3.Connection, reservation: InternalDispatchReservation) -> tuple[bool, TaskSnapshot]:
    admitted = conn.execute(
        """
        SELECT task_json, started
        FROM admitted_completion_tasks
        WHERE task_id = ? AND thread_id = ? AND correlation_id = ?
        """,
        (reservation.task_id, reservation.thread_id, reservation.correlation_id),
    ).fetchone()
    if admitted is None:
        raise TriggerError("PERSISTENCE_UNAVAILABLE")
    try:
        task = TaskSnapshot.model_validate_json(admitted[0])
    except ValidationError:
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None
    if (
        task.task_id != reservation.task_id
        or task.request_id != reservation.event_id
        or not _is_valid_trigger_task(task)
    ):
        raise TriggerError("PERSISTENCE_UNAVAILABLE")
    return admitted[1] != 0, task


def claim_reservation(
    conn: sqlite3.Connection,
    reservation: InternalDispatchReservation,
    *,
    claim_kind: ClaimKind = "PRIMARY",
) -> ClaimResult:
    """Atomically claim a B2 reservation under BEGIN IMMEDIATE before Worker dispatch."""
    reservation = _validated_reservation(reservation)
    if claim_kind not in ("PRIMARY", "MANUAL_RECOVERY"):
        raise TriggerError("INVALID_DISPATCH_RESERVATION")

    owns_tx = not conn.in_transaction
    try:
        if owns_tx:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT event_id, dispatch_id, task_id, thread_id, correlation_id, owner_attempt_id
            FROM trigger_dispatch_reservations
            WHERE event_id = ?
            """,
            (reservation.event_id,),
        ).fetchone()
        if row is None:
            if owns_tx and conn.in_transaction:
                conn.rollback()
            return ClaimResult(status="NOT_FOUND", reservation=reservation)
        if tuple(row[:5]) != (
            reservation.event_id,
            reservation.dispatch_id,
            reservation.task_id,
            reservation.thread_id,
            reservation.correlation_id,
        ):
            raise TriggerError("INVALID_DISPATCH_RESERVATION")
        if claim_kind == "PRIMARY" and not compare_digest(
            reservation.owner_attempt_id.encode("utf-8"),
            row[5].encode("utf-8"),
        ):
            if owns_tx and conn.in_transaction:
                conn.rollback()
            return ClaimResult(status="OWNER_MISMATCH", reservation=reservation)

        already_claimed = conn.execute(
            "SELECT 1 FROM trigger_dispatch_claims WHERE event_id = ?",
            (reservation.event_id,),
        ).fetchone()
        already_started, task = _load_trusted_task(conn, reservation)
        already_completed = conn.execute(
            "SELECT 1 FROM application_task_results WHERE task_id = ?",
            (reservation.task_id,),
        ).fetchone()
        if already_claimed is not None or already_started or already_completed is not None:
            if owns_tx and conn.in_transaction:
                conn.rollback()
            return ClaimResult(status="ALREADY_CLAIMED", reservation=reservation)

        attempt_id = reservation.owner_attempt_id if claim_kind == "PRIMARY" else str(uuid4())
        when = datetime.now(UTC).isoformat()
        try:
            conn.execute(
                """
                INSERT INTO trigger_dispatch_claims
                  (event_id, dispatch_id, task_id, thread_id, correlation_id,
                   claim_kind, claimed_by_attempt_id, claimed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reservation.event_id,
                    reservation.dispatch_id,
                    reservation.task_id,
                    reservation.thread_id,
                    reservation.correlation_id,
                    claim_kind,
                    attempt_id,
                    when,
                ),
            )
        except sqlite3.IntegrityError:
            winner = conn.execute(
                "SELECT 1 FROM trigger_dispatch_claims WHERE event_id = ?",
                (reservation.event_id,),
            ).fetchone()
            if owns_tx and conn.in_transaction:
                conn.rollback()
            if winner is not None:
                return ClaimResult(status="ALREADY_CLAIMED", reservation=reservation)
            raise TriggerError("PERSISTENCE_UNAVAILABLE") from None

        audit_kind = "DISPATCH_CLAIMED" if claim_kind == "PRIMARY" else "MANUAL_RECOVERY_CLAIMED"
        conn.execute(
            "INSERT INTO trigger_event_audit (event_id, kind, occurred_at) VALUES (?, ?, ?)",
            (reservation.event_id, audit_kind, when),
        )
        if owns_tx:
            conn.commit()
        return ClaimResult(status="CLAIMED", reservation=reservation, task=task, claim_kind=claim_kind)
    except TriggerError:
        if owns_tx and conn.in_transaction:
            conn.rollback()
        raise
    except sqlite3.Error:
        if owns_tx and conn.in_transaction:
            conn.rollback()
        raise TriggerError("PERSISTENCE_UNAVAILABLE") from None


class LocalAssignmentDispatcher:
    """Application-owned local dispatcher bridging B2 reservations into Gate A ReviewWorkflow."""

    def __init__(self, workflow: ReviewWorkflow, *, db_path: DatabasePath | None = None):
        ledger_path = Path(workflow.completion.approvals.db_path)
        resolved = Path(db_path) if db_path is not None else ledger_path
        if resolved.resolve() != ledger_path.resolve():
            raise ValueError("Dispatcher db_path must match the workflow approval business ledger")
        self.workflow = workflow
        self.db_path = resolved

    async def _execute_claimed(self, claim: ClaimResult) -> DispatchOutcome:
        assert claim.claimed and claim.reservation is not None and claim.task is not None and claim.claim_kind is not None
        reservation = claim.reservation
        graph_request = build_trigger_graph_request(claim.task)

        try:
            progress = await self.workflow.start(graph_request, thread_id=reservation.thread_id)
        except asyncio.CancelledError:
            raise
        except (ApprovalServiceError, TriggerError) as error:
            error_code = _safe_error_code(error.code)
            _persist_outcome(self.db_path, reservation=reservation, status="FAILED", error_code=error_code)
            return DispatchOutcome(
                status="FAILED",
                event_id=reservation.event_id,
                dispatch_id=reservation.dispatch_id,
                task_id=reservation.task_id,
                thread_id=reservation.thread_id,
                correlation_id=reservation.correlation_id,
                claim_kind=claim.claim_kind,
                worker_invoked=True,
                progress=None,
                error_code=error_code,
            )
        except Exception:
            _persist_outcome(self.db_path, reservation=reservation, status="FAILED", error_code="DISPATCH_FAILED")
            return DispatchOutcome(
                status="FAILED",
                event_id=reservation.event_id,
                dispatch_id=reservation.dispatch_id,
                task_id=reservation.task_id,
                thread_id=reservation.thread_id,
                correlation_id=reservation.correlation_id,
                claim_kind=claim.claim_kind,
                worker_invoked=True,
                progress=None,
                error_code="DISPATCH_FAILED",
            )

        failed = [item for item in progress.outcomes if item.status != "SUCCEEDED"]
        if not progress.outcomes or failed:
            raw_code = failed[0].error.code if failed and failed[0].error is not None else None
            error_code = _safe_error_code(raw_code)
            _persist_outcome(self.db_path, reservation=reservation, status="FAILED", error_code=error_code)
            return DispatchOutcome(
                status="FAILED",
                event_id=reservation.event_id,
                dispatch_id=reservation.dispatch_id,
                task_id=reservation.task_id,
                thread_id=reservation.thread_id,
                correlation_id=reservation.correlation_id,
                claim_kind=claim.claim_kind,
                worker_invoked=True,
                progress=None,
                error_code=error_code,
            )

        _persist_outcome(self.db_path, reservation=reservation, status="DISPATCHED")
        return DispatchOutcome(
            status="DISPATCHED",
            event_id=reservation.event_id,
            dispatch_id=reservation.dispatch_id,
            task_id=reservation.task_id,
            thread_id=reservation.thread_id,
            correlation_id=reservation.correlation_id,
            claim_kind=claim.claim_kind,
            worker_invoked=True,
            progress=progress,
            error_code=None,
        )

    async def dispatch_reservation(self, reservation: InternalDispatchReservation) -> DispatchOutcome:
        """Atomically claim and dispatch a granted B2 reservation without holding locks across Worker execution."""
        reservation = _validated_reservation(reservation)
        try:
            with open_dispatch_connection(self.db_path) as conn:
                claim = claim_reservation(conn, reservation, claim_kind="PRIMARY")
        except sqlite3.Error:
            raise TriggerError("PERSISTENCE_UNAVAILABLE") from None
        if not claim.claimed:
            return _unclaimed_outcome(claim)
        return await self._execute_claimed(claim)

    async def recover_unstarted_reservation(
        self, *, event_id: str | None = None, dispatch_id: str | None = None,
    ) -> DispatchOutcome:
        """Explicitly recover and dispatch an unstarted B2 reservation by event_id or dispatch_id."""
        if (event_id is None) == (dispatch_id is None):
            raise TriggerError("INVALID_DISPATCH_RESERVATION")
        column = "event_id" if event_id is not None else "dispatch_id"
        lookup = event_id if event_id is not None else dispatch_id
        try:
            lookup = _IDENTIFIER.validate_python(lookup, strict=True)
        except ValidationError:
            raise TriggerError("INVALID_DISPATCH_RESERVATION") from None

        try:
            with open_dispatch_connection(self.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        f"""
                        SELECT event_id, dispatch_id, task_id, thread_id, correlation_id, owner_attempt_id
                        FROM trigger_dispatch_reservations
                        WHERE {column} = ?
                        """,
                        (lookup,),
                    ).fetchone()
                    if row is None:
                        conn.rollback()
                        return DispatchOutcome(
                            status="NOT_FOUND",
                            event_id=event_id,
                            dispatch_id=dispatch_id,
                            worker_invoked=False,
                        )
                    reservation = InternalDispatchReservation(
                        event_id=row[0],
                        dispatch_id=row[1],
                        task_id=row[2],
                        thread_id=row[3],
                        correlation_id=row[4],
                        owner_attempt_id=row[5],
                    )
                    claim = claim_reservation(conn, reservation, claim_kind="MANUAL_RECOVERY")
                    if claim.claimed:
                        conn.commit()
                    elif conn.in_transaction:
                        conn.rollback()
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
        except sqlite3.Error:
            raise TriggerError("PERSISTENCE_UNAVAILABLE") from None

        if not claim.claimed:
            return _unclaimed_outcome(claim)
        return await self._execute_claimed(claim)


class OrchestratorTriggerDispatcher:
    """Orchestrator-backed Trigger dispatcher uniting intake, capacity admission, and Worker scheduling."""

    def __init__(
        self,
        orchestrator: AsyncOrchestrator,
        workflow: ReviewWorkflow,
        *,
        db_path: DatabasePath | None = None,
    ) -> None:
        ledger_path = Path(workflow.completion.approvals.db_path)
        resolved = Path(db_path) if db_path is not None else ledger_path
        if resolved.resolve() != ledger_path.resolve():
            raise ValueError("Dispatcher db_path must match the workflow approval business ledger")
        if str(orchestrator.db_path) != ":memory:" and Path(orchestrator.db_path).resolve() != resolved.resolve():
            raise ValueError("Dispatcher db_path must match the AsyncOrchestrator database")
        self.orchestrator = orchestrator
        self.workflow = workflow
        self.db_path = resolved
        self._pending_dispatches: set[asyncio.Task[DispatchOutcome]] = set()

    def _done(self, task: asyncio.Task[DispatchOutcome]) -> None:
        self._pending_dispatches.discard(task)
        if not task.cancelled():
            task.exception()

    def _track_outcome(self, coro) -> asyncio.Task[DispatchOutcome]:
        task: asyncio.Task[DispatchOutcome] = asyncio.create_task(coro)
        self._pending_dispatches.add(task)
        task.add_done_callback(self._done)
        return task

    async def wait_idle(self) -> None:
        while self._pending_dispatches:
            pending = tuple(self._pending_dispatches)
            await asyncio.gather(*pending, return_exceptions=True)

    def _build_spec(self, task: TaskSnapshot, reservation: InternalDispatchReservation) -> TaskSpec:
        decision = classify_request(build_trigger_graph_request(task))
        if decision.intent not in ("GRADING", "LESSON_PREP"):
            raise TriggerError("INVALID_TASK_SPEC")
        return TaskSpec(
            task_id=reservation.task_id,
            correlation_id=reservation.correlation_id,
            origin_type="TRIGGER",
            origin_id=reservation.event_id,
            worker_type=task.worker_type,
            input=task.input,
            timeout_seconds=self.orchestrator.config.default_worker_timeout_seconds,
            request_id=reservation.event_id,
            position=task.position,
        )

    async def _finalize_task(
        self,
        task_future: asyncio.Future[ScheduledTaskRecord],
        reservation: InternalDispatchReservation,
        claim_kind: ClaimKind,
    ) -> DispatchOutcome:
        try:
            record = await asyncio.shield(task_future)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            code = _safe_error_code(getattr(error, "code", None))
            await self._safe_persist_failure(reservation, code)
            return self._failed_outcome(reservation, claim_kind, code, worker_invoked=True)

        if record.status == "SUCCEEDED":
            try:
                progress = await self.workflow.initialize_review_checkpoint(reservation.thread_id)
            except (ApprovalServiceError, TriggerError) as error:
                code = _safe_error_code(error.code)
                await self._safe_persist_failure(reservation, code)
                return self._failed_outcome(reservation, claim_kind, code, worker_invoked=True)
            except Exception:
                await self._safe_persist_failure(reservation, "DISPATCH_FAILED")
                return self._failed_outcome(reservation, claim_kind, "DISPATCH_FAILED", worker_invoked=True)
            await asyncio.to_thread(_persist_outcome, self.db_path, reservation=reservation, status="DISPATCHED")
            return DispatchOutcome(
                status="DISPATCHED",
                event_id=reservation.event_id,
                dispatch_id=reservation.dispatch_id,
                task_id=reservation.task_id,
                thread_id=reservation.thread_id,
                correlation_id=reservation.correlation_id,
                claim_kind=claim_kind,
                worker_invoked=True,
                progress=progress,
                error_code=None,
            )

        error_code = _safe_error_code(record.error.code if record.error is not None else None)
        await self._safe_persist_failure(reservation, error_code)
        return self._failed_outcome(
            reservation, claim_kind, error_code, worker_invoked=record.started_at is not None,
        )

    async def _safe_persist_failure(self, reservation: InternalDispatchReservation, error_code: str) -> None:
        try:
            await asyncio.to_thread(
                _persist_outcome, self.db_path, reservation=reservation, status="FAILED", error_code=error_code,
            )
        except TriggerError:
            pass

    @staticmethod
    def _failed_outcome(
        reservation: InternalDispatchReservation,
        claim_kind: ClaimKind,
        error_code: str,
        *,
        worker_invoked: bool,
    ) -> DispatchOutcome:
        return DispatchOutcome(
            status="FAILED",
            event_id=reservation.event_id,
            dispatch_id=reservation.dispatch_id,
            task_id=reservation.task_id,
            thread_id=reservation.thread_id,
            correlation_id=reservation.correlation_id,
            claim_kind=claim_kind,
            worker_invoked=worker_invoked,
            progress=None,
            error_code=error_code,
        )

    async def admit_and_dispatch_event(
        self,
        intake,
        event: TriggerEvent | RiskTriggerEvent,
        *,
        include_risk_summary: bool = False,
    ) -> tuple[CanonicalEventReceipt, RiskCaseSummary | None, bool, asyncio.Task[DispatchOutcome] | None]:
        """Atomically record intake + claim + QUEUED task without phantom rows on QUEUE_FULL."""

        def writer(conn: sqlite3.Connection, *, is_open: bool, has_capacity: bool):
            try:
                (receipt, grant), summary = intake.accept_in_transaction(
                    conn, event, include_risk_summary=include_risk_summary,
                )
            except (ApprovalServiceError, ValueError):
                raise TriggerError("PERSISTENCE_UNAVAILABLE") from None
            if grant is None:
                return (receipt, summary, None), None, None, None
            if not is_open:
                raise TriggerError("SCHEDULER_UNAVAILABLE")
            if not has_capacity:
                raise TriggerError("QUEUE_FULL")
            claim = claim_reservation(conn, grant, claim_kind="PRIMARY")
            if not claim.claimed or claim.task is None:
                raise TriggerError("PERSISTENCE_UNAVAILABLE")
            spec = self._build_spec(claim.task, grant)
            ctx = CompletionContext(thread_id=grant.thread_id, correlation_id=grant.correlation_id)
            return (receipt, summary, grant), spec, ctx, None

        try:
            (receipt, summary, grant), task_future = await self.orchestrator.admit_custom(writer)
        except SchedulerError as error:
            raise TriggerError(error.code, outcome_unknown=error.outcome_unknown) from None

        if grant is None or task_future is None:
            return receipt, summary, False, None
        outcome_task = self._track_outcome(self._finalize_task(task_future, grant, "PRIMARY"))
        return receipt, summary, True, outcome_task

    async def _claim_and_schedule(
        self,
        *,
        column: str,
        lookup: str,
        claim_kind: ClaimKind,
        expected: InternalDispatchReservation | None = None,
        event_id: str | None = None,
        dispatch_id: str | None = None,
    ) -> DispatchOutcome:
        def writer(conn: sqlite3.Connection, *, is_open: bool, has_capacity: bool):
            row = conn.execute(
                f"""
                SELECT event_id, dispatch_id, task_id, thread_id, correlation_id, owner_attempt_id
                FROM trigger_dispatch_reservations
                WHERE {column} = ?
                """,
                (lookup,),
            ).fetchone()
            if row is None:
                if expected is not None:
                    return (_unclaimed_outcome(ClaimResult(status="NOT_FOUND", reservation=expected)), None), None, None, None
                return (
                    DispatchOutcome(
                        status="NOT_FOUND", event_id=event_id, dispatch_id=dispatch_id, worker_invoked=False,
                    ),
                    None,
                ), None, None, None
            reservation = InternalDispatchReservation(
                event_id=row[0],
                dispatch_id=row[1],
                task_id=row[2],
                thread_id=row[3],
                correlation_id=row[4],
                owner_attempt_id=row[5],
            )
            if expected is not None:
                if (
                    reservation.event_id,
                    reservation.dispatch_id,
                    reservation.task_id,
                    reservation.thread_id,
                    reservation.correlation_id,
                ) != (
                    expected.event_id,
                    expected.dispatch_id,
                    expected.task_id,
                    expected.thread_id,
                    expected.correlation_id,
                ):
                    raise TriggerError("INVALID_DISPATCH_RESERVATION")
                if not compare_digest(expected.owner_attempt_id.encode("utf-8"), reservation.owner_attempt_id.encode("utf-8")):
                    return (_unclaimed_outcome(ClaimResult(status="OWNER_MISMATCH", reservation=expected)), None), None, None, None

            already_claimed = conn.execute(
                "SELECT 1 FROM trigger_dispatch_claims WHERE event_id = ?",
                (reservation.event_id,),
            ).fetchone()
            already_started, _ = _load_trusted_task(conn, reservation)
            already_completed = conn.execute(
                "SELECT 1 FROM application_task_results WHERE task_id = ?",
                (reservation.task_id,),
            ).fetchone()
            if already_claimed is not None or already_started or already_completed is not None:
                return (
                    _unclaimed_outcome(ClaimResult(status="ALREADY_CLAIMED", reservation=expected or reservation)),
                    None,
                ), None, None, None
            if not is_open:
                raise TriggerError("SCHEDULER_UNAVAILABLE")
            if not has_capacity:
                raise TriggerError("QUEUE_FULL")
            claim = claim_reservation(conn, expected or reservation, claim_kind=claim_kind)
            if not claim.claimed or claim.task is None:
                return (_unclaimed_outcome(claim), None), None, None, None
            spec = self._build_spec(claim.task, reservation)
            ctx = CompletionContext(thread_id=reservation.thread_id, correlation_id=reservation.correlation_id)
            return (claim, reservation), spec, ctx, None

        try:
            (claim_or_outcome, grant), task_future = await self.orchestrator.admit_custom(writer)
        except SchedulerError as error:
            raise TriggerError(error.code, outcome_unknown=error.outcome_unknown) from None

        if isinstance(claim_or_outcome, DispatchOutcome):
            return claim_or_outcome
        if not claim_or_outcome.claimed or grant is None or task_future is None:
            return _unclaimed_outcome(claim_or_outcome)
        outcome_task = self._track_outcome(self._finalize_task(task_future, grant, claim_kind))
        return await asyncio.shield(outcome_task)

    async def dispatch_reservation(self, reservation: InternalDispatchReservation) -> DispatchOutcome:
        """Atomically claim and admit a granted B2/C reservation into AsyncOrchestrator."""
        reservation = _validated_reservation(reservation)
        return await self._claim_and_schedule(
            column="event_id",
            lookup=reservation.event_id,
            claim_kind="PRIMARY",
            expected=reservation,
        )

    async def recover_unstarted_reservation(
        self, *, event_id: str | None = None, dispatch_id: str | None = None,
    ) -> DispatchOutcome:
        """Explicitly recover and schedule an unstarted B2/C reservation through AsyncOrchestrator."""
        if (event_id is None) == (dispatch_id is None):
            raise TriggerError("INVALID_DISPATCH_RESERVATION")
        column = "event_id" if event_id is not None else "dispatch_id"
        lookup = event_id if event_id is not None else dispatch_id
        try:
            lookup = _IDENTIFIER.validate_python(lookup, strict=True)
        except ValidationError:
            raise TriggerError("INVALID_DISPATCH_RESERVATION") from None
        return await self._claim_and_schedule(
            column=column,
            lookup=lookup,
            claim_kind="MANUAL_RECOVERY",
            event_id=event_id,
            dispatch_id=dispatch_id,
        )
