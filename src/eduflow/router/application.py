"""Unified interactive TaskRequest intake, NL routing, deduplication, and task inspection."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import compare_digest
import sqlite3
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import TypeAdapter, ValidationError

from eduflow.approval.application import ReviewerConfig, open_approval_application
from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import Identifier, MessageTarget
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.review import ReviewWorkflow
from eduflow.orchestration.scheduler import AsyncOrchestrator, CompletionContext
from eduflow.orchestration.scheduler_errors import SchedulerError
from eduflow.orchestration.scheduler_schemas import (
    ScheduledTaskRecord,
    SchedulerConfig,
    TaskAuditEvent,
    TaskSpec,
)
from eduflow.orchestration.schemas import TaskSnapshot, WorkerResult
from eduflow.storage.sqlite_store import DatabasePath, initialize_database
from eduflow.workers.specialist_schemas import GradingRequest, LessonRequest, Rubric

from .errors import RouterError
from .nl_router import classify_natural_language_request
from .nl_schemas import (
    InteractiveRequestBody,
    InteractiveRequestResponse,
    InteractiveTaskSummary,
    RouterDecision,
    SubmissionReference,
    TaskInspectionResponse,
    TaskRequest,
)

_ID = TypeAdapter(Identifier)


@dataclass(frozen=True, repr=False)
class OperatorConfig:
    """Trusted interactive operator principal configured outside request payloads."""

    actor_id: str
    token: str


def operator_config() -> OperatorConfig | None:
    """Load and validate configured interactive operator credentials."""
    actor_id = os.environ.get("EDUFLOW_OPERATOR_ID")
    token = os.environ.get("EDUFLOW_OPERATOR_TOKEN")
    if actor_id is None and token is None:
        return None
    if not actor_id or not token or not token.strip():
        raise RouterError("PERSISTENCE_UNAVAILABLE")
    try:
        validated = _ID.validate_python(actor_id, strict=True)
    except ValidationError:
        raise RouterError("PERSISTENCE_UNAVAILABLE") from None
    return OperatorConfig(actor_id=validated, token=token)


def _connect_rw(db_path: DatabasePath) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _rubric_maximum(rubric: Rubric) -> float:
    return float(sum(Decimal(str(criterion.maximum)) for criterion in rubric.criteria))


def _payload_sha256(request: TaskRequest) -> str:
    canonical = {
        "text": request.text,
        "conversation_id": request.conversation_id,
        "submission_refs": [ref.model_dump(mode="json") for ref in request.submission_refs],
        "grading_requests": [item.model_dump(mode="json") for item in request.grading_requests],
        "lesson_request": (
            request.lesson_request.model_dump(mode="json")
            if request.lesson_request is not None
            else None
        ),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


def _lookup_recipient(
    conn: sqlite3.Connection,
    submission_id: str,
    submission_revision: int,
) -> MessageTarget | None:
    row = conn.execute(
        """
        SELECT r.student_id, r.course_id, r.recipient_id, r.recipient_kind
        FROM assignment_feedback_recipients AS r
        JOIN approved_synthetic_recipients AS a
          ON (a.student_id, a.course_id, a.recipient_id, a.recipient_kind)
           = (r.student_id, r.course_id, r.recipient_id, r.recipient_kind)
        WHERE r.submission_id = ? AND r.submission_revision = ?
        """,
        (submission_id, submission_revision),
    ).fetchone()
    if row is None:
        return None
    return MessageTarget(
        student_id=row["student_id"],
        course_id=row["course_id"],
        recipient_id=row["recipient_id"],
        recipient_kind=row["recipient_kind"],
    )


def _resolve_submission_ref(
    conn: sqlite3.Connection,
    ref: SubmissionReference,
    *,
    require_current_revision: bool,
) -> tuple[GradingRequest, MessageTarget | None]:
    current = conn.execute(
        """
        SELECT student_id, course_id, assignment_id, submission_revision, rubric_id, rubric_version
        FROM approval_current_submissions
        WHERE submission_id = ?
        """,
        (ref.submission_id,),
    ).fetchone()
    if current is None:
        raise RouterError("NOT_FOUND")
    revision = ref.submission_revision if ref.submission_revision is not None else int(current["submission_revision"])
    if revision > int(current["submission_revision"]):
        raise RouterError("NOT_FOUND")
    if require_current_revision and revision != int(current["submission_revision"]):
        raise RouterError("INVALID_INPUT")
    rev_row = conn.execute(
        """
        SELECT content_ref, evidence_json, rubric_id, rubric_version
        FROM assignment_submission_revisions
        WHERE submission_id = ? AND submission_revision = ?
        """,
        (ref.submission_id, revision),
    ).fetchone()
    if rev_row is None:
        raise RouterError("NOT_FOUND")
    rubric_id = ref.rubric_id if ref.rubric_id is not None else rev_row["rubric_id"]
    rubric_version = ref.rubric_version if ref.rubric_version is not None else rev_row["rubric_version"]
    rubric_row = conn.execute(
        """
        SELECT m.course_id, m.assignment_id, m.maximum_score, d.rubric_json
        FROM approval_rubric_versions AS m
        LEFT JOIN assignment_rubric_details AS d USING (rubric_id, rubric_version)
        WHERE m.rubric_id = ? AND m.rubric_version = ?
        """,
        (rubric_id, rubric_version),
    ).fetchone()
    if rubric_row is None or rubric_row["rubric_json"] is None:
        raise RouterError("NOT_FOUND")
    if (rubric_id, rubric_version) != (rev_row["rubric_id"], rev_row["rubric_version"]):
        raise RouterError("INVALID_INPUT")
    if require_current_revision and (rubric_id, rubric_version) != (
        current["rubric_id"],
        current["rubric_version"],
    ):
        raise RouterError("INVALID_INPUT")
    try:
        rubric = Rubric.model_validate_json(rubric_row["rubric_json"])
        if (rubric.rubric_id, rubric.version) != (rubric_id, rubric_version) or (
            rubric.course_id,
            rubric.assignment_id,
            _rubric_maximum(rubric),
        ) != (
            rubric_row["course_id"],
            rubric_row["assignment_id"],
            float(rubric_row["maximum_score"]),
        ):
            raise RouterError("PERSISTENCE_UNAVAILABLE")
        grading_req = GradingRequest(
            student_id=current["student_id"],
            course_id=current["course_id"],
            assignment_id=current["assignment_id"],
            submission_id=ref.submission_id,
            submission_revision=revision,
            submission_evidence=json.loads(rev_row["evidence_json"]),
            rubric=rubric,
        )
    except (ValidationError, ValueError):
        raise RouterError("PERSISTENCE_UNAVAILABLE") from None
    recipient = _lookup_recipient(conn, ref.submission_id, revision)
    return grading_req, recipient


def _validate_explicit_grading(
    conn: sqlite3.Connection,
    req: GradingRequest,
    *,
    require_seeded: bool,
) -> tuple[GradingRequest, MessageTarget | None]:
    if not require_seeded:
        return req, None
    current = conn.execute(
        """
        SELECT student_id, course_id, assignment_id, submission_revision, rubric_id, rubric_version
        FROM approval_current_submissions
        WHERE submission_id = ?
        """,
        (req.submission_id,),
    ).fetchone()
    if current is None:
        raise RouterError("NOT_FOUND")
    rubric_row = conn.execute(
        """
        SELECT course_id, assignment_id, maximum_score
        FROM approval_rubric_versions
        WHERE rubric_id = ? AND rubric_version = ?
        """,
        (req.rubric.rubric_id, req.rubric.version),
    ).fetchone()
    if rubric_row is None:
        raise RouterError("NOT_FOUND")
    maximum = _rubric_maximum(req.rubric)
    if (
        current["student_id"],
        current["course_id"],
        current["assignment_id"],
        int(current["submission_revision"]),
        current["rubric_id"],
        current["rubric_version"],
    ) != (
        req.student_id,
        req.course_id,
        req.assignment_id,
        req.submission_revision,
        req.rubric.rubric_id,
        req.rubric.version,
    ) or (
        rubric_row["course_id"],
        rubric_row["assignment_id"],
        float(rubric_row["maximum_score"]),
    ) != (
        req.course_id,
        req.assignment_id,
        maximum,
    ):
        raise RouterError("INVALID_INPUT")
    recipient = _lookup_recipient(conn, req.submission_id, req.submission_revision)
    return req, recipient


def _approval_ids_for_task(conn: sqlite3.Connection, task_id: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT a.approval_id
        FROM approval_requests AS a
        JOIN proposed_actions AS p ON p.action_id = a.action_id
        WHERE p.origin_type = 'TASK' AND p.origin_id = ?
        ORDER BY p.action_type, a.approval_id
        """,
        (task_id,),
    ).fetchall()
    return [row["approval_id"] for row in rows]


