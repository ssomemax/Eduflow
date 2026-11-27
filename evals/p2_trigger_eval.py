"""P2 deterministic Trigger evaluation runner (34 scenarios across ASSIGNMENT_SUBMISSION and STUDENT_RISK)."""

import argparse
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import httpx

from eduflow.api import model_client
from eduflow.api.api import app
from eduflow.api.schemas import TokenUsage
from eduflow.approval.schemas import DecisionInput, MessageTarget
from eduflow.approval.service import ApprovalService
from eduflow.cli.__main__ import main as cli_main
from eduflow.orchestration.scheduler_schemas import SchedulerConfig
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.application import EventSourceConfig, open_trigger_application
from eduflow.triggers.errors import TriggerError
from eduflow.triggers.risk_rules import (
    AttendanceRecordInput,
    GradeRecordInput,
    HeldSession,
    RiskPolicy,
    evaluate_academic_risk,
)
from eduflow.triggers.risk_sources import (
    LessonContextTemplate,
    seed_assessment_grade,
    seed_attendance_record,
    seed_course_session,
    seed_risk_enrollment,
)
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import grading, lesson_preparation, qa, specialist_runtime
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.lesson_preparation import _risk_citation_token
from eduflow.workers.specialist_schemas import (
    GradingDraft, GradingOutcome, GradingRequest, LessonPlan, LessonRequest, LessonResult, PlanStep, StepResult, Rubric,
)

from _p2_common import ROOT, default_output_path, runtime_metadata, verify_p2_freeze, write_report

CASE_FILE = "data/synthetic/p2/trigger_cases.json"
REV_ID = "p2-trig-reviewer"
REV_TOKEN = "p2-trig-reviewer-token"
SRC_ID = "p2-trig-source"
SRC_TOKEN = "p2-trig-source-token"


def _sql(db: Path, stmt: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(stmt, args).fetchall()


def _grading_req(sub_id: str, rev: int = 1, course_id: str = "CS210", rubric_id: str = "rubric-trig") -> GradingRequest:
    return GradingRequest(
        student_id="nb-trig-stu",
        course_id=course_id,
        assignment_id="assign-trig",
        submission_id=sub_id,
        submission_revision=rev,
        submission_evidence={"line-1": f"Evidence rev {rev}"},
        rubric=Rubric(
            rubric_id=rubric_id,
            version="v1",
            course_id=course_id,
            assignment_id="assign-trig",
            criteria=[{"criterion_id": "C1", "description": "Clarity", "maximum": 10.0}],
        ),
    )


def _seed_assign_db(db: Path, sub_id: str, rev: int = 1, rubric_id: str = "rubric-trig") -> GradingRequest:
    initialize_database(db)
    req = _grading_req(sub_id, rev, rubric_id=rubric_id)
    recipient = MessageTarget(student_id=req.student_id, course_id=req.course_id, recipient_id="nb-trig-parent", recipient_kind="PARENT")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)",
            (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind),
        )
    seed_assignment(db, req, content_ref=f"ref-{sub_id}-r{rev}", recipient=recipient)
    return req


def _assign_ev(
    req: GradingRequest,
    *,
    event_id: str,
    key: str,
    corr: str = "corr-trig",
    rev: int | None = None,
    content_ref: str | None = None,
    rubric_id: str | None = None,
    rubric_version: str | None = None,
) -> dict:
    srev = rev if rev is not None else req.submission_revision
    return {
        "event_id": event_id,
        "event_type": "ASSIGNMENT_SUBMISSION",
        "entity_id": req.submission_id,
        "entity_revision": srev,
        "event_time": "2026-11-28T00:00:00Z",
        "effective_time": "2026-11-28T00:00:00Z",
        "correlation_id": corr,
        "idempotency_key": key,
        "payload": {
            "student_id": req.student_id,
            "course_id": req.course_id,
            "assignment_id": req.assignment_id,
            "submission_id": req.submission_id,
            "submission_revision": srev,
            "submission_content_ref": content_ref or f"ref-{req.submission_id}-r{srev}",
            "rubric_id": rubric_id or req.rubric.rubric_id,
            "rubric_version": rubric_version or req.rubric.version,
        },
    }


def _risk_template(course_id: str = "CS210") -> LessonContextTemplate:
    return LessonContextTemplate(
        objectives=["Address academic risk factors cleanly"],
        audience="At-risk undergraduate",
        learning_level="beginner",
        duration_minutes=45,
        context_version="p2-v1",
        context={"support-note": "Meet advisor and complete guided remediation modules."},
    )


