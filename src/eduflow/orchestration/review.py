"""Internal authenticated review orchestration. Effects stay in ApprovalService."""
import asyncio
import sqlite3
from dataclasses import dataclass
from typing import NamedTuple
from uuid import uuid4

from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt
from langsmith import tracing_context
from pydantic import ValidationError

from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import ApprovalDecision, ApprovalRequest, DecisionInput
from eduflow.approval.service import ReviewerPrincipal, _decision, _decision_for_key, _replacement_for_decision, _review, _REVIEW_SQL

from .completion import CompletionService
from .schemas import GraphRequest, WorkerResult


class ReviewProgress(NamedTuple):
    outcomes: list[WorkerResult]
    pending: dict | None
    interrupt_id: str | None


class CommittedReviewDecision(NamedTuple):
    decision: ApprovalDecision
    thread_id: str
    progress: ReviewProgress | None
    continuation_error: ApprovalServiceError | None


@dataclass(frozen=True)
class ReviewResumeContext:
    """Ephemeral identity of the pause verified by the authenticated controller."""

    thread_id: str
    approval_id: str
    action_id: str
    interrupt_id: str


def _display(approval: ApprovalRequest) -> dict:
    return {
        "thread_id": approval.thread_id, "approval_id": approval.approval_id,
        "action_id": approval.action_id, "correlation_id": approval.correlation_id,
        "proposal": approval.proposal.model_dump(mode="json"),
    }


class ReviewLedger:
    """Read authoritative proposals, replacements and decisions for one review thread."""

    def __init__(self, completion: CompletionService):
        self.completion = completion

    def matches_subject(self, subject: dict, thread_id: str) -> bool:
        if not isinstance(subject, dict) or type(subject.get("approval_id")) is not str:
            return False
        with self.completion._read() as conn:
            row = conn.execute(_REVIEW_SQL + """
                JOIN admitted_completion_tasks AS t ON t.task_id=p.origin_id AND t.thread_id=a.thread_id
                JOIN application_task_results AS result ON result.task_id=t.task_id
                WHERE a.approval_id=? AND a.thread_id=? AND result.status='SUCCEEDED'
            """, (subject["approval_id"], thread_id)).fetchone()
        return row is not None and subject == _display(_review(row))

    def next_pending(self, thread_id: str) -> dict | None:
        with self.completion._read() as conn:
            rows = conn.execute(_REVIEW_SQL + """
                JOIN admitted_completion_tasks AS t ON t.task_id=p.origin_id AND t.thread_id=a.thread_id
                JOIN application_task_results AS result ON result.task_id=t.task_id
                LEFT JOIN approval_feedback_replacements AS edit ON edit.replacement_action_id=a.action_id
                WHERE a.thread_id=? AND result.status='SUCCEEDED' AND edit.replacement_action_id IS NULL
                ORDER BY t.position, CASE p.action_type WHEN 'CHANGE_RECORDED_GRADE' THEN 0 ELSE 1 END,
                         p.proposal_key
            """, (thread_id,)).fetchall()
            for row in rows:
                while row["status"] == "REJECTED" and row["decision_id"] is not None:
                    successor = _replacement_for_decision(conn, row["decision_id"])
                    if successor is None:
                        break
                    row = conn.execute(_REVIEW_SQL + " WHERE a.approval_id=? AND a.thread_id=?",
                                       (successor, thread_id)).fetchone()
                    if row is None:
                        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE")
                if row["status"] == "PENDING_APPROVAL":
                    return _display(_review(row))
        return None

    def decision_id(self, subject: dict) -> str | None:
        with self.completion._read() as conn:
            row = conn.execute("""
                SELECT d.* FROM approval_requests AS a
                JOIN approval_decisions AS d ON d.decision_id=a.decision_id
                WHERE (a.thread_id,a.approval_id,a.action_id,a.correlation_id) = (?, ?, ?, ?)
                  AND (a.status='REJECTED' AND d.decision='REJECT'
                       OR a.status IN ('APPROVED','EXECUTED') AND d.decision='APPROVE')
            """, tuple(subject[key] for key in ("thread_id", "approval_id", "action_id", "correlation_id"))).fetchone()
            return _decision(row).decision_id if row is not None else None

    def pick(self, state):
        return {"review_subject": self.next_pending(state["review_thread_id"])}

    def pause(self, state, runtime: Runtime[ReviewResumeContext]):
        subject = state["review_subject"]
        if not self.matches_subject(subject, state["review_thread_id"]):
            raise ApprovalServiceError("INVALID_REVIEW_RESUME")
        # The display is pinned before this node. A replacement must not alter it
        # while LangGraph replays the interrupting node.
        reference = interrupt(subject)
        context = runtime.context
        if (
            context is None
            or (context.thread_id, context.approval_id, context.action_id)
            != (subject["thread_id"], subject["approval_id"], subject["action_id"])
            or not isinstance(reference, dict)
            or set(reference) != {"decision_id", "interrupt_id"}
            or reference["interrupt_id"] != context.interrupt_id
            or not isinstance(reference["decision_id"], str)
            or reference["decision_id"] != self.decision_id(subject)
        ):
            raise ApprovalServiceError("INVALID_REVIEW_RESUME")
        return {"review_receipts": {
            **state.get("review_receipts", {}),
            reference["interrupt_id"]: reference["decision_id"],
        }}


