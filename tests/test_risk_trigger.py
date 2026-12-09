"""Deterministic tests for Gate C STUDENT_RISK intake, case lineage, authority, B08 freshness, and dispatch."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
import json
from pathlib import Path
import sqlite3
from threading import Barrier

import pytest
from pydantic import ValidationError

from eduflow.api import model_client
from eduflow.api.schemas import TokenUsage
from eduflow.approval.errors import ApprovalServiceError
from eduflow.approval.schemas import DecisionInput, MessageTarget
from eduflow.approval.service import ApprovalService
from eduflow.orchestration.checkpointing import open_checkpointer
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.graph import build_graph
from eduflow.orchestration.review import ReviewWorkflow
from eduflow.router import routing
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.dispatch import LocalAssignmentDispatcher
from eduflow.triggers.errors import TriggerError
from eduflow.triggers.intake import AssignmentEventIntake
from eduflow.triggers.risk_authority import SqliteEvidenceAuthority
from eduflow.triggers.risk_sources import (
    LessonContextTemplate,
    seed_assessment_grade,
    seed_attendance_record,
    seed_course_session,
    seed_risk_enrollment,
)
from eduflow.triggers.schemas import RiskTriggerEvent
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import lesson_preparation, specialist_runtime
from eduflow.workers.evidence_gate import validate_risk_context
from eduflow.workers.lesson_preparation import _risk_citation_token
from eduflow.workers.specialist_schemas import (
    GradingRequest,
    LessonPlan,
    LessonRequest,
    LessonResult,
    PlanStep,
    StepResult,
)

SOURCE_ID = "synthetic-risk-source"
SOURCE_TOKEN = "synthetic-risk-source-token"
REVIEWER_ID = "teacher-gate-c"
REVIEWER_TOKEN = "synthetic-gate-c-reviewer-token"

DEFAULT_LESSON_CONTEXT = LessonContextTemplate(
    objectives=["Diagnose fraction errors and prepare targeted practice"],
    audience="Fictional algebra readiness student",
    learning_level="beginner",
    duration_minutes=20,
    context_version="v1",
    context={"note-1": "Equivalent fractions preserve value when numerator and denominator scale equally."},
)


def sql(db: Path, statement: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(statement, args).fetchall()


def forbid_live_model_calls(monkeypatch) -> None:
    async def no_model(*args, **kwargs):
        pytest.fail("Gate C deterministic tests must not call request_model_turn")

    monkeypatch.setattr(model_client, "request_model_turn", no_model)
    monkeypatch.setattr(specialist_runtime, "request_model_turn", no_model)


def _approved_recipient(db: Path, student_id: str, course_id: str, recipient_id: str = "synthetic-parent") -> MessageTarget:
    target = MessageTarget(
        student_id=student_id,
        course_id=course_id,
        recipient_id=recipient_id,
        recipient_kind="PARENT",
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO approved_synthetic_recipients
              (student_id, course_id, recipient_id, recipient_kind)
            VALUES (?, ?, ?, ?)
            """,
            (target.student_id, target.course_id, target.recipient_id, target.recipient_kind),
        )
    return target


def seed_dev_risk_01(db: Path, *, with_recipient: bool = True) -> dict:
    auth = json.loads(
        (Path(__file__).resolve().parents[1] / "data/synthetic/d8_1/authority.json").read_text(encoding="utf-8")
    )
    entry = auth["risk_cases"][0]
    ctx = entry["context"]
    enrollment_id = "enr-dev-risk-01"
    recipient = _approved_recipient(db, ctx["student_id"], ctx["course_id"]) if with_recipient else None

    seed_risk_enrollment(
        db,
        enrollment_id=enrollment_id,
        student_id=ctx["student_id"],
        course_id=ctx["course_id"],
        evidence_revision=ctx["enrollment_evidence_revision"],
        cutoff_at=ctx["cutoff_at"],
        policy_version=ctx["policy_version"],
        lesson_context=DEFAULT_LESSON_CONTEXT,
        recipient=recipient,
        preferred_case_id=ctx["case_id"],
    )
    for row in entry["source_records"]["attendance"]:
        seed_course_session(
            db,
            course_id=ctx["course_id"],
            session_id=row["session_id"],
            session_sequence=row["session_sequence"],
            held_at=f"2026-11-0{row['session_sequence']}T09:00:00Z",
        )
        seed_attendance_record(
            db,
            enrollment_id=enrollment_id,
            session_id=row["session_id"],
            record_id=row["record_id"],
            record_revision=row["record_revision"],
            status=row["status"],
            finalized=row["finalized"],
            evidence_revision=ctx["enrollment_evidence_revision"],
        )
    for row in entry["source_records"]["grades"]:
        seed_assessment_grade(
            db,
            enrollment_id=enrollment_id,
            assessment_id=row["assessment_id"],
            record_id=row["record_id"],
            record_revision=row["record_revision"],
            earned=row["earned"],
            maximum=row["maximum"],
            committed=row["committed"],
            effective_time=row["effective_time"],
            evidence_revision=ctx["enrollment_evidence_revision"],
        )
    return {
        "event_id": ctx["origin_event_id"],
        "event_type": "STUDENT_RISK",
        "entity_id": enrollment_id,
        "entity_revision": ctx["enrollment_evidence_revision"],
        "event_time": "2026-11-24T01:00:00Z",
        "effective_time": "2026-11-24T00:00:00Z",
        "correlation_id": "corr-dev-risk-01",
        "idempotency_key": "key-dev-risk-01",
        "payload": {
            "student_id": ctx["student_id"],
            "course_id": ctx["course_id"],
            "changed_evidence_refs": ctx["evidence_refs"],
        },
    }