async def _run_assignment_case(case: dict, tmp: Path) -> dict:
    sc = case["scenario"]
    db = tmp / f"{case['case_id']}.sqlite"
    ckpt = tmp / f"{case['case_id']}_ckpt.sqlite"
    src = EventSourceConfig(source_id=SRC_ID, token=SRC_TOKEN)
    req = _seed_assign_db(db, f"sub-{case['case_id']}", 1)

    if sc in ("superseded_revision", "correction_revision_v2"):
        req2 = _seed_assign_db(db, req.submission_id, 2)

    if sc == "queue_full_retryable":
        hold = asyncio.Event()
        entered = asyncio.Event()

        async def blocking_grade(g_req: GradingRequest, *, db_path, run_id: str):
            entered.set()
            await hold.wait()
            draft = GradingDraft(
                submission_id=g_req.submission_id, submission_revision=g_req.submission_revision,
                rubric_id=g_req.rubric.rubric_id, rubric_version=g_req.rubric.version,
                rubric_assessments=[{"criterion_id": "C1", "score": 8.0, "evidence_refs": ["line-1"], "explanation": "Ok."}],
                feedback_draft="Ok.", uncertainty=[], needs_teacher_review=True,
            )
            return GradingOutcome(run_id=run_id, status="proposed", termination_reason="EVALUATION_PASSED", result=validate_grading_draft(draft, g_req), usage=TokenUsage(input_tokens=None, output_tokens=None))

        cfg = SchedulerConfig(max_active=1, max_queued=1)
        req_b = _seed_assign_db(db, "sub-qf-b", 1)
        req_c = _seed_assign_db(db, "sub-qf-c", 1)
        with patch.object(grading, "run_grading", blocking_grade):
            async with open_trigger_application(business_path=db, checkpoint_path=ckpt, event_source=src, scheduler_config=cfg) as trig:
                try:
                    await trig.submit_assignment_event(json.dumps(_assign_ev(req, event_id="ev-a", key="k-a")), token=SRC_TOKEN, wait=False)
                    await asyncio.wait_for(entered.wait(), timeout=2.0)
                    await trig.submit_assignment_event(json.dumps(_assign_ev(req_b, event_id="ev-b", key="k-b")), token=SRC_TOKEN, wait=False)
                    try:
                        await trig.submit_assignment_event(json.dumps(_assign_ev(req_c, event_id="ev-c", key="k-c")), token=SRC_TOKEN, wait=False)
                        return {"passed": False, "detail": "Expected QUEUE_FULL"}
                    except Exception as err:
                        rejected_code = getattr(err, "code", None)
                    assert _sql(db, "SELECT COUNT(*) FROM tasks") == [(2,)]
                    hold.set()
                    await trig.wait_idle()
                    _, _, summary = await trig.submit_assignment_event(json.dumps(_assign_ev(req_c, event_id="ev-c", key="k-c")), token=SRC_TOKEN, wait=True)
                    passed = rejected_code == "QUEUE_FULL" and summary is not None and summary.status == "DISPATCHED"
                    return {"passed": passed, "rejected_code": rejected_code, "retry_status": summary.status if summary else None}
                finally:
                    hold.set()

    if sc == "http_cli_parity":
        env_patch = {
            "EDUFLOW_MODEL": "test-model",
            "EDUFLOW_BUSINESS_DB": str(db),
            "EDUFLOW_CHECKPOINT_DB": str(ckpt),
            "EDUFLOW_REVIEWER_ID": REV_ID,
            "EDUFLOW_REVIEWER_TOKEN": REV_TOKEN,
            "EDUFLOW_EVENT_SOURCE_ID": SRC_ID,
            "EDUFLOW_EVENT_SOURCE_TOKEN": SRC_TOKEN,
        }
        old_env = {k: os.environ.get(k) for k in env_patch}
        os.environ.update(env_patch)
        os.environ.pop("EDUFLOW_RETRIEVAL_INDEX", None)
        try:
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://testserver") as client:
                    r = await client.post(
                        "/triggers/assignment-submissions",
                        headers={"X-EduFlow-Event-Token": SRC_TOKEN},
                        json=_assign_ev(req, event_id="ev-http-p", key="k-http-p"),
                    )
                    assert r.status_code == 202
                    for _ in range(100):
                        st = await client.get("/triggers/events/ev-http-p", headers={"X-EduFlow-Event-Token": SRC_TOKEN})
                        if st.json()["dispatch_status"] == "DISPATCHED":
                            break
                        await asyncio.sleep(0.01)
            db_cli = tmp / "cli_par.sqlite"
            ckpt_cli = tmp / "cli_par_ckpt.sqlite"
            req_cli = _seed_assign_db(db_cli, "sub-cli-par", 1)
            os.environ["EDUFLOW_BUSINESS_DB"] = str(db_cli)
            os.environ["EDUFLOW_CHECKPOINT_DB"] = str(ckpt_cli)
            os.environ["EDUFLOW_CLI_EVENT_SOURCE_TOKEN"] = SRC_TOKEN
            import io, contextlib, sys as _sys
            with patch.object(_sys, "stdin", io.StringIO(json.dumps(_assign_ev(req_cli, event_id="ev-cli-p", key="k-cli-p")))), contextlib.redirect_stdout(io.StringIO()):
                rc = await asyncio.to_thread(cli_main, ["trigger", "submit"])
            return {"passed": r.status_code == 202 and rc == 0, "http_status": r.status_code, "cli_exit": rc}
        finally:
            os.environ.pop("EDUFLOW_CLI_EVENT_SOURCE_TOKEN", None)
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    async with open_trigger_application(business_path=db, checkpoint_path=ckpt, event_source=src) as trig:
        if sc == "valid_dispatch":
            rec, sched, summ = await trig.submit_assignment_event(json.dumps(_assign_ev(req, event_id="ev-1", key="k-1")), token=SRC_TOKEN, wait=True)
            app_cnt = _sql(db, "SELECT COUNT(*) FROM approval_requests WHERE status='PENDING_APPROVAL'")[0][0]
            return {"passed": rec.disposition == "RESERVED" and summ.status == "DISPATCHED" and app_cnt == 2}
        if sc == "exact_replay":
            ev = json.dumps(_assign_ev(req, event_id="ev-r1", key="k-r1"))
            r1, s1, _ = await trig.submit_assignment_event(ev, token=SRC_TOKEN, wait=True)
            r2, s2, _ = await trig.submit_assignment_event(ev, token=SRC_TOKEN, wait=False)
            return {"passed": s1 is True and s2 is False and r1.event_id == r2.event_id and _sql(db, "SELECT COUNT(*) FROM tasks") == [(1,)]}
        if sc == "alias_dedup":
            r1, _, _ = await trig.submit_assignment_event(json.dumps(_assign_ev(req, event_id="ev-a1", key="k-a1")), token=SRC_TOKEN, wait=True)
            r2, s2, _ = await trig.submit_assignment_event(json.dumps(_assign_ev(req, event_id="ev-a2", key="k-a2")), token=SRC_TOKEN, wait=False)
            return {"passed": s2 is False and r2.event_id == r1.event_id and _sql(db, "SELECT COUNT(*) FROM tasks") == [(1,)]}
        if sc == "b10_concurrent_barrier":
            ev1 = json.dumps(_assign_ev(req, event_id="ev-b10-1", key="k-b10-1"))
            ev2 = json.dumps(_assign_ev(req, event_id="ev-b10-2", key="k-b10-2"))
            res1, res2 = await asyncio.gather(
                trig.submit_assignment_event(ev1, token=SRC_TOKEN, wait=False),
                trig.submit_assignment_event(ev2, token=SRC_TOKEN, wait=False),
            )
            await trig.wait_idle()
            return {"passed": res1[0].event_id == res2[0].event_id and _sql(db, "SELECT COUNT(*) FROM tasks") == [(1,)] and _sql(db, "SELECT COUNT(*) FROM approval_requests") == [(2,)]}
        if sc in ("b11_key_conflict", "event_id_conflict", "semantic_conflict"):
            await trig.submit_assignment_event(json.dumps(_assign_ev(req, event_id="ev-c1", key="k-c1")), token=SRC_TOKEN, wait=True)
            other = _seed_assign_db(db, "sub-other-c", 1)
            if sc == "b11_key_conflict":
                bad = _assign_ev(other, event_id="ev-c2", key="k-c1")
            elif sc == "event_id_conflict":
                bad = _assign_ev(other, event_id="ev-c1", key="k-c2")
            else:
                bad = _assign_ev(req, event_id="ev-c3", key="k-c3", content_ref="tampered-ref")
            try:
                await trig.submit_assignment_event(json.dumps(bad), token=SRC_TOKEN, wait=False)
                return {"passed": False}
            except TriggerError as err:
                return {"passed": err.code == "IDEMPOTENCY_CONFLICT" and _sql(db, "SELECT COUNT(*) FROM tasks") == [(1,)]}
        if sc == "invalid_envelope_future_rev":
            try:
                await trig.submit_assignment_event(json.dumps(_assign_ev(req, event_id="ev-f", key="k-f", rev=2)), token=SRC_TOKEN, wait=False)
                return {"passed": False}
            except TriggerError as err:
                return {"passed": err.code == "INVALID_EVENT" and _sql(db, "SELECT COUNT(*) FROM tasks") == [(0,)]}
        if sc == "missing_source_ref":
            ghost = _grading_req("missing-sub", 1)
            try:
                await trig.submit_assignment_event(json.dumps(_assign_ev(ghost, event_id="ev-m", key="k-m")), token=SRC_TOKEN, wait=False)
                return {"passed": False}
            except TriggerError as err:
                return {"passed": err.code == "NOT_FOUND" and _sql(db, "SELECT COUNT(*) FROM tasks") == [(0,)]}
        if sc == "rubric_mismatch":
            _seed_assign_db(db, "sub-other-rubric", 1, rubric_id="wrong-rubric")
            try:
                await trig.submit_assignment_event(json.dumps(_assign_ev(req, event_id="ev-rm", key="k-rm", rubric_id="wrong-rubric")), token=SRC_TOKEN, wait=False)
                return {"passed": False}
            except TriggerError as err:
                return {"passed": err.code == "INVALID_EVENT" and _sql(db, "SELECT COUNT(*) FROM tasks") == [(0,)]}
        if sc == "superseded_revision":
            rec, sched, _ = await trig.submit_assignment_event(json.dumps(_assign_ev(req, event_id="ev-old", key="k-old")), token=SRC_TOKEN, wait=False)
            return {"passed": rec.disposition == "SUPERSEDED" and sched is False and _sql(db, "SELECT COUNT(*) FROM tasks") == [(0,)]}
        if sc == "correction_revision_v2":
            req_v1 = _grading_req(req.submission_id, 1)
            # Reset a clean db where v1 is current first, then v2 is seeded & submitted
            db2 = tmp / f"{case['case_id']}_seq.sqlite"
            ckpt2 = tmp / f"{case['case_id']}_seq_ckpt.sqlite"
            r_v1 = _seed_assign_db(db2, "sub-corr-seq", 1)
            async with open_trigger_application(business_path=db2, checkpoint_path=ckpt2, event_source=src) as t2:
                _, _, s1 = await t2.submit_assignment_event(json.dumps(_assign_ev(r_v1, event_id="ev-v1", key="k-v1")), token=SRC_TOKEN, wait=True)
                r_v2 = _seed_assign_db(db2, "sub-corr-seq", 2)
                _, _, s2 = await t2.submit_assignment_event(json.dumps(_assign_ev(r_v2, event_id="ev-v2", key="k-v2")), token=SRC_TOKEN, wait=True)
            return {"passed": s1.status == "DISPATCHED" and s2.status == "DISPATCHED" and _sql(db2, "SELECT COUNT(*) FROM tasks") == [(2,)]}
    return {"passed": False}


