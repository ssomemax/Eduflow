"""Single-owner in-process AsyncOrchestrator with durable SQLite state and bounded concurrency."""
import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
from time import monotonic
from typing import Any

import httpx
from pydantic import ValidationError

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.api.schemas import ChatResponse
from eduflow.approval.errors import ApprovalServiceError
from eduflow.storage.sqlite_store import DatabasePath, initialize_database
from eduflow.workers import grading, lesson_preparation, qa
from eduflow.workers.evidence_gate import EvidenceAuthority, EvidenceAuthorityError, check_evidence, count_met, validate_risk_context
from eduflow.workers.lesson_preparation import _build_citation_catalog
from eduflow.workers.specialist_schemas import (
    GradingOutcome,
    GradingRequest,
    LessonRequest,
    LessonResult,
)

from .budget import MODEL_CALL_TIMEOUT_SECONDS, WORKER_DEADLINE_MONOTONIC
from .completion import CompletionService
from .scheduler_errors import SchedulerError
from .scheduler_schemas import (
    TERMINAL_TASK_STATUSES,
    ScheduledTaskRecord,
    SchedulerConfig,
    TaskAdmission,
    TaskAuditEvent,
    TaskSpec,
    TaskStatus,
)
from .schemas import SafeGraphError, TaskSnapshot, WorkerResult

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


_IN_PROCESS_OWNERS: set[str] = set()
_IN_PROCESS_GUARD = threading.Lock()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _safe_task_error(code: str, message: str) -> SafeGraphError:
    return SafeGraphError(code=code, message=message)


def _grading_identity(spec: TaskSpec) -> dict[str, Any]:
    if spec.worker_type == "ASSIGNMENT_GRADING" and isinstance(spec.input, GradingRequest):
        return {
            "assignment_id": spec.input.assignment_id,
            "submission_id": spec.input.submission_id,
            "submission_revision": spec.input.submission_revision,
        }
    return {}


def _is_memory_db(db_path: DatabasePath) -> bool:
    text = str(db_path)
    return text == ":memory:" or text.startswith("file::memory:")