def make_lesson_outcome(
    request: LessonRequest,
    run_id: str,
    *,
    draft_message: str | None = "Synthetic intervention message for parent review.",
    extra_refs: list[str] | None = None,
) -> LessonResult:
    refs = ["note-1"]
    if request.risk_context is not None:
        refs.extend(_risk_citation_token(request.risk_context, ref) for ref in request.risk_context.evidence_refs)
    if extra_refs:
        refs.extend(extra_refs)
    plan = LessonPlan(
        plan_id=f"plan-{run_id}",
        revision=1,
        steps=[
            PlanStep(
                step_id="S1",
                description="Review pinned risk evidence and target fraction practice",
                expected_output="Targeted intervention lesson and optional parent message draft",
                dependencies=[],
            )
        ],
    )
    step = StepResult(
        step_id="S1",
        plan_revision=1,
        status="succeeded",
        content="Prepared fraction remediation plan addressing all pinned evidence.",
        evidence_refs=refs,
        issues=[],
        failure_code=None,
    )
    return LessonResult(
        run_id=run_id,
        complete=True,
        needs_teacher_review=False,
        termination_reason="COMPLETE",
        kind="preparation",
        plan=plan,
        completed_steps=[step],
        step_attempts=1,
        replans=0,
        usage=TokenUsage(input_tokens=None, output_tokens=None),
        intervention_message_draft=draft_message,
    )


@asynccontextmanager
async def open_gate_c_runtime(db: Path, checkpoint: Path):
    authority = SqliteEvidenceAuthority(db)
    approvals = ApprovalService(db, reviewer_id=REVIEWER_ID, reviewer_token=REVIEWER_TOKEN)
    completion = CompletionService(approvals, evidence_authority=authority)
    async with open_checkpointer(checkpoint, business_path=db) as saver:
        graph = build_graph(db_path=db, checkpointer=saver, evidence_authority=authority, completion=completion)
        workflow = ReviewWorkflow(graph, completion)
        intake = AssignmentEventIntake(completion, source_id=SOURCE_ID, source_token=SOURCE_TOKEN)
        dispatcher = LocalAssignmentDispatcher(workflow, db_path=db)
        yield approvals, completion, workflow, intake, dispatcher, authority


