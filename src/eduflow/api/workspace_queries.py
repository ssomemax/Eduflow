"""Read-only workspace projections over the EduFlow business ledger."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
from typing import Literal

from pydantic import BaseModel

from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import ActionType, ApprovalDecision, ApprovalRequest, ApprovalStatus, ExecutionReceipt, Identifier, UtcTimestamp
from eduflow.approval.service import _decision, _find_receipt, _load_approval
from eduflow.orchestration.scheduler_schemas import OriginType, ScheduledWorkerType, TaskStatus
from eduflow.orchestration.schemas import TaskSnapshot, WorkerResult
from eduflow.router.application import _read_task_inspection
from eduflow.router.nl_schemas import TaskInspectionResponse
from eduflow.workers.specialist_schemas import GradingOutcome, GradingRequest, GradingResult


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


class RunDetail(BaseModel):
    task: TaskInspectionResponse
    reviews: list[ReviewSummary]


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
    decision: ApprovalDecision | None
    receipt: ExecutionReceipt | None
    course_name: str | None = None
    learner_name: str | None = None


class AssignmentEventSummary(BaseModel):
    event_id: Identifier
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
        return RunDetail(task=task, reviews=reviews)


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


def _read_grading_evidence(conn: sqlite3.Connection, task_id: str) -> tuple[GradingRequest | None, GradingResult | None]:
    row = conn.execute("""
        SELECT a.task_json, r.outcome_json
        FROM admitted_completion_tasks AS a LEFT JOIN application_task_results AS r USING (task_id)
        WHERE a.task_id = ?
    """, (task_id,)).fetchone()
    if row is None:
        return None, None
    request = TaskSnapshot.model_validate_json(row["task_json"]).input
    if not isinstance(request, GradingRequest):
        return None, None
    if row["outcome_json"] is None:
        return request, None
    output = WorkerResult.model_validate_json(row["outcome_json"]).output
    return request, output.result if isinstance(output, GradingOutcome) else None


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
        grading_input, grading_result = _read_grading_evidence(conn, approval.proposal.origin_id)
        return ReviewDetail(
            approval=approval,
            grading_input=grading_input,
            grading_result=grading_result,
            decision=_read_decision(conn, approval),
            receipt=_find_receipt(conn, approval.action_id),
        )


def read_assignment_events(db_path: Path, limit: int) -> list[AssignmentEventSummary]:
    return _read_rows(db_path, AssignmentEventSummary, """
        SELECT e.event_id, e.entity_id, e.entity_revision, e.disposition, e.received_at, r.task_id
        FROM trigger_events AS e LEFT JOIN trigger_dispatch_reservations AS r USING (event_id)
        WHERE e.event_type = 'ASSIGNMENT_SUBMISSION'
        ORDER BY e.received_at DESC, e.event_id DESC LIMIT ?
    """, limit)
