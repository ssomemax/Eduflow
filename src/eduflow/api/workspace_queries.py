"""Read-only workspace projections over the EduFlow business ledger."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
from typing import Literal

from pydantic import BaseModel

from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import ActionType, ApprovalDecision, ApprovalRequest, ApprovalStatus, ExecutionReceipt, Identifier, UtcTimestamp
from eduflow.approval.service import ApprovalService, _decision, _find_receipt, _load_approval
from eduflow.orchestration.scheduler_schemas import OriginType, ScheduledWorkerType, TaskStatus
from eduflow.orchestration.schemas import TaskSnapshot, WorkerResult
from eduflow.router.application import _read_task_inspection
from eduflow.router.nl_schemas import TaskInspectionResponse
from eduflow.triggers.schemas import TriggerEventType
from eduflow.workers.specialist_schemas import GradingOutcome, GradingRequest, GradingResult, LessonRequest, RiskPreparationContext


class RunSummary(BaseModel):
    task_id: Identifier
    origin_type: OriginType
    origin_id: Identifier
    worker_type: ScheduledWorkerType
    status: TaskStatus
    created_at: UtcTimestamp
    error_code: str | None


class ReviewSummary(BaseModel):
    approval_id: Identifier
    action_type: ActionType
    status: ApprovalStatus
    executed_at: UtcTimestamp | None


class LedgerTotals(BaseModel):
    """Row counts read from the business ledger inside the same read-only snapshot."""
    tasks: int | None
    recorded_grades: int
    simulated_deliveries: int
    execution_receipts: int


class ActionLedger(BaseModel):
    """Writes actually bound to the viewed action(s), counted rather than inferred from status."""
    totals: LedgerTotals
    action_receipts: int
    action_deliveries: int
    target_grade_revision: int | None = None


class WorkerTraceEvent(BaseModel):
    """One model-layer ledger row, reduced to bounded summary fields: no prompts, drafts or model text."""
    event_number: int
    kind: str
    created_at: UtcTimestamp
    task: str | None = None
    model_tag: str | None = None
    attempt: int | None = None
    call_number: int | None = None
    usage: dict[str, int | None] | None = None
    criteria: list[dict] | None = None
    error_code: str | None = None
    stage: str | None = None
    passed: bool | None = None


class RunDetail(BaseModel):
    task: TaskInspectionResponse
    reviews: list[ReviewSummary]
    grading_input: GradingRequest | None = None
    grading_result: GradingResult | None = None
    ledger: ActionLedger | None = None
    worker_events: list[WorkerTraceEvent] = []


class ReviewInboxItem(ReviewSummary):
    student_id: Identifier
    course_id: Identifier
    task_id: Identifier
    created_at: UtcTimestamp
    course_name: str | None = None
    learner_name: str | None = None


class ReviewDetail(BaseModel):
    approval: ApprovalRequest
    grading_input: GradingRequest | None
    grading_result: GradingResult | None
    risk_context: RiskPreparationContext | None = None
    decision: ApprovalDecision | None
    receipt: ExecutionReceipt | None
    course_name: str | None = None
    learner_name: str | None = None
    ledger: ActionLedger | None = None
    thread_active_approval_id: Identifier | None = None
    replaces_approval_id: Identifier | None = None
    replacement_approval_id: Identifier | None = None


class ExecutionCheck(BaseModel):
    """What POST /actions/{id}/execute would answer right now, computed on a read-only snapshot."""
    approval_id: Identifier
    action_id: Identifier
    approval_status: ApprovalStatus
    would_write: bool
    code: str | None
    ledger: ActionLedger


class TriggerEventSummary(BaseModel):
    event_id: Identifier
    event_type: TriggerEventType
    entity_id: Identifier
    entity_revision: int
    disposition: Literal["RESERVED", "SUPERSEDED", "NO_DISPATCH"]
    task_id: Identifier | None
    received_at: UtcTimestamp


@contextmanager
def _read_snapshot(db_path: Path | str):
    with closing(sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        yield conn


def _read_rows[Row: BaseModel](
    db_path: Path | str, model: type[Row], statement: str, limit: int,
) -> list[Row]:
    with _read_snapshot(db_path) as conn:
        return [model.model_validate(dict(row)) for row in conn.execute(statement, (limit,))]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def _ledger_totals(conn: sqlite3.Connection) -> LedgerTotals:
    # Table names are source-code constants, never request input.
    def count(table: str) -> int:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    return LedgerTotals(
        tasks=count("tasks") if _table_exists(conn, "tasks") else None,
        recorded_grades=count("recorded_grades"),
        simulated_deliveries=count("simulated_deliveries"),
        execution_receipts=count("approval_execution_receipts"),
    )


def _action_ledger(conn: sqlite3.Connection, action_ids: list[str], grade_target=None) -> ActionLedger:
    marks = ",".join("?" * len(action_ids))
    receipts = deliveries = 0
    if action_ids:
        receipts = conn.execute(
            f"SELECT count(*) FROM approval_execution_receipts WHERE action_id IN ({marks})", action_ids,
        ).fetchone()[0]
        deliveries = conn.execute(
            f"SELECT count(*) FROM simulated_deliveries WHERE action_id IN ({marks})", action_ids,
        ).fetchone()[0]
    revision = None
    if grade_target is not None:
        row = conn.execute("""
            SELECT grade_revision FROM recorded_grades
            WHERE student_id = ? AND course_id = ? AND assignment_id = ?
        """, (grade_target.student_id, grade_target.course_id, grade_target.assignment_id)).fetchone()
        revision = row[0] if row is not None else None
    return ActionLedger(totals=_ledger_totals(conn), action_receipts=receipts, action_deliveries=deliveries,
                        target_grade_revision=revision)


def read_ledger_totals(db_path: Path | str) -> LedgerTotals:
    with _read_snapshot(db_path) as conn:
        return _ledger_totals(conn)


def read_runs(db_path: Path, limit: int) -> list[RunSummary]:
    return _read_rows(db_path, RunSummary, """
        SELECT task_id, origin_type, origin_id, worker_type, status, created_at, error_code
        FROM tasks ORDER BY created_at DESC, task_id DESC LIMIT ?
    """, limit)


def read_run_detail(db_path: Path, task_id: str) -> RunDetail:
    with _read_snapshot(db_path) as conn:
        task = _read_task_inspection(conn, task_id)
        reviews = [
            ReviewSummary.model_validate(dict(row))
            for row in conn.execute("""
                SELECT a.approval_id, p.action_type, a.status, a.executed_at
                FROM approval_requests AS a JOIN proposed_actions AS p USING (action_id)
                WHERE p.origin_id = ? AND p.origin_type = 'TASK'
                ORDER BY a.created_at, a.approval_id
            """, (task_id,))
        ]
        grading_input, grading_result, _ = (
            _read_task_evidence(conn, task_id) if task.worker_type == "ASSIGNMENT_GRADING" else (None, None, None)
        )
        action_ids = [row[0] for row in conn.execute(
            "SELECT action_id FROM proposed_actions WHERE origin_id = ? AND origin_type = 'TASK'", (task_id,),
        )]
        worker_events = [] if task.worker_type == "RAG_QA" else _read_worker_events(conn, task_id)
        return RunDetail(task=task, reviews=reviews, grading_input=grading_input, grading_result=grading_result,
                         ledger=_action_ledger(conn, action_ids), worker_events=worker_events)


def _read_worker_events(conn: sqlite3.Connection, run_id: str) -> list[WorkerTraceEvent]:
    # Specialist Workers use the scheduler task_id as their run_id. Only summary paths are projected.
    rows = conn.execute("""
        SELECT event_number, kind, created_at,
            json_extract(payload_json, '$.task') AS task,
            json_extract(payload_json, '$.model_tag') AS model_tag,
            json_extract(payload_json, '$.attempt') AS attempt,
            json_extract(payload_json, '$.call_number') AS call_number,
            json_extract(payload_json, '$.usage') AS usage,
            json_extract(payload_json, '$.criteria') AS criteria,
            json_extract(payload_json, '$.error_code') AS error_code,
            json_extract(payload_json, '$.stage') AS stage,
            json_extract(payload_json, '$.evaluation.passed') AS passed
        FROM worker_events WHERE run_id = ? ORDER BY event_number
    """, (run_id,))
    return [WorkerTraceEvent.model_validate({
        **dict(row),
        "usage": json.loads(row["usage"]) if row["usage"] is not None else None,
        "criteria": json.loads(row["criteria"]) if row["criteria"] is not None else None,
        "passed": bool(row["passed"]) if row["passed"] is not None else None,
    }) for row in rows]


def read_review_inbox(db_path: Path | str, limit: int) -> list[ReviewInboxItem]:
    return _read_rows(db_path, ReviewInboxItem, """
        SELECT a.approval_id, p.action_type, a.status, a.executed_at, a.created_at, p.origin_id AS task_id,
            json_extract(p.proposal_json, '$.target.student_id') AS student_id,
            json_extract(p.proposal_json, '$.target.course_id') AS course_id
        FROM approval_requests AS a JOIN proposed_actions AS p USING (action_id)
        ORDER BY CASE a.status WHEN 'PENDING_APPROVAL' THEN 0 WHEN 'APPROVED' THEN 1 ELSE 2 END,
            a.created_at DESC, a.approval_id DESC
        LIMIT ?
    """, limit)


def _read_task_evidence(conn: sqlite3.Connection, task_id: str) -> tuple[GradingRequest | None, GradingResult | None, RiskPreparationContext | None]:
    row = conn.execute("""
        SELECT a.task_json, r.outcome_json
        FROM admitted_completion_tasks AS a LEFT JOIN application_task_results AS r USING (task_id)
        WHERE a.task_id = ?
    """, (task_id,)).fetchone()
    if row is None:
        return None, None, None
    request = TaskSnapshot.model_validate_json(row["task_json"]).input
    if isinstance(request, LessonRequest):
        return None, None, request.risk_context
    if not isinstance(request, GradingRequest):
        return None, None, None
    if row["outcome_json"] is None:
        return request, None, None
    output = WorkerResult.model_validate_json(row["outcome_json"]).output
    return request, output.result if isinstance(output, GradingOutcome) else None, None


def _read_decision(conn: sqlite3.Connection, approval: ApprovalRequest) -> ApprovalDecision | None:
    if approval.decision_id is None:
        return None
    row = conn.execute("SELECT * FROM approval_decisions WHERE decision_id = ?", (approval.decision_id,)).fetchone()
    if row is None:
        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE")
    return _decision(row)


def read_review_detail(db_path: Path | str, approval_id: str) -> ReviewDetail:
    with _read_snapshot(db_path) as conn:
        approval = _load_approval(conn, approval_id)
        grading_input, grading_result, risk_context = _read_task_evidence(conn, approval.proposal.origin_id)
        target = approval.proposal.target
        is_grade = approval.proposal.action_type == "CHANGE_RECORDED_GRADE"
        replaces = conn.execute(
            "SELECT original_approval_id FROM approval_feedback_replacements WHERE replacement_approval_id = ?",
            (approval_id,),
        ).fetchone()
        replacement = conn.execute(
            "SELECT replacement_approval_id FROM approval_feedback_replacements WHERE original_approval_id = ?",
            (approval_id,),
        ).fetchone()
        # Earliest still-pending approval on the same review thread: the one the graph is paused on.
        active = conn.execute("""
            SELECT approval_id FROM approval_requests
            WHERE thread_id = ? AND status = 'PENDING_APPROVAL'
            ORDER BY created_at, approval_id LIMIT 1
        """, (approval.thread_id,)).fetchone()
        return ReviewDetail(
            approval=approval,
            grading_input=grading_input,
            grading_result=grading_result,
            risk_context=risk_context,
            decision=_read_decision(conn, approval),
            receipt=_find_receipt(conn, approval.action_id),
            ledger=_action_ledger(conn, [approval.action_id], target if is_grade else None),
            thread_active_approval_id=active[0] if active is not None else None,
            replaces_approval_id=replaces[0] if replaces is not None else None,
            replacement_approval_id=replacement[0] if replacement is not None else None,
        )


def read_execution_check(db_path: Path | str, approval_id: str) -> ExecutionCheck:
    # mode=ro: even a future change to the shared gate cannot turn this pre-check into a write.
    with _read_snapshot(db_path) as conn:
        approval = _load_approval(conn, approval_id)
        code = None
        if _find_receipt(conn, approval.action_id) is not None:
            code = "ALREADY_EXECUTED"
        else:
            try:
                ApprovalService.execution_gate(conn, approval)
            except ApprovalServiceError as error:
                code = error.code
        is_grade = approval.proposal.action_type == "CHANGE_RECORDED_GRADE"
        return ExecutionCheck(
            approval_id=approval.approval_id, action_id=approval.action_id, approval_status=approval.status,
            would_write=code is None, code=code,
            ledger=_action_ledger(conn, [approval.action_id], approval.proposal.target if is_grade else None),
        )


def read_trigger_events(db_path: Path, limit: int) -> list[TriggerEventSummary]:
    return _read_rows(db_path, TriggerEventSummary, """
        SELECT e.event_id, e.event_type, e.entity_id, e.entity_revision, e.disposition, e.received_at,
            COALESCE(r.task_id, d.task_id) AS task_id
        FROM trigger_events AS e
        LEFT JOIN trigger_dispatch_reservations AS r ON r.event_id = e.event_id
        LEFT JOIN risk_event_evaluations AS re ON re.event_id = e.event_id
        LEFT JOIN risk_case_dispatches AS d ON d.case_id = re.case_id AND d.case_revision = re.case_revision
        ORDER BY e.received_at DESC, e.event_id DESC LIMIT ?
    """, limit)