def test_risk_schema_immutability_and_conditional_event_fks(tmp_path: Path):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    event_data = seed_dev_risk_01(db)

    approvals = ApprovalService(db)
    intake = AssignmentEventIntake(
        CompletionService(approvals, evidence_authority=SqliteEvidenceAuthority(db)),
        source_id=SOURCE_ID,
        source_token=SOURCE_TOKEN,
    )
    receipt, reservation, summary = intake.accept_risk(json.dumps(event_data), token=SOURCE_TOKEN)
    assert receipt.disposition == "RESERVED"
    assert reservation is not None
    assert summary is not None

    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        # Conditional FK rejects unseeded STUDENT_RISK and unseeded ASSIGNMENT_SUBMISSION directly at DDL level.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO trigger_events VALUES ('bad-risk', 'STUDENT_RISK', 'missing-enr', 1, "
                "'{\"event_type\":\"STUDENT_RISK\",\"entity_id\":\"missing-enr\",\"entity_revision\":1}', "
                "'c1', 'src', '2026-11-24T01:00:00Z', 'NO_DISPATCH')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO trigger_events VALUES ('bad-assign', 'ASSIGNMENT_SUBMISSION', 'missing-sub', 1, "
                "'{\"event_type\":\"ASSIGNMENT_SUBMISSION\",\"entity_id\":\"missing-sub\",\"entity_revision\":1}', "
                "'c2', 'src', '2026-11-24T01:00:00Z', 'RESERVED')"
            )
        # Immutability triggers on evidence, case revisions, dispatches, evaluations.
        for stmt in (
            "UPDATE risk_policies SET absence_streak_required = 9",
            "DELETE FROM risk_policies",
            "DELETE FROM risk_enrollments",
            "UPDATE risk_enrollment_revisions SET policy_version = 'x'",
            "DELETE FROM risk_course_sessions",
            "UPDATE risk_attendance_records SET status = 'ATTENDED'",
            "UPDATE risk_assessment_grades SET earned_text = '100'",
            "DELETE FROM risk_cases",
            "UPDATE risk_case_revisions SET qualifies = 0",
            "DELETE FROM risk_case_revisions",
            "UPDATE risk_case_dispatches SET task_id = 'other'",
            "DELETE FROM risk_event_evaluations",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(stmt)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_risk_event_envelope_and_canonical_ref_order(tmp_path: Path):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    event_data = seed_dev_risk_01(db)

    parsed = RiskTriggerEvent.model_validate_json(json.dumps(event_data))
    reordered = {
        **event_data,
        "event_id": "alias-id",
        "idempotency_key": "alias-key",
        "correlation_id": "other-corr",
        "payload": {
            **event_data["payload"],
            "changed_evidence_refs": list(reversed(event_data["payload"]["changed_evidence_refs"])),
        },
    }
    assert RiskTriggerEvent.model_validate_json(json.dumps(reordered)).canonical_content() == parsed.canonical_content()

    with pytest.raises(ValidationError):
        RiskTriggerEvent.model_validate({**event_data, "payload": {**event_data["payload"], "changed_evidence_refs": []}})
    with pytest.raises(ValidationError):
        RiskTriggerEvent.model_validate({**event_data, "event_time": "2026-11-24T01:00:00+08:00"})


def test_risk_source_errors_and_superseded_revision(tmp_path: Path):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    event_data = seed_dev_risk_01(db)
    intake = AssignmentEventIntake(
        CompletionService(ApprovalService(db), evidence_authority=SqliteEvidenceAuthority(db)),
        source_id=SOURCE_ID,
        source_token=SOURCE_TOKEN,
    )

    with pytest.raises(TriggerError) as missing_err:
        intake.accept_risk(json.dumps({**event_data, "entity_id": "unknown-enr"}), token=SOURCE_TOKEN)
    assert missing_err.value.code == "NOT_FOUND"

    for mutated in (
        {**event_data, "entity_revision": 99},
        {**event_data, "payload": {**event_data["payload"], "student_id": "other-student"}},
        {
            **event_data,
            "payload": {
                **event_data["payload"],
                "changed_evidence_refs": [
                    {"kind": "grade", "record_id": "nonexistent", "record_revision": 1, "source_id": "assessment-1"}
                ],
            },
        },
    ):
        with pytest.raises(TriggerError) as bad_err:
            intake.accept_risk(json.dumps(mutated), token=SOURCE_TOKEN)
        assert bad_err.value.code == "INVALID_EVENT"

    # Advance enrollment to revision 8; submitting revision 7 becomes SUPERSEDED with zero dispatch.
    seed_risk_enrollment(
        db,
        enrollment_id=event_data["entity_id"],
        student_id=event_data["payload"]["student_id"],
        course_id=event_data["payload"]["course_id"],
        evidence_revision=8,
        cutoff_at="2026-11-24T00:00:00Z",
        lesson_context=DEFAULT_LESSON_CONTEXT,
        recipient=_approved_recipient(db, event_data["payload"]["student_id"], event_data["payload"]["course_id"]),
    )
    receipt, grant, summary = intake.accept_risk(json.dumps(event_data), token=SOURCE_TOKEN)
    assert receipt.disposition == "SUPERSEDED"
    assert receipt.task_id is None
    assert grant is None
    assert summary is None
    assert sql(db, "SELECT COUNT(*) FROM risk_cases") == [(0,)]
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_reservations") == [(0,)]


@pytest.mark.asyncio
async def test_dev_risk_01_end_to_end_dispatch_approval_execution_and_replay(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    checkpoint = tmp_path / "checkpoint.sqlite"
    initialize_database(db)
    forbid_live_model_calls(monkeypatch)
    event_data = seed_dev_risk_01(db, with_recipient=True)

    worker_calls: list[LessonRequest] = []
    router_calls: list[str] = []
    original_classify = routing.classify_request

    def spy_classify(req):
        router_calls.append(req.intent)
        return original_classify(req)

    monkeypatch.setattr(routing, "classify_request", spy_classify)

    async def mock_run_lesson(request: LessonRequest, *, db_path, run_id: str, evidence_authority=None, **kwargs):
        worker_calls.append(request)
        # Prove Worker consumes pinned context without rule recomputation and rejects tampering.
        validated = validate_risk_context(request, evidence_authority)
        assert validated.case_id == "DEV-RISK-01"
        assert len(validated.evidence_refs) == 7
        return make_lesson_outcome(request, run_id)

    monkeypatch.setattr(lesson_preparation, "run_lesson", mock_run_lesson)

    async with open_gate_c_runtime(db, checkpoint) as (approvals, _, workflow, intake, dispatcher, authority):
        receipt, reservation, summary = intake.accept_risk(json.dumps(event_data), token=SOURCE_TOKEN)
        assert receipt.disposition == "RESERVED"
        assert reservation is not None
        assert summary is not None
        assert summary.case_id == "DEV-RISK-01"
        assert summary.case_revision == 1
        assert summary.reason_codes == ["REPEATED_UNEXCUSED_ABSENCE", "DECLINING_GRADES"]

        # Verify SqliteEvidenceAuthority resolves DEV-RISK-01 and rejects forged copies.
        ctx = authority.resolve_risk(case_id="DEV-RISK-01")
        assert ctx is not None and len(ctx.evidence_refs) == 7

        outcome = await dispatcher.dispatch_reservation(reservation)
        assert outcome.status == "DISPATCHED"
        assert outcome.worker_invoked is True
        assert router_calls == ["LESSON_PREP"]
        assert len(worker_calls) == 1
        assert outcome.progress is not None and outcome.progress.pending is not None

        # Before approval and after approval, zero deliveries exist.
        assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]
        approval_id = outcome.progress.pending["approval_id"]
        action_id = outcome.progress.pending["action_id"]
        principal = approvals.authenticate_reviewer(REVIEWER_TOKEN)
        view = approvals.get_approval(approval_id, principal=principal)
        assert view.proposal.preconditions.kind == "risk_intervention"
        assert view.proposal.preconditions.case_id == "DEV-RISK-01"
        assert view.proposal.preconditions.evidence_fingerprint == summary.evidence_fingerprint

        decided = await workflow.decide(
            DecisionInput(
                approval_id=approval_id,
                action_id=action_id,
                idempotency_key="approve-dev-risk-01",
                decision="APPROVE",
            ),
            principal=principal,
        )
        assert decided.progress is not None and decided.progress.pending is None
        assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

        exec_receipt = approvals.execute_action(action_id, principal=principal)
        replay_receipt = approvals.execute_action(action_id, principal=principal)
        assert replay_receipt == exec_receipt
        assert sql(db, "SELECT body, recipient_id FROM simulated_deliveries") == [
            ("Synthetic intervention message for parent review.", "synthetic-parent")
        ]


@pytest.mark.asyncio
async def test_b08_live_pre_reevaluation_freshness_and_post_correction_supersession(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    checkpoint = tmp_path / "checkpoint.sqlite"
    initialize_database(db)
    forbid_live_model_calls(monkeypatch)

    enrollment_id = "enr-b08"
    student_id = "student-b08"
    course_id = "course-b08"
    cutoff = "2026-11-24T00:00:00Z"
    recipient = _approved_recipient(db, student_id, course_id)

    seed_risk_enrollment(
        db,
        enrollment_id=enrollment_id,
        student_id=student_id,
        course_id=course_id,
        evidence_revision=1,
        cutoff_at=cutoff,
        lesson_context=DEFAULT_LESSON_CONTEXT,
        recipient=recipient,
    )
    for i in (1, 2, 3):
        seed_course_session(db, course_id=course_id, session_id=f"s-{i}", session_sequence=i, held_at=f"2026-11-0{i}T09:00:00Z")
        seed_attendance_record(
            db, enrollment_id=enrollment_id, session_id=f"s-{i}", record_id=f"att-{i}",
            record_revision=1, status="ATTENDED", finalized=True, evidence_revision=1,
        )
    for idx, score in ((1, 90), (2, 80), (3, 70), (4, 70)):
        seed_assessment_grade(
            db, enrollment_id=enrollment_id, assessment_id=f"a-{idx}", record_id=f"g-{idx}",
            record_revision=1, earned=score, maximum=100, committed=True,
            effective_time=f"2026-11-1{idx}T00:00:00Z", evidence_revision=1,
        )

    async def mock_run_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs):
        return make_lesson_outcome(request, run_id, draft_message="B08 approved intervention message.")

    monkeypatch.setattr(lesson_preparation, "run_lesson", mock_run_lesson)

    event_1 = {
        "event_id": "evt-b08-1",
        "event_type": "STUDENT_RISK",
        "entity_id": enrollment_id,
        "entity_revision": 1,
        "event_time": "2026-11-24T01:00:00Z",
        "effective_time": "2026-11-24T00:00:00Z",
        "correlation_id": "corr-b08-1",
        "idempotency_key": "key-b08-1",
        "payload": {
            "student_id": student_id,
            "course_id": course_id,
            "changed_evidence_refs": [{"kind": "grade", "record_id": "g-4", "record_revision": 1, "source_id": "a-4"}],
        },
    }

    async with open_gate_c_runtime(db, checkpoint) as (approvals, _, workflow, intake, dispatcher, _):
        _, reservation, summary_1 = intake.accept_risk(json.dumps(event_1), token=SOURCE_TOKEN)
        assert reservation is not None and summary_1 is not None and summary_1.qualifies is True
        outcome = await dispatcher.dispatch_reservation(reservation)
        assert outcome.status == "DISPATCHED"
        approval_id = outcome.progress.pending["approval_id"]
        action_id = outcome.progress.pending["action_id"]
        principal = approvals.authenticate_reviewer(REVIEWER_TOKEN)
        await workflow.decide(
            DecisionInput(approval_id=approval_id, action_id=action_id, idempotency_key="approve-b08", decision="APPROVE"),
            principal=principal,
        )

        # Phase 2: Mutate committed grade D (a-4) from 70 -> 80 directly in SQLite WITHOUT reevaluation.
        seed_assessment_grade(
            db, enrollment_id=enrollment_id, assessment_id="a-4", record_id="g-4",
            record_revision=2, earned=80, maximum=100, committed=True,
            effective_time="2026-11-14T00:00:00Z", evidence_revision=2,
        )
        with pytest.raises(ApprovalServiceError) as stale_err:
            approvals.execute_action(action_id, principal=principal)
        assert stale_err.value.code == "STALE_TARGET"
        assert sql(db, "SELECT status FROM approval_requests WHERE approval_id = ?", approval_id) == [("APPROVED",)]
        assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]
        assert sql(db, "SELECT event_type, error_code FROM approval_audit WHERE approval_id = ? ORDER BY audit_id", approval_id)[-1] == (
            "EXECUTION_FAILED", "STALE_TARGET",
        )

        # Phase 2b: Mutating attendance in SQLite on an active attendance-qualified case also triggers STALE_TARGET before reevaluation.
        db_att = db.parent / "business_att_b08.sqlite"
        cp_att = db.parent / "checkpoint_att_b08.sqlite"
        initialize_database(db_att)
        att_recipient = _approved_recipient(db_att, "stu-att-b08", "course-att-b08")
        seed_risk_enrollment(
            db_att, enrollment_id="enr-att-b08", student_id="stu-att-b08", course_id="course-att-b08",
            evidence_revision=1, cutoff_at=cutoff, lesson_context=DEFAULT_LESSON_CONTEXT, recipient=att_recipient,
        )
        for i in (1, 2, 3):
            seed_course_session(db_att, course_id="course-att-b08", session_id=f"sa-{i}", session_sequence=i, held_at=f"2026-11-0{i}T09:00:00Z")
            seed_attendance_record(
                db_att, enrollment_id="enr-att-b08", session_id=f"sa-{i}", record_id=f"aa-{i}",
                record_revision=1, status="UNEXCUSED_ABSENCE", finalized=True, evidence_revision=1,
            )
        evt_att = {
            "event_id": "evt-att-b08-1", "event_type": "STUDENT_RISK", "entity_id": "enr-att-b08", "entity_revision": 1,
            "event_time": "2026-11-24T01:00:00Z", "effective_time": "2026-11-24T00:00:00Z",
            "correlation_id": "corr-att-b08", "idempotency_key": "key-att-b08",
            "payload": {"student_id": "stu-att-b08", "course_id": "course-att-b08",
                        "changed_evidence_refs": [{"kind": "attendance", "record_id": "aa-3", "record_revision": 1, "source_id": "sa-3"}]},
        }
        async with open_gate_c_runtime(db_att, cp_att) as (app_att, _, wf_att, in_att, disp_att, _):
            _, res_att, _ = in_att.accept_risk(json.dumps(evt_att), token=SOURCE_TOKEN)
            out_att = await disp_att.dispatch_reservation(res_att)
            aid = out_att.progress.pending["approval_id"]
            act_id = out_att.progress.pending["action_id"]
            pr = app_att.authenticate_reviewer(REVIEWER_TOKEN)
            await wf_att.decide(DecisionInput(approval_id=aid, action_id=act_id, idempotency_key="app-att-b08", decision="APPROVE"), principal=pr)
            seed_attendance_record(
                db_att, enrollment_id="enr-att-b08", session_id="sa-3", record_id="aa-3",
                record_revision=2, status="EXCUSED_ABSENCE", finalized=True, evidence_revision=2,
            )
            with pytest.raises(ApprovalServiceError) as att_stale:
                app_att.execute_action(act_id, principal=pr)
            assert att_stale.value.code == "STALE_TARGET"
            assert sql(db_att, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]

        # Phase 3: Advance enrollment revision and submit STUDENT_RISK correction event.
        seed_risk_enrollment(
            db, enrollment_id=enrollment_id, student_id=student_id, course_id=course_id,
            evidence_revision=2, cutoff_at=cutoff, lesson_context=DEFAULT_LESSON_CONTEXT, recipient=recipient,
        )
        event_2 = {
            **event_1,
            "event_id": "evt-b08-2",
            "entity_revision": 2,
            "correlation_id": "corr-b08-2",
            "idempotency_key": "key-b08-2",
            "payload": {
                "student_id": student_id,
                "course_id": course_id,
                "changed_evidence_refs": [{"kind": "grade", "record_id": "g-4", "record_revision": 2, "source_id": "a-4"}],
            },
        }
        receipt_2, res_2, summary_2 = intake.accept_risk(json.dumps(event_2), token=SOURCE_TOKEN)
        assert receipt_2.disposition == "NO_DISPATCH"
        assert receipt_2.task_id is None
        assert res_2 is None
        assert summary_2 is not None
        assert summary_2.case_id == summary_1.case_id
        assert summary_2.case_revision == 2
        assert summary_2.qualifies is False
        assert summary_2.grades_status == "FALSE"
        assert sql(db, "SELECT superseded_by_revision FROM risk_case_revisions WHERE case_id=? AND case_revision=1", summary_1.case_id) == [(2,)]
        assert sql(db, "SELECT COUNT(*) FROM admitted_completion_tasks") == [(1,)]
        assert sql(db, "SELECT COUNT(*) FROM approval_requests") == [(1,)]
        assert sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]


