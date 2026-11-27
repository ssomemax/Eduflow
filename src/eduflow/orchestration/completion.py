"""Accept Worker results and proposal candidates at one SQLite boundary."""
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
import json
import sqlite3
from uuid import NAMESPACE_URL, uuid5

from pydantic import TypeAdapter, ValidationError

from eduflow.api.schemas import ChatResponse
from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import Identifier, MessageTarget, ProposedAction
from eduflow.approval.service import ApprovalService, _now
from eduflow.workers.evidence_gate import check_evidence, count_met, validate_risk_context
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.lesson_preparation import _build_citation_catalog
from eduflow.workers.specialist_schemas import (
    GradingDraft, GradingOutcome, GradingRequest, LessonRequest, LessonResult, RuleViolation,
)

from .schemas import SafeGraphError, TaskSnapshot, WorkerResult

_IDENTIFIER = TypeAdapter(Identifier)


def _encode(value) -> str:
    return json.dumps(value.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def _scope(req: GradingRequest):
    return req.student_id, req.course_id, req.assignment_id


def _validate_grading_source(conn, req):
    source = conn.execute("""
        SELECT s.student_id, s.course_id, s.assignment_id, s.submission_revision,
               s.rubric_id, s.rubric_version, r.maximum_score
        FROM approval_current_submissions AS s
        JOIN approval_rubric_versions AS r
          ON (r.rubric_id,r.rubric_version,r.course_id,r.assignment_id)
           = (s.rubric_id,s.rubric_version,s.course_id,s.assignment_id)
        WHERE s.submission_id=?
    """, (req.submission_id,)).fetchone()
    maximum = float(sum(Decimal(str(criterion.maximum)) for criterion in req.rubric.criteria))
    if source is None or tuple(source) != (
        *_scope(req), req.submission_revision, req.rubric.rubric_id, req.rubric.version, maximum,
    ):
        raise ApprovalServiceError("INVALID_TASK_SPEC")


def _verified_grade(task, output):
    if not isinstance(output, GradingOutcome) or output.status != "proposed" or output.result is None:
        raise ApprovalServiceError("INVALID_WORKER_RESULT")
    if output.run_id != task.task_id:
        raise ApprovalServiceError("INVALID_WORKER_RESULT")
    result = output.result
    try:
        draft = GradingDraft.model_validate(result.model_dump(exclude={"proposed_score", "maximum_score"}))
        checked = validate_grading_draft(draft, task.input)
    except (RuleViolation, ValidationError):
        raise ApprovalServiceError("INVALID_WORKER_RESULT") from None
    if checked != result:
        raise ApprovalServiceError("INVALID_WORKER_RESULT")
    return checked


def _proposals(task, admitted, grade):
    req = task.input
    source = dict(submission_id=req.submission_id, submission_revision=req.submission_revision,
                  rubric_id=req.rubric.rubric_id, rubric_version=req.rubric.version)

    def proposal(key, action_type, target, payload, preconditions, reason):
        return ProposedAction.model_validate(dict(
            action_id=str(uuid5(NAMESPACE_URL, f"eduflow:completion:{key}:{task.task_id}")),
            correlation_id=admitted["correlation_id"], origin_type="TASK", origin_id=task.task_id,
            proposal_key=key, action_type=action_type, target=target, payload=payload,
            preconditions=preconditions, reason=reason,
        ))

    proposals = [proposal(
        "grade", "CHANGE_RECORDED_GRADE",
        dict(student_id=req.student_id, course_id=req.course_id, assignment_id=req.assignment_id),
        dict(proposed_score=grade.proposed_score, maximum_score=grade.maximum_score),
        dict(kind="grade", expected_grade_revision=admitted["expected_grade_revision"], **source),
        "Review the proposed grade for this submission.",
    )]
    if admitted["recipient_json"] is not None:
        target = MessageTarget.model_validate_json(admitted["recipient_json"])
        proposals.append(proposal(
            "message", "RELEASE_MESSAGE", target, dict(body=grade.feedback_draft),
            dict(kind="grading_feedback", **source), "Review the draft feedback for this submission.",
        ))
    return proposals


def _risk_proposals(conn: sqlite3.Connection, task: TaskSnapshot, admitted, lesson: LessonResult) -> list[ProposedAction]:
    req = task.input
    assert isinstance(req, LessonRequest) and req.risk_context is not None
    if admitted["recipient_json"] is None or lesson.intervention_message_draft is None:
        return []
    risk = req.risk_context
    row = conn.execute(
        """
        SELECT c.current_case_revision, r.qualifies, r.policy_version, r.evidence_fingerprint
        FROM risk_cases AS c
        JOIN risk_case_revisions AS r
          ON r.case_id = c.case_id AND r.case_revision = c.current_case_revision
        WHERE c.case_id = ?
        """,
        (risk.case_id,),
    ).fetchone()
    if row is None:
        raise ApprovalServiceError("RISK_AUTHORITY_UNAVAILABLE")
    if (
        row["current_case_revision"] != risk.case_revision
        or row["qualifies"] != 1
        or row["policy_version"] != risk.policy_version
    ):
        raise ApprovalServiceError("STALE_TARGET")
    target = MessageTarget.model_validate_json(admitted["recipient_json"])
    return [
        ProposedAction.model_validate(
            dict(
                action_id=str(uuid5(NAMESPACE_URL, f"eduflow:completion:risk_message:{task.task_id}")),
                correlation_id=admitted["correlation_id"],
                origin_type="TASK",
                origin_id=task.task_id,
                proposal_key="risk_message",
                action_type="RELEASE_MESSAGE",
                target=target,
                payload=dict(body=lesson.intervention_message_draft),
                preconditions=dict(
                    kind="risk_intervention",
                    case_id=risk.case_id,
                    case_revision=risk.case_revision,
                    evidence_fingerprint=row["evidence_fingerprint"],
                    policy_version=row["policy_version"],
                ),
                reason="Review the proposed academic-risk intervention message before release.",
            )
        )
    ]


class CompletionService:
    def __init__(self, approvals: ApprovalService, *, evidence_authority=None):
        self.approvals = approvals
        self.evidence_authority = evidence_authority

    @contextmanager
    def _read(self):
        try:
            with self.approvals._connection() as conn:
                yield conn
        except sqlite3.Error:
            raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE") from None

    def admit_fixture(
        self, task: TaskSnapshot, *, thread_id: str, correlation_id: str,
        recipient: MessageTarget | None = None,
    ) -> None:
        """Trusted synthetic fixture seam, with no request or Worker-output access."""
        with self.approvals._write() as conn:
            self.stage_task_snapshot(conn, task, thread_id=thread_id, correlation_id=correlation_id, recipient=recipient)

    def stage_task_snapshot(
        self, conn: sqlite3.Connection, task: TaskSnapshot, *, thread_id: str, correlation_id: str,
        recipient: MessageTarget | None = None,
    ) -> None:
        """Persist a trusted input and capture the grade precondition in the caller's write transaction."""
        if not conn.in_transaction:
            raise RuntimeError("Staging a completion snapshot requires an active write transaction")
        try:
            task = TaskSnapshot.model_validate(task.model_dump())
            for value in (task.task_id, task.request_id, thread_id, correlation_id):
                _IDENTIFIER.validate_python(value, strict=True)
            recipient = MessageTarget.model_validate(recipient.model_dump()) if recipient is not None else None
        except (AttributeError, ValidationError):
            raise ApprovalServiceError("INVALID_TASK_SPEC") from None
        is_risk_lesson = (
            task.worker_type == "LESSON_PREPARATION"
            and isinstance(task.input, LessonRequest)
            and task.input.risk_context is not None
        )
        if task.worker_type == "UNKNOWN" or task.position > 9 or (
            recipient is not None and task.worker_type != "ASSIGNMENT_GRADING" and not is_risk_lesson
        ):
            raise ApprovalServiceError("INVALID_TASK_SPEC")
        if conn.execute("SELECT 1 FROM admitted_completion_tasks WHERE thread_id=? AND started=1",
                        (thread_id,)).fetchone():
            raise ApprovalServiceError("INVALID_TASK_SPEC")
        revision = None
        if isinstance(task.input, GradingRequest):
            _validate_grading_source(conn, task.input)
            grade = conn.execute("""
                SELECT grade_revision FROM recorded_grades
                WHERE (student_id,course_id,assignment_id) = (?, ?, ?)
            """, _scope(task.input)).fetchone()
            revision = grade[0] if grade else None
        recipient_scope = (
            _scope(task.input)[:2]
            if isinstance(task.input, GradingRequest)
            else (
                (task.input.risk_context.student_id, task.input.risk_context.course_id)
                if is_risk_lesson
                else None
            )
        )
        if recipient is not None and (
            recipient_scope is None
            or (recipient.student_id, recipient.course_id) != recipient_scope
            or not conn.execute("""
                SELECT 1 FROM approved_synthetic_recipients WHERE
                (student_id,course_id,recipient_id,recipient_kind) = (?, ?, ?, ?)
            """, (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind)).fetchone()
        ):
            raise ApprovalServiceError("INVALID_TASK_SPEC")
        conn.execute("""
            INSERT INTO admitted_completion_tasks
              (task_id,thread_id,correlation_id,position,task_json,recipient_json,expected_grade_revision)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (task.task_id, thread_id, correlation_id, task.position, _encode(task),
              _encode(recipient) if recipient else None, revision))

    def claim(self, thread_id: str, request_id: str) -> None:
        """Claim once before dispatch. Recovery never changes this marker."""
        with self.approvals._write() as conn:
            rows = conn.execute("SELECT * FROM admitted_completion_tasks WHERE thread_id=?",
                                (thread_id,)).fetchall()
            if (
                not rows
                or len({row["correlation_id"] for row in rows}) != 1
                or any(TaskSnapshot.model_validate_json(row["task_json"]).request_id != request_id for row in rows)
            ):
                raise ApprovalServiceError("INVALID_TASK_SPEC")
            if any(row["started"] for row in rows):
                raise ApprovalServiceError("WORKFLOW_INTERRUPTED")
            conn.execute("UPDATE admitted_completion_tasks SET started=1 WHERE thread_id=?", (thread_id,))

    def bind(self, thread_id: str, tasks: list[TaskSnapshot]) -> tuple[list[TaskSnapshot], str]:
        with self._read() as conn:
            rows = conn.execute("""
                SELECT task_json, correlation_id FROM admitted_completion_tasks
                WHERE thread_id=? AND started=1 ORDER BY position
            """, (thread_id,)).fetchall()
        trusted = [TaskSnapshot.model_validate_json(row["task_json"]) for row in rows]
        if not trusted or len(tasks) != len(trusted) or any(
            received.model_dump(exclude={"task_id"}) != expected.model_dump(exclude={"task_id"})
            for received, expected in zip(tasks, trusted, strict=True)
        ):
            raise ApprovalServiceError("INVALID_TASK_SPEC")
        return trusted, rows[0]["correlation_id"]

    def complete(self, result: WorkerResult, *, thread_id: str, correlation_id: str) -> WorkerResult:
        try:
            result = WorkerResult.model_validate(result.model_dump())
        except (AttributeError, ValidationError):
            raise ApprovalServiceError("INVALID_WORKER_RESULT") from None
        with self.approvals._write() as conn:
            return self.complete_in_transaction(conn, result, thread_id=thread_id, correlation_id=correlation_id)

    def complete_in_transaction(
        self, conn: sqlite3.Connection, result: WorkerResult, *, thread_id: str, correlation_id: str,
    ) -> WorkerResult:
        """Validate and persist a terminal WorkerResult inside the caller's open SQLite write transaction."""
        if not conn.in_transaction:
            raise RuntimeError("Completing a task requires an active write transaction")
        try:
            result = WorkerResult.model_validate(result.model_dump())
        except (AttributeError, ValidationError):
            raise ApprovalServiceError("INVALID_WORKER_RESULT") from None
        admitted = conn.execute("""
            SELECT * FROM admitted_completion_tasks WHERE task_id=? AND thread_id=? AND started=1
        """, (result.task_id, thread_id)).fetchone()
        if admitted is None or admitted["correlation_id"] != correlation_id:
            raise ApprovalServiceError("INVALID_TASK_SPEC")
        task = TaskSnapshot.model_validate_json(admitted["task_json"])
        # Replay compares the candidate without storing rejected partial material as a result.
        candidate = sha256(_encode(result).encode("utf-8")).hexdigest()
        existing = conn.execute(
            "SELECT * FROM application_task_results WHERE task_id=?", (task.task_id,),
        ).fetchone()
        if existing is not None:
            if existing["candidate_sha256"] != candidate and _encode(result) != existing["outcome_json"]:
                raise ApprovalServiceError("IDEMPOTENCY_CONFLICT")
            return WorkerResult.model_validate_json(existing["outcome_json"])
        canonical = self._validate_result(task, result)
        now = _now().isoformat()
        conn.execute("""
            INSERT INTO application_task_results (task_id,candidate_sha256,outcome_json,status,completed_at)
            VALUES (?, ?, ?, ?, ?)
        """, (task.task_id, candidate, _encode(canonical), canonical.status, now))
        proposals: list[ProposedAction] = []
        if canonical.status == "SUCCEEDED" and task.worker_type == "ASSIGNMENT_GRADING":
            try:
                proposals = _proposals(task, admitted, canonical.output.result)
            except ValidationError:
                raise ApprovalServiceError("INVALID_PROPOSAL") from None
        elif (
            canonical.status == "SUCCEEDED"
            and task.worker_type == "LESSON_PREPARATION"
            and isinstance(task.input, LessonRequest)
            and task.input.risk_context is not None
        ):
            try:
                proposals = _risk_proposals(conn, task, admitted, canonical.output)
            except ValidationError:
                raise ApprovalServiceError("INVALID_PROPOSAL") from None
        if proposals:
            conn.execute("""
                INSERT INTO accepted_approval_tasks (task_id,correlation_id,thread_id,worker_type,proposals_json)
                VALUES (?, ?, ?, ?, ?)
            """, (task.task_id, admitted["correlation_id"], thread_id, task.worker_type,
                  json.dumps([p.model_dump(mode="json") for p in proposals])))
            for proposal in proposals:
                self.approvals._accept_proposal(conn, proposal, thread_id=thread_id)
        conn.execute("INSERT INTO task_completion_audit VALUES (?, ?, ?, ?)",
                     (task.task_id, admitted["correlation_id"], canonical.status, now))
        return canonical

    def _validate_result(self, task: TaskSnapshot, result: WorkerResult) -> WorkerResult:
        if (result.request_id, result.worker_type) != (task.request_id, task.worker_type):
            raise ApprovalServiceError("INVALID_WORKER_RESULT")
        if isinstance(task.input, GradingRequest) and (
            result.assignment_id, result.submission_id, result.submission_revision
        ) != (task.input.assignment_id, task.input.submission_id, task.input.submission_revision):
            raise ApprovalServiceError("INVALID_WORKER_RESULT")
        if result.clarification is not None or result.status == "CLARIFICATION_REQUIRED":
            raise ApprovalServiceError("INVALID_WORKER_RESULT")
        if result.status == "INCOMPLETE":
            return result.model_copy(update={
                "status": "FAILED", "output": None,
                "error": SafeGraphError(code="WORKER_FAILED", message="Worker output was incomplete"),
            })
        if result.status != "SUCCEEDED":
            if result.output is not None or result.error is None:
                raise ApprovalServiceError("INVALID_WORKER_RESULT")
            return result
        if result.error is not None:
            raise ApprovalServiceError("INVALID_WORKER_RESULT")
        if task.worker_type == "ASSIGNMENT_GRADING":
            _verified_grade(task, result.output)
        elif task.worker_type == "RAG_QA":
            if not isinstance(result.output, ChatResponse):
                raise ApprovalServiceError("INVALID_WORKER_RESULT")
        else:
            if not isinstance(result.output, LessonResult) or not result.output.complete or result.output.run_id != task.task_id:
                raise ApprovalServiceError("INVALID_WORKER_RESULT")
            if task.input.operation == "ATTAINMENT_COUNT":
                if self.evidence_authority is None or result.output.kind != "attainment_count":
                    raise ApprovalServiceError("INVALID_WORKER_RESULT")
                decision = check_evidence(task.input, self.evidence_authority)
                if decision.verified is None or result.output.attainment_result != count_met(
                    task.input.attainment_query, decision.verified,
                ):
                    raise ApprovalServiceError("INVALID_WORKER_RESULT")
                return result
            if result.output.kind != "preparation":
                raise ApprovalServiceError("INVALID_WORKER_RESULT")
            risk = None
            if task.input.risk_context is not None:
                if self.evidence_authority is None:
                    raise ApprovalServiceError("INVALID_WORKER_RESULT")
                risk = validate_risk_context(task.input, self.evidence_authority)
            elif result.output.intervention_message_draft is not None:
                raise ApprovalServiceError("INVALID_WORKER_RESULT")
            catalog = _build_citation_catalog(task.input.context, risk)
            if any(not set(step.evidence_refs) <= catalog.keys() for step in result.output.completed_steps):
                raise ApprovalServiceError("INVALID_WORKER_RESULT")
        return result

    def outcomes(self, thread_id: str) -> list[WorkerResult]:
        with self._read() as conn:
            rows = conn.execute("""
                SELECT r.outcome_json FROM admitted_completion_tasks AS a
                LEFT JOIN application_task_results AS r USING(task_id)
                WHERE a.thread_id=? ORDER BY a.position
            """, (thread_id,)).fetchall()
        if not rows or any(row["outcome_json"] is None for row in rows):
            raise ApprovalServiceError("WORKFLOW_INTERRUPTED")
        return [WorkerResult.model_validate_json(row["outcome_json"]) for row in rows]