class ReviewWorkflow:
    """Application-owned, single-process controller around the opt-in A5 graph."""

    def __init__(self, graph, completion: CompletionService):
        self.graph = graph
        self.completion = completion
        self.ledger = ReviewLedger(completion)
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, thread_id: str) -> asyncio.Lock:
        if not isinstance(thread_id, str) or not thread_id.strip() or len(thread_id) > 256:
            raise ApprovalServiceError("INVALID_REVIEW_RESUME")
        return self._locks.setdefault(thread_id, asyncio.Lock())

    @staticmethod
    def _config(thread_id: str) -> dict:
        return {"configurable": {"thread_id": thread_id}, "recursion_limit": 16, "max_concurrency": 3, "callbacks": []}

    async def _checkpoint(self, fn, *args, **kwargs):
        try:
            with tracing_context(enabled=False):
                return await fn(*args, **kwargs)
        except (sqlite3.Error, OSError):
            raise ApprovalServiceError("CHECKPOINT_UNAVAILABLE") from None

    async def _state(self, thread_id):
        return await self._checkpoint(self.graph.aget_state, self._config(thread_id))

    async def _run(self, value, thread_id, *, context=None):
        await self._checkpoint(self.graph.ainvoke, value, self._config(thread_id), context=context, durability="sync")
        return await self._state(thread_id)

    async def _advance(self, pending, decision_id, thread_id):
        subject = pending.value
        context = ReviewResumeContext(thread_id, subject["approval_id"], subject["action_id"], pending.id)
        return await self._run(Command(resume={
            "interrupt_id": pending.id, "decision_id": decision_id,
        }), thread_id, context=context)

    @staticmethod
    def _pending(state):
        pending = [item for task in state.tasks for item in task.interrupts]
        if len(pending) > 1:
            raise ApprovalServiceError("CHECKPOINT_UNAVAILABLE")
        return pending[0] if pending else None

    def _progress(self, state, thread_id) -> ReviewProgress:
        outcomes = self.completion.outcomes(thread_id)
        pending = self._pending(state)
        if pending is None and (state.next or self.ledger.next_pending(thread_id) is not None):
            raise ApprovalServiceError("CHECKPOINT_UNAVAILABLE")
        if pending is not None and (
            pending.value != state.values.get("review_subject") or not self.ledger.matches_subject(pending.value, thread_id)
        ):
            raise ApprovalServiceError("CHECKPOINT_UNAVAILABLE")
        return ReviewProgress(outcomes, pending.value if pending else None, pending.id if pending else None)

    def _matches_pending(self, state, pending, thread_id: str, command: DecisionInput) -> bool:
        subject = pending.value
        return (
            subject == state.values.get("review_subject")
            and self.ledger.matches_subject(subject, thread_id)
            and (subject["thread_id"], subject["approval_id"], subject["action_id"])
            == (thread_id, command.approval_id, command.action_id)
        )

    async def decide(self, command: DecisionInput, *, principal: ReviewerPrincipal) -> CommittedReviewDecision:
        """Resolve the active pause on the server. Report a known commit even if resume fails."""
        approvals = self.completion.approvals
        approvals._authorize(principal)
        try:
            command = DecisionInput.model_validate(command.model_dump())
        except (AttributeError, ValidationError):
            raise ApprovalServiceError("INVALID_INPUT") from None
        approval = approvals.get_approval(command.approval_id, principal=principal)
        if approval.action_id != command.action_id:
            raise ApprovalServiceError("INVALID_REVIEW_RESUME")
        thread_id = approval.thread_id
        async with self._lock(thread_id):
            with self.completion._read() as conn:
                committed = _decision_for_key(conn, principal.reviewer_id, command.idempotency_key)
                if committed is not None and (
                    _replacement_for_decision(conn, committed.decision_id) is not None
                    or committed.model_dump(include=set(DecisionInput.model_fields)) != command.model_dump()
                ):
                    raise ApprovalServiceError("IDEMPOTENCY_CONFLICT")
            try:
                state = await self._state(thread_id)
                pending = self._pending(state)
                if pending is not None and self._matches_pending(state, pending, thread_id, command):
                    if committed is None:
                        committed = approvals.record_decision(command, principal=principal)
                    return CommittedReviewDecision(
                        committed, thread_id,
                        self._progress(await self._advance(pending, committed.decision_id, thread_id), thread_id),
                        None,
                    )
                if committed is None:
                    raise ApprovalServiceError("INVALID_REVIEW_RESUME")
                if committed.decision_id not in state.values.get("review_receipts", {}).values():
                    raise ApprovalServiceError("CHECKPOINT_UNAVAILABLE")
                return CommittedReviewDecision(committed, thread_id, self._progress(state, thread_id), None)
            except ApprovalServiceError as error:
                if committed is None:
                    raise
                return CommittedReviewDecision(committed, thread_id, None, error)
            except Exception:
                if committed is None:
                    raise
                # A graph or serializer failure cannot undo the durable decision.
                return CommittedReviewDecision(
                    committed, thread_id, None, ApprovalServiceError("CHECKPOINT_UNAVAILABLE"),
                )

    async def start(self, request: GraphRequest | dict, *, thread_id: str) -> ReviewProgress:
        """Only the trusted application dispatch path may start an admitted run."""
        request = GraphRequest.model_validate(request)
        async with self._lock(thread_id):
            existing = await self._state(thread_id)
            if existing.created_at is not None:
                raise ApprovalServiceError("WORKFLOW_INTERRUPTED")
            self.completion.claim(thread_id, request.request_id)
            return self._progress(await self._run({
                "request": request, "request_id": request.request_id, "invocation_id": str(uuid4()),
                "results": [], "review_thread_id": thread_id, "review_receipts": {},
            }, thread_id), thread_id)

    async def resume(
        self, thread_id: str, interrupt_id: str, command: DecisionInput, *, principal: ReviewerPrincipal,
    ) -> ReviewProgress:
        approvals = self.completion.approvals
        approvals._authorize(principal)
        try:
            command = DecisionInput.model_validate(command.model_dump())
        except (AttributeError, ValidationError):
            raise ApprovalServiceError("INVALID_INPUT") from None
        async with self._lock(thread_id):
            state = await self._state(thread_id)
            pending = self._pending(state)
            if pending is not None and pending.id == interrupt_id:
                if not self._matches_pending(state, pending, thread_id, command):
                    raise ApprovalServiceError("INVALID_REVIEW_RESUME")
                decision = approvals.record_decision(command, principal=principal)
                return self._progress(await self._advance(pending, decision.decision_id, thread_id), thread_id)
            with self.completion._read() as conn:
                stored = _decision_for_key(conn, principal.reviewer_id, command.idempotency_key)
                consumed = state.values.get("review_receipts", {}).get(interrupt_id)
                if stored is None or stored.decision_id != consumed:
                    raise ApprovalServiceError("INVALID_REVIEW_RESUME")
                if (_replacement_for_decision(conn, stored.decision_id) is not None
                        or stored.model_dump(include=set(DecisionInput.model_fields)) != command.model_dump()):
                    raise ApprovalServiceError("IDEMPOTENCY_CONFLICT")
            return self._progress(state, thread_id)

    async def initialize_review_checkpoint(self, thread_id: str) -> ReviewProgress:
        """Advance the review checkpoint from pre-committed task outcomes without running Workers."""
        async with self._lock(thread_id):
            self.completion.outcomes(thread_id)
            state = await self._state(thread_id)
            pending = self._pending(state)
            if pending is not None:
                return self._progress(state, thread_id)
            if state.created_at is None or state.next or self.ledger.next_pending(thread_id) is not None:
                await self._checkpoint(
                    self.graph.aupdate_state, self._config(thread_id),
                    {"review_thread_id": thread_id, "review_subject": None}, as_node="complete",
                )
                state = await self._run(None, thread_id)
            return self._progress(state, thread_id)

    async def recover(self, thread_id: str, *, principal: ReviewerPrincipal) -> ReviewProgress:
        """Recover only committed review progress. Never dispatch or execute an action."""
        self.completion.approvals._authorize(principal)
        async with self._lock(thread_id):
            self.completion.outcomes(thread_id)
            state = await self._state(thread_id)
            pending = self._pending(state)
            if pending is not None:
                self._progress(state, thread_id)
                decision_id = self.ledger.decision_id(pending.value)
                if decision_id is not None:
                    state = await self._advance(pending, decision_id, thread_id)
            elif state.created_at is None or state.next or self.ledger.next_pending(thread_id) is not None:
                await self._checkpoint(
                    self.graph.aupdate_state, self._config(thread_id),
                    {"review_thread_id": thread_id, "review_subject": None}, as_node="complete",
                )
                state = await self._run(None, thread_id)
            return self._progress(state, thread_id)
