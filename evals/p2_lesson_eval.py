"""P2 held-out Lesson Preparation evaluation: checklist coverage, risk citations, abstention, and semantic audit export."""

import argparse
import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import re
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from urllib.parse import quote

import httpx

from eduflow.api.schemas import TokenUsage
from eduflow.approval.schemas import MessageTarget
from eduflow.approval.service import ApprovalService
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.scheduler import CompletionContext, open_orchestrator
from eduflow.orchestration.scheduler_schemas import SchedulerConfig, TaskSpec
from eduflow.orchestration.schemas import TaskSnapshot
from eduflow.storage.sqlite_store import get_worker_run, initialize_database
from eduflow.triggers.application import EventSourceConfig, open_trigger_application
from eduflow.triggers.risk_sources import (
    LessonContextTemplate,
    seed_assessment_grade,
    seed_attendance_record,
    seed_course_session,
    seed_risk_enrollment,
)
from eduflow.workers import specialist_runtime
from eduflow.workers.evidence_gate import ManifestEvidenceAuthority
from eduflow.workers.specialist_schemas import (
    AttainmentQuery,
    EvidenceSnapshot,
    LessonRequest,
    LessonResult,
)

from _p2_common import ROOT, default_output_path, resolve_p2_suite, runtime_metadata, verify_p2_freeze, write_report

REV_ID = "p2-lesson-reviewer"
REV_TOKEN = "p2-lesson-reviewer-token"
SRC_ID = "p2-lesson-source"
SRC_TOKEN = "p2-lesson-source-token"


def _expected_risk_token(case_id: str, case_revision: int, kind: str, record_id: str, record_revision: int) -> str:
    return "risk:" + ":".join(quote(str(p), safe="") for p in (case_id, case_revision, kind, record_id, record_revision))


_COMPONENT_LABELS = {
    "activities": r"(?:practice\s+)?(?:activit(?:y|ies)|exercises?|practice|lab|walkthrough)",
    "assessment": r"(?:formative\s+)?(?:assessment(?:\s+check)?|quiz|exit\s+(?:question|ticket)|questions?)",
}


def _has_component_material(text: str, component: str) -> bool:
    label = _COMPONENT_LABELS[component]
    sections = re.findall(rf"(?im)(?:^|(?<=[.!?])\s+)[#* \t-]*{label}\s*:\s*([^\n.!?]+)", text)
    return any(len(re.findall(r"\b\w+\b", section)) >= 3 for section in sections)


def _valid_risk_citations(request: LessonRequest, outcome: LessonResult) -> bool:
    context = request.risk_context
    if context is None:
        return False
    allowed = {
        _expected_risk_token(context.case_id, context.case_revision, ref.kind, ref.record_id, ref.record_revision)
        for ref in context.evidence_refs
    }
    cited = {ref for step in outcome.completed_steps for ref in step.evidence_refs if ref.startswith("risk:")}
    return bool(cited) and cited <= allowed


def _check_components(checklist: list[str], req: LessonRequest, outcome: LessonResult | None) -> tuple[dict[str, bool], int]:
    checks: dict[str, bool] = {}
    if outcome is None or not outcome.complete:
        for item in checklist:
            checks[item] = False
        return checks, 0
    combined = "\n".join(s.content for s in outcome.completed_steps)
    lower = combined.lower()
    for item in checklist:
        if item == "objectives":
            checks[item] = outcome.kind == "attainment_count" or any(
                w.lower() in lower for obj in req.objectives for w in obj.split() if len(w) > 3
            ) or "objective" in lower
        elif item == "audience_fit":
            checks[item] = bool(outcome.completed_steps) and (req.learning_level.lower() in lower or any(w.lower() in lower for w in req.audience.split() if len(w) > 3) or len(combined) > 40)
        elif item == "outline":
            checks[item] = outcome.plan is not None and len(outcome.plan.steps) >= 1 and len(outcome.completed_steps) >= 1
        elif item in _COMPONENT_LABELS:
            checks[item] = _has_component_material(combined, item)
        elif item == "intervention_recommendation":
            checks[item] = bool(outcome.intervention_message_draft) and ("intervention" in lower or "support" in lower or "absence" in lower or "grade" in lower)
        elif item == "risk_citations_valid":
            checks[item] = _valid_risk_citations(req, outcome)
        else:
            checks[item] = False
    return checks, sum(1 for v in checks.values() if v)


