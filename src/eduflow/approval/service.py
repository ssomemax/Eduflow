"""Transactional human approvals and local synthetic effects."""
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from secrets import compare_digest
from uuid import uuid4

from pydantic import PrivateAttr, TypeAdapter, ValidationError

from eduflow.storage.sqlite_store import DatabasePath

from .errors import ApprovalServiceError
from .schemas import (
    ApprovalDecision, ApprovalRecord, ApprovalRequest, DecisionInput, ExecutionReceipt,
    FeedbackPreconditions, GradePreconditions, Identifier, MessagePayload, ProposedAction, ReplaceFeedbackInput,
)
from .targets import apply_effect, validate_target


_IDENTIFIER = TypeAdapter(Identifier)
_PROPOSALS = TypeAdapter(list[ProposedAction])
_EFFECT = TypeAdapter(ExecutionReceipt.model_fields["effect"].rebuild_annotation())
_REVIEW_SQL = """
    SELECT a.*, p.proposal_json FROM approval_requests AS a
    JOIN proposed_actions AS p ON p.action_id = a.action_id
"""
_SUPERSESSION_REASON = "SUPERSEDED_BY_REPLACEMENT"


class ReviewerPrincipal(ApprovalRecord):
    """Created by the trusted credential boundary, never from request JSON."""

    reviewer_id: Identifier
    _issuer: object | None = PrivateAttr(default=None)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _review(row) -> ApprovalRequest:
    try:
        data = dict(row)
        data["proposal"] = ProposedAction.model_validate_json(data.pop("proposal_json"))
        for key in ("created_at", "executed_at"):
            if data[key] is not None:
                data[key] = datetime.fromisoformat(data[key])
        return ApprovalRequest.model_validate(data)
    except ValueError:
        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE") from None


def _decision(row) -> ApprovalDecision:
    try:
        data = dict(row)
        data["decided_at"] = datetime.fromisoformat(data["decided_at"])
        return ApprovalDecision.model_validate(data)
    except ValueError:
        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE") from None


def _load_approval(conn, approval_id: str) -> ApprovalRequest:
    row = conn.execute(_REVIEW_SQL + " WHERE a.approval_id = ?", (approval_id,)).fetchone()
    if row is None:
        raise ApprovalServiceError("NOT_FOUND")
    return _review(row)


def _decision_for_key(conn, reviewer_id: str, key: str) -> ApprovalDecision | None:
    row = conn.execute("""
        SELECT * FROM approval_decisions WHERE reviewer_id = ? AND idempotency_key = ?
    """, (reviewer_id, key)).fetchone()
    return _decision(row) if row is not None else None


def _replacement_for_decision(conn, decision_id: str) -> str | None:
    row = conn.execute("""
        SELECT replacement_approval_id FROM approval_feedback_replacements
        WHERE supersession_decision_id = ?
    """, (decision_id,)).fetchone()
    return row["replacement_approval_id"] if row is not None else None


def _decision_replay_conflicts(conn, decision: ApprovalDecision, command: DecisionInput) -> bool:
    """A stored decision replays a command only if it was not superseded and matches it exactly."""
    return (
        _replacement_for_decision(conn, decision.decision_id) is not None
        or decision.model_dump(include=set(DecisionInput.model_fields)) != command.model_dump()
    )