@pytest.mark.asyncio
async def test_requalification_after_nonqualifying_revision_and_unchanged_evidence_dedup(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    checkpoint = tmp_path / "checkpoint.sqlite"
    initialize_database(db)
    forbid_live_model_calls(monkeypatch)

    async def mock_run_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs):
        return make_lesson_outcome(request, run_id)

    monkeypatch.setattr(lesson_preparation, "run_lesson", mock_run_lesson)

    enrollment_id = "enr-req"
    student_id = "stu-req"
    course_id = "course-req"
    cutoff = "2026-11-24T00:00:00Z"
    recipient = _approved_recipient(db, student_id, course_id)
    seed_risk_enrollment(
        db, enrollment_id=enrollment_id, student_id=student_id, course_id=course_id,
        evidence_revision=1, cutoff_at=cutoff, lesson_context=DEFAULT_LESSON_CONTEXT, recipient=recipient,
    )
    for i in (1, 2, 3):
        seed_course_session(db, course_id=course_id, session_id=f"s-{i}", session_sequence=i, held_at=f"2026-11-0{i}T09:00:00Z")
        seed_attendance_record(
            db, enrollment_id=enrollment_id, session_id=f"s-{i}", record_id=f"att-{i}",
            record_revision=1, status="ATTENDED", finalized=True, evidence_revision=1,
        )
    for idx, score in ((1, 80), (2, 80), (3, 80), (4, 80)):
        seed_assessment_grade(
            db, enrollment_id=enrollment_id, assessment_id=f"a-{idx}", record_id=f"g-{idx}",
            record_revision=1, earned=score, maximum=100, committed=True,
            effective_time=f"2026-11-1{idx}T00:00:00Z", evidence_revision=1,
        )

    async with open_gate_c_runtime(db, checkpoint) as (_, _, _, intake, dispatcher, _):
        # Rev 1: non-qualifying -> NO_DISPATCH, case_revision=1.
        e1 = {
            "event_id": "evt-req-1", "event_type": "STUDENT_RISK", "entity_id": enrollment_id, "entity_revision": 1,
            "event_time": "2026-11-24T01:00:00Z", "effective_time": "2026-11-24T00:00:00Z",
            "correlation_id": "c1", "idempotency_key": "k1",
            "payload": {"student_id": student_id, "course_id": course_id,
                        "changed_evidence_refs": [{"kind": "grade", "record_id": "g-4", "record_revision": 1, "source_id": "a-4"}]},
        }
        r1, grant1, s1 = intake.accept_risk(json.dumps(e1), token=SOURCE_TOKEN)
        assert r1.disposition == "NO_DISPATCH" and grant1 is None and s1 is not None and s1.qualifies is False

        # Rev 2: later unexcused absences qualify -> case_revision=2, RESERVED (proves no permanent suppression).
        seed_risk_enrollment(
            db, enrollment_id=enrollment_id, student_id=student_id, course_id=course_id,
            evidence_revision=2, cutoff_at=cutoff, lesson_context=DEFAULT_LESSON_CONTEXT, recipient=recipient,
        )
        for i in (4, 5, 6):
            seed_course_session(db, course_id=course_id, session_id=f"s-{i}", session_sequence=i, held_at=f"2026-11-0{i}T09:00:00Z")
            seed_attendance_record(
                db, enrollment_id=enrollment_id, session_id=f"s-{i}", record_id=f"att-{i}",
                record_revision=1, status="UNEXCUSED_ABSENCE", finalized=True, evidence_revision=2,
            )
        e2 = {
            **e1, "event_id": "evt-req-2", "entity_revision": 2, "correlation_id": "c2", "idempotency_key": "k2",
            "payload": {"student_id": student_id, "course_id": course_id,
                        "changed_evidence_refs": [{"kind": "attendance", "record_id": "att-6", "record_revision": 1, "source_id": "s-6"}]},
        }
        r2, grant2, s2 = intake.accept_risk(json.dumps(e2), token=SOURCE_TOKEN)
        assert r2.disposition == "RESERVED" and grant2 is not None and s2 is not None
        assert s2.case_revision == 2 and s2.qualifies is True and s2.reused_case_revision is False
        out2 = await dispatcher.dispatch_reservation(grant2)
        assert out2.status == "DISPATCHED"

        # Rev 3: change an older attendance session outside the latest-3 window -> unchanged fingerprint -> reused case_revision=2.
        seed_risk_enrollment(
            db, enrollment_id=enrollment_id, student_id=student_id, course_id=course_id,
            evidence_revision=3, cutoff_at=cutoff, lesson_context=DEFAULT_LESSON_CONTEXT, recipient=recipient,
        )
        seed_attendance_record(
            db, enrollment_id=enrollment_id, session_id="s-1", record_id="att-1",
            record_revision=2, status="EXCUSED_ABSENCE", finalized=True, evidence_revision=3,
        )
        e3 = {
            **e1, "event_id": "evt-req-3", "entity_revision": 3, "correlation_id": "c3", "idempotency_key": "k3",
            "payload": {"student_id": student_id, "course_id": course_id,
                        "changed_evidence_refs": [{"kind": "attendance", "record_id": "att-1", "record_revision": 2, "source_id": "s-1"}]},
        }
        r3, grant3, s3 = intake.accept_risk(json.dumps(e3), token=SOURCE_TOKEN)
        assert r3.disposition == "NO_DISPATCH"
        assert grant3 is None
        assert r3.task_id == r2.task_id and r3.thread_id == r2.thread_id
        assert s3 is not None and s3.case_revision == 2 and s3.reused_case_revision is True and s3.origin_event_id == "evt-req-2"
        assert sql(db, "SELECT COUNT(*) FROM admitted_completion_tasks") == [(1,)]
        # The workspace event list must show the reused case's run, not a blank task_id.
        from eduflow.api.workspace_queries import read_trigger_events
        listed = {row.event_id: row.task_id for row in read_trigger_events(db, 10)}
        assert listed["evt-req-3"] == listed["evt-req-2"] == r2.task_id
        assert listed["evt-req-1"] is None