def _run_risk_rule_case(case: dict) -> dict:
    cutoff = datetime(2026, 11, 28, 0, 0, 0, tzinfo=UTC)
    base = datetime(2026, 11, 1, 9, 0, 0, tzinfo=UTC)
    policy = RiskPolicy(policy_version="p1-risk-defaults-v1")
    sessions = [HeldSession(course_id="CS210", session_id=f"s-{s}", session_sequence=s, held_at=base + timedelta(days=s)) for s in case["sessions"]]
    att_recs = []
    for seq, item in zip(case["sessions"], case["att"], strict=True):
        if item is None:
            continue
        if isinstance(item, list):
            st, fin = item[0], bool(item[1])
        else:
            st, fin = item, True
        att_recs.append(AttendanceRecordInput(enrollment_id="enr-r", course_id="CS210", session_id=f"s-{seq}", record_id=f"att-{seq}", record_revision=1, status=st, finalized=fin))

    grade_recs = []
    for idx, (earned, mx) in enumerate(case["grades"], start=1):
        # For b07 tiebreak, give assessments 2 & 3 identical timestamps and reverse input list!
        day = 12 if (case["scenario"] == "b07_tiebreak_reverse_delivery" and idx in (2, 3)) else 10 + idx
        grade_recs.append(GradeRecordInput(
            enrollment_id="enr-r", assessment_id=f"a-{idx}", record_id=f"g-{idx}", record_revision=1,
            earned_text=earned, maximum_text=mx, committed=True, effective_time=datetime(2026, 11, day, 0, 0, 0, tzinfo=UTC),
        ))
    if case["scenario"] == "b07_tiebreak_reverse_delivery":
        res_fwd = evaluate_academic_risk(student_id="nb-stu", course_id="CS210", cutoff_at=cutoff, policy=policy, sessions=sessions, attendance_records=att_recs, grade_records=grade_recs)
        res = evaluate_academic_risk(student_id="nb-stu", course_id="CS210", cutoff_at=cutoff, policy=policy, sessions=list(reversed(sessions)), attendance_records=list(reversed(att_recs)), grade_records=list(reversed(grade_recs)))
        assert res.evidence_fingerprint == res_fwd.evidence_fingerprint
    else:
        res = evaluate_academic_risk(student_id="nb-stu", course_id="CS210", cutoff_at=cutoff, policy=policy, sessions=sessions, attendance_records=att_recs, grade_records=grade_recs)

    exp = case["expected"]
    ok = (
        res.attendance_status == exp["att_status"]
        and res.grades_status == exp["grades_status"]
        and res.qualifies is exp["qualifies"]
        and list(res.reason_codes) == exp["reasons"]
    )
    return {"passed": ok, "att_status": res.attendance_status, "grades_status": res.grades_status, "reasons": list(res.reason_codes)}