def _read_request_response(
    conn: sqlite3.Connection,
    request_row: sqlite3.Row,
    *,
    replayed: bool,
) -> InteractiveRequestResponse:
    task_links = conn.execute(
        """
        SELECT l.position, l.task_id, l.worker_type,
               t.status, t.error_code, t.error_message, t.result_json
        FROM interactive_request_tasks AS l
        JOIN tasks AS t ON t.task_id = l.task_id
        WHERE l.request_id = ?
        ORDER BY l.position
        """,
        (request_row["request_id"],),
    ).fetchall()
    summaries: list[InteractiveTaskSummary] = []
    for row in task_links:
        result = WorkerResult.model_validate_json(row["result_json"]) if row["result_json"] else None
        summaries.append(
            InteractiveTaskSummary(
                task_id=row["task_id"],
                position=int(row["position"]),
                worker_type=row["worker_type"],
                status=row["status"],
                error_code=row["error_code"],
                error_message=row["error_message"],
                result=result,
                approval_ids=_approval_ids_for_task(conn, row["task_id"]),
            )
        )
    workers = json.loads(request_row["workers_json"])
    return InteractiveRequestResponse(
        request_id=request_row["request_id"],
        correlation_id=request_row["correlation_id"],
        actor_id=request_row["actor_id"],
        idempotency_key=request_row["idempotency_key"],
        disposition=request_row["disposition"],
        replayed=replayed,
        workers=workers,
        clarification=request_row["clarification"],
        reason=request_row["reason"],
        task_ids=[item.task_id for item in summaries],
        tasks=summaries,
        received_at=datetime.fromisoformat(request_row["received_at"]),
    )