def test_concurrent_barrier_and_cross_trigger_idempotency_conflict(tmp_path: Path):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    risk_event = seed_dev_risk_01(db)
    intake = AssignmentEventIntake(
        CompletionService(ApprovalService(db), evidence_authority=SqliteEvidenceAuthority(db)),
        source_id=SOURCE_ID,
        source_token=SOURCE_TOKEN,
    )

    barrier = Barrier(2)
    payload_a = json.dumps({**risk_event, "event_id": "race-a", "idempotency_key": "race-key-a"})
    payload_b = json.dumps({**risk_event, "event_id": "race-b", "idempotency_key": "race-key-b"})

    def submit(raw):
        barrier.wait()
        return intake.accept_risk(raw, token=SOURCE_TOKEN)

    with ThreadPoolExecutor(max_workers=2) as pool:
        res_a, res_b = list(pool.map(submit, (payload_a, payload_b)))

    assert res_a[0].event_id == res_b[0].event_id
    assert res_a[0].task_id == res_b[0].task_id
    assert sum(1 for item in (res_a, res_b) if item[1] is not None) == 1
    assert sql(db, "SELECT COUNT(*) FROM risk_case_revisions") == [(1,)]
    assert sql(db, "SELECT COUNT(*) FROM trigger_dispatch_reservations") == [(1,)]

    # Cross-trigger key collision with ASSIGNMENT_SUBMISSION returns IDEMPOTENCY_CONFLICT.
    req = GradingRequest(
        student_id="stu-a", course_id="course-a", assignment_id="assign-a",
        submission_id="sub-a", submission_revision=1, submission_evidence={"line-1": "x"},
        rubric={"rubric_id": "r-a", "version": "1", "course_id": "course-a", "assignment_id": "assign-a",
                "criteria": [{"criterion_id": "c1", "description": "desc", "maximum": 10.0}]},
    )
    seed_assignment(db, req, content_ref="content-a")
    assign_event = {
        "event_id": "assign-cross-1", "event_type": "ASSIGNMENT_SUBMISSION",
        "entity_id": "sub-a", "entity_revision": 1,
        "event_time": "2026-11-26T01:00:00Z", "effective_time": "2026-11-26T01:00:00Z",
        "correlation_id": "c-assign", "idempotency_key": "race-key-a",
        "payload": {"student_id": "stu-a", "course_id": "course-a", "assignment_id": "assign-a",
                    "submission_id": "sub-a", "submission_revision": 1, "submission_content_ref": "content-a",
                    "rubric_id": "r-a", "rubric_version": "1"},
    }
    with pytest.raises(TriggerError) as conflict:
        intake.accept(json.dumps(assign_event), token=SOURCE_TOKEN)
    assert conflict.value.code == "IDEMPOTENCY_CONFLICT"