class _OwnerLock:
    """Exclusive single-owner lock across both in-process instances and OS processes."""

    def __init__(self, db_path: DatabasePath) -> None:
        self._db_path = db_path
        self._is_memory = _is_memory_db(db_path)
        self._key = str(db_path) if self._is_memory else str(Path(db_path).resolve())
        self._lock_path = None if self._is_memory else Path(f"{self._key}.scheduler.lock")
        self._fd: int | None = None
        self._held = False

    def acquire(self) -> None:
        if self._held:
            return
        with _IN_PROCESS_GUARD:
            if not self._is_memory and self._key in _IN_PROCESS_OWNERS:
                raise SchedulerError("SCHEDULER_UNAVAILABLE")
            fd: int | None = None
            try:
                if not self._is_memory and self._lock_path is not None:
                    self._lock_path.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"1")
                    os.lseek(fd, 0, os.SEEK_SET)
                    if sys.platform == "win32":
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._fd = fd
                if not self._is_memory:
                    _IN_PROCESS_OWNERS.add(self._key)
                self._held = True
            except OSError:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                raise SchedulerError("SCHEDULER_UNAVAILABLE") from None

    def release(self) -> None:
        if not self._held:
            return
        with _IN_PROCESS_GUARD:
            try:
                if self._fd is not None:
                    try:
                        os.lseek(self._fd, 0, os.SEEK_SET)
                        if sys.platform == "win32":
                            msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                        else:
                            fcntl.flock(self._fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                    try:
                        os.close(self._fd)
                    except OSError:
                        pass
                    self._fd = None
                if self._lock_path is not None:
                    try:
                        self._lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            finally:
                if not self._is_memory:
                    _IN_PROCESS_OWNERS.discard(self._key)
                self._held = False


@dataclass(frozen=True)
class CompletionContext:
    """Trusted Gate A completion binding for atomic terminal persistence."""

    thread_id: str
    correlation_id: str


@dataclass
class _QueuedEntry:
    spec: TaskSpec
    completion_context: CompletionContext | None
    done_future: asyncio.Future[ScheduledTaskRecord]
    post_complete: Callable[[ScheduledTaskRecord], Awaitable[None]] | None = None


def _row_to_task_record(row: sqlite3.Row) -> ScheduledTaskRecord:
    error = None
    if row["error_code"] is not None:
        error = SafeGraphError(code=row["error_code"], message=row["error_message"])
    result = WorkerResult.model_validate_json(row["result_json"]) if row["result_json"] is not None else None
    return ScheduledTaskRecord(
        task_id=row["task_id"],
        correlation_id=row["correlation_id"],
        origin_type=row["origin_type"],
        origin_id=row["origin_id"],
        worker_type=row["worker_type"],
        timeout_seconds=float(row["timeout_seconds"]),
        timeout_unit="seconds",
        status=row["status"],
        created_at=datetime.fromisoformat(row["created_at"]),
        started_at=datetime.fromisoformat(row["started_at"]) if row["started_at"] is not None else None,
        completed_at=datetime.fromisoformat(row["completed_at"]) if row["completed_at"] is not None else None,
        error=error,
        result=result,
    )


def _row_to_audit_event(row: sqlite3.Row) -> TaskAuditEvent:
    return TaskAuditEvent(
        audit_id=row["audit_id"],
        task_id=row["task_id"],
        correlation_id=row["correlation_id"],
        from_status=row["from_status"],
        to_status=row["to_status"],
        error_code=row["error_code"],
        occurred_at=datetime.fromisoformat(row["occurred_at"]),
    )


class AsyncOrchestrator:
    """Process-owned async Worker scheduler backed by single-owner SQLite durability."""

    def __init__(
        self,
        db_path: DatabasePath,
        *,
        config: SchedulerConfig | None = None,
        completion: CompletionService | None = None,
        retrieve=None,
        evidence_authority: EvidenceAuthority | None = None,
        lazy_start: bool = False,
        qa_runner=None,
        grading_runner=None,
        lesson_runner=None,
    ) -> None:
        if completion is not None and not _is_memory_db(db_path):
            if Path(completion.approvals.db_path).resolve() != Path(db_path).resolve():
                raise ValueError("AsyncOrchestrator and CompletionService must share the same SQLite database")
        if completion is not None and evidence_authority is not None:
            if evidence_authority is not completion.evidence_authority:
                raise ValueError("AsyncOrchestrator and CompletionService must share the same EvidenceAuthority")
        self.db_path = db_path
        self.config = config if config is not None else SchedulerConfig()
        self.completion = completion
        self.retrieve = retrieve
        self.evidence_authority = (
            completion.evidence_authority if completion is not None and evidence_authority is None else evidence_authority
        )
        self._lazy_start = lazy_start
        self._qa_runner = qa_runner
        self._grading_runner = grading_runner
        self._lesson_runner = lesson_runner

        self._owner_lock = _OwnerLock(db_path)
        self._lifecycle_lock = asyncio.Lock()
        self._admission_lock = asyncio.Lock()
        self._state: str = "CREATED"  # CREATED -> OPEN -> CLOSING -> CLOSED
        self._pending_reservations = 0
        self._queue: deque[_QueuedEntry] = deque()
        self._active_count = 0
        self._peak_active = 0
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._completion_futures: dict[str, asyncio.Future[ScheduledTaskRecord]] = {}
        self._post_complete_tasks: set[asyncio.Task[None]] = set()
        self._shutdown_grace_expired = asyncio.Event()

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_open(self) -> bool:
        return self._state == "OPEN"

    @property
    def active_count(self) -> int:
        return self._active_count

    @property
    def peak_active(self) -> int:
        return self._peak_active

    @property
    def queued_count(self) -> int:
        return len(self._queue) + self._pending_reservations

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @staticmethod
    def _commit_admission(conn: sqlite3.Connection) -> None:
        """Explicit commit seam for lost-acknowledgement fault injection."""
        conn.commit()

    def _reconcile_orphans_sync(self) -> int:
        initialize_database(self.db_path)
        now = _now_iso()
        reconciled = 0
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    """
                    SELECT task_id, correlation_id, origin_type, origin_id, worker_type, input_json, status
                    FROM tasks
                    WHERE status IN ('QUEUED', 'RUNNING')
                    ORDER BY created_at, task_id
                    """
                ).fetchall()
                for row in rows:
                    task_id = row["task_id"]
                    correlation_id = row["correlation_id"]
                    worker_type = row["worker_type"]
                    old_status = row["status"]
                    admitted = conn.execute(
                        "SELECT thread_id, correlation_id, task_json, started FROM admitted_completion_tasks WHERE task_id = ?",
                        (task_id,),
                    ).fetchone()
                    request_id = (
                        TaskSnapshot.model_validate_json(admitted["task_json"]).request_id
                        if admitted is not None
                        else row["origin_id"]
                    )
                    identity = {}
                    if worker_type == "ASSIGNMENT_GRADING":
                        payload = json.loads(row["input_json"])
                        identity = {
                            "assignment_id": payload["assignment_id"],
                            "submission_id": payload["submission_id"],
                            "submission_revision": payload["submission_revision"],
                        }
                    error = _safe_task_error(
                        "PROCESS_INTERRUPTED",
                        "Task was interrupted by a process restart",
                    )
                    worker_result = WorkerResult(
                        request_id=request_id,
                        task_id=task_id,
                        worker_type=worker_type,
                        status="FAILED",
                        error=error,
                        **identity,
                    )
                    cursor = conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'FAILED',
                            completed_at = ?,
                            result_json = ?,
                            error_code = 'PROCESS_INTERRUPTED',
                            error_message = ?
                        WHERE task_id = ? AND status = ?
                        """,
                        (now, worker_result.model_dump_json(), error.message, task_id, old_status),
                    )
                    if cursor.rowcount != 1:
                        raise SchedulerError("INVALID_TASK_TRANSITION")
                    conn.execute(
                        """
                        INSERT INTO task_audit_events
                          (task_id, correlation_id, from_status, to_status, error_code, occurred_at)
                        VALUES (?, ?, ?, 'FAILED', 'PROCESS_INTERRUPTED', ?)
                        """,
                        (task_id, correlation_id, old_status, now),
                    )
                    if admitted is not None and self.completion is not None:
                        existing_result = conn.execute(
                            "SELECT 1 FROM application_task_results WHERE task_id = ?",
                            (task_id,),
                        ).fetchone()
                        if existing_result is None:
                            if admitted["started"] == 0:
                                conn.execute(
                                    "UPDATE admitted_completion_tasks SET started = 1 WHERE task_id = ? AND started = 0",
                                    (task_id,),
                                )
                            self.completion.complete_in_transaction(
                                conn,
                                worker_result,
                                thread_id=admitted["thread_id"],
                                correlation_id=admitted["correlation_id"],
                            )
                    claim = conn.execute(
                        """
                        SELECT event_id, dispatch_id, task_id, thread_id, correlation_id
                        FROM trigger_dispatch_claims
                        WHERE task_id = ?
                        """,
                        (task_id,),
                    ).fetchone()
                    if claim is not None:
                        existing_outcome = conn.execute(
                            "SELECT 1 FROM trigger_dispatch_outcomes WHERE task_id = ?",
                            (task_id,),
                        ).fetchone()
                        if existing_outcome is None:
                            conn.execute(
                                """
                                INSERT INTO trigger_dispatch_outcomes
                                  (event_id, dispatch_id, task_id, thread_id, correlation_id, status, error_code, completed_at)
                                VALUES (?, ?, ?, ?, ?, 'FAILED', 'PROCESS_INTERRUPTED', ?)
                                """,
                                (
                                    claim["event_id"],
                                    claim["dispatch_id"],
                                    claim["task_id"],
                                    claim["thread_id"],
                                    claim["correlation_id"],
                                    now,
                                ),
                            )
                            conn.execute(
                                "INSERT INTO trigger_event_audit (event_id, kind, occurred_at) VALUES (?, 'DISPATCH_FAILED', ?)",
                                (claim["event_id"], now),
                            )
                    reconciled += 1
                conn.commit()
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
        return reconciled

    async def start(self) -> int:
        """Acquire single-owner lock, initialize schema, and reconcile prior-process orphans before intake."""
        async with self._lifecycle_lock:
            if self._state == "OPEN":
                return 0
            if self._state != "CREATED":
                raise SchedulerError("SCHEDULER_UNAVAILABLE")
            self._owner_lock.acquire()
            try:
                reconciled = await asyncio.to_thread(self._reconcile_orphans_sync)
            except SchedulerError:
                self._owner_lock.release()
                raise
            except (sqlite3.Error, ApprovalServiceError, OSError, ValueError):
                self._owner_lock.release()
                raise SchedulerError("PERSISTENCE_UNAVAILABLE") from None
            self._shutdown_grace_expired.clear()
            self._state = "OPEN"
            return reconciled

    async def _ensure_started(self) -> None:
        if self._state == "CREATED" and self._lazy_start:
            await self.start()

    @staticmethod
    def _insert_queued_in_tx(conn: sqlite3.Connection, spec: TaskSpec, created_at: str) -> None:
        conn.execute(
            """
            INSERT INTO tasks
              (task_id, correlation_id, origin_type, origin_id, worker_type, input_json,
               timeout_seconds, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'QUEUED', ?)
            """,
            (
                spec.task_id,
                spec.correlation_id,
                spec.origin_type,
                spec.origin_id,
                spec.worker_type,
                spec.canonical_input_json(),
                float(spec.timeout_seconds),
                created_at,
            ),
        )
        conn.execute(
            """
            INSERT INTO task_audit_events
              (task_id, correlation_id, from_status, to_status, error_code, occurred_at)
            VALUES (?, ?, NULL, 'QUEUED', NULL, ?)
            """,
            (spec.task_id, spec.correlation_id, created_at),
        )

    def _lookup_origin_sync(self, origin_type: str, origin_id: str) -> sqlite3.Row | None:
        with closing(self._connect()) as conn:
            return conn.execute(
                "SELECT * FROM tasks WHERE origin_type = ? AND origin_id = ?",
                (origin_type, origin_id),
            ).fetchone()

    def _matches_existing_origin(self, row: sqlite3.Row, spec: TaskSpec) -> bool:
        return (
            row["worker_type"] == spec.worker_type
            and row["input_json"] == spec.canonical_input_json()
            and float(row["timeout_seconds"]) == float(spec.timeout_seconds)
        )

    def _admit_standard_sync(self, spec: TaskSpec) -> tuple[str, TaskAdmission]:
        created_at = spec.created_at.isoformat() if spec.created_at is not None else _now_iso()
        commit_attempted = False
        try:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM tasks WHERE origin_type = ? AND origin_id = ?",
                    (spec.origin_type, spec.origin_id),
                ).fetchone()
                if existing is not None:
                    if not self._matches_existing_origin(existing, spec):
                        raise SchedulerError("IDEMPOTENCY_CONFLICT")
                    conn.rollback()
                    return (
                        "REPLAY",
                        TaskAdmission(
                            task_id=existing["task_id"],
                            correlation_id=existing["correlation_id"],
                            origin_type=existing["origin_type"],
                            origin_id=existing["origin_id"],
                            status=existing["status"],
                            replayed=True,
                        ),
                    )
                self._insert_queued_in_tx(conn, spec, created_at)
                commit_attempted = True
                self._commit_admission(conn)
                return (
                    "ADMITTED",
                    TaskAdmission(
                        task_id=spec.task_id,
                        correlation_id=spec.correlation_id,
                        origin_type=spec.origin_type,
                        origin_id=spec.origin_id,
                        status="QUEUED",
                        replayed=False,
                    ),
                )
        except sqlite3.Error:
            if not commit_attempted:
                raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=False) from None
            try:
                existing = self._lookup_origin_sync(spec.origin_type, spec.origin_id)
            except sqlite3.Error:
                raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=True) from None
            if existing is None:
                raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=False) from None
            if not self._matches_existing_origin(existing, spec):
                raise SchedulerError("IDEMPOTENCY_CONFLICT") from None
            return (
                "ADMITTED",
                TaskAdmission(
                    task_id=existing["task_id"],
                    correlation_id=existing["correlation_id"],
                    origin_type=existing["origin_type"],
                    origin_id=existing["origin_id"],
                    status=existing["status"],
                    replayed=False,
                ),
            )

    def _enqueue_and_pump(
        self,
        spec: TaskSpec,
        *,
        completion_context: CompletionContext | None,
        post_complete: Callable[[ScheduledTaskRecord], Awaitable[None]] | None,
    ) -> asyncio.Future[ScheduledTaskRecord]:
        loop = asyncio.get_running_loop()
        done_future: asyncio.Future[ScheduledTaskRecord] = loop.create_future()
        entry = _QueuedEntry(
            spec=spec,
            completion_context=completion_context,
            done_future=done_future,
            post_complete=post_complete,
        )
        self._queue.append(entry)
        self._completion_futures[spec.task_id] = done_future
        self._pump_dispatcher()
        return done_future

    def _pump_dispatcher(self) -> None:
        while self._state == "OPEN" and self._active_count < self.config.max_active and self._queue:
            entry = self._queue.popleft()
            self._active_count += 1
            if self._active_count > self._peak_active:
                self._peak_active = self._active_count
            task = asyncio.create_task(self._execute_entry(entry))
            self._active_tasks[entry.spec.task_id] = task

    async def submit(
        self,
        spec: TaskSpec | dict,
        *,
        completion_context: CompletionContext | None = None,
        post_complete: Callable[[ScheduledTaskRecord], Awaitable[None]] | None = None,
    ) -> TaskAdmission:
        """Validate, deduplicate, reserve capacity, persist QUEUED + audit, and publish into queue."""
        try:
            validated = spec if isinstance(spec, TaskSpec) else TaskSpec.model_validate(spec)
        except ValidationError:
            raise SchedulerError("INVALID_TASK_SPEC") from None

        await self._ensure_started()
        async with self._admission_lock:
            try:
                existing = await asyncio.to_thread(
                    self._lookup_origin_sync, validated.origin_type, validated.origin_id,
                )
            except sqlite3.Error:
                raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=False) from None
            if existing is not None:
                if not self._matches_existing_origin(existing, validated):
                    raise SchedulerError("IDEMPOTENCY_CONFLICT")
                return TaskAdmission(
                    task_id=existing["task_id"],
                    correlation_id=existing["correlation_id"],
                    origin_type=existing["origin_type"],
                    origin_id=existing["origin_id"],
                    status=existing["status"],
                    replayed=True,
                )
            if self._state != "OPEN":
                raise SchedulerError("SCHEDULER_UNAVAILABLE")
            if self._pending_reservations + len(self._queue) >= self.config.max_queued:
                raise SchedulerError("QUEUE_FULL")

            self._pending_reservations += 1
            try:
                outcome, admission = await asyncio.to_thread(self._admit_standard_sync, validated)
            except SchedulerError as error:
                self._pending_reservations -= 1
                if error.outcome_unknown:
                    self._state = "CLOSED"
                raise
            except Exception:
                self._pending_reservations -= 1
                raise

            self._pending_reservations -= 1
            if outcome == "ADMITTED":
                # Publish into the reserved queue position synchronously without yielding.
                self._enqueue_and_pump(
                    validated,
                    completion_context=completion_context,
                    post_complete=post_complete,
                )
            return admission

    async def admit_custom(
        self,
        writer_fn: Callable[..., tuple[Any, TaskSpec | None, CompletionContext | None, Callable[[ScheduledTaskRecord], Awaitable[None]] | None]],
        *,
        recover_fn: Callable[[sqlite3.Connection], tuple[Any, TaskSpec | None, CompletionContext | None, Callable[[ScheduledTaskRecord], Awaitable[None]] | None] | None] | None = None,
    ) -> tuple[Any, asyncio.Future[ScheduledTaskRecord] | None]:
        """Execute an atomic trigger intake + task admission transaction under admission serialization."""
        await self._ensure_started()
        async with self._admission_lock:
            is_open = self._state == "OPEN"
            has_capacity = is_open and (self._pending_reservations + len(self._queue) < self.config.max_queued)
            if has_capacity:
                self._pending_reservations += 1

            def run_tx():
                commit_attempted = False
                try:
                    with closing(self._connect()) as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            payload, spec, completion_context, post_complete = writer_fn(
                                conn, is_open=is_open, has_capacity=has_capacity,
                            )
                            if spec is not None:
                                if not has_capacity:
                                    raise SchedulerError("SCHEDULER_UNAVAILABLE" if not is_open else "QUEUE_FULL")
                                created_at = spec.created_at.isoformat() if spec.created_at is not None else _now_iso()
                                self._insert_queued_in_tx(conn, spec, created_at)
                            commit_attempted = True
                            self._commit_admission(conn)
                            return payload, spec, completion_context, post_complete
                        except Exception:
                            if conn.in_transaction:
                                conn.rollback()
                            raise
                except sqlite3.Error:
                    if not commit_attempted:
                        raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=False) from None
                    if recover_fn is not None:
                        try:
                            with closing(self._connect()) as conn:
                                recovered = recover_fn(conn)
                        except sqlite3.Error:
                            raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=True) from None
                        if recovered is not None:
                            return recovered
                        raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=False) from None
                    raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=True) from None

            try:
                payload, spec, completion_context, post_complete = await asyncio.to_thread(run_tx)
            except SchedulerError as error:
                if has_capacity:
                    self._pending_reservations -= 1
                if error.outcome_unknown:
                    self._state = "CLOSED"
                raise
            except Exception:
                if has_capacity:
                    self._pending_reservations -= 1
                raise

            if has_capacity:
                self._pending_reservations -= 1

            future = None
            if spec is not None:
                future = self._enqueue_and_pump(
                    spec,
                    completion_context=completion_context,
                    post_complete=post_complete,
                )
            return payload, future

    async def admit_batch(
        self,
        writer_fn: Callable[
            ...,
            tuple[
                Any,
                list[
                    tuple[
                        TaskSpec,
                        CompletionContext | None,
                        Callable[[ScheduledTaskRecord], Awaitable[None]] | None,
                    ]
                ],
            ],
        ],
        *,
        max_new_tasks: int = 10,
        recover_fn: Callable[[sqlite3.Connection], tuple[Any, list[Any]] | None] | None = None,
    ) -> tuple[Any, list[asyncio.Future[ScheduledTaskRecord]]]:
        """Atomically persist an interactive request and zero or more QUEUED tasks under capacity limits."""
        if max_new_tasks < 0:
            raise ValueError("max_new_tasks must be non-negative")
        await self._ensure_started()
        async with self._admission_lock:
            is_open = self._state == "OPEN"
            available_capacity = (
                max(0, self.config.max_queued - (self._pending_reservations + len(self._queue)))
                if is_open
                else 0
            )
            reserved = min(available_capacity, max_new_tasks)
            if reserved:
                self._pending_reservations += reserved

            def run_tx():
                commit_attempted = False
                inserted_ids: set[str] = set()

                def insert_task_in_tx(conn: sqlite3.Connection, spec: TaskSpec) -> None:
                    if not isinstance(spec, TaskSpec):
                        raise SchedulerError("INVALID_TASK_SPEC")
                    if not is_open:
                        raise SchedulerError("SCHEDULER_UNAVAILABLE")
                    if len(inserted_ids) + 1 > available_capacity:
                        raise SchedulerError("QUEUE_FULL")
                    created_at = spec.created_at.isoformat() if spec.created_at is not None else _now_iso()
                    self._insert_queued_in_tx(conn, spec, created_at)
                    inserted_ids.add(spec.task_id)

                try:
                    with closing(self._connect()) as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            payload, items = writer_fn(
                                conn,
                                is_open=is_open,
                                available_capacity=available_capacity,
                                insert_task=insert_task_in_tx,
                            )
                            if len(items) > max_new_tasks:
                                raise SchedulerError("INVALID_TASK_SPEC")
                            if items:
                                if not is_open:
                                    raise SchedulerError("SCHEDULER_UNAVAILABLE")
                                if len(items) > available_capacity:
                                    raise SchedulerError("QUEUE_FULL")
                                for spec, _, _ in items:
                                    if not isinstance(spec, TaskSpec):
                                        raise SchedulerError("INVALID_TASK_SPEC")
                                    if spec.task_id not in inserted_ids:
                                        created_at = (
                                            spec.created_at.isoformat()
                                            if spec.created_at is not None
                                            else _now_iso()
                                        )
                                        self._insert_queued_in_tx(conn, spec, created_at)
                                        inserted_ids.add(spec.task_id)
                            commit_attempted = True
                            self._commit_admission(conn)
                            return payload, items
                        except Exception:
                            if conn.in_transaction:
                                conn.rollback()
                            raise
                except sqlite3.Error:
                    if not commit_attempted:
                        raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=False) from None
                    if recover_fn is not None:
                        try:
                            with closing(self._connect()) as conn:
                                recovered = recover_fn(conn)
                        except sqlite3.Error:
                            raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=True) from None
                        if recovered is not None:
                            return recovered
                        raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=False) from None
                    raise SchedulerError("PERSISTENCE_UNAVAILABLE", outcome_unknown=True) from None

            try:
                payload, items = await asyncio.to_thread(run_tx)
            except SchedulerError as error:
                if reserved:
                    self._pending_reservations -= reserved
                if error.outcome_unknown:
                    self._state = "CLOSED"
                raise
            except Exception:
                if reserved:
                    self._pending_reservations -= reserved
                raise

            if reserved:
                self._pending_reservations -= reserved

            futures: list[asyncio.Future[ScheduledTaskRecord]] = []
            for spec, completion_context, post_complete in items:
                futures.append(
                    self._enqueue_and_pump(
                        spec,
                        completion_context=completion_context,
                        post_complete=post_complete,
                    )
                )
            return payload, futures

    async def drain_post_complete(self) -> None:
        """Await any scheduled post-completion callbacks such as review checkpoint initialization."""
        while self._post_complete_tasks:
            hooks = list(self._post_complete_tasks)
            await asyncio.gather(*hooks, return_exceptions=True)

    def _schedule_post_complete(
        self,
        entry: _QueuedEntry,
        record: ScheduledTaskRecord,
    ) -> None:
        if entry.post_complete is None:
            return

        async def run_hook() -> None:
            try:
                await entry.post_complete(record)
            except Exception:
                return None

        hook_task = asyncio.create_task(run_hook())
        self._post_complete_tasks.add(hook_task)
        hook_task.add_done_callback(self._post_complete_tasks.discard)

    def _mark_running_sync(self, entry: _QueuedEntry) -> bool:
        now = _now_iso()
        spec = entry.spec
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    "UPDATE tasks SET status = 'RUNNING', started_at = ? WHERE task_id = ? AND status = 'QUEUED'",
                    (now, spec.task_id),
                )
                if cursor.rowcount != 1:
                    raise SchedulerError("INVALID_TASK_TRANSITION")
                conn.execute(
                    """
                    INSERT INTO task_audit_events
                      (task_id, correlation_id, from_status, to_status, error_code, occurred_at)
                    VALUES (?, ?, 'QUEUED', 'RUNNING', NULL, ?)
                    """,
                    (spec.task_id, spec.correlation_id, now),
                )
                if entry.completion_context is not None:
                    conn.execute(
                        "UPDATE admitted_completion_tasks SET started = 1 WHERE task_id = ? AND started = 0",
                        (spec.task_id,),
                    )
                conn.commit()
                return True
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def _commit_terminal_sync(
        self,
        entry: _QueuedEntry,
        *,
        expected_from: TaskStatus,
        worker_result: WorkerResult,
    ) -> ScheduledTaskRecord:
        spec = entry.spec
        terminal_status = worker_result.status
        if terminal_status not in TERMINAL_TASK_STATUSES:
            raise SchedulerError("INVALID_WORKER_RESULT")
        now = _now_iso()
        error_code = worker_result.error.code if worker_result.error is not None else None
        error_message = worker_result.error.message if worker_result.error is not None else None

        def attempt(candidate: WorkerResult) -> ScheduledTaskRecord:
            c_status = candidate.status
            c_code = candidate.error.code if candidate.error is not None else None
            c_msg = candidate.error.message if candidate.error is not None else None
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    canonical = candidate
                    if entry.completion_context is not None and self.completion is not None:
                        if expected_from == "QUEUED":
                            conn.execute(
                                "UPDATE admitted_completion_tasks SET started = 1 WHERE task_id = ? AND started = 0",
                                (spec.task_id,),
                            )
                        canonical = self.completion.complete_in_transaction(
                            conn,
                            candidate,
                            thread_id=entry.completion_context.thread_id,
                            correlation_id=entry.completion_context.correlation_id,
                        )
                        c_status = canonical.status
                        c_code = canonical.error.code if canonical.error is not None else None
                        c_msg = canonical.error.message if canonical.error is not None else None
                    cursor = conn.execute(
                        """
                        UPDATE tasks
                        SET status = ?,
                            completed_at = ?,
                            result_json = ?,
                            error_code = ?,
                            error_message = ?
                        WHERE task_id = ? AND status = ?
                        """,
                        (
                            c_status,
                            now,
                            canonical.model_dump_json(),
                            c_code,
                            c_msg,
                            spec.task_id,
                            expected_from,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise SchedulerError("INVALID_TASK_TRANSITION")
                    conn.execute(
                        """
                        INSERT INTO task_audit_events
                          (task_id, correlation_id, from_status, to_status, error_code, occurred_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (spec.task_id, spec.correlation_id, expected_from, c_status, c_code, now),
                    )
                    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (spec.task_id,)).fetchone()
                    conn.commit()
                    return _row_to_task_record(row)
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise

        try:
            return attempt(worker_result)
        except ApprovalServiceError as error:
            if error.code in {"INVALID_WORKER_RESULT", "INVALID_PROPOSAL", "STALE_TARGET"} and terminal_status == "SUCCEEDED":
                fallback = WorkerResult(
                    request_id=worker_result.request_id,
                    task_id=spec.task_id,
                    worker_type=spec.worker_type,
                    status="FAILED",
                    error=_safe_task_error("INVALID_WORKER_RESULT", "Worker result or proposal was not accepted"),
                    **_grading_identity(spec),
                )
                return attempt(fallback)
            if error.code == "PERSISTENCE_UNAVAILABLE":
                raise SchedulerError("PERSISTENCE_UNAVAILABLE") from None
            raise SchedulerError("INVALID_WORKER_RESULT") from None
        except sqlite3.Error:
            raise SchedulerError("PERSISTENCE_UNAVAILABLE") from None

    async def _run_worker_isolated(self, entry: _QueuedEntry, deadline_monotonic: float) -> WorkerResult:
        spec = entry.spec
        request_id = spec.request_id if spec.request_id is not None else spec.origin_id
        isolated_input = spec.input if isinstance(spec.input, str) else spec.input.model_copy(deep=True)
        token_deadline = WORKER_DEADLINE_MONOTONIC.set(deadline_monotonic)
        token_model_cap = MODEL_CALL_TIMEOUT_SECONDS.set(self.config.default_model_timeout_seconds)
        try:
            if spec.worker_type == "RAG_QA":
                runner = self._qa_runner if self._qa_runner is not None else qa.run_qa
                answer, usage = await runner(isolated_input, retrieve=self.retrieve)
                output = ChatResponse(result=answer, usage=usage)
                return WorkerResult(
                    request_id=request_id,
                    task_id=spec.task_id,
                    worker_type="RAG_QA",
                    status="SUCCEEDED",
                    output=output,
                )

            if spec.worker_type == "ASSIGNMENT_GRADING":
                runner = self._grading_runner if self._grading_runner is not None else grading.run_grading
                outcome = GradingOutcome.model_validate(
                    await runner(isolated_input, db_path=self.db_path, run_id=spec.task_id)
                )
                if outcome.run_id != spec.task_id:
                    return WorkerResult(
                        request_id=request_id,
                        task_id=spec.task_id,
                        worker_type="ASSIGNMENT_GRADING",
                        status="FAILED",
                        error=_safe_task_error("INVALID_WORKER_RESULT", "Worker run ID differs from its task ID"),
                        **_grading_identity(spec),
                    )
                if outcome.status != "proposed":
                    return WorkerResult(
                        request_id=request_id,
                        task_id=spec.task_id,
                        worker_type="ASSIGNMENT_GRADING",
                        status="FAILED",
                        error=_safe_task_error("WORKER_FAILED", "Worker output was incomplete"),
                        **_grading_identity(spec),
                    )
                if outcome.result is None or not outcome.result.needs_teacher_review:
                    return WorkerResult(
                        request_id=request_id,
                        task_id=spec.task_id,
                        worker_type="ASSIGNMENT_GRADING",
                        status="FAILED",
                        error=_safe_task_error("INVALID_WORKER_RESULT", "Grading result requires teacher review"),
                        **_grading_identity(spec),
                    )
                assert isinstance(spec.input, GradingRequest)
                if (
                    outcome.result.submission_id,
                    outcome.result.submission_revision,
                    outcome.result.rubric_id,
                    outcome.result.rubric_version,
                ) != (
                    spec.input.submission_id,
                    spec.input.submission_revision,
                    spec.input.rubric.rubric_id,
                    spec.input.rubric.version,
                ):
                    return WorkerResult(
                        request_id=request_id,
                        task_id=spec.task_id,
                        worker_type="ASSIGNMENT_GRADING",
                        status="FAILED",
                        error=_safe_task_error("INVALID_WORKER_RESULT", "Grading result does not match submission"),
                        **_grading_identity(spec),
                    )
                return WorkerResult(
                    request_id=request_id,
                    task_id=spec.task_id,
                    worker_type="ASSIGNMENT_GRADING",
                    status="SUCCEEDED",
                    output=outcome,
                    **_grading_identity(spec),
                )

            runner = self._lesson_runner if self._lesson_runner is not None else lesson_preparation.run_lesson
            outcome = LessonResult.model_validate(
                await runner(
                    isolated_input,
                    db_path=self.db_path,
                    run_id=spec.task_id,
                    evidence_authority=self.evidence_authority,
                )
            )
            if outcome.run_id != spec.task_id:
                return WorkerResult(
                    request_id=request_id,
                    task_id=spec.task_id,
                    worker_type="LESSON_PREPARATION",
                    status="FAILED",
                    error=_safe_task_error("INVALID_WORKER_RESULT", "Worker run ID differs from its task ID"),
                )
            if not outcome.complete:
                return WorkerResult(
                    request_id=request_id,
                    task_id=spec.task_id,
                    worker_type="LESSON_PREPARATION",
                    status="FAILED",
                    error=_safe_task_error("WORKER_FAILED", "Worker output was incomplete"),
                )
            assert isinstance(spec.input, LessonRequest)
            if self.completion is None:
                # Validate lesson semantics directly when CompletionService is not bound.
                if spec.input.operation == "ATTAINMENT_COUNT":
                    if self.evidence_authority is None or outcome.kind != "attainment_count":
                        raise ValueError("Invalid attainment lesson result")
                    decision = check_evidence(spec.input, self.evidence_authority)
                    if decision.verified is None or outcome.attainment_result != count_met(
                        spec.input.attainment_query, decision.verified,
                    ):
                        raise ValueError("Attainment result mismatch")
                else:
                    if outcome.kind != "preparation":
                        raise ValueError("Invalid preparation lesson result")
                    risk = None
                    if spec.input.risk_context is not None:
                        if self.evidence_authority is None:
                            raise ValueError("Missing evidence authority")
                        risk = validate_risk_context(spec.input, self.evidence_authority)
                    elif outcome.intervention_message_draft is not None:
                        raise ValueError("Unexpected risk message draft")
                    catalog = _build_citation_catalog(spec.input.context, risk)
                    if any(not set(step.evidence_refs) <= catalog.keys() for step in outcome.completed_steps):
                        raise ValueError("Invalid lesson evidence reference")
            return WorkerResult(
                request_id=request_id,
                task_id=spec.task_id,
                worker_type="LESSON_PREPARATION",
                status="SUCCEEDED",
                output=outcome,
            )
        except httpx.TimeoutException:
            return WorkerResult(
                request_id=request_id,
                task_id=spec.task_id,
                worker_type=spec.worker_type,
                status="FAILED",
                error=_safe_task_error("MODEL_SERVICE_FAILED", "The model request timed out"),
                **_grading_identity(spec),
            )
        except (httpx.RequestError, httpx.HTTPStatusError):
            return WorkerResult(
                request_id=request_id,
                task_id=spec.task_id,
                worker_type=spec.worker_type,
                status="FAILED",
                error=_safe_task_error("MODEL_SERVICE_FAILED", "The model service failed"),
                **_grading_identity(spec),
            )
        except qa.RetrievalError:
            return WorkerResult(
                request_id=request_id,
                task_id=spec.task_id,
                worker_type=spec.worker_type,
                status="FAILED",
                error=_safe_task_error("RETRIEVAL_FAILED", "Document retrieval failed"),
                **_grading_identity(spec),
            )
        except InvalidModelResponseError:
            return WorkerResult(
                request_id=request_id,
                task_id=spec.task_id,
                worker_type=spec.worker_type,
                status="FAILED",
                error=_safe_task_error("INVALID_MODEL_OUTPUT", "The model returned invalid output"),
                **_grading_identity(spec),
            )
        except (ValidationError, ValueError, EvidenceAuthorityError):
            return WorkerResult(
                request_id=request_id,
                task_id=spec.task_id,
                worker_type=spec.worker_type,
                status="FAILED",
                error=_safe_task_error("INVALID_WORKER_RESULT", "Worker result failed validation"),
                **_grading_identity(spec),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            return WorkerResult(
                request_id=request_id,
                task_id=spec.task_id,
                worker_type=spec.worker_type,
                status="FAILED",
                error=_safe_task_error("WORKER_FAILED", "Worker execution failed"),
                **_grading_identity(spec),
            )
        finally:
            WORKER_DEADLINE_MONOTONIC.reset(token_deadline)
            MODEL_CALL_TIMEOUT_SECONDS.reset(token_model_cap)

    async def _execute_entry(self, entry: _QueuedEntry) -> None:
        spec = entry.spec
        request_id = spec.request_id if spec.request_id is not None else spec.origin_id
        record: ScheduledTaskRecord | None = None
        terminal_error: SchedulerError | None = None
        try:
            if self._state != "OPEN":
                interrupted = WorkerResult(
                    request_id=request_id,
                    task_id=spec.task_id,
                    worker_type=spec.worker_type,
                    status="FAILED",
                    error=_safe_task_error("SHUTDOWN_INTERRUPTED", "Task was interrupted by graceful shutdown"),
                    **_grading_identity(spec),
                )
                record = await asyncio.to_thread(
                    self._commit_terminal_sync,
                    entry,
                    expected_from="QUEUED",
                    worker_result=interrupted,
                )
                return

            try:
                await asyncio.to_thread(self._mark_running_sync, entry)
            except sqlite3.Error:
                terminal_error = SchedulerError("PERSISTENCE_UNAVAILABLE")
                return

            deadline = monotonic() + float(spec.timeout_seconds)
            worker_task = asyncio.create_task(self._run_worker_isolated(entry, deadline))
            grace_task = asyncio.create_task(self._shutdown_grace_expired.wait())
            remaining = max(0.0, deadline - monotonic())
            done, _ = await asyncio.wait(
                {worker_task, grace_task},
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if worker_task in done:
                grace_task.cancel()
                try:
                    await grace_task
                except asyncio.CancelledError:
                    pass
                try:
                    worker_result = worker_task.result()
                except asyncio.CancelledError:
                    worker_result = WorkerResult(
                        request_id=request_id,
                        task_id=spec.task_id,
                        worker_type=spec.worker_type,
                        status="FAILED",
                        error=_safe_task_error("SHUTDOWN_INTERRUPTED", "Task was interrupted by graceful shutdown"),
                        **_grading_identity(spec),
                    )
                except Exception:
                    worker_result = WorkerResult(
                        request_id=request_id,
                        task_id=spec.task_id,
                        worker_type=spec.worker_type,
                        status="FAILED",
                        error=_safe_task_error("WORKER_FAILED", "Worker execution failed"),
                        **_grading_identity(spec),
                    )
                try:
                    record = await asyncio.to_thread(
                        self._commit_terminal_sync,
                        entry,
                        expected_from="RUNNING",
                        worker_result=worker_result,
                    )
                except SchedulerError as error:
                    terminal_error = error
                return

            grace_task.cancel()
            try:
                await grace_task
            except asyncio.CancelledError:
                pass

            # Deadline or shutdown grace expired before a valid result was collected.
            is_timeout = monotonic() >= deadline or not self._shutdown_grace_expired.is_set()
            if is_timeout:
                terminal_result = WorkerResult(
                    request_id=request_id,
                    task_id=spec.task_id,
                    worker_type=spec.worker_type,
                    status="TIMED_OUT",
                    error=_safe_task_error("TASK_TIMEOUT", "Task execution exceeded its deadline"),
                    **_grading_identity(spec),
                )
            else:
                terminal_result = WorkerResult(
                    request_id=request_id,
                    task_id=spec.task_id,
                    worker_type=spec.worker_type,
                    status="FAILED",
                    error=_safe_task_error("SHUTDOWN_INTERRUPTED", "Task was interrupted by graceful shutdown"),
                    **_grading_identity(spec),
                )

            # Request cooperative cancellation and record terminal outcome immediately
            # before awaiting cleanup, keeping the Worker slot reserved until cleanup finishes.
            worker_task.cancel()
            try:
                record = await asyncio.to_thread(
                    self._commit_terminal_sync,
                    entry,
                    expected_from="RUNNING",
                    worker_result=terminal_result,
                )
            except SchedulerError as error:
                terminal_error = error
            finally:
                try:
                    await worker_task
                except BaseException:
                    pass
        except Exception:
            terminal_error = SchedulerError("PERSISTENCE_UNAVAILABLE")
        finally:
            self._active_tasks.pop(spec.task_id, None)
            self._active_count = max(0, self._active_count - 1)
            self._pump_dispatcher()
            if not entry.done_future.done():
                if record is not None:
                    entry.done_future.set_result(record)
                    self._schedule_post_complete(entry, record)
                else:
                    err = terminal_error if terminal_error is not None else SchedulerError("PERSISTENCE_UNAVAILABLE")
                    entry.done_future.set_exception(err)

    def get_task(self, task_id: str) -> ScheduledTaskRecord:
        try:
            with closing(self._connect()) as conn:
                row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        except sqlite3.Error:
            raise SchedulerError("PERSISTENCE_UNAVAILABLE") from None
        if row is None:
            raise SchedulerError("NOT_FOUND")
        return _row_to_task_record(row)

    def get_tasks(self, task_ids: Sequence[str]) -> dict[str, ScheduledTaskRecord]:
        return {task_id: self.get_task(task_id) for task_id in task_ids}

    def get_audit_events(self, task_id: str) -> list[TaskAuditEvent]:
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT * FROM task_audit_events WHERE task_id = ? ORDER BY audit_id",
                    (task_id,),
                ).fetchall()
        except sqlite3.Error:
            raise SchedulerError("PERSISTENCE_UNAVAILABLE") from None
        return [_row_to_audit_event(row) for row in rows]

    def transition_task(
        self,
        task_id: str,
        *,
        expected_from: TaskStatus,
        to_status: TaskStatus,
        error_code: str | None = None,
        error_message: str | None = None,
        result: WorkerResult | None = None,
    ) -> ScheduledTaskRecord:
        """Apply an explicit state transition, enforcing allowed task edges."""
        allowed_edges = {
            ("QUEUED", "RUNNING"),
            ("QUEUED", "FAILED"),
            ("RUNNING", "SUCCEEDED"),
            ("RUNNING", "FAILED"),
            ("RUNNING", "TIMED_OUT"),
        }
        if (expected_from, to_status) not in allowed_edges:
            raise SchedulerError("INVALID_TASK_TRANSITION")
        now = _now_iso()
        try:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if row is None:
                    raise SchedulerError("NOT_FOUND")
                if row["status"] != expected_from:
                    raise SchedulerError("INVALID_TASK_TRANSITION")
                if to_status == "RUNNING":
                    conn.execute(
                        "UPDATE tasks SET status = 'RUNNING', started_at = ? WHERE task_id = ? AND status = 'QUEUED'",
                        (now, task_id),
                    )
                else:
                    if result is None:
                        raise SchedulerError("INVALID_WORKER_RESULT")
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status = ?, completed_at = ?, result_json = ?, error_code = ?, error_message = ?
                        WHERE task_id = ? AND status = ?
                        """,
                        (to_status, now, result.model_dump_json(), error_code, error_message, task_id, expected_from),
                    )
                conn.execute(
                    """
                    INSERT INTO task_audit_events
                      (task_id, correlation_id, from_status, to_status, error_code, occurred_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (task_id, row["correlation_id"], expected_from, to_status, error_code, now),
                )
                updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                conn.commit()
                return _row_to_task_record(updated)
        except sqlite3.Error:
            raise SchedulerError("PERSISTENCE_UNAVAILABLE") from None

    async def wait_for_task(self, task_id: str) -> ScheduledTaskRecord:
        """Await completion of an admitted task by ID or return its already-terminal record."""
        future = self._completion_futures.get(task_id)
        if future is not None:
            return await asyncio.shield(future)
        record = await asyncio.to_thread(self.get_task, task_id)
        if record.status in TERMINAL_TASK_STATUSES:
            return record
        raise SchedulerError("SCHEDULER_UNAVAILABLE")

    async def collect(self, task_ids: Sequence[str]) -> dict[str, ScheduledTaskRecord]:
        """Wait for all requested task IDs independently without sibling failure cancellation."""
        if not task_ids:
            return {}
        records = await asyncio.gather(*(self.wait_for_task(task_id) for task_id in task_ids))
        return {task_id: record for task_id, record in zip(task_ids, records, strict=True)}

    async def shutdown(self) -> None:
        """Close intake, fail queued tasks, drain active Workers within grace, and cancel remainder."""
        async with self._lifecycle_lock:
            async with self._admission_lock:
                if self._state == "CLOSED":
                    return
                if self._state == "CREATED":
                    self._state = "CLOSED"
                    return
                self._state = "CLOSING"
                queued_entries = list(self._queue)
                self._queue.clear()

            for entry in queued_entries:
                spec = entry.spec
                request_id = spec.request_id if spec.request_id is not None else spec.origin_id
                interrupted = WorkerResult(
                    request_id=request_id,
                    task_id=spec.task_id,
                    worker_type=spec.worker_type,
                    status="FAILED",
                    error=_safe_task_error("SHUTDOWN_INTERRUPTED", "Task was interrupted by graceful shutdown"),
                    **_grading_identity(spec),
                )
                try:
                    record = await asyncio.to_thread(
                        self._commit_terminal_sync,
                        entry,
                        expected_from="QUEUED",
                        worker_result=interrupted,
                    )
                    if not entry.done_future.done():
                        entry.done_future.set_result(record)
                    self._schedule_post_complete(entry, record)
                except Exception as error:
                    if not entry.done_future.done():
                        entry.done_future.set_exception(error)

            active = list(self._active_tasks.values())
            if active:
                _, pending = await asyncio.wait(active, timeout=self.config.shutdown_grace_seconds)
                if pending:
                    self._shutdown_grace_expired.set()
                    await asyncio.gather(*pending, return_exceptions=True)

            while self._post_complete_tasks:
                hooks = list(self._post_complete_tasks)
                await asyncio.gather(*hooks, return_exceptions=True)

            self._state = "CLOSED"

    def release_owner_lock(self) -> None:
        """Release the single-owner in-process and OS file locks."""
        self._owner_lock.release()

    async def close(self) -> None:
        """Gracefully shut down active work and release single-owner lock."""
        try:
            await self.shutdown()
        finally:
            self.release_owner_lock()


@asynccontextmanager
async def open_orchestrator(
    db_path: DatabasePath,
    *,
    config: SchedulerConfig | None = None,
    completion: CompletionService | None = None,
    retrieve=None,
    evidence_authority: EvidenceAuthority | None = None,
    lazy_start: bool = False,
):
    """Open, start, and cleanly shut down a single-owner AsyncOrchestrator."""
    orchestrator = AsyncOrchestrator(
        db_path,
        config=config,
        completion=completion,
        retrieve=retrieve,
        evidence_authority=evidence_authority,
        lazy_start=lazy_start,
    )
    if not lazy_start:
        await orchestrator.start()
    try:
        yield orchestrator
    finally:
        await orchestrator.close()