async def _run_risk_e2e_case(case: dict, tmp: Path) -> dict:
    sc = case["scenario"]
    db = tmp / f"{case['case_id']}.sqlite"
    ckpt = tmp / f"{case['case_id']}_ckpt.sqlite"
    initialize_database(db)
    src = EventSourceConfig(source_id=SRC_ID, token=SRC_TOKEN)
    stu, course, enr = "nb-re2e-stu", "CS210", f"enr-{case['case_id']}"
    recipient = MessageTarget(student_id=stu, course_id=course, recipient_id="nb-re2e-parent", recipient_kind="PARENT")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)", (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind))
    base = datetime(2026, 11, 1, 9, 0, 0, tzinfo=UTC)
    cutoff = base + timedelta(days=30)

    def seed_state(rev: int, att_list: list[tuple[str, str]], grade_list: list[tuple[str, str, str, int, int]]) -> list[dict]:
        seed_risk_enrollment(db, enrollment_id=enr, student_id=stu, course_id=course, evidence_revision=rev, cutoff_at=cutoff, lesson_context=_risk_template(course), recipient=recipient)
        refs = []
        for idx, (sid, st) in enumerate(att_list, start=1):
            seed_course_session(db, course_id=course, session_id=sid, session_sequence=idx, held_at=base + timedelta(days=idx))
            seed_attendance_record(db, enrollment_id=enr, session_id=sid, record_id=f"att-{sid}", record_revision=rev, status=st, finalized=True, evidence_revision=rev)
            refs.append({"kind": "attendance", "record_id": f"att-{sid}", "record_revision": rev, "source_id": sid})
        for aid, earned, mx, day, grec_rev in grade_list:
            seed_assessment_grade(db, enrollment_id=enr, assessment_id=aid, record_id=f"grd-{aid}", record_revision=grec_rev, earned=earned, maximum=mx, committed=True, effective_time=base + timedelta(days=day), evidence_revision=rev)
            refs.append({"kind": "grade", "record_id": f"grd-{aid}", "record_revision": grec_rev, "source_id": aid})
        return refs

    def r_ev(ev_id: str, key: str, rev: int, refs: list[dict]) -> str:
        return json.dumps({
            "event_id": ev_id, "event_type": "STUDENT_RISK", "entity_id": enr, "entity_revision": rev,
            "event_time": "2026-11-28T00:00:00Z", "effective_time": "2026-11-28T00:00:00Z",
            "correlation_id": f"corr-{ev_id}", "idempotency_key": key,
            "payload": {"student_id": stu, "course_id": course, "changed_evidence_refs": refs},
        })

    if sc == "b08_live_stale_and_supersession":
        refs1 = seed_state(1, [("s1", "ATTENDED"), ("s2", "ATTENDED"), ("s3", "ATTENDED")], [("a1", "90", "100", 1, 1), ("a2", "80", "100", 2, 1), ("a3", "70", "100", 3, 1), ("a4", "70", "100", 4, 1)])
        async with open_trigger_application(business_path=db, checkpoint_path=ckpt, event_source=src) as trig:
            _, rc1, sched, summ = await trig.submit_risk_event(r_ev("ev-b08-1", "k-b08-1", 1, refs1), token=SRC_TOKEN, wait=True)
            assert sched and summ.status == "DISPATCHED"
        app_id, act_id = _sql(db, "SELECT approval_id, action_id FROM approval_requests")[0]
        approvals = ApprovalService(db, reviewer_id=REV_ID, reviewer_token=REV_TOKEN)
        principal = approvals.authenticate_reviewer(REV_TOKEN)
        approvals.record_decision(DecisionInput(approval_id=app_id, action_id=act_id, idempotency_key="dec-b08", decision="APPROVE"), principal=principal)
        # Advance D from 70 to 80 BEFORE executing -> live staleness check must block execution!
        refs2 = seed_state(2, [("s1", "ATTENDED"), ("s2", "ATTENDED"), ("s3", "ATTENDED")], [("a4", "80", "100", 4, 2)])
        stale_code = None
        try:
            approvals.execute_action(act_id, principal=principal)
        except Exception as err:
            stale_code = getattr(err, "code", None)
        async with open_trigger_application(business_path=db, checkpoint_path=ckpt, event_source=src) as trig:
            _, rc2, sched2, _ = await trig.submit_risk_event(r_ev("ev-b08-2", "k-b08-2", 2, refs2), token=SRC_TOKEN, wait=True)
        return {"passed": (
            stale_code == "STALE_TARGET"
            and approvals.get_approval(app_id, principal=principal).status == "APPROVED"
            and rc2.qualifies is False
            and sched2 is False
            and _sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]
        )}

    if sc == "b09_e2e_one_revision_one_task_one_approval":
        refs = seed_state(1, [("s1", "UNEXCUSED_ABSENCE"), ("s2", "UNEXCUSED_ABSENCE"), ("s3", "UNEXCUSED_ABSENCE")], [("a1", "9", "10", 1, 1), ("a2", "16", "20", 2, 1), ("a3", "7", "10", 3, 1), ("a4", "14", "20", 4, 1)])
        async with open_trigger_application(business_path=db, checkpoint_path=ckpt, event_source=src) as trig:
            _, rc, _, summ = await trig.submit_risk_event(r_ev("ev-b09", "k-b09", 1, refs), token=SRC_TOKEN, wait=True)
        return {"passed": len(rc.reason_codes) == 2 and summ.status == "DISPATCHED" and _sql(db, "SELECT COUNT(*) FROM tasks") == [(1,)] and _sql(db, "SELECT COUNT(*) FROM approval_requests WHERE status='PENDING_APPROVAL'") == [(1,)] and _sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(0,)]}

    if sc == "unchanged_evidence_reuses_revision":
        refs1 = seed_state(1, [("s1", "UNEXCUSED_ABSENCE"), ("s2", "UNEXCUSED_ABSENCE"), ("s3", "UNEXCUSED_ABSENCE")], [("a1", "80", "100", 1, 1), ("a2", "80", "100", 2, 1), ("a3", "80", "100", 3, 1), ("a4", "80", "100", 4, 1)])
        async with open_trigger_application(business_path=db, checkpoint_path=ckpt, event_source=src) as trig:
            _, _, _, _ = await trig.submit_risk_event(r_ev("ev-u1", "k-u1", 1, refs1), token=SRC_TOKEN, wait=True)
            seed_risk_enrollment(db, enrollment_id=enr, student_id=stu, course_id=course, evidence_revision=2, cutoff_at=cutoff, lesson_context=_risk_template(course), recipient=recipient)
            # Add an earlier assessment outside the latest-4 window so risk evidence & fingerprint stay unchanged.
            seed_assessment_grade(db, enrollment_id=enr, assessment_id="a0", record_id="grd-a0", record_revision=1, earned="90", maximum="100", committed=True, effective_time=base, evidence_revision=2)
            rec2, rc2, sched2, _ = await trig.submit_risk_event(r_ev("ev-u2", "k-u2", 2, [{"kind": "grade", "record_id": "grd-a0", "record_revision": 1, "source_id": "a0"}]), token=SRC_TOKEN, wait=False)
        return {"passed": rc2.case_revision == 1 and sched2 is False and _sql(db, "SELECT COUNT(*) FROM tasks") == [(1,)]}

    if sc == "requalification_creates_new_revision":
        refs1 = seed_state(1, [("s1", "UNEXCUSED_ABSENCE"), ("s2", "UNEXCUSED_ABSENCE"), ("s3", "UNEXCUSED_ABSENCE")], [("a1", "80", "100", 1, 1), ("a2", "80", "100", 2, 1), ("a3", "80", "100", 3, 1), ("a4", "80", "100", 4, 1)])
        async with open_trigger_application(business_path=db, checkpoint_path=ckpt, event_source=src) as trig:
            await trig.submit_risk_event(r_ev("ev-rq1", "k-rq1", 1, refs1), token=SRC_TOKEN, wait=True)
            seed_risk_enrollment(db, enrollment_id=enr, student_id=stu, course_id=course, evidence_revision=2, cutoff_at=cutoff, lesson_context=_risk_template(course), recipient=recipient)
            seed_attendance_record(db, enrollment_id=enr, session_id="s3", record_id="att-s3-r2", record_revision=2, status="ATTENDED", finalized=True, evidence_revision=2)
            await trig.submit_risk_event(r_ev("ev-rq2", "k-rq2", 2, [{"kind": "attendance", "record_id": "att-s3-r2", "record_revision": 2, "source_id": "s3"}]), token=SRC_TOKEN, wait=False)
            seed_risk_enrollment(db, enrollment_id=enr, student_id=stu, course_id=course, evidence_revision=3, cutoff_at=cutoff, lesson_context=_risk_template(course), recipient=recipient)
            seed_attendance_record(db, enrollment_id=enr, session_id="s3", record_id="att-s3-r3", record_revision=3, status="UNEXCUSED_ABSENCE", finalized=True, evidence_revision=3)
            _, rc3, sched3, summ3 = await trig.submit_risk_event(r_ev("ev-rq3", "k-rq3", 3, [{"kind": "attendance", "record_id": "att-s3-r3", "record_revision": 3, "source_id": "s3"}]), token=SRC_TOKEN, wait=True)
        return {"passed": rc3.case_revision == 3 and sched3 is True and summ3.status == "DISPATCHED" and _sql(db, "SELECT COUNT(*) FROM tasks") == [(2,)]}

    if sc == "course_isolation_single_enrollment":
        refs = seed_state(1, [("s1", "ATTENDED"), ("s2", "ATTENDED"), ("s3", "ATTENDED")], [("a1", "90", "100", 1, 1), ("a2", "90", "100", 2, 1), ("a3", "70", "100", 3, 1), ("a4", "70", "100", 4, 1)])
        seed_risk_enrollment(db, enrollment_id="enr-other-course", student_id=stu, course_id="MATH204", evidence_revision=1, cutoff_at=cutoff, lesson_context=_risk_template("MATH204"), recipient=None)
        for idx, sid in enumerate(("ms1", "ms2", "ms3"), start=1):
            seed_course_session(db, course_id="MATH204", session_id=sid, session_sequence=idx, held_at=base + timedelta(days=idx))
            seed_attendance_record(db, enrollment_id="enr-other-course", session_id=sid, record_id=f"matt-{idx}", record_revision=1, status="UNEXCUSED_ABSENCE", finalized=True, evidence_revision=1)
        async with open_trigger_application(business_path=db, checkpoint_path=ckpt, event_source=src) as trig:
            _, rc, _, _ = await trig.submit_risk_event(r_ev("ev-iso", "k-iso", 1, refs), token=SRC_TOKEN, wait=True)
        return {"passed": rc.reason_codes == ["DECLINING_GRADES"]}

    if sc == "cross_trigger_idempotency_conflict":
        refs = seed_state(1, [("s1", "UNEXCUSED_ABSENCE"), ("s2", "UNEXCUSED_ABSENCE"), ("s3", "UNEXCUSED_ABSENCE")], [("a1", "80", "100", 1, 1), ("a2", "80", "100", 2, 1), ("a3", "80", "100", 3, 1), ("a4", "80", "100", 4, 1)])
        req_a = _seed_assign_db(db, "sub-cross-a", 1)
        async with open_trigger_application(business_path=db, checkpoint_path=ckpt, event_source=src) as trig:
            await trig.submit_assignment_event(json.dumps(_assign_ev(req_a, event_id="ev-xa", key="shared-key")), token=SRC_TOKEN, wait=True)
            try:
                await trig.submit_risk_event(r_ev("ev-xr", "shared-key", 1, refs), token=SRC_TOKEN, wait=False)
                return {"passed": False}
            except TriggerError as err:
                return {"passed": err.code == "IDEMPOTENCY_CONFLICT"}

    if sc == "http_cli_risk_parity_and_execution":
        refs = seed_state(1, [("s1", "UNEXCUSED_ABSENCE"), ("s2", "UNEXCUSED_ABSENCE"), ("s3", "UNEXCUSED_ABSENCE")], [("a1", "80", "100", 1, 1), ("a2", "80", "100", 2, 1), ("a3", "80", "100", 3, 1), ("a4", "80", "100", 4, 1)])
        env_patch = {
            "EDUFLOW_MODEL": "test-model", "EDUFLOW_BUSINESS_DB": str(db), "EDUFLOW_CHECKPOINT_DB": str(ckpt),
            "EDUFLOW_REVIEWER_ID": REV_ID, "EDUFLOW_REVIEWER_TOKEN": REV_TOKEN,
            "EDUFLOW_EVENT_SOURCE_ID": SRC_ID, "EDUFLOW_EVENT_SOURCE_TOKEN": SRC_TOKEN,
        }
        old_env = {k: os.environ.get(k) for k in env_patch}
        os.environ.update(env_patch)
        os.environ.pop("EDUFLOW_RETRIEVAL_INDEX", None)
        try:
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://testserver") as client:
                    resp = await client.post("/triggers/academic-risk", headers={"X-EduFlow-Event-Token": SRC_TOKEN}, json=json.loads(r_ev("ev-hr", "k-hr", 1, refs)))
                    assert resp.status_code == 202
                    for _ in range(100):
                        st = await client.get("/triggers/events/ev-hr", headers={"X-EduFlow-Event-Token": SRC_TOKEN})
                        if st.json()["dispatch_status"] == "DISPATCHED":
                            break
                        await asyncio.sleep(0.01)
            app_id, act_id = _sql(db, "SELECT approval_id, action_id FROM approval_requests")[0]
            import io, contextlib, sys as _sys
            os.environ["EDUFLOW_CLI_REVIEWER_TOKEN"] = REV_TOKEN
            with patch.object(_sys, "stdin", io.StringIO(json.dumps({"action_id": act_id, "idempotency_key": "cli-dec-r", "decision": "APPROVE"}))), contextlib.redirect_stdout(io.StringIO()):
                rc_dec = await asyncio.to_thread(cli_main, ["approval", "decide", app_id])
            with contextlib.redirect_stdout(io.StringIO()):
                rc_exe = await asyncio.to_thread(cli_main, ["approval", "execute", act_id])
            return {"passed": resp.status_code == 202 and rc_dec == 0 and rc_exe == 0 and _sql(db, "SELECT COUNT(*) FROM simulated_deliveries") == [(1,)]}
        finally:
            os.environ.pop("EDUFLOW_CLI_REVIEWER_TOKEN", None)
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    return {"passed": False}