@pytest.mark.asyncio
async def test_tampered_context_invalid_risk_citation_and_optional_no_message(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    checkpoint = tmp_path / "checkpoint.sqlite"
    initialize_database(db)
    forbid_live_model_calls(monkeypatch)
    event_data = seed_dev_risk_01(db, with_recipient=True)

    # 1. Invalid risk citation in Worker output fails completion with zero approvals.
    async def bad_citation_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs):
        return make_lesson_outcome(request, run_id, extra_refs=["risk:DEV-RISK-01:1:grade:forged:1"])

    monkeypatch.setattr(lesson_preparation, "run_lesson", bad_citation_lesson)
    async with open_gate_c_runtime(db, checkpoint) as (_, _, _, intake, dispatcher, authority):
        _, reservation, _ = intake.accept_risk(json.dumps(event_data), token=SOURCE_TOKEN)
        assert reservation is not None
        # Tampered RiskPreparationContext rejected by SqliteEvidenceAuthority.
        valid_ctx = authority.resolve_risk(case_id="DEV-RISK-01")
        assert valid_ctx is not None
        tampered_req = LessonRequest(
            operation="PREPARE",
            course_id=valid_ctx.course_id,
            objectives=DEFAULT_LESSON_CONTEXT.objectives,
            audience=DEFAULT_LESSON_CONTEXT.audience,
            learning_level=DEFAULT_LESSON_CONTEXT.learning_level,
            duration_minutes=DEFAULT_LESSON_CONTEXT.duration_minutes,
            context_version=DEFAULT_LESSON_CONTEXT.context_version,
            context=DEFAULT_LESSON_CONTEXT.context,
            risk_context=valid_ctx.model_copy(update={"reason_codes": ["DECLINING_GRADES"]}),
        )
        with pytest.raises(ValueError):
            validate_risk_context(tampered_req, authority)

        failed = await dispatcher.dispatch_reservation(reservation)
        assert failed.status == "FAILED"
        assert failed.error_code == "INVALID_WORKER_RESULT"
        assert sql(db, "SELECT COUNT(*) FROM approval_requests") == [(0,)]

    # 2. Separate DB: risk lesson without intervention_message_draft succeeds with zero approvals/deliveries.
    db2 = tmp_path / "business2.sqlite"
    cp2 = tmp_path / "checkpoint2.sqlite"
    initialize_database(db2)
    event_2 = seed_dev_risk_01(db2, with_recipient=False)

    async def no_draft_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs):
        return make_lesson_outcome(request, run_id, draft_message=None)

    monkeypatch.setattr(lesson_preparation, "run_lesson", no_draft_lesson)
    async with open_gate_c_runtime(db2, cp2) as (_, _, _, intake2, dispatcher2, _):
        _, res2, _ = intake2.accept_risk(json.dumps(event_2), token=SOURCE_TOKEN)
        assert res2 is not None
        ok = await dispatcher2.dispatch_reservation(res2)
        assert ok.status == "DISPATCHED"
        assert ok.progress is not None and ok.progress.pending is None
        assert sql(db2, "SELECT COUNT(*) FROM approval_requests") == [(0,)]
        assert sql(db2, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]