def _read_task_inspection(conn: sqlite3.Connection, task_id: str) -> TaskInspectionResponse:
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        raise RouterError("NOT_FOUND")
    audit_rows = conn.execute(
        "SELECT * FROM task_audit_events WHERE task_id = ? ORDER BY audit_id",
        (task_id,),
    ).fetchall()
    audit_events = [
        TaskAuditEvent(
            audit_id=item["audit_id"],
            task_id=item["task_id"],
            correlation_id=item["correlation_id"],
            from_status=item["from_status"],
            to_status=item["to_status"],
            error_code=item["error_code"],
            occurred_at=datetime.fromisoformat(item["occurred_at"]),
        )
        for item in audit_rows
    ]
    result = WorkerResult.model_validate_json(row["result_json"]) if row["result_json"] else None
    return TaskInspectionResponse(
        task_id=row["task_id"],
        correlation_id=row["correlation_id"],
        origin_type=row["origin_type"],
        origin_id=row["origin_id"],
        worker_type=row["worker_type"],
        status=row["status"],
        created_at=datetime.fromisoformat(row["created_at"]),
        started_at=datetime.fromisoformat(row["started_at"]) if row["started_at"] else None,
        completed_at=datetime.fromisoformat(row["completed_at"]) if row["completed_at"] else None,
        error_code=row["error_code"],
        error_message=row["error_message"],
        result=result,
        approval_ids=_approval_ids_for_task(conn, task_id),
        audit_events=audit_events,
    )


