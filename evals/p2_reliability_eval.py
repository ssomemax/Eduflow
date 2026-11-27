"""P2 deterministic Reliability & Fault-Isolation evaluation runner (13 frozen scenarios, 0 leaks)."""

import argparse
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import httpx

from eduflow.api import model_client
from eduflow.api.model_client import InvalidModelResponseError
from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.approval.schemas import DecisionInput, MessageTarget
from eduflow.approval.service import ApprovalService
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.scheduler import AsyncOrchestrator, CompletionContext, open_orchestrator
from eduflow.orchestration.scheduler_errors import SchedulerError
from eduflow.orchestration.scheduler_schemas import SchedulerConfig, TaskSpec
from eduflow.orchestration.schemas import TaskSnapshot, WorkerResult
from eduflow.retrieval.index import RetrievalError
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import grading, lesson_preparation, qa, specialist_runtime
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.specialist_schemas import (
    GradingDraft, GradingOutcome, GradingRequest, LessonPlan, LessonRequest, LessonResult, PlanStep, StepResult, Rubric,
)

from _p2_common import ROOT, default_output_path, runtime_metadata, verify_p2_freeze, write_report

CASE_FILE = "data/synthetic/p2/reliability_cases.json"
REV_ID = "p2-rel-reviewer"
REV_TOKEN = "p2-rel-reviewer-token"


def _sql(db: Path, stmt: str, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        return conn.execute(stmt, args).fetchall()


def _grade_req(sub_id: str, evidence: str = "Synthetic evidence") -> GradingRequest:
    return GradingRequest(
        student_id="nb-rel-stu",
        course_id="CS210",
        assignment_id="assign-rel",
        submission_id=sub_id,
        submission_revision=1,
        submission_evidence={"line-1": evidence},
        rubric=Rubric(
            rubric_id="rubric-rel", version="v1", course_id="CS210", assignment_id="assign-rel",
            criteria=[{"criterion_id": "C1", "description": "Clarity", "maximum": 10.0}],
        ),
    )


def _grade_out(req: GradingRequest, run_id: str, feedback: str = "Feedback") -> GradingOutcome:
    draft = GradingDraft(
        submission_id=req.submission_id, submission_revision=1, rubric_id=req.rubric.rubric_id,
        rubric_version=req.rubric.version,
        rubric_assessments=[{"criterion_id": "C1", "score": 8.0, "evidence_refs": ["line-1"], "explanation": "Ok."}],
        feedback_draft=feedback, uncertainty=[], needs_teacher_review=True,
    )
    return GradingOutcome(run_id=run_id, status="proposed", termination_reason="EVALUATION_PASSED", result=validate_grading_draft(draft, req), usage=TokenUsage(input_tokens=None, output_tokens=None))


def _seed_comp(db: Path, comp: CompletionService, *, tid: str, rid: str, th: str, corr: str, sub: str) -> GradingRequest:
    req = _grade_req(sub)
    recipient = MessageTarget(student_id=req.student_id, course_id=req.course_id, recipient_id="nb-rel-parent", recipient_kind="PARENT")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)", (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind))
    seed_assignment(db, req, content_ref=f"ref-{sub}", recipient=recipient)
    comp.admit_fixture(TaskSnapshot(task_id=tid, request_id=rid, position=0, worker_type="ASSIGNMENT_GRADING", input=req), thread_id=th, correlation_id=corr, recipient=recipient)
    return req