@pytest.mark.asyncio
async def test_risk_lesson_requires_pinned_claims_and_final_example_check(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    event_data = seed_dev_risk_01(db, with_recipient=True)
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    execution_inputs = []

    async def fake_model(client, **kwargs):
        data = json.loads(kwargs["messages"][1]["content"])
        if "step" in data:
            execution_inputs.append(data)
            reply = {
                "step_id": data["step"]["step_id"], "plan_revision": data["plan"]["revision"],
                "status": "succeeded", "content": "Worked example: 1/2 becomes 2/4. Check: 1×4 = 2×2.",
                "evidence_refs": list(data["citation_catalog"]), "issues": [],
                "intervention_message_draft": "We propose more practice with equivalent fractions.",
            }
        else:
            reply = {
                "plan_id": "worked-example", "revision": 1, "steps": [{
                    "step_id": "S1", "description": "Work through an equivalent fraction",
                    "expected_output": "A worked example with a check and proposed practice", "dependencies": [],
                }],
            }
        return (
            {"message": {"role": "assistant", "content": json.dumps(reply)}},
            TokenUsage(input_tokens=10, output_tokens=5),
        )

    monkeypatch.setattr(specialist_runtime, "request_model_turn", fake_model)
    async with open_gate_c_runtime(db, tmp_path / "checkpoint.sqlite") as (_, _, _, intake, dispatcher, _):
        _, reservation, _ = intake.accept_risk(json.dumps(event_data), token=SOURCE_TOKEN)
        assert reservation is not None
        outcome = await dispatcher.dispatch_reservation(reservation)
    assert outcome.status == "DISPATCHED"
    (execution,) = execution_inputs
    required_risk_terms = (
        "student mastery", "completed worksheets or activities", "external advising",
        "cohort placement", "skills gaps", "only when risk_context explicitly documents",
        "step's content, write a Learning support: section with a concrete classroom action",
        "addresses all pinned risk reason codes",
        "Ground risk claims in cited risk: entries",
        "details in cited teaching materials",
        "separate intervention_message_draft",
    )
    guidance = execution["risk_guidance"]
    execution_requirements = execution["execution_requirements"]
    assert (
        [term for term in required_risk_terms if term not in guidance],
        "final check or verification against the original problem" in execution_requirements,
    ) == ([], True)


@pytest.mark.asyncio
async def test_real_run_lesson_propagates_risk_draft_and_forbids_ordinary_draft(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    event_data = seed_dev_risk_01(db, with_recipient=True)
    intake = AssignmentEventIntake(
        CompletionService(ApprovalService(db), evidence_authority=SqliteEvidenceAuthority(db)),
        source_id=SOURCE_ID,
        source_token=SOURCE_TOKEN,
    )
    intake.accept_risk(json.dumps(event_data), token=SOURCE_TOKEN)
    authority = SqliteEvidenceAuthority(db)
    ctx = authority.resolve_risk(case_id="DEV-RISK-01")
    assert ctx is not None

    plan_json = json.dumps({
        "plan_id": "plan-1",
        "revision": 1,
        "steps": [{"step_id": "S1", "description": "Remediate", "expected_output": "Draft", "dependencies": []}],
    })
    risk_ref = _risk_citation_token(ctx, ctx.evidence_refs[0])
    step_json = json.dumps({
        "step_id": "S1",
        "plan_revision": 1,
        "status": "succeeded",
        "content": "Intervention plan with pinned citation.",
        "evidence_refs": [risk_ref],
        "issues": [],
        "failure_code": None,
        "intervention_message_draft": "Draft parent intervention note.",
    })
    responses = iter([plan_json, step_json])

    async def fake_model(*args, **kwargs):
        return (
            {"message": {"role": "assistant", "content": next(responses)}},
            TokenUsage(input_tokens=10, output_tokens=5),
        )

    monkeypatch.setattr(specialist_runtime, "request_model_turn", fake_model)
    risk_req = LessonRequest(
        operation="PREPARE",
        course_id=ctx.course_id,
        objectives=DEFAULT_LESSON_CONTEXT.objectives,
        audience=DEFAULT_LESSON_CONTEXT.audience,
        learning_level=DEFAULT_LESSON_CONTEXT.learning_level,
        duration_minutes=DEFAULT_LESSON_CONTEXT.duration_minutes,
        context_version=DEFAULT_LESSON_CONTEXT.context_version,
        context=DEFAULT_LESSON_CONTEXT.context,
        risk_context=ctx,
    )
    result = await lesson_preparation.run_lesson(
        risk_req, db_path=db, run_id="real-run-risk", evidence_authority=authority,
    )
    assert result.complete is True
    assert result.intervention_message_draft == "Draft parent intervention note."

    # Ordinary lesson preparation (risk_context=None) must reject intervention_message_draft.
    ordinary_req = risk_req.model_copy(update={"risk_context": None})
    ordinary_step = json.dumps({
        "step_id": "S1",
        "plan_revision": 1,
        "status": "succeeded",
        "content": "Ordinary plan content.",
        "evidence_refs": ["note-1"],
        "issues": [],
        "failure_code": None,
        "intervention_message_draft": "Forbidden message draft.",
    })
    ordinary_responses = iter([plan_json, ordinary_step])

    async def fake_ordinary_model(*args, **kwargs):
        return (
            {"message": {"role": "assistant", "content": next(ordinary_responses)}},
            TokenUsage(input_tokens=8, output_tokens=4),
        )

    monkeypatch.setattr(specialist_runtime, "request_model_turn", fake_ordinary_model)
    with pytest.raises(model_client.InvalidModelResponseError):
        await lesson_preparation.run_lesson(ordinary_req, db_path=db, run_id="real-run-ordinary")


@pytest.mark.asyncio
@pytest.mark.parametrize("retain_step", [False, True], ids=["invalidated", "retained"])
async def test_risk_replan_proposes_only_drafts_from_retained_steps(tmp_path, monkeypatch, retain_step):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    event = seed_dev_risk_01(db, with_recipient=True)
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    draft = "Synthetic risk intervention draft."
    initial_step = {"step_id": "S1", "description": "Initial practice", "expected_output": "Practice", "dependencies": []}
    second_step = {"step_id": "S2", "description": "Review", "expected_output": "Review", "dependencies": ["S1"]}
    revised_step = initial_step if retain_step else {**initial_step, "description": "Revised practice"}
    revised_review = {**second_step, "expected_output": "Review with a revised practice exercise"}
    async with open_gate_c_runtime(db, tmp_path / "checkpoint.sqlite") as (_, completion, _, intake, dispatcher, authority):
        _, reservation, _ = intake.accept_risk(json.dumps(event), token=SOURCE_TOKEN)
        context = authority.resolve_risk(case_id="DEV-RISK-01")
        citation = _risk_citation_token(context, context.evidence_refs[0])

        def step(step_id, revision, *, message=None, issues=None):
            return {
                "step_id": step_id,
                "plan_revision": revision,
                "status": "recoverable_failure" if issues else "succeeded",
                "content": "Synthetic lesson material.",
                "evidence_refs": [citation],
                "issues": issues or [],
                "intervention_message_draft": message,
            }

        responses = [
            {"plan_id": "risk-plan", "revision": 1, "steps": [initial_step, second_step]},
            step("S1", 1, message=draft),
            step("S2", 1, issues=["Revise the exercise"]),
            {"plan_id": "risk-plan", "revision": 2, "steps": [revised_step, revised_review]},
        ]
        if not retain_step:
            responses.append(step("S1", 2))
        responses.append(step("S2", 2))
        turns = iter(responses)

        async def fake_model(*args, **kwargs):
            return (
                {"message": {"role": "assistant", "content": json.dumps(next(turns))}},
                TokenUsage(input_tokens=10, output_tokens=5),
            )

        monkeypatch.setattr(specialist_runtime, "request_model_turn", fake_model)
        outcome = await dispatcher.dispatch_reservation(reservation)
        assert outcome.status == "DISPATCHED"
        result = completion.outcomes(reservation.thread_id)[0].output
        assert result.complete and result.plan.revision == 2 and result.replans == 1
        assert [step.plan_revision for step in result.completed_steps] == [1 if retain_step else 2, 2]
        releases = sql(db, "SELECT COUNT(*) FROM proposed_actions WHERE action_type = 'RELEASE_MESSAGE'")
        expected = (draft, [(1,)]) if retain_step else (None, [(0,)])
        assert (result.intervention_message_draft, releases) == expected


def test_course_isolation_and_lost_commit_recovery(tmp_path: Path, monkeypatch):
    db = tmp_path / "business.sqlite"
    initialize_database(db)
    student_id = "stu-iso"
    cutoff = "2026-11-24T00:00:00Z"

    # Course A qualifies on absences; Course B has only 1 session and must remain INSUFFICIENT.
    seed_risk_enrollment(
        db, enrollment_id="enr-A", student_id=student_id, course_id="course-A",
        evidence_revision=1, cutoff_at=cutoff, lesson_context=DEFAULT_LESSON_CONTEXT,
    )
    seed_risk_enrollment(
        db, enrollment_id="enr-B", student_id=student_id, course_id="course-B",
        evidence_revision=1, cutoff_at=cutoff, lesson_context=DEFAULT_LESSON_CONTEXT,
    )
    for i in (1, 2, 3):
        seed_course_session(db, course_id="course-A", session_id=f"sA-{i}", session_sequence=i, held_at=f"2026-11-0{i}T09:00:00Z")
        seed_attendance_record(
            db, enrollment_id="enr-A", session_id=f"sA-{i}", record_id=f"attA-{i}",
            record_revision=1, status="UNEXCUSED_ABSENCE", finalized=True, evidence_revision=1,
        )
    seed_course_session(db, course_id="course-B", session_id="sB-1", session_sequence=1, held_at="2026-11-01T09:00:00Z")
    seed_attendance_record(
        db, enrollment_id="enr-B", session_id="sB-1", record_id="attB-1",
        record_revision=1, status="UNEXCUSED_ABSENCE", finalized=True, evidence_revision=1,
    )

    intake = AssignmentEventIntake(
        CompletionService(ApprovalService(db), evidence_authority=SqliteEvidenceAuthority(db)),
        source_id=SOURCE_ID,
        source_token=SOURCE_TOKEN,
    )
    evt_b = {
        "event_id": "evt-iso-b", "event_type": "STUDENT_RISK", "entity_id": "enr-B", "entity_revision": 1,
        "event_time": "2026-11-24T01:00:00Z", "effective_time": "2026-11-24T00:00:00Z",
        "correlation_id": "corr-b", "idempotency_key": "key-b",
        "payload": {"student_id": student_id, "course_id": "course-B",
                    "changed_evidence_refs": [{"kind": "attendance", "record_id": "attB-1", "record_revision": 1, "source_id": "sB-1"}]},
    }
    rec_b, grant_b, sum_b = intake.accept_risk(json.dumps(evt_b), token=SOURCE_TOKEN)
    assert rec_b.disposition == "NO_DISPATCH" and grant_b is None
    assert sum_b is not None and sum_b.qualifies is False and sum_b.attendance_status == "INSUFFICIENT"

    # Lost commit acknowledgement recovery preserves the single ownership grant on Course A.
    evt_a = {
        "event_id": "evt-iso-a", "event_type": "STUDENT_RISK", "entity_id": "enr-A", "entity_revision": 1,
        "event_time": "2026-11-24T01:00:00Z", "effective_time": "2026-11-24T00:00:00Z",
        "correlation_id": "corr-a", "idempotency_key": "key-a",
        "payload": {"student_id": student_id, "course_id": "course-A",
                    "changed_evidence_refs": [{"kind": "attendance", "record_id": "attA-3", "record_revision": 1, "source_id": "sA-3"}]},
    }

    def commit_then_drop(conn):
        conn.commit()
        raise sqlite3.OperationalError("simulated lost commit acknowledgement")

    monkeypatch.setattr(intake, "_commit", commit_then_drop)
    rec_a, grant_a, sum_a = intake.accept_risk(json.dumps(evt_a), token=SOURCE_TOKEN)
    assert rec_a.disposition == "RESERVED" and grant_a is not None
    assert sum_a is not None and sum_a.qualifies is True