def read_task_status_from_db(db_path: Path, task_id: str) -> TaskInspectionResponse:
    """Read durable task status without acquiring single-owner scheduler locks."""
    try:
        validated_id = _ID.validate_python(task_id, strict=True)
    except ValidationError:
        raise RouterError("INVALID_INPUT") from None
    if not db_path.exists():
        raise RouterError("NOT_FOUND")
    try:
        with closing(_connect_ro(db_path)) as conn:
            return _read_task_inspection(conn, validated_id)
    except RouterError:
        raise
    except sqlite3.OperationalError as error:
        if "no such table" in str(error).lower():
            raise RouterError("NOT_FOUND") from None
        raise RouterError("PERSISTENCE_UNAVAILABLE") from None
    except sqlite3.Error:
        raise RouterError("PERSISTENCE_UNAVAILABLE") from None


class InteractiveApplication:
    """Shared interactive request intake, NL Router, orchestrator dispatch, and task inspection."""

    def __init__(
        self,
        db_path: DatabasePath,
        *,
        orchestrator: AsyncOrchestrator,
        operator: OperatorConfig,
        completion: CompletionService | None = None,
        workflow: ReviewWorkflow | None = None,
        router_classifier: Callable[[TaskRequest], Awaitable[RouterDecision]] = classify_natural_language_request,
    ) -> None:
        self.db_path = db_path if str(db_path) == ":memory:" else Path(db_path)
        if str(orchestrator.db_path) != ":memory:" and str(self.db_path) != ":memory:":
            if Path(orchestrator.db_path).resolve() != Path(self.db_path).resolve():
                raise ValueError("InteractiveApplication and AsyncOrchestrator must share the same database")
        if completion is not None and orchestrator.completion is not None and orchestrator.completion is not completion:
            raise ValueError("InteractiveApplication and AsyncOrchestrator must share the same CompletionService")
        if orchestrator.completion is None and completion is not None:
            orchestrator.completion = completion
        self.orchestrator = orchestrator
        self.operator = operator
        self.completion = completion
        self.workflow = workflow
        self.router_classifier = router_classifier

    def authorize(self, token: str | None) -> str:
        """Verify caller token using constant-time comparison and return trusted actor_id."""
        if not token or not compare_digest(token.encode("utf-8"), self.operator.token.encode("utf-8")):
            raise RouterError("FORBIDDEN")
        return self.operator.actor_id

    def _lookup_existing_sync(
        self,
        actor_id: str,
        idempotency_key: str,
        payload_hash: str,
    ) -> InteractiveRequestResponse | None:
        try:
            initialize_database(self.db_path)
            with closing(_connect_rw(self.db_path)) as conn:
                row = conn.execute(
                    "SELECT * FROM interactive_requests WHERE actor_id = ? AND idempotency_key = ?",
                    (actor_id, idempotency_key),
                ).fetchone()
                if row is None:
                    return None
                if row["payload_sha256"] != payload_hash:
                    raise RouterError("IDEMPOTENCY_CONFLICT", correlation_id=row["correlation_id"])
                return _read_request_response(conn, row, replayed=True)
        except RouterError:
            raise
        except sqlite3.Error:
            raise RouterError("PERSISTENCE_UNAVAILABLE") from None

    def _resolve_grading_inputs_sync(
        self,
        request: TaskRequest,
    ) -> dict[str, tuple[GradingRequest, MessageTarget | None]]:
        if not request.submission_refs and not request.grading_requests:
            return {}
        try:
            initialize_database(self.db_path)
            with closing(_connect_rw(self.db_path)) as conn:
                resolved: dict[str, tuple[GradingRequest, MessageTarget | None]] = {}
                for ref in request.submission_refs:
                    item, recipient = _resolve_submission_ref(
                        conn,
                        ref,
                        require_current_revision=self.completion is not None,
                    )
                    resolved[item.submission_id] = (item, recipient)
                for req in request.grading_requests:
                    item, recipient = _validate_explicit_grading(
                        conn,
                        req,
                        require_seeded=self.completion is not None,
                    )
                    resolved[item.submission_id] = (item, recipient)
                return resolved
        except RouterError:
            raise
        except sqlite3.Error:
            raise RouterError("PERSISTENCE_UNAVAILABLE", correlation_id=request.correlation_id) from None

    def _build_dispatch_bundle(
        self,
        request: TaskRequest,
        decision: RouterDecision,
        grading_by_submission: dict[str, tuple[GradingRequest, MessageTarget | None]],
    ) -> list[tuple[TaskSpec, TaskSnapshot, MessageTarget | None]]:
        if decision.disposition == "CLARIFICATION":
            return []

        bundle: list[tuple[TaskSpec, TaskSnapshot, MessageTarget | None]] = []
        seen_submissions: set[str] = set()
        position = 0
        default_timeout = self.orchestrator.config.default_worker_timeout_seconds

        def append_item(worker_type: str, worker_input, recipient: MessageTarget | None) -> None:
            nonlocal position
            if position >= 10:
                raise RouterError("INVALID_MODEL_OUTPUT", correlation_id=request.correlation_id)
            task_id = str(uuid5(NAMESPACE_URL, f"eduflow:request:{request.request_id}:{position}"))
            spec = TaskSpec(
                task_id=task_id,
                correlation_id=request.correlation_id,
                origin_type="REQUEST",
                origin_id=f"{request.request_id}:{position}",
                worker_type=worker_type,
                input=worker_input,
                timeout_seconds=default_timeout,
                request_id=request.request_id,
                position=position,
            )
            snapshot = TaskSnapshot(
                request_id=request.request_id,
                task_id=task_id,
                position=position,
                worker_type=worker_type,
                input=worker_input,
            )
            bundle.append((spec, snapshot, recipient))
            position += 1

        grading_items = [item for item in decision.workers if item.worker_type == "ASSIGNMENT_GRADING"]
        for item in decision.workers:
            if item.worker_type == "RAG_QA":
                append_item("RAG_QA", item.query, None)
            elif item.worker_type == "ASSIGNMENT_GRADING":
                if not grading_by_submission:
                    raise RouterError("INVALID_MODEL_OUTPUT", correlation_id=request.correlation_id)
                if item.submission_id is None:
                    if len(grading_items) != 1:
                        raise RouterError("INVALID_MODEL_OUTPUT", correlation_id=request.correlation_id)
                    for sub_id, (grading_req, recipient) in grading_by_submission.items():
                        if sub_id in seen_submissions:
                            raise RouterError("INVALID_MODEL_OUTPUT", correlation_id=request.correlation_id)
                        seen_submissions.add(sub_id)
                        append_item("ASSIGNMENT_GRADING", grading_req, recipient)
                else:
                    match = grading_by_submission.get(item.submission_id)
                    if match is None or item.submission_id in seen_submissions:
                        raise RouterError("INVALID_MODEL_OUTPUT", correlation_id=request.correlation_id)
                    seen_submissions.add(item.submission_id)
                    append_item("ASSIGNMENT_GRADING", match[0], match[1])
            elif item.worker_type == "LESSON_PREPARATION":
                if request.lesson_request is not None:
                    lesson_req = request.lesson_request
                else:
                    if not item.lesson_objectives or item.lesson_audience is None:
                        raise RouterError("INVALID_MODEL_OUTPUT", correlation_id=request.correlation_id)
                    try:
                        lesson_req = LessonRequest(
                            operation="PREPARE",
                            course_id=item.lesson_course_id or "GENERAL",
                            objectives=item.lesson_objectives,
                            audience=item.lesson_audience,
                            learning_level=item.lesson_level or "beginner",
                            duration_minutes=item.lesson_duration_minutes or 45,
                            context_version="v1",
                            context={"topic": item.lesson_topic or request.text},
                        )
                    except ValidationError:
                        raise RouterError("INVALID_MODEL_OUTPUT", correlation_id=request.correlation_id) from None
                append_item("LESSON_PREPARATION", lesson_req, None)

        return bundle

    async def submit_request(
        self,
        body: InteractiveRequestBody | TaskRequest | dict | str | bytes,
        *,
        token: str | None,
        wait: bool = False,
    ) -> InteractiveRequestResponse:
        """Authorize, deduplicate, classify with NL Router, and admit through AsyncOrchestrator."""
        actor_id = self.authorize(token)
        try:
            if isinstance(body, (str, bytes)):
                parsed = InteractiveRequestBody.model_validate_json(body)
            elif isinstance(body, TaskRequest):
                parsed = InteractiveRequestBody.model_validate(body.model_dump())
            elif isinstance(body, InteractiveRequestBody):
                parsed = body
            else:
                parsed = InteractiveRequestBody.model_validate(body)
        except ValidationError:
            raise RouterError("INVALID_INPUT") from None

        if parsed.actor_id is not None and parsed.actor_id != actor_id:
            raise RouterError("FORBIDDEN")

        task_request = TaskRequest(
            request_id=parsed.request_id or str(uuid4()),
            correlation_id=parsed.correlation_id or str(uuid4()),
            actor_id=actor_id,
            idempotency_key=parsed.idempotency_key,
            text=parsed.text,
            received_at=parsed.received_at or datetime.now(UTC),
            conversation_id=parsed.conversation_id,
            submission_refs=parsed.submission_refs,
            grading_requests=parsed.grading_requests,
            lesson_request=parsed.lesson_request,
        )
        payload_hash = _payload_sha256(task_request)

        existing = await asyncio.to_thread(
            self._lookup_existing_sync,
            task_request.actor_id,
            task_request.idempotency_key,
            payload_hash,
        )
        if existing is not None:
            if wait and existing.task_ids:
                await asyncio.gather(
                    *(self.orchestrator.wait_for_task(tid) for tid in existing.task_ids),
                    return_exceptions=True,
                )
                await self.orchestrator.drain_post_complete()
                return await self._read_request_by_id(existing.request_id, replayed=True)
            return existing

        grading_by_submission = await asyncio.to_thread(self._resolve_grading_inputs_sync, task_request)

        try:
            decision = await self.router_classifier(task_request)
            if not isinstance(decision, RouterDecision):
                decision = RouterDecision.model_validate(decision)
        except RouterError:
            raise
        except ValidationError:
            raise RouterError("INVALID_MODEL_OUTPUT", correlation_id=task_request.correlation_id) from None
        except Exception:
            raise RouterError("MODEL_SERVICE_FAILED", correlation_id=task_request.correlation_id) from None

        bundle = self._build_dispatch_bundle(task_request, decision, grading_by_submission)
        worker_types = [spec.worker_type for spec, _, _ in bundle]
        request_json = json.dumps(task_request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        workers_json = json.dumps(worker_types, separators=(",", ":"))
        received_iso = task_request.received_at.isoformat()

        def make_post_complete(thread_id: str | None) -> Callable[[ScheduledTaskRecord], Awaitable[None]] | None:
            if thread_id is None or self.workflow is None:
                return None

            async def _init_review(record: ScheduledTaskRecord) -> None:
                if record.status == "SUCCEEDED":
                    await self.workflow.initialize_review_checkpoint(thread_id)

            return _init_review

        def writer(
            conn: sqlite3.Connection,
            *,
            is_open: bool,
            available_capacity: int,
            insert_task: Callable[[sqlite3.Connection, TaskSpec], None],
        ):
            prior = conn.execute(
                "SELECT * FROM interactive_requests WHERE actor_id = ? AND idempotency_key = ?",
                (task_request.actor_id, task_request.idempotency_key),
            ).fetchone()
            if prior is not None:
                if prior["payload_sha256"] != payload_hash:
                    raise RouterError("IDEMPOTENCY_CONFLICT", correlation_id=prior["correlation_id"])
                return _read_request_response(conn, prior, replayed=True), []

            if conn.execute(
                "SELECT 1 FROM interactive_requests WHERE request_id = ?",
                (task_request.request_id,),
            ).fetchone() is not None:
                raise RouterError("INVALID_INPUT", correlation_id=task_request.correlation_id)

            if decision.disposition == "CLARIFICATION":
                conn.execute(
                    """
                    INSERT INTO interactive_requests (
                        request_id, correlation_id, actor_id, idempotency_key,
                        conversation_id, payload_sha256, request_json, disposition,
                        workers_json, clarification, reason, received_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'CLARIFICATION', '[]', ?, ?, ?)
                    """,
                    (
                        task_request.request_id,
                        task_request.correlation_id,
                        task_request.actor_id,
                        task_request.idempotency_key,
                        task_request.conversation_id,
                        payload_hash,
                        request_json,
                        decision.clarification,
                        decision.reason,
                        received_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM interactive_requests WHERE request_id = ?",
                    (task_request.request_id,),
                ).fetchone()
                assert row is not None
                return _read_request_response(conn, row, replayed=False), []

            if not is_open:
                raise SchedulerError("SCHEDULER_UNAVAILABLE")
            if len(bundle) > available_capacity:
                raise SchedulerError("QUEUE_FULL")

            conn.execute(
                """
                INSERT INTO interactive_requests (
                    request_id, correlation_id, actor_id, idempotency_key,
                    conversation_id, payload_sha256, request_json, disposition,
                    workers_json, clarification, reason, received_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'DISPATCH', ?, NULL, ?, ?)
                """,
                (
                    task_request.request_id,
                    task_request.correlation_id,
                    task_request.actor_id,
                    task_request.idempotency_key,
                    task_request.conversation_id,
                    payload_hash,
                    request_json,
                    workers_json,
                    decision.reason,
                    received_iso,
                ),
            )

            admit_items = []
            for spec, snapshot, recipient in bundle:
                insert_task(conn, spec)
                is_risk_lesson = (
                    spec.worker_type == "LESSON_PREPARATION"
                    and isinstance(spec.input, LessonRequest)
                    and spec.input.risk_context is not None
                )
                completion_ctx: CompletionContext | None = None
                thread_id: str | None = None
                if self.completion is not None and (spec.worker_type == "ASSIGNMENT_GRADING" or is_risk_lesson):
                    thread_id = f"req-{task_request.request_id}-{spec.position}"
                    try:
                        self.completion.stage_task_snapshot(
                            conn,
                            snapshot,
                            thread_id=thread_id,
                            correlation_id=task_request.correlation_id,
                            recipient=recipient,
                        )
                    except ApprovalServiceError as error:
                        if error.code == "INVALID_TASK_SPEC":
                            raise RouterError("INVALID_TASK_SPEC", correlation_id=task_request.correlation_id) from None
                        raise RouterError("PERSISTENCE_UNAVAILABLE", correlation_id=task_request.correlation_id) from None
                    completion_ctx = CompletionContext(
                        thread_id=thread_id,
                        correlation_id=task_request.correlation_id,
                    )
                conn.execute(
                    """
                    INSERT INTO interactive_request_tasks
                      (request_id, position, task_id, worker_type, thread_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        task_request.request_id,
                        spec.position,
                        spec.task_id,
                        spec.worker_type,
                        thread_id,
                    ),
                )
                admit_items.append((spec, completion_ctx, make_post_complete(thread_id)))

            row = conn.execute(
                "SELECT * FROM interactive_requests WHERE request_id = ?",
                (task_request.request_id,),
            ).fetchone()
            assert row is not None
            return _read_request_response(conn, row, replayed=False), admit_items

        response, futures = await self.orchestrator.admit_batch(writer, max_new_tasks=max(1, len(bundle)))
        if wait and futures:
            await self.orchestrator.collect(response.task_ids)
            await self.orchestrator.drain_post_complete()
            return await self._read_request_by_id(response.request_id, replayed=response.replayed)
        return response

    async def _read_request_by_id(self, request_id: str, *, replayed: bool) -> InteractiveRequestResponse:
        def read_sync() -> InteractiveRequestResponse:
            with closing(_connect_rw(self.db_path)) as conn:
                row = conn.execute(
                    "SELECT * FROM interactive_requests WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
                if row is None:
                    raise RouterError("NOT_FOUND")
                return _read_request_response(conn, row, replayed=replayed)

        return await asyncio.to_thread(read_sync)

    async def get_task_status(self, task_id: str, *, token: str | None) -> TaskInspectionResponse:
        """Inspect task status, terminal WorkerResult, linked approvals, and audit events."""
        self.authorize(token)
        try:
            validated_id = _ID.validate_python(task_id, strict=True)
        except ValidationError:
            raise RouterError("INVALID_INPUT") from None
        await self.orchestrator.drain_post_complete()

        def read_sync() -> TaskInspectionResponse:
            try:
                initialize_database(self.db_path)
                with closing(_connect_rw(self.db_path)) as conn:
                    return _read_task_inspection(conn, validated_id)
            except RouterError:
                raise
            except sqlite3.Error:
                raise RouterError("PERSISTENCE_UNAVAILABLE") from None

        return await asyncio.to_thread(read_sync)


@asynccontextmanager
async def open_interactive_application(
    *,
    business_path,
    operator: OperatorConfig,
    checkpoint_path=None,
    reviewer: ReviewerConfig | None = None,
    retrieve=None,
    evidence_authority=None,
    orchestrator: AsyncOrchestrator | None = None,
    scheduler_config: SchedulerConfig | None = None,
    router_classifier: Callable[[TaskRequest], Awaitable[RouterDecision]] = classify_natural_language_request,
):
    """Open an InteractiveApplication with single-owner AsyncOrchestrator lifecycle."""
    if not business_path:
        raise RouterError("PERSISTENCE_UNAVAILABLE")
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

        completion: CompletionService | None = None
        workflow: ReviewWorkflow | None = None
        if reviewer is not None and checkpoint_path:
            approval_app = await resources.enter_async_context(
                open_approval_application(
                    business_path=business_path,
                    checkpoint_path=checkpoint_path,
                    reviewer=reviewer,
                    retrieve=retrieve,
                    evidence_authority=evidence_authority,
                    orchestrator=orchestrator,
                )
            )
            completion = approval_app.workflow.completion
            workflow = approval_app.workflow
            if orchestrator.evidence_authority is None:
                orchestrator.evidence_authority = completion.evidence_authority
        elif reviewer is not None and not checkpoint_path:
            raise RouterError("PERSISTENCE_UNAVAILABLE")

        if owns_orchestrator:
            await orchestrator.start()

        app = InteractiveApplication(
            business_path,
            orchestrator=orchestrator,
            operator=operator,
            completion=completion,
            workflow=workflow,
            router_classifier=router_classifier,
        )
        try:
            yield app
        finally:
            if owns_orchestrator:
                await orchestrator.shutdown()