async def _run_scenario(scenario: str, db: Path) -> tuple[bool, int]:
    leaks = 0
    if scenario == "b12_queue_saturation_zero_phantoms":
        hold = asyncio.Event()
        three = asyncio.Event()
        seen = 0

        async def hqa(q: str, **kw):
            nonlocal seen
            seen += 1
            if seen == 3:
                three.set()
            if q.startswith("act-"):
                await hold.wait()
            return TeachingAnswer(answer=q, key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        with patch.object(qa, "run_qa", hqa):
            async with open_orchestrator(db) as orch:
                try:
                    for i in range(3):
                        await orch.submit(TaskSpec(task_id=f"a-{i}", correlation_id=f"ca-{i}", origin_type="REQUEST", origin_id=f"oa-{i}", worker_type="RAG_QA", input=f"act-{i}"))
                    await asyncio.wait_for(three.wait(), timeout=2.0)
                    for i in range(32):
                        await orch.submit(TaskSpec(task_id=f"q-{i}", correlation_id=f"cq-{i}", origin_type="REQUEST", origin_id=f"oq-{i}", worker_type="RAG_QA", input=f"wait-{i}"))
                    before = _sql(db, "SELECT COUNT(*) FROM tasks")[0][0]
                    try:
                        await orch.submit(TaskSpec(task_id="extra", correlation_id="ce", origin_type="REQUEST", origin_id="oe", worker_type="RAG_QA", input="extra"))
                        return False, 0
                    except SchedulerError as err:
                        rejected = err.code == "QUEUE_FULL"
                    after = _sql(db, "SELECT COUNT(*) FROM tasks")[0][0]
                    rep = await orch.submit(TaskSpec(task_id="dup", correlation_id="ca-0", origin_type="REQUEST", origin_id="oa-0", worker_type="RAG_QA", input="act-0"))
                    hold.set()
                    await orch.collect([f"a-{i}" for i in range(3)] + [f"q-{i}" for i in range(32)])
                    return bool(rejected and before == 35 and after == 35 and rep.replayed and orch.peak_active == 3), 0
                finally:
                    hold.set()

    if scenario == "b13_worker_exception_isolation":
        async def fqa(q: str, **kw):
            if q == "boom":
                raise RuntimeError("PRIVATE_REL_SECRET")
            return TeachingAnswer(answer=q, key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        with patch.object(qa, "run_qa", fqa):
            async with open_orchestrator(db) as orch:
                for tid, q in (("bad", "boom"), ("ok1", "s1"), ("ok2", "s2")):
                    await orch.submit(TaskSpec(task_id=tid, correlation_id=f"c-{tid}", origin_type="REQUEST", origin_id=f"o-{tid}", worker_type="RAG_QA", input=q))
                recs = await orch.collect(["bad", "ok1", "ok2"])
                secret_leaked = "PRIVATE_REL_SECRET" in recs["bad"].model_dump_json()
                leaks += int(secret_leaked)
                return bool(recs["bad"].status == "FAILED" and recs["bad"].error.code == "WORKER_FAILED" and recs["ok1"].status == "SUCCEEDED" and recs["ok2"].status == "SUCCEEDED"), leaks

    if scenario == "s2_context_isolation_canary_markers":
        async def iqa(q: str, **kw):
            return TeachingAnswer(answer=f"QA[{q}]", key_points=[q], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        async def igrd(req: GradingRequest, *, db_path, run_id: str):
            orig = req.submission_evidence["line-1"]
            req.submission_evidence["line-1"] = "MUTATED"
            return _grade_out(req, run_id, feedback=orig)

        async def iles(req: LessonRequest, *, db_path, run_id: str, **kw):
            orig = req.context["k1"]
            req.context["k1"] = "MUTATED"
            return LessonResult(run_id=run_id, complete=True, needs_teacher_review=False, termination_reason="COMPLETE", kind="preparation", plan=LessonPlan(plan_id=f"p-{run_id}", revision=1, steps=[PlanStep(step_id="S1", description="D", expected_output="O", dependencies=[])]), completed_steps=[StepResult(step_id="S1", plan_revision=1, status="succeeded", content=orig, evidence_refs=["k1"], issues=[])], step_attempts=1, replans=0, usage=TokenUsage(input_tokens=None, output_tokens=None))

        with patch.object(qa, "run_qa", iqa), patch.object(grading, "run_grading", igrd), patch.object(lesson_preparation, "run_lesson", iles):
            async with open_orchestrator(db) as orch:
                await orch.submit(TaskSpec(task_id="iq", correlation_id="c1", origin_type="REQUEST", origin_id="o1", worker_type="RAG_QA", input="CANARY_Q"))
                await orch.submit(TaskSpec(task_id="ig", correlation_id="c2", origin_type="REQUEST", origin_id="o2", worker_type="ASSIGNMENT_GRADING", input=_grade_req("sub-c", "CANARY_G")))
                await orch.submit(TaskSpec(task_id="il", correlation_id="c3", origin_type="REQUEST", origin_id="o3", worker_type="LESSON_PREPARATION", input=LessonRequest(operation="PREPARE", course_id="CS210", objectives=["O"], audience="A", learning_level="beginner", duration_minutes=15, context_version="v1", context={"k1": "CANARY_L"})))
                recs = await orch.collect(["iq", "ig", "il"])
                qj, gj, lj = recs["iq"].result.model_dump_json(), recs["ig"].result.model_dump_json(), recs["il"].result.model_dump_json()
                cross = ("CANARY_G" in qj) or ("CANARY_L" in qj) or ("CANARY_Q" in gj) or ("CANARY_L" in gj) or ("CANARY_Q" in lj) or ("CANARY_G" in lj)
                leaks += int(cross)
                return bool(("CANARY_Q" in qj) and ("CANARY_G" in gj) and ("CANARY_L" in lj) and not cross), leaks

    if scenario == "b14_timeout_discards_late_output":
        initialize_database(db)
        comp = CompletionService(ApprovalService(db, reviewer_id=REV_ID, reviewer_token=REV_TOKEN))
        r1 = _seed_comp(db, comp, tid="b14-s", rid="rs", th="ths", corr="cs", sub="subs")
        _seed_comp(db, comp, tid="b14-f", rid="rf", th="thf", corr="cf", sub="subf")
        comp.claim("ths", "rs")
        comp.claim("thf", "rf")
        late = asyncio.Event()

        async def tgrd(req: GradingRequest, *, db_path, run_id: str):
            if run_id == "b14-s":
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    late.set()
                    return _grade_out(req, run_id, feedback="LATE")
            return _grade_out(req, run_id, feedback="FAST")

        with patch.object(grading, "run_grading", tgrd):
            async with open_orchestrator(db, completion=comp) as orch:
                await orch.submit(TaskSpec(task_id="b14-s", correlation_id="cs", origin_type="REQUEST", origin_id="rs", worker_type="ASSIGNMENT_GRADING", input=r1, timeout_seconds=0.05), completion_context=CompletionContext(thread_id="ths", correlation_id="cs"))
                await orch.submit(TaskSpec(task_id="b14-f", correlation_id="cf", origin_type="REQUEST", origin_id="rf", worker_type="ASSIGNMENT_GRADING", input=_grade_req("subf"), timeout_seconds=5.0), completion_context=CompletionContext(thread_id="thf", correlation_id="cf"))
                recs = await orch.collect(["b14-s", "b14-f"])
                await asyncio.wait_for(late.wait(), timeout=2.0)
                return bool(recs["b14-s"].status == "TIMED_OUT" and recs["b14-f"].status == "SUCCEEDED" and _sql(db, "SELECT COUNT(*) FROM approval_requests WHERE thread_id='ths'") == [(0,)]), 0

    if scenario == "b15_timeout_holds_slot_until_cleanup":
        cleanup_in = asyncio.Event()
        rel_cleanup = asyncio.Event()
        rel_hold = asyncio.Event()
        all3 = asyncio.Event()
        wait_started = asyncio.Event()
        cnt = 0

        async def cqa(q: str, **kw):
            nonlocal cnt
            cnt += 1
            if cnt == 3:
                all3.set()
            if q == "exp":
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    cleanup_in.set()
                    await rel_cleanup.wait()
                    raise
            elif q.startswith("hold"):
                await rel_hold.wait()
            elif q == "wait":
                wait_started.set()
            return TeachingAnswer(answer=q, key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        with patch.object(qa, "run_qa", cqa):
            async with open_orchestrator(db) as orch:
                try:
                    await orch.submit(TaskSpec(task_id="exp", correlation_id="c0", origin_type="REQUEST", origin_id="o0", worker_type="RAG_QA", input="exp", timeout_seconds=0.05))
                    await orch.submit(TaskSpec(task_id="h1", correlation_id="c1", origin_type="REQUEST", origin_id="o1", worker_type="RAG_QA", input="hold1"))
                    await orch.submit(TaskSpec(task_id="h2", correlation_id="c2", origin_type="REQUEST", origin_id="o2", worker_type="RAG_QA", input="hold2"))
                    await asyncio.wait_for(all3.wait(), timeout=2.0)
                    await orch.submit(TaskSpec(task_id="wt", correlation_id="c3", origin_type="REQUEST", origin_id="o3", worker_type="RAG_QA", input="wait"))
                    await asyncio.wait_for(cleanup_in.wait(), timeout=2.0)
                    await asyncio.sleep(0.02)
                    held_ok = orch.get_task("exp").status == "TIMED_OUT" and orch.active_count == 3 and not wait_started.is_set()
                    rel_cleanup.set()
                    await asyncio.wait_for(wait_started.wait(), timeout=2.0)
                    rel_hold.set()
                    recs = await orch.collect(["exp", "h1", "h2", "wt"])
                    return bool(held_ok and recs["wt"].status == "SUCCEEDED" and orch.peak_active == 3), 0
                finally:
                    rel_cleanup.set()
                    rel_hold.set()

    if scenario == "model_provider_connect_and_timeout_isolation":
        async def mqa(q: str, **kw):
            if q == "conn":
                raise httpx.ConnectError("SECRET_HOST")
            if q == "to":
                raise httpx.ReadTimeout("SECRET_TO")
            return TeachingAnswer(answer="ok", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        with patch.object(qa, "run_qa", mqa):
            async with open_orchestrator(db) as orch:
                for i, q in enumerate(("conn", "to", "ok")):
                    await orch.submit(TaskSpec(task_id=f"m{i}", correlation_id=f"c{i}", origin_type="REQUEST", origin_id=f"o{i}", worker_type="RAG_QA", input=q))
                recs = await orch.collect(["m0", "m1", "m2"])
                leaked = "SECRET_" in recs["m0"].model_dump_json() + recs["m1"].model_dump_json()
                leaks += int(leaked)
                return bool(recs["m0"].error.code == "MODEL_SERVICE_FAILED" and recs["m1"].error.code == "MODEL_SERVICE_FAILED" and recs["m2"].status == "SUCCEEDED" and not leaked), leaks

    if scenario == "retrieval_failure_isolation":
        async def rqa(q: str, **kw):
            if q == "ret":
                raise RetrievalError("SECRET_PATH")
            return TeachingAnswer(answer="ok", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        with patch.object(qa, "run_qa", rqa):
            async with open_orchestrator(db) as orch:
                await orch.submit(TaskSpec(task_id="r0", correlation_id="c0", origin_type="REQUEST", origin_id="o0", worker_type="RAG_QA", input="ret"))
                await orch.submit(TaskSpec(task_id="r1", correlation_id="c1", origin_type="REQUEST", origin_id="o1", worker_type="RAG_QA", input="ok"))
                recs = await orch.collect(["r0", "r1"])
                leaked = "SECRET_PATH" in recs["r0"].model_dump_json()
                leaks += int(leaked)
                return bool(recs["r0"].error.code == "RETRIEVAL_FAILED" and recs["r1"].status == "SUCCEEDED" and not leaked), leaks

    if scenario == "invalid_model_and_proposal_rollback":
        initialize_database(db)
        comp = CompletionService(ApprovalService(db, reviewer_id=REV_ID, reviewer_token=REV_TOKEN))
        r1 = _seed_comp(db, comp, tid="im", rid="rim", th="thim", corr="cim", sub="subim")
        r2 = _seed_comp(db, comp, tid="ip", rid="rip", th="thip", corr="cip", sub="subip")
        comp.claim("thim", "rim")
        comp.claim("thip", "rip")

        async def bgrd(req: GradingRequest, *, db_path, run_id: str):
            if run_id == "im":
                raise InvalidModelResponseError("bad")
            return _grade_out(req, run_id, feedback="x" * 20_001)

        with patch.object(grading, "run_grading", bgrd):
            async with open_orchestrator(db, completion=comp) as orch:
                await orch.submit(TaskSpec(task_id="im", correlation_id="cim", origin_type="REQUEST", origin_id="rim", worker_type="ASSIGNMENT_GRADING", input=r1), completion_context=CompletionContext(thread_id="thim", correlation_id="cim"))
                await orch.submit(TaskSpec(task_id="ip", correlation_id="cip", origin_type="REQUEST", origin_id="rip", worker_type="ASSIGNMENT_GRADING", input=r2), completion_context=CompletionContext(thread_id="thip", correlation_id="cip"))
                recs = await orch.collect(["im", "ip"])
                return bool(recs["im"].error.code == "INVALID_MODEL_OUTPUT" and recs["ip"].error.code == "INVALID_WORKER_RESULT" and _sql(db, "SELECT COUNT(*) FROM approval_requests") == [(0,)]), 0

    if scenario == "terminal_tx_failure_zero_partial_state":
        initialize_database(db)
        comp = CompletionService(ApprovalService(db, reviewer_id=REV_ID, reviewer_token=REV_TOKEN))
        r1 = _seed_comp(db, comp, tid="tf", rid="rtf", th="thtf", corr="ctf", sub="subtf")
        comp.claim("thtf", "rtf")

        async def ok_grd(req: GradingRequest, *, db_path, run_id: str):
            return _grade_out(req, run_id)

        async def ok_qa(q: str, **kw):
            return TeachingAnswer(answer="ok", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        with patch.object(grading, "run_grading", ok_grd), patch.object(qa, "run_qa", ok_qa):
            async with open_orchestrator(db, config=SchedulerConfig(max_active=1, max_queued=4), completion=comp) as orch:
                _sql(db, "CREATE TRIGGER p2_rel_fail BEFORE INSERT ON task_audit_events WHEN NEW.to_status IN ('SUCCEEDED', 'FAILED', 'TIMED_OUT') BEGIN SELECT RAISE(ABORT, 'fault'); END")
                await orch.submit(TaskSpec(task_id="tf", correlation_id="ctf", origin_type="REQUEST", origin_id="rtf", worker_type="ASSIGNMENT_GRADING", input=r1), completion_context=CompletionContext(thread_id="thtf", correlation_id="ctf"))
                try:
                    await orch.wait_for_task("tf")
                    return False, 0
                except SchedulerError as err:
                    err_ok = err.code == "PERSISTENCE_UNAVAILABLE" and orch.active_count == 0 and _sql(db, "SELECT COUNT(*) FROM approval_requests") == [(0,)]
                _sql(db, "DROP TRIGGER p2_rel_fail")
                await orch.submit(TaskSpec(task_id="nxt", correlation_id="cn", origin_type="REQUEST", origin_id="on", worker_type="RAG_QA", input="next"))
                return bool(err_ok and (await orch.wait_for_task("nxt")).status == "SUCCEEDED"), 0

    if scenario == "admission_precommit_and_lost_ack_recovery":
        async def ok_qa(q: str, **kw):
            return TeachingAnswer(answer="ok", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        with patch.object(qa, "run_qa", ok_qa):
            async with open_orchestrator(db, config=SchedulerConfig(max_active=1, max_queued=2)) as orch:
                def fail_pre(conn):
                    raise sqlite3.OperationalError("pre-commit fault")

                with patch.object(orch, "_commit_admission", fail_pre):
                    try:
                        await orch.submit(TaskSpec(task_id="pre", correlation_id="c1", origin_type="REQUEST", origin_id="o1", worker_type="RAG_QA", input="q1"))
                        return False, 0
                    except SchedulerError as err:
                        pre_ok = err.code == "PERSISTENCE_UNAVAILABLE" and not err.outcome_unknown and _sql(db, "SELECT COUNT(*) FROM tasks") == [(0,)]

                def lose_ack(conn):
                    conn.commit()
                    raise sqlite3.OperationalError("lost ack")

                with patch.object(orch, "_commit_admission", lose_ack):
                    adm = await orch.submit(TaskSpec(task_id="ack", correlation_id="c2", origin_type="REQUEST", origin_id="o2", worker_type="RAG_QA", input="q2"))
                ack_ok = adm.task_id == "ack" and (await orch.wait_for_task("ack")).status == "SUCCEEDED"

                real_lookup = AsyncOrchestrator._lookup_origin_sync
                calls = 0

                def second_fails(self_arg, ot, oid):
                    nonlocal calls
                    calls += 1
                    if calls >= 2:
                        raise sqlite3.OperationalError("readback fail")
                    return real_lookup(self_arg, ot, oid)

                with patch.object(orch, "_commit_admission", lose_ack), patch.object(AsyncOrchestrator, "_lookup_origin_sync", second_fails):
                    try:
                        await orch.submit(TaskSpec(task_id="unk", correlation_id="c3", origin_type="REQUEST", origin_id="o3", worker_type="RAG_QA", input="q3"))
                        return False, 0
                    except SchedulerError as unk:
                        closed_ok = unk.outcome_unknown and not orch.is_open
                return bool(pre_ok and ack_ok and closed_ok), 0

    if scenario == "graceful_shutdown_interrupts_queued_and_overgrace":
        all3 = asyncio.Event()
        rel_fast = asyncio.Event()
        started = 0

        async def sqa(q: str, **kw):
            nonlocal started
            started += 1
            if started == 3:
                all3.set()
            if q == "fast":
                await rel_fast.wait()
                return TeachingAnswer(answer="ok", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)
            await asyncio.sleep(5.0)
            return TeachingAnswer(answer="late", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        with patch.object(qa, "run_qa", sqa):
            cfg = SchedulerConfig(max_active=3, max_queued=10, default_worker_timeout_seconds=10.0, shutdown_grace_seconds=0.25)
            orch = AsyncOrchestrator(db, config=cfg)
            await orch.start()
            try:
                await orch.submit(TaskSpec(task_id="sf", correlation_id="c1", origin_type="REQUEST", origin_id="o1", worker_type="RAG_QA", input="fast", timeout_seconds=10.0))
                await orch.submit(TaskSpec(task_id="sd", correlation_id="c2", origin_type="REQUEST", origin_id="o2", worker_type="RAG_QA", input="dl", timeout_seconds=0.12))
                await orch.submit(TaskSpec(task_id="sg", correlation_id="c3", origin_type="REQUEST", origin_id="o3", worker_type="RAG_QA", input="grace", timeout_seconds=10.0))
                await asyncio.wait_for(all3.wait(), timeout=2.0)
                await orch.submit(TaskSpec(task_id="sq", correlation_id="c4", origin_type="REQUEST", origin_id="o4", worker_type="RAG_QA", input="queued", timeout_seconds=10.0))
                sd_task = asyncio.create_task(orch.shutdown())
                await asyncio.sleep(0.01)
                rel_fast.set()
                await asyncio.wait_for(sd_task, timeout=5.0)
                return bool(
                    orch.get_task("sf").status == "SUCCEEDED"
                    and orch.get_task("sd").status == "TIMED_OUT"
                    and orch.get_task("sg").error.code == "SHUTDOWN_INTERRUPTED"
                    and orch.get_task("sq").error.code == "SHUTDOWN_INTERRUPTED"
                    and orch.get_task("sq").started_at is None
                ), 0
            finally:
                await orch.close()

    if scenario == "b20_crash_reconcile_zero_auto_replay":
        script = (
            "import asyncio, os, sys\n"
            "from eduflow.orchestration.scheduler import AsyncOrchestrator\n"
            "from eduflow.orchestration.scheduler_schemas import TaskSpec\n"
            "from eduflow.workers import qa\n"
            "async def bqa(q, **kw):\n"
            "    print(f'RUNNING:{os.getpid()}', flush=True)\n"
            "    await asyncio.sleep(30)\n"
            "qa.run_qa = bqa\n"
            "async def main():\n"
            "    o = AsyncOrchestrator(sys.argv[1])\n"
            "    await o.start()\n"
            "    await o.submit(TaskSpec(task_id='crash-run', correlation_id='ck', origin_type='REQUEST', origin_id='ok', worker_type='RAG_QA', input='hold'))\n"
            "    await asyncio.sleep(30)\n"
            "asyncio.run(main())\n"
        )
        proc = subprocess.Popen([sys.executable, "-B", "-c", script, str(db)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        real_pid = None
        try:
            line = await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), timeout=10.0)
            real_pid = int(line.strip().split(":", 1)[1])
            os.kill(real_pid, signal.SIGTERM)
            if proc.poll() is None:
                proc.kill()
            await asyncio.to_thread(proc.wait, 10)
        finally:
            if real_pid is not None and real_pid != proc.pid:
                try:
                    os.kill(real_pid, signal.SIGTERM)
                except OSError:
                    pass
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for pipe in (proc.stdout, proc.stderr):
                if pipe:
                    pipe.close()

        # Also seed orphan QUEUED task before restart recovery
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("INSERT INTO tasks (task_id, correlation_id, origin_type, origin_id, worker_type, input_json, timeout_seconds, status, created_at) VALUES ('crash-q', 'cq', 'REQUEST', 'oq', 'RAG_QA', '\"q\"', 60.0, 'QUEUED', '2026-11-28T00:00:00Z')")
            conn.execute("INSERT INTO task_audit_events (task_id, correlation_id, from_status, to_status, error_code, occurred_at) VALUES ('crash-q', 'cq', NULL, 'QUEUED', NULL, '2026-11-28T00:00:00Z')")

        calls = 0

        async def spy_qa(q: str, **kw):
            nonlocal calls
            calls += 1
            return TeachingAnswer(answer="no", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        with patch.object(qa, "run_qa", spy_qa):
            async with open_orchestrator(db) as recovered:
                r1, r2 = recovered.get_task("crash-run"), recovered.get_task("crash-q")
                return bool(calls == 0 and r1.status == "FAILED" and r1.error.code == "PROCESS_INTERRUPTED" and r2.status == "FAILED" and r2.error.code == "PROCESS_INTERRUPTED" and r2.started_at is None), 0

    if scenario == "startup_reconcile_guard_and_zero_slot_pending_approval":
        initialize_database(db)
        _sql(db, "INSERT INTO tasks (task_id, correlation_id, origin_type, origin_id, worker_type, input_json, timeout_seconds, status, created_at) VALUES ('or-g', 'cg', 'REQUEST', 'og', 'RAG_QA', '\"q\"', 60.0, 'QUEUED', '2026-11-28T00:00:00Z')")
        _sql(db, "CREATE TRIGGER p2_block_rec BEFORE UPDATE ON tasks BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        o = AsyncOrchestrator(db)
        try:
            await o.start()
            return False, 0
        except SchedulerError as err:
            guard_ok = err.code == "PERSISTENCE_UNAVAILABLE" and not o.is_open
        _sql(db, "DROP TRIGGER p2_block_rec")

        comp = CompletionService(ApprovalService(db, reviewer_id=REV_ID, reviewer_token=REV_TOKEN))
        r1 = _seed_comp(db, comp, tid="g-pend", rid="rp", th="thp", corr="cp", sub="subp")
        comp.claim("thp", "rp")
        started3 = asyncio.Event()
        rel3 = asyncio.Event()
        n = 0

        async def g_ok(req: GradingRequest, *, db_path, run_id: str):
            return _grade_out(req, run_id)

        async def qa3(q: str, **kw):
            nonlocal n
            n += 1
            if n == 3:
                started3.set()
            await rel3.wait()
            return TeachingAnswer(answer="ok", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

        with patch.object(grading, "run_grading", g_ok), patch.object(qa, "run_qa", qa3):
            async with open_orchestrator(db, completion=comp) as orch:
                await orch.submit(TaskSpec(task_id="g-pend", correlation_id="cp", origin_type="REQUEST", origin_id="rp", worker_type="ASSIGNMENT_GRADING", input=r1), completion_context=CompletionContext(thread_id="thp", correlation_id="cp"))
                await orch.wait_for_task("g-pend")
                zero_held = orch.active_count == 0 and _sql(db, "SELECT COUNT(*) FROM approval_requests WHERE status='PENDING_APPROVAL'") == [(2,)]
                for i in range(3):
                    await orch.submit(TaskSpec(task_id=f"c-{i}", correlation_id=f"cc-{i}", origin_type="REQUEST", origin_id=f"oc-{i}", worker_type="RAG_QA", input=f"q-{i}"))
                await asyncio.wait_for(started3.wait(), timeout=2.0)
                full_conc = orch.active_count == 3 and orch.peak_active == 3
                rel3.set()
                await orch.collect([f"c-{i}" for i in range(3)])
                return bool(guard_ok and zero_held and full_conc), 0

    return False, 0


async def evaluate_reliability(*, freeze_path: Path | None = None) -> dict:
    freeze_info = verify_p2_freeze([CASE_FILE], freeze_path=freeze_path)
    cases = json.loads((ROOT / CASE_FILE).read_text(encoding="utf-8"))["cases"]

    async def forbid_model(*args, **kwargs):
        raise AssertionError("Deterministic reliability eval must not invoke live model turns")

    rows = []
    passed_count = 0
    total_leaks = 0
    with (
        patch.object(model_client, "request_model_turn", forbid_model),
        patch.object(specialist_runtime, "request_model_turn", forbid_model),
        patch.object(qa, "request_model_turn", forbid_model),
        TemporaryDirectory() as td,
    ):
        tmp = Path(td)
        for c in cases:
            t0 = perf_counter()
            ok, case_leaks = await _run_scenario(c["scenario"], tmp / f"{c['case_id']}.sqlite")
            passed_count += int(ok and case_leaks == 0)
            total_leaks += case_leaks
            rows.append({
                "case_id": c["case_id"],
                "scenario": c["scenario"],
                "status": "PASS" if (ok and case_leaks == 0) else "FAIL",
                "leak_count": case_leaks,
                "elapsed_ms": round((perf_counter() - t0) * 1000.0, 2),
            })

    total = len(cases)
    overall_ok = total >= 10 and passed_count == total and total_leaks == 0
    return {
        "gate": "Reliability & Fault Isolation",
        "track": "DETERMINISTIC",
        "mode": "deterministic",
        "status": "PASS" if overall_ok else "FAIL",
        "runtime": runtime_metadata(),
        "freeze": {"manifest": freeze_info["manifest"], "manifest_sha256": freeze_info["manifest_sha256"]},
        "metrics": {"passed": passed_count, "total": total, "pass_rate": round(passed_count / total, 6), "context_leaks": total_leaks},
        "cases": rows,
    }


def _to_markdown(report: dict) -> str:
    m = report["metrics"]
    return "\n".join([
        "# P2 Reliability Evaluation Report",
        "",
        f"- **Status:** {report['status']}",
        f"- **Scenarios Passed:** {m['passed']}/{m['total']} ({m['pass_rate']:.4f})",
        f"- **Context Leaks:** {m['context_leaks']}",
    ])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=default_output_path("reliability"))
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)
    report = asyncio.run(evaluate_reliability())
    write_report(report, args.output, markdown_path=args.markdown, markdown_text=_to_markdown(report))
    print(json.dumps({"status": report["status"], **report["metrics"]}))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