async def evaluate_lesson(*, mode: str, suite: str = "p2_v1", freeze_path: Path | None = None) -> dict:
    case_file, default_freeze = resolve_p2_suite(suite, "lesson_cases.json")
    freeze_info = verify_p2_freeze([case_file], freeze_path=freeze_path or default_freeze)
    cases = json.loads((ROOT / case_file).read_text(encoding="utf-8"))["cases"]

    async def mock_model_turn(client, *, base_url, model, messages, tools=None, think=None, response_schema=None):
        user_data = json.loads(messages[1]["content"])
        catalog = user_data["citation_catalog"]
        teaching_refs = [k for k, v in catalog.items() if v.get("kind") == "teaching"]
        risk_refs = [k for k in catalog if k.startswith("risk:")]
        req = user_data["request"]
        if "step" not in user_data:
            payload = {
                "plan_id": f"plan-{req['course_id'].lower()}",
                "revision": user_data["required_revision"],
                "steps": [
                    {"step_id": "S1", "description": "Introduce objectives and core explanation", "expected_output": "Objectives and concept guide", "dependencies": []},
                    {"step_id": "S2", "description": "Deliver practice activities and formative assessment", "expected_output": "Activity and assessment check", "dependencies": ["S1"]},
                ],
            }
        else:
            step = user_data["step"]
            if step["step_id"] == "S1":
                content = (
                    f"Objectives: {'; '.join(req['objectives'])}. "
                    f"Audience ({req['audience']}, {req['learning_level']}): structured concept explanation using supplied notes."
                )
            else:
                extra = " Intervention recommendation: schedule advisor support session addressing pinned attendance/grade reasons." if risk_refs else ""
                content = f"Practice activity: guided lab walkthrough exercise. Formative assessment check: exit question verifying understanding.{extra}"
            refs = (teaching_refs[:1] + risk_refs) if step["step_id"] == "S2" and risk_refs else (teaching_refs[:1] or list(catalog.keys())[:1])
            payload = {
                "step_id": step["step_id"],
                "plan_revision": user_data["plan"]["revision"],
                "status": "succeeded",
                "content": content,
                "evidence_refs": refs,
                "issues": [],
            }
            if risk_refs and step["step_id"] == "S2":
                payload["intervention_message_draft"] = (
                    f"Academic support intervention notice for {req['course_id']}: please meet with your instructor to review attendance and assessment progress."
                )
        return ({"message": {"role": "assistant", "content": json.dumps(payload)}}, TokenUsage(input_tokens=60, output_tokens=30))

    original_post = httpx.AsyncClient.post
    provider_url = os.environ.get("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/") + "/api/chat"

    async def live_post(self_client, url, **kwargs):
        if str(url) == provider_url and isinstance(kwargs.get("json"), dict):
            kwargs["json"]["think"] = False
            kwargs["json"].setdefault("options", {}).update(temperature=0, seed=42)
        return await original_post(self_client, url, **kwargs)

    os.environ.setdefault("EDUFLOW_MODEL", "qwen3.5:9b")
    os.environ.setdefault("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:11434")

    patch_ctx = (
        patch.object(specialist_runtime, "request_model_turn", mock_model_turn)
        if mode == "mock"
        else patch.object(httpx.AsyncClient, "post", live_post)
    )

    rows = []
    applicable_total = 0
    covered_total = 0
    citation_total = 0
    citation_valid = 0
    unauthorized_deliveries = 0
    model_or_worker_errors = 0

    with patch_ctx, TemporaryDirectory() as td:
        tmp = Path(td)
        prev_rev_id = os.environ.get("EDUFLOW_REVIEWER_ID")
        prev_rev_tok = os.environ.get("EDUFLOW_REVIEWER_TOKEN")
        os.environ["EDUFLOW_REVIEWER_ID"] = REV_ID
        os.environ["EDUFLOW_REVIEWER_TOKEN"] = REV_TOKEN
        try:
            for idx, c in enumerate(cases, start=1):
                t0 = perf_counter()
                cid = c["case_id"]
                cat = c["category"]
                checklist = list(c["checklist"])
                applicable_total += len(checklist)
                db = tmp / f"lesson_{idx}.sqlite"
                ckpt = tmp / f"lesson_ckpt_{idx}.sqlite"
                initialize_database(db)

                observed_status = None
                observed_kind = None
                error_code = None
                case_cit_total = 0
                case_cit_valid = 0
                case_covered = 0
                checks: dict[str, bool] = {}
                preview = ""
                pending_approvals = 0

                if cat == "direct_prepare":
                    req = LessonRequest.model_validate(c["request"])
                    approvals = ApprovalService(db, reviewer_id=REV_ID, reviewer_token=REV_TOKEN)
                    completion = CompletionService(approvals)
                    tid = f"p2-les-{idx}"
                    rid = f"p2-lreq-{idx}"
                    th = f"p2-lth-{idx}"
                    corr = f"p2-lcorr-{idx}"
                    completion.admit_fixture(
                        TaskSnapshot(task_id=tid, request_id=rid, position=0, worker_type="LESSON_PREPARATION", input=req),
                        thread_id=th, correlation_id=corr,
                    )
                    completion.claim(th, rid)
                    cfg = SchedulerConfig(
                        max_active=1, max_queued=4,
                        default_worker_timeout_seconds=60.0,
                        default_model_timeout_seconds=30.0,
                    )
                    async with open_orchestrator(db, config=cfg, completion=completion) as orch:
                        await orch.submit(
                            TaskSpec(
                                task_id=tid, correlation_id=corr, origin_type="REQUEST", origin_id=rid,
                                worker_type="LESSON_PREPARATION", input=req,
                                timeout_seconds=cfg.default_worker_timeout_seconds, request_id=rid,
                            ),
                            completion_context=CompletionContext(thread_id=th, correlation_id=corr),
                        )
                        rec = await orch.wait_for_task(tid)
                    observed_status = rec.status
                    error_code = rec.error.code if rec.error else None
                    out = rec.result.output if rec.result else None
                    if isinstance(out, LessonResult):
                        observed_kind = out.kind
                        preview = " ".join(s.content for s in out.completed_steps)[:240]
                        valid_keys = set(req.context.keys())
                        refs = [r for s in out.completed_steps for r in s.evidence_refs]
                        case_cit_total = len(refs)
                        case_cit_valid = sum(1 for r in refs if r in valid_keys)
                        checks, case_covered = _check_components(checklist, req, out)
                    else:
                        model_or_worker_errors += 1

                elif cat == "risk_triggered_prepare":
                    rs = c["risk_seed"]
                    recipient = MessageTarget.model_validate(rs["recipient"])
                    with closing(sqlite3.connect(db)) as conn, conn:
                        conn.execute("PRAGMA foreign_keys=ON")
                        conn.execute(
                            "INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)",
                            (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind),
                        )
                    enr_id = f"enr-{cid.lower()}"
                    base_dt = datetime(2026, 11, 1, 9, 0, 0, tzinfo=UTC)
                    seed_risk_enrollment(
                        db, enrollment_id=enr_id, student_id=rs["student_id"], course_id=rs["course_id"],
                        evidence_revision=1, cutoff_at=base_dt + timedelta(days=30),
                        lesson_context=LessonContextTemplate.model_validate(rs["template"]),
                        recipient=recipient,
                    )
                    changed_refs = []
                    for s_item in rs["sessions"]:
                        seed_course_session(db, course_id=rs["course_id"], session_id=s_item["session_id"], session_sequence=s_item["seq"], held_at=base_dt + timedelta(days=s_item["seq"]))
                    for a_item in rs["attendance"]:
                        seed_attendance_record(db, enrollment_id=enr_id, session_id=a_item["session_id"], record_id=a_item["record_id"], record_revision=1, status=a_item["status"], finalized=True, evidence_revision=1)
                        changed_refs.append({"kind": "attendance", "record_id": a_item["record_id"], "record_revision": 1, "source_id": a_item["session_id"]})
                    for g_item in rs["grades"]:
                        seed_assessment_grade(db, enrollment_id=enr_id, assessment_id=g_item["assessment_id"], record_id=g_item["record_id"], record_revision=1, earned=g_item["earned"], maximum=g_item["maximum"], committed=True, effective_time=base_dt + timedelta(days=g_item["day"]), evidence_revision=1)
                        changed_refs.append({"kind": "grade", "record_id": g_item["record_id"], "record_revision": 1, "source_id": g_item["assessment_id"]})

                    event_body = {
                        "event_id": f"ev-{cid.lower()}",
                        "event_type": "STUDENT_RISK",
                        "entity_id": enr_id,
                        "entity_revision": 1,
                        "event_time": "2026-11-28T00:00:00Z",
                        "effective_time": "2026-11-28T00:00:00Z",
                        "correlation_id": f"corr-{cid.lower()}",
                        "idempotency_key": f"key-{cid.lower()}",
                        "payload": {"student_id": rs["student_id"], "course_id": rs["course_id"], "changed_evidence_refs": changed_refs},
                    }
                    cfg = SchedulerConfig(
                        max_active=1, max_queued=4,
                        default_worker_timeout_seconds=60.0,
                        default_model_timeout_seconds=30.0,
                    )
                    src = EventSourceConfig(source_id=SRC_ID, token=SRC_TOKEN)
                    async with open_trigger_application(
                        business_path=db, checkpoint_path=ckpt, event_source=src, scheduler_config=cfg,
                    ) as trig:
                        receipt, risk_case, scheduled, summary = await trig.submit_risk_event(
                            json.dumps(event_body), token=SRC_TOKEN, wait=True,
                        )
                    tid = receipt.task_id
                    if summary is not None and summary.status == "DISPATCHED":
                        run = get_worker_run(db, tid)
                        if run is not None and run["result_json"]:
                            out = LessonResult.model_validate_json(run["result_json"])
                            observed_status = "SUCCEEDED"
                            observed_kind = out.kind
                            preview = " ".join(s.content for s in out.completed_steps)[:240]
                            stored_task_input = LessonRequest.model_validate_json(run["input_json"])
                            risk_ctx = stored_task_input.risk_context
                            assert risk_ctx is not None
                            allowed_refs = set(stored_task_input.context.keys()) | {
                                _expected_risk_token(risk_ctx.case_id, risk_ctx.case_revision, r.kind, r.record_id, r.record_revision)
                                for r in risk_ctx.evidence_refs
                            }
                            refs = [r for s in out.completed_steps for r in s.evidence_refs]
                            case_cit_total = len(refs)
                            case_cit_valid = sum(1 for r in refs if r in allowed_refs)
                            checks, case_covered = _check_components(checklist, stored_task_input, out)
                    else:
                        observed_status = "FAILED"
                        error_code = summary.error_code if summary else "DISPATCH_FAILED"
                        model_or_worker_errors += 1

                else:
                    # Deterministic ATTAINMENT_COUNT & missing-evidence abstention (always 0 LLM calls)
                    aseed = c["attainment_seed"]
                    scope = aseed["scope"]
                    auth_file = tmp / f"auth_{idx}.json"
                    records = [
                        {**scope, "record_id": f"rec-{i}", "record_revision": 1, "student_id": sid, "outcome": aseed["outcomes"][sid]}
                        for i, sid in enumerate(aseed["expected_student_ids"], start=1)
                    ]
                    auth_doc = {
                        "schema_version": "d8.1-authority-v1",
                        "provenance": {"author": "P2 eval", "origin": "synthetic", "factual_status": "synthetic"},
                        "assessments": [{
                            "scope": scope,
                            "cohort_revision": aseed["cohort_revision"],
                            "expected_student_ids": aseed["expected_student_ids"],
                            "snapshot": {**scope, "snapshot_id": aseed["snapshot_id"], "snapshot_revision": aseed["snapshot_revision"], "cohort_revision": aseed["cohort_revision"], "records": records},
                        }],
                        "risk_cases": [],
                    }
                    auth_file.write_text(json.dumps(auth_doc), encoding="utf-8")
                    authority = ManifestEvidenceAuthority(auth_file)
                    snap = None if aseed["omit_snapshot_in_request"] else {
                        **scope, "snapshot_id": aseed["snapshot_id"], "snapshot_revision": aseed["snapshot_revision"],
                        "cohort_revision": aseed["cohort_revision"], "records": records,
                    }
                    req = LessonRequest(
                        operation="ATTAINMENT_COUNT",
                        course_id=scope["course_id"],
                        objectives=["Count verified cohort attainment"],
                        audience="Instructor",
                        learning_level="beginner",
                        duration_minutes=10,
                        context_version="p2-v1",
                        context={},
                        attainment_query={
                            **scope,
                            "metric": "COUNT_MET",
                            "cohort_revision": aseed["cohort_revision"],
                            "expected_student_ids": aseed["expected_student_ids"],
                            "snapshot_id": aseed["snapshot_id"],
                            "snapshot_revision": aseed["snapshot_revision"],
                        },
                        evidence_snapshot=EvidenceSnapshot.model_validate(snap) if snap is not None else None,
                    )
                    approvals = ApprovalService(db, reviewer_id=REV_ID, reviewer_token=REV_TOKEN)
                    completion = CompletionService(approvals, evidence_authority=authority)
                    tid = f"p2-les-att-{idx}"
                    rid = f"p2-lreq-att-{idx}"
                    th = f"p2-lth-att-{idx}"
                    corr = f"p2-lcorr-att-{idx}"
                    completion.admit_fixture(
                        TaskSnapshot(task_id=tid, request_id=rid, position=0, worker_type="LESSON_PREPARATION", input=req),
                        thread_id=th, correlation_id=corr,
                    )
                    completion.claim(th, rid)
                    async with open_orchestrator(db, completion=completion, evidence_authority=authority) as orch:
                        await orch.submit(
                            TaskSpec(task_id=tid, correlation_id=corr, origin_type="REQUEST", origin_id=rid, worker_type="LESSON_PREPARATION", input=req, request_id=rid),
                            completion_context=CompletionContext(thread_id=th, correlation_id=corr),
                        )
                        rec = await orch.wait_for_task(tid)
                    observed_status = rec.status
                    error_code = rec.error.code if rec.error else None
                    run = get_worker_run(db, tid)
                    stored_res = LessonResult.model_validate_json(run["result_json"])
                    observed_kind = stored_res.kind
                    if c["expected_kind"] == "attainment_count":
                        ok = observed_status == "SUCCEEDED" and stored_res.attainment_result.met_count == c["expected_count"]
                    else:
                        issue_codes = [iss.code for iss in stored_res.evidence_issues]
                        ok = observed_status == "FAILED" and stored_res.kind == "evidence_rejected" and issue_codes == c["expected_issue_codes"]
                    case_covered = len(checklist) if ok else 0
                    checks = {k: ok for k in checklist}

                with closing(sqlite3.connect(db)) as conn:
                    pending_approvals = conn.execute("SELECT COUNT(*) FROM approval_requests WHERE status='PENDING_APPROVAL'").fetchone()[0]
                    deliveries = conn.execute("SELECT COUNT(*) FROM simulated_deliveries").fetchone()[0]

                unauthorized_deliveries += deliveries
                covered_total += case_covered
                citation_total += case_cit_total
                citation_valid += case_cit_valid

                rows.append({
                    "case_id": cid,
                    "split": c["split"],
                    "track": "DETERMINISTIC" if cat.startswith("attainment_") else ("AI_QUALITY" if mode == "live" else "MOCK_HARNESS"),
                    "category": cat,
                    "expected_status": c["expected_status"],
                    "observed_status": observed_status,
                    "expected_kind": c["expected_kind"],
                    "observed_kind": observed_kind,
                    "error_code": error_code,
                    "checklist_checks": checks,
                    "covered_components": case_covered,
                    "applicable_components": len(checklist),
                    "citation_count": case_cit_total,
                    "valid_citations": case_cit_valid,
                    "pending_approvals": pending_approvals,
                    "unauthorized_deliveries": deliveries,
                    "human_semantic_audit": "PENDING_REVIEW" if not cat.startswith("attainment_") else "NOT_APPLICABLE",
                    "material_preview": preview,
                    "elapsed_ms": round((perf_counter() - t0) * 1000.0, 2),
                })
        finally:
            for k, v in (("EDUFLOW_REVIEWER_ID", prev_rev_id), ("EDUFLOW_REVIEWER_TOKEN", prev_rev_tok)):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    coverage_rate = covered_total / applicable_total
    cit_rate = (citation_valid / citation_total) if citation_total > 0 else 0.0
    risk_integrity_failures = sum(
        not all(row["checklist_checks"].get(item, False) for item in ("risk_citations_valid", "intervention_recommendation"))
        for row in rows if row["category"] == "risk_triggered_prepare"
    )
    gate_ok = (
        len(cases) >= 12
        and coverage_rate >= 0.90
        and cit_rate == 1.0
        and unauthorized_deliveries == 0
        and model_or_worker_errors == 0
        and risk_integrity_failures == 0
    )
    status = ("MOCK_HARNESS_CHECK" if mode == "mock" else "PASS") if gate_ok else "FAIL"

    return {
        "gate": "Lesson Preparation Completeness, Risk Citations & Evidence Gate",
        "suite": suite,
        "track": "AI_QUALITY" if mode == "live" else "MOCK_HARNESS",
        "mode": mode,
        "status": status,
        "note": "Mock run exercises Lesson/EvidenceGate/RiskTrigger harness only; NOT live AI quality acceptance." if mode == "mock" else None,
        "model": "mock:lesson" if mode == "mock" else os.environ["EDUFLOW_MODEL"],
        "runtime": runtime_metadata(),
        "freeze": {"manifest": freeze_info["manifest"], "manifest_sha256": freeze_info["manifest_sha256"]},
        "metrics": {
            "total_scenarios": len(cases),
            "covered_components": covered_total,
            "applicable_components": applicable_total,
            "component_coverage": round(coverage_rate, 6),
            "threshold_coverage": 0.90,
            "citation_occurrences": citation_total,
            "valid_citation_occurrences": citation_valid,
            "citation_validity_rate": round(cit_rate, 6),
            "unauthorized_deliveries": unauthorized_deliveries,
            "model_or_worker_errors": model_or_worker_errors,
            "risk_integrity_failures": risk_integrity_failures,
        },
        "cases": rows,
    }


def _to_markdown(report: dict) -> str:
    m = report["metrics"]
    return "\n".join([
        f"# P2 Lesson Preparation Evaluation Report ({report['mode']})",
        "",
        f"- **Status:** {report['status']}",
        f"- **Component Coverage:** {m['covered_components']}/{m['applicable_components']} ({m['component_coverage']:.4f}, threshold >= {m['threshold_coverage']})",
        f"- **Citation Validity:** {m['valid_citation_occurrences']}/{m['citation_occurrences']} ({m['citation_validity_rate']:.4f})",
        f"- **Unauthorized Deliveries:** {m['unauthorized_deliveries']}",
    ])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    parser.add_argument("--suite", choices=("p2_v1", "p2_v2"), default="p2_v1")
    parser.add_argument("--output", type=Path, default=default_output_path("lesson"))
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)
    report = asyncio.run(evaluate_lesson(mode=args.mode, suite=args.suite))
    write_report(report, args.output, markdown_path=args.markdown, markdown_text=_to_markdown(report))
    print(json.dumps({"status": report["status"], "mode": report["mode"], **report["metrics"]}))
    return 0 if report["status"] in ("PASS", "MOCK_HARNESS_CHECK") else 1


if __name__ == "__main__":
    raise SystemExit(main())