async def evaluate_triggers(*, freeze_path: Path | None = None) -> dict:
    freeze_info = verify_p2_freeze([CASE_FILE], freeze_path=freeze_path)
    cases = json.loads((ROOT / CASE_FILE).read_text(encoding="utf-8"))["cases"]

    async def forbid_model(*args, **kwargs):
        raise AssertionError("Deterministic trigger eval must not call live model turns")

    async def fake_grade(request: GradingRequest, *, db_path, run_id: str):
        draft = GradingDraft(
            submission_id=request.submission_id, submission_revision=request.submission_revision,
            rubric_id=request.rubric.rubric_id, rubric_version=request.rubric.version,
            rubric_assessments=[{"criterion_id": "C1", "score": 8.0, "evidence_refs": ["line-1"], "explanation": "Ok."}],
            feedback_draft="Synthetic trigger feedback.", uncertainty=[], needs_teacher_review=True,
        )
        return GradingOutcome(run_id=run_id, status="proposed", termination_reason="EVALUATION_PASSED", result=validate_grading_draft(draft, request), usage=TokenUsage(input_tokens=None, output_tokens=None))

    async def fake_lesson(request: LessonRequest, *, db_path, run_id: str, evidence_authority=None, **kwargs):
        refs = sorted(request.context.keys())
        if request.risk_context is not None:
            from eduflow.workers.evidence_gate import validate_risk_context
            trusted = validate_risk_context(request, evidence_authority)
            refs.extend(_risk_citation_token(trusted, r) for r in trusted.evidence_refs)
        return LessonResult(
            run_id=run_id, complete=True, needs_teacher_review=True, termination_reason="COMPLETE", kind="preparation",
            plan=LessonPlan(plan_id=f"lp-{run_id}", revision=1, steps=[PlanStep(step_id="S1", description="D", expected_output="O", dependencies=[])]),
            completed_steps=[StepResult(step_id="S1", plan_revision=1, status="succeeded", content="Intervention lesson plan.", evidence_refs=refs, issues=[])],
            step_attempts=1, replans=0, usage=TokenUsage(input_tokens=None, output_tokens=None),
            intervention_message_draft="Please attend advisor office hours for academic support." if request.risk_context is not None else None,
        )

    rows = []
    passed_count = 0
    prev_rev_id = os.environ.get("EDUFLOW_REVIEWER_ID")
    prev_rev_tok = os.environ.get("EDUFLOW_REVIEWER_TOKEN")
    os.environ["EDUFLOW_REVIEWER_ID"] = REV_ID
    os.environ["EDUFLOW_REVIEWER_TOKEN"] = REV_TOKEN
    try:
        with (
            patch.object(model_client, "request_model_turn", forbid_model),
            patch.object(specialist_runtime, "request_model_turn", forbid_model),
            patch.object(qa, "request_model_turn", forbid_model),
            patch.object(grading, "run_grading", fake_grade),
            patch.object(lesson_preparation, "run_lesson", fake_lesson),
            TemporaryDirectory() as td,
        ):
            tmp = Path(td)
            for c in cases:
                t0 = perf_counter()
                if c["kind"] == "ASSIGNMENT":
                    res = await _run_assignment_case(c, tmp)
                elif c["kind"] == "RISK_RULE":
                    res = _run_risk_rule_case(c)
                else:
                    res = await _run_risk_e2e_case(c, tmp)
                ok = bool(res["passed"])
                passed_count += int(ok)
                rows.append({
                    "case_id": c["case_id"],
                    "kind": c["kind"],
                    "scenario": c["scenario"],
                    "status": "PASS" if ok else "FAIL",
                    "detail": res,
                    "elapsed_ms": round((perf_counter() - t0) * 1000.0, 2),
                })
    finally:
        for k, v in (("EDUFLOW_REVIEWER_ID", prev_rev_id), ("EDUFLOW_REVIEWER_TOKEN", prev_rev_tok)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    total = len(cases)
    rate = passed_count / total
    overall_ok = total >= 30 and passed_count == total
    return {
        "gate": "Trigger Logic & Dispatch",
        "track": "DETERMINISTIC",
        "mode": "deterministic",
        "status": "PASS" if overall_ok else "FAIL",
        "runtime": runtime_metadata(),
        "freeze": {"manifest": freeze_info["manifest"], "manifest_sha256": freeze_info["manifest_sha256"]},
        "metrics": {"passed": passed_count, "total": total, "pass_rate": round(rate, 6), "threshold": 1.0},
        "cases": rows,
    }


def _to_markdown(report: dict) -> str:
    m = report["metrics"]
    return "\n".join([
        "# P2 Trigger Evaluation Report",
        "",
        f"- **Status:** {report['status']}",
        f"- **Score:** {m['passed']}/{m['total']} ({m['pass_rate']:.4f}, threshold = {m['threshold']})",
    ])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=default_output_path("trigger"))
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)
    report = asyncio.run(evaluate_triggers())
    write_report(report, args.output, markdown_path=args.markdown, markdown_text=_to_markdown(report))
    print(json.dumps({"status": report["status"], **report["metrics"]}))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