def _find_receipt(conn, action_id: str) -> ExecutionReceipt | None:
    row = conn.execute(
        "SELECT * FROM approval_execution_receipts WHERE action_id = ?", (action_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        data = dict(row)
        data["executed_at"] = datetime.fromisoformat(data["executed_at"])
        data["effect"] = _EFFECT.validate_json(data.pop("effect_json"))
        return ExecutionReceipt.model_validate(data)
    except ValueError:
        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE") from None


def _audit(conn, approval: ApprovalRequest, event: str, now: datetime, error_code=None) -> None:
    conn.execute("""
        INSERT INTO approval_audit
          (approval_id, action_id, correlation_id, event_type, occurred_at, error_code)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (approval.approval_id, approval.action_id, approval.correlation_id, event, now.isoformat(), error_code))


def _allowed_proposal(worker_type: str, proposal: ProposedAction) -> bool:
    if worker_type == "ASSIGNMENT_GRADING":
        return isinstance(proposal.preconditions, (GradePreconditions, FeedbackPreconditions))
    return worker_type == "LESSON_PREPARATION" and not isinstance(
        proposal.preconditions, (GradePreconditions, FeedbackPreconditions),
    )


def _validate_origin(conn, proposal: ProposedAction, thread_id: str) -> None:
    origin = conn.execute(
        "SELECT * FROM accepted_approval_tasks WHERE task_id = ?", (proposal.origin_id,),
    ).fetchone()
    if origin is None or (origin["thread_id"], origin["correlation_id"]) != (thread_id, proposal.correlation_id):
        raise ApprovalServiceError("INVALID_PROPOSAL")
    try:
        accepted = _PROPOSALS.validate_json(origin["proposals_json"])
    except ValidationError:
        raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE") from None
    action_types = {item.action_type for item in accepted}
    if (
        sum(item == proposal for item in accepted) != 1
        or len(action_types) != len(accepted)
        or not _allowed_proposal(origin["worker_type"], proposal)
    ):
        raise ApprovalServiceError("INVALID_PROPOSAL")
    validate_target(conn, proposal)


class ApprovalService:
    def __init__(
        self, db_path: DatabasePath, *, reviewer_id: str | None = None,
        reviewer_token: str | None = None,
    ):
        self.db_path = db_path
        if (reviewer_id is None) != (reviewer_token is None):
            raise ValueError("Configure both reviewer identity and credential")
        self._reviewer_id = _IDENTIFIER.validate_python(reviewer_id, strict=True) if reviewer_id is not None else None
        if reviewer_token is not None and (not isinstance(reviewer_token, str) or not reviewer_token.strip()):
            raise ValueError("Reviewer credential must be nonblank")
        self._reviewer_token = reviewer_token.encode("utf-8") if reviewer_token is not None else None
        self._issuer = object()

    def authenticate_reviewer(self, token: str) -> ReviewerPrincipal:
        if self._reviewer_id is None or self._reviewer_token is None or not isinstance(token, str):
            raise ApprovalServiceError("FORBIDDEN")
        try:
            matches = compare_digest(token.encode("utf-8"), self._reviewer_token)
        except UnicodeEncodeError:
            raise ApprovalServiceError("FORBIDDEN") from None
        if not matches:
            raise ApprovalServiceError("FORBIDDEN")
        principal = ReviewerPrincipal(reviewer_id=self._reviewer_id)
        principal._issuer = self._issuer
        return principal

    def _authorize(self, principal: ReviewerPrincipal) -> None:
        if (
            not isinstance(principal, ReviewerPrincipal) or principal._issuer is not self._issuer
            or principal.reviewer_id != self._reviewer_id
        ):
            raise ApprovalServiceError("FORBIDDEN")

    @contextmanager
    def _connection(self):
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn

    @contextmanager
    def _write(self):
        try:
            with self._connection() as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
        except sqlite3.Error:
            raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE") from None

    def accept_proposal(self, proposal: ProposedAction, *, thread_id: str) -> ApprovalRequest:
        """Validate persisted task provenance and create or read its canonical approval."""
        with self._write() as conn:
            return self._accept_proposal(conn, proposal, thread_id=thread_id)

    def _accept_proposal(self, conn, proposal: ProposedAction, *, thread_id: str) -> ApprovalRequest:
        """Join result-completion writes using the caller's open write transaction."""
        if not conn.in_transaction:
            raise RuntimeError("Proposal acceptance requires an open write transaction")
        try:
            proposal = ProposedAction.model_validate(proposal.model_dump())
            thread_id = _IDENTIFIER.validate_python(thread_id, strict=True)
        except (AttributeError, ValidationError):
            raise ApprovalServiceError("INVALID_PROPOSAL") from None
        rows = conn.execute(_REVIEW_SQL + """
            WHERE p.action_id = ? OR (p.origin_type, p.origin_id, p.proposal_key) = (?, ?, ?)
        """, (proposal.action_id, proposal.origin_type, proposal.origin_id, proposal.proposal_key)).fetchall()
        if rows:
            original = _review(rows[0])
            if len(rows) != 1 or original.proposal != proposal or original.thread_id != thread_id:
                raise ApprovalServiceError("IDEMPOTENCY_CONFLICT")
            return original
        _validate_origin(conn, proposal, thread_id)
        approval = self._insert_pending(conn, proposal, thread_id=thread_id)
        _audit(conn, approval, "PROPOSAL_ACCEPTED", approval.created_at)
        return approval

    @staticmethod
    def _insert_pending(conn, proposal: ProposedAction, *, thread_id: str) -> ApprovalRequest:
        """Persist a verified immutable proposal in the caller's write transaction."""
        if not conn.in_transaction:
            raise RuntimeError("Approval creation requires an open write transaction")
        approval = ApprovalRequest(
            approval_id=str(uuid4()), action_id=proposal.action_id, correlation_id=proposal.correlation_id,
            thread_id=thread_id, created_at=_now(), status="PENDING_APPROVAL", proposal=proposal,
        )
        conn.execute("""
            INSERT INTO proposed_actions
              (action_id, correlation_id, origin_type, origin_id, proposal_key, action_type, proposal_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (proposal.action_id, proposal.correlation_id, proposal.origin_type, proposal.origin_id,
              proposal.proposal_key, proposal.action_type, proposal.model_dump_json()))
        conn.execute("""
            INSERT INTO approval_requests (approval_id, action_id, correlation_id, thread_id, created_at, status)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (approval.approval_id, approval.action_id, approval.correlation_id, approval.thread_id,
              approval.created_at.isoformat(), approval.status))
        return approval

    def get_approval(self, approval_id: str, *, principal: ReviewerPrincipal) -> ApprovalRequest:
        """Read the exact immutable proposal and current approval for an authorized reviewer."""
        self._authorize(principal)
        try:
            with self._connection() as conn:
                return _load_approval(conn, approval_id)
        except sqlite3.Error:
            raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE") from None

    def replace_feedback(self, command: ReplaceFeedbackInput, *, principal: ReviewerPrincipal) -> ApprovalRequest:
        """Supersede pending grading feedback and return its new pending approval."""
        self._authorize(principal)
        try:
            command = ReplaceFeedbackInput.model_validate(command.model_dump())
        except (AttributeError, ValidationError):
            raise ApprovalServiceError("INVALID_INPUT") from None

        with self._write() as conn:
            replay = _decision_for_key(conn, principal.reviewer_id, command.idempotency_key)
            if replay is not None:
                return self._replay_feedback_replacement(conn, replay, command)

            original = _load_approval(conn, command.original_approval_id)
            if original.action_id != command.original_action_id or original.status != "PENDING_APPROVAL":
                raise ApprovalServiceError("INVALID_APPROVAL_STATE")
            if not isinstance(original.proposal.preconditions, FeedbackPreconditions):
                raise ApprovalServiceError("INVALID_PROPOSAL")
            validate_target(conn, original.proposal)

            action_id = str(uuid4())
            # The authenticated edit derives its provenance from the immutable original.
            # Do not rewrite the accepted Worker snapshot or accept new target fields.
            proposal = original.proposal.model_copy(update={
                "action_id": action_id,
                "proposal_key": f"feedback-replacement:{action_id}",
                "payload": MessagePayload(body=command.edited_body),
            })
            replacement = self._insert_pending(conn, proposal, thread_id=original.thread_id)
            rejection = ApprovalDecision(
                decision_id=str(uuid4()), approval_id=original.approval_id, action_id=original.action_id,
                correlation_id=original.correlation_id, reviewer_id=principal.reviewer_id,
                idempotency_key=command.idempotency_key, decision="REJECT",
                reason=_SUPERSESSION_REASON, decided_at=_now(),
            )
            self._save_decision(conn, original, rejection)
            conn.execute("""
                INSERT INTO approval_feedback_replacements
                  (original_action_id, original_approval_id, replacement_action_id,
                   replacement_approval_id, supersession_decision_id, correlation_id)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (original.action_id, original.approval_id, replacement.action_id, replacement.approval_id,
                  rejection.decision_id, original.correlation_id))
            _audit(conn, replacement, "FEEDBACK_REPLACEMENT_CREATED", rejection.decided_at)
            return replacement

    @staticmethod
    def _replay_feedback_replacement(
        conn, decision: ApprovalDecision, command: ReplaceFeedbackInput,
    ) -> ApprovalRequest:
        successor_id = _replacement_for_decision(conn, decision.decision_id)
        if successor_id is None or (decision.approval_id, decision.action_id) != (
            command.original_approval_id, command.original_action_id
        ):
            raise ApprovalServiceError("IDEMPOTENCY_CONFLICT")
        successor = _load_approval(conn, successor_id)
        if successor.proposal.payload != MessagePayload(body=command.edited_body):
            raise ApprovalServiceError("IDEMPOTENCY_CONFLICT")
        return successor

    def record_decision(self, command: DecisionInput, *, principal: ReviewerPrincipal) -> ApprovalDecision:
        """Commit one accepted decision and its transition audit."""
        self._authorize(principal)
        try:
            command = DecisionInput.model_validate(command.model_dump())
        except (AttributeError, ValidationError):
            raise ApprovalServiceError("INVALID_INPUT") from None
        with self._write() as conn:
            replay = _decision_for_key(conn, principal.reviewer_id, command.idempotency_key)
            if replay is not None:
                if _decision_replay_conflicts(conn, replay, command):
                    raise ApprovalServiceError("IDEMPOTENCY_CONFLICT")
                return replay
            approval = _load_approval(conn, command.approval_id)
            if approval.action_id != command.action_id or approval.status != "PENDING_APPROVAL":
                raise ApprovalServiceError("INVALID_APPROVAL_STATE")
            decision = ApprovalDecision(
                **command.model_dump(), decision_id=str(uuid4()), correlation_id=approval.correlation_id,
                reviewer_id=principal.reviewer_id, decided_at=_now(),
            )
            self._save_decision(conn, approval, decision)
            return decision

    @staticmethod
    def _save_decision(conn, approval: ApprovalRequest, decision: ApprovalDecision) -> None:
        conn.execute("""
            INSERT INTO approval_decisions (decision_id, approval_id, action_id, correlation_id, reviewer_id,
                                            idempotency_key, decision, decided_at, reason, comment)
            VALUES (:decision_id, :approval_id, :action_id, :correlation_id, :reviewer_id,
                    :idempotency_key, :decision, :decided_at, :reason, :comment)
        """, decision.model_dump(mode="json"))
        status = "APPROVED" if decision.decision == "APPROVE" else "REJECTED"
        conn.execute("""
            UPDATE approval_requests SET status = ?, decision_id = ? WHERE approval_id = ?
        """, (status, decision.decision_id, approval.approval_id))
        _audit(conn, approval, status, decision.decided_at)

    def execute_action(self, action_id: str, *, principal: ReviewerPrincipal) -> ExecutionReceipt:
        """Apply an approved effect once, or return its committed receipt."""
        self._authorize(principal)
        approval = None
        commit_attempted = False
        try:
            with self._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                prior = _find_receipt(conn, action_id)
                if prior is not None:
                    return prior
                row = conn.execute(_REVIEW_SQL + " WHERE a.action_id = ?", (action_id,)).fetchone()
                if row is None:
                    raise ApprovalServiceError("NOT_FOUND")
                approval = _review(row)
                receipt = self._execute_approved(conn, approval)
                commit_attempted = True
                self._commit_effect(conn)
                return receipt
        except sqlite3.Error:
            if commit_attempted:
                recovered = self._resolve_commit(action_id)
                if recovered is not None:
                    return recovered
            self._audit_failed_execution(approval, "PERSISTENCE_UNAVAILABLE")
            raise ApprovalServiceError("PERSISTENCE_UNAVAILABLE") from None
        except ApprovalServiceError as error:
            self._audit_failed_execution(approval, error.code)
            raise

    @staticmethod
    def execution_gate(conn, approval: ApprovalRequest) -> str:
        """Every read-only check execution makes before writing; returns the approving decision ID.

        Shared with the workspace pre-check so a dry run can never drift from the real gate.
        """
        if approval.status == "PENDING_APPROVAL":
            raise ApprovalServiceError("APPROVAL_REQUIRED")
        if approval.status != "APPROVED":
            raise ApprovalServiceError("INVALID_APPROVAL_STATE")
        decision = conn.execute("""
            SELECT decision_id FROM approval_decisions WHERE
            (decision_id, approval_id, action_id, correlation_id) = (?, ?, ?, ?) AND decision = 'APPROVE'
        """, (approval.decision_id, approval.approval_id, approval.action_id, approval.correlation_id)).fetchone()
        if decision is None:
            raise ApprovalServiceError("INVALID_APPROVAL_STATE")
        validate_target(conn, approval.proposal)
        return decision["decision_id"]

    @staticmethod
    def _execute_approved(conn, approval: ApprovalRequest) -> ExecutionReceipt:
        decision_id = ApprovalService.execution_gate(conn, approval)
        now = _now()
        effect = apply_effect(conn, approval.proposal, now.isoformat())
        receipt = ExecutionReceipt(
            action_id=approval.action_id, approval_id=approval.approval_id, decision_id=decision_id,
            correlation_id=approval.correlation_id, executed_at=now, effect=effect,
        )
        conn.execute("""
            INSERT INTO approval_execution_receipts
              (action_id, approval_id, decision_id, correlation_id, executed_at, effect_json)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (receipt.action_id, receipt.approval_id, receipt.decision_id, receipt.correlation_id,
              now.isoformat(), effect.model_dump_json()))
        conn.execute("""
            UPDATE approval_requests SET status = 'EXECUTED', executed_at = ? WHERE approval_id = ?
        """, (now.isoformat(), approval.approval_id))
        _audit(conn, approval, "EXECUTED", now)
        return receipt

    @staticmethod
    def _commit_effect(conn) -> None:
        conn.commit()

    def _resolve_commit(self, action_id: str) -> ExecutionReceipt | None:
        try:
            with self._connection() as conn:
                return _find_receipt(conn, action_id)
        except (sqlite3.Error, ApprovalServiceError):
            raise ApprovalServiceError("EXECUTION_OUTCOME_UNKNOWN") from None

    def _audit_failed_execution(self, approval: ApprovalRequest | None, code: str) -> None:
        if approval is None:
            return
        try:
            with self._write() as conn:
                _audit(conn, approval, "EXECUTION_FAILED", _now(), code)
        except ApprovalServiceError:
            pass  # Preserve the underlying safe error if storage is still unavailable.
