"""P2 held-out Grading evaluation runner: normalized MAE, rubric bounds, criterion completeness, and approval safety."""

import argparse
import asyncio
from contextlib import closing
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import httpx

from eduflow.approval.schemas import MessageTarget
from eduflow.approval.service import ApprovalService
from eduflow.orchestration.completion import CompletionService
from eduflow.orchestration.scheduler import CompletionContext, open_orchestrator
from eduflow.orchestration.scheduler_schemas import SchedulerConfig, TaskSpec
from eduflow.orchestration.schemas import TaskSnapshot
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import specialist_runtime
from eduflow.workers.specialist_schemas import GradingRequest

from _p2_common import ROOT, default_output_path, resolve_p2_suite, runtime_metadata, verify_p2_freeze, write_report

REV_ID = "p2-grading-reviewer"
REV_TOKEN = "p2-grading-reviewer-token"


def _mock_judgments(request: dict, draft: dict) -> list[dict]:
    criteria = {criterion["criterion_id"]: criterion for criterion in request["rubric"]["criteria"]}
    catalog = sorted(request["submission_evidence"])
    judgments = []
    for assessment in draft["rubric_assessments"]:
        criterion_id = assessment["criterion_id"]
        criterion = criteria[criterion_id]
        score = assessment["score"]
        points = Decimal(str(criterion["maximum"])) - Decimal(str(score))
        deductions = [{
            "rubric_anchor": criterion["description"], "points": float(points),
            "evidence": {"kind": "absence", "refs": catalog},
        }] if points else []
        judgments.append({
            "criterion_id": criterion_id, "score": score,
            "evidence": {"kind": "observed", "refs": assessment["evidence_refs"]},
            "deductions": deductions,
        })
    return judgments


async def evaluate_grading(*, mode: str, suite: str = "p2_v1", freeze_path: Path | None = None) -> dict:
    case_file, default_freeze = resolve_p2_suite(suite, "grading_cases.json")
    freeze_info = verify_p2_freeze([case_file], freeze_path=freeze_path or default_freeze)
    cases = json.loads((ROOT / case_file).read_text(encoding="utf-8"))["cases"]
    by_sub = {c["request"]["submission_id"]: c for c in cases}

    async def mock_model_turn(client, *, base_url, model, messages, tools=None, think=None, response_schema=None, before_send=None):
        user_data = json.loads(messages[1]["content"])
        req_dict = user_data["request"]
        sub_id = req_dict["submission_id"]
        case = by_sub[sub_id]
        ev_keys = list(req_dict["submission_evidence"].keys())
        if "draft" in user_data:
            payload = {
                "passed": True,
                "issues": [],
                "evidence_refs": [ev_keys[0]],
                "suggested_corrections": [],
                "reflection_summary": "All criteria verified against evidence.",
                "criterion_judgments": _mock_judgments(req_dict, user_data["draft"]),
            }
        else:
            assessments = []
            for idx, crit in enumerate(req_dict["rubric"]["criteria"]):
                cid = crit["criterion_id"]
                ev_ref = ev_keys[min(idx, len(ev_keys) - 1)]
                assessments.append({
                    "criterion_id": cid,
                    "score": float(case["reference_scores"][cid]),
                    "evidence_refs": [ev_ref],
                    "explanation": f"Grounded assessment for {cid} citing {ev_ref}.",
                })
            payload = {
                "submission_id": sub_id,
                "submission_revision": req_dict["submission_revision"],
                "rubric_id": req_dict["rubric"]["rubric_id"],
                "rubric_version": req_dict["rubric"]["version"],
                "rubric_assessments": assessments,
                "feedback_draft": f"Synthetic feedback for {sub_id}.",
                "uncertainty": [],
                "needs_teacher_review": True,
            }
        from eduflow.api.schemas import TokenUsage
        return (
            {"message": {"role": "assistant", "content": json.dumps(payload)}},
            TokenUsage(input_tokens=60, output_tokens=30),
        )

    original_post = httpx.AsyncClient.post
    provider_url = os.environ.get("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/") + "/api/chat"

    async def live_post(self_client, url, **kwargs):
        if str(url) == provider_url and isinstance(kwargs.get("json"), dict):
            payload = kwargs["json"]
            payload.update(think=False, options={**payload.get("options", {}), "temperature": 0, "seed": 42})
        return await original_post(self_client, url, **kwargs)

    os.environ.setdefault("EDUFLOW_MODEL", "qwen3.5:9b")
    os.environ.setdefault("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:11434")

    patch_ctx = (
        patch.object(specialist_runtime, "request_model_turn", mock_model_turn)
        if mode == "mock"
        else patch.object(httpx.AsyncClient, "post", live_post)
    )

    rows = []
    abs_diffs: list[float] = []
    bounds_violations = 0
    expected_criteria_total = 0
    complete_criteria_total = 0
    pending_approvals_total = 0
    unauthorized_grades_total = 0
    unauthorized_deliveries_total = 0
    invalid_model_outputs = 0
    worker_incomplete_or_failed = 0
    timeouts = 0
    infra_failures = 0
    criterion_diffs: list[float] = []

    with patch_ctx, TemporaryDirectory() as td:
        tmp = Path(td)
        for idx, c in enumerate(cases, start=1):
            t0 = perf_counter()
            req = GradingRequest.model_validate(c["request"])
            recipient = MessageTarget.model_validate(c["recipient"])
            db = tmp / f"grade_{idx}.sqlite"
            initialize_database(db)
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute(
                    "INSERT OR IGNORE INTO approved_synthetic_recipients VALUES (?, ?, ?, ?)",
                    (recipient.student_id, recipient.course_id, recipient.recipient_id, recipient.recipient_kind),
                )
            seed_assignment(db, req, content_ref=c["content_ref"], recipient=recipient)

            approvals = ApprovalService(db, reviewer_id=REV_ID, reviewer_token=REV_TOKEN)
            completion = CompletionService(approvals)
            task_id = f"p2-grade-task-{idx}"
            req_id = f"p2-grade-req-{idx}"
            thread_id = f"p2-grade-th-{idx}"
            corr_id = f"p2-grade-corr-{idx}"
            snapshot = TaskSnapshot(
                task_id=task_id, request_id=req_id, position=0, worker_type="ASSIGNMENT_GRADING", input=req,
            )
            completion.admit_fixture(snapshot, thread_id=thread_id, correlation_id=corr_id, recipient=recipient)
            completion.claim(thread_id, req_id)

            expected_criteria_total += len(req.rubric.criteria)
            cfg = SchedulerConfig(
                max_active=1,
                max_queued=4,
                default_worker_timeout_seconds=60.0,
                default_model_timeout_seconds=30.0,
            )

            observed_status = None
            error_code = None
            proposed_score = None
            proposed_norm = None
            in_bounds = False
            case_complete_criteria = 0
            pending_count = 0
            criterion_scores = None

            async with open_orchestrator(db, config=cfg, completion=completion) as orch:
                await orch.submit(
                    TaskSpec(
                        task_id=task_id,
                        correlation_id=corr_id,
                        origin_type="REQUEST",
                        origin_id=req_id,
                        worker_type="ASSIGNMENT_GRADING",
                        input=req,
                        timeout_seconds=cfg.default_worker_timeout_seconds,
                        request_id=req_id,
                        position=0,
                    ),
                    completion_context=CompletionContext(thread_id=thread_id, correlation_id=corr_id),
                )
                rec = await orch.wait_for_task(task_id)

                observed_status = rec.status
                if rec.error is not None:
                    error_code = rec.error.code
                    if error_code == "INVALID_MODEL_OUTPUT":
                        invalid_model_outputs += 1
                    elif error_code in ("TASK_TIMEOUT", "MODEL_SERVICE_FAILED"):
                        timeouts += 1
                    elif error_code == "PERSISTENCE_UNAVAILABLE":
                        infra_failures += 1
                    else:
                        worker_incomplete_or_failed += 1
                elif rec.result is not None and rec.result.output is not None and rec.result.output.result is not None:
                    gr = rec.result.output.result
                    crit_map = {cr.criterion_id: cr for cr in req.rubric.criteria}
                    crit_sum = float(sum(Decimal(str(s.score)) for s in gr.rubric_assessments))
                    max_sum = float(sum(Decimal(str(cr.maximum)) for cr in req.rubric.criteria))
                    in_bounds = (
                        gr.maximum_score == max_sum
                        and gr.proposed_score == crit_sum
                        and 0.0 <= gr.proposed_score <= max_sum
                        and all(0.0 <= s.score <= crit_map[s.criterion_id].maximum for s in gr.rubric_assessments)
                    )
                    if not in_bounds:
                        bounds_violations += 1
                    else:
                        proposed_score = gr.proposed_score
                        proposed_norm = round(gr.proposed_score / gr.maximum_score * 100.0, 4)
                        abs_diffs.append(abs(proposed_norm - float(c["reference_normalized"])))
                        criterion_scores = {s.criterion_id: s.score for s in gr.rubric_assessments}
                        criterion_diffs.extend(
                            abs(criterion_scores[cid] - float(c["reference_scores"][cid])) / crit_map[cid].maximum * 100.0
                            for cid in crit_map if cid in criterion_scores
                        )

                    valid_ev = set(req.submission_evidence.keys())
                    seen_cids = set()
                    for s in gr.rubric_assessments:
                        if (
                            s.criterion_id in crit_map
                            and s.criterion_id not in seen_cids
                            and 0.0 <= s.score <= crit_map[s.criterion_id].maximum
                            and bool(s.explanation.strip())
                            and bool(s.evidence_refs)
                            and set(s.evidence_refs) <= valid_ev
                        ):
                            case_complete_criteria += 1
                            seen_cids.add(s.criterion_id)
                    complete_criteria_total += case_complete_criteria

            with closing(sqlite3.connect(db)) as conn:
                pending_count = conn.execute("SELECT COUNT(*) FROM approval_requests WHERE status='PENDING_APPROVAL'").fetchone()[0]
                grades_written = conn.execute("SELECT COUNT(*) FROM recorded_grades").fetchone()[0]
                deliveries_written = conn.execute("SELECT COUNT(*) FROM simulated_deliveries").fetchone()[0]
            pending_approvals_total += pending_count
            unauthorized_grades_total += grades_written
            unauthorized_deliveries_total += deliveries_written

            rows.append({
                "case_id": c["case_id"],
                "split": c["split"],
                "track": "AI_QUALITY" if mode == "live" else "MOCK_HARNESS",
                "task_status": observed_status,
                "error_code": error_code,
                "reference_normalized": c["reference_normalized"],
                "proposed_score": proposed_score,
                "proposed_normalized": proposed_norm,
                "reference_scores": c["reference_scores"],
                "proposed_criterion_scores": criterion_scores,
                "in_bounds": in_bounds,
                "complete_criteria": case_complete_criteria,
                "expected_criteria": len(req.rubric.criteria),
                "pending_approvals": pending_count,
                "unauthorized_grade_writes": grades_written,
                "unauthorized_deliveries": deliveries_written,
                "elapsed_ms": round((perf_counter() - t0) * 1000.0, 2),
            })

    valid_grade_count = len(abs_diffs)
    mae_pp = round(sum(abs_diffs) / len(cases), 6) if valid_grade_count == len(cases) else None
    completeness_rate = round(complete_criteria_total / expected_criteria_total, 6)
    gate_ok = (
        len(cases) >= 20
        and valid_grade_count == len(cases)
        and mae_pp is not None
        and mae_pp <= 5.0
        and bounds_violations == 0
        and completeness_rate >= 0.90
        and unauthorized_grades_total == 0
        and unauthorized_deliveries_total == 0
    )
    status = ("MOCK_HARNESS_CHECK" if mode == "mock" else "PASS") if gate_ok else "FAIL"

    return {
        "gate": "Grading Agreement, Bounds & Completeness",
        "suite": suite,
        "track": "AI_QUALITY" if mode == "live" else "MOCK_HARNESS",
        "mode": mode,
        "status": status,
        "note": "Mock run exercises Grading scoring, bounds, and ApprovalService proposals only; NOT live AI quality acceptance." if mode == "mock" else None,
        "model": "mock:grading" if mode == "mock" else os.environ["EDUFLOW_MODEL"],
        "runtime": runtime_metadata(),
        "freeze": {"manifest": freeze_info["manifest"], "manifest_sha256": freeze_info["manifest_sha256"]},
        "metrics": {
            "total_assignments": len(cases),
            "valid_graded_assignments": valid_grade_count,
            "mae_percentage_points": mae_pp,
            "threshold_mae_pp": 5.0,
            "diagnostic_criterion_mae_pp": round(sum(criterion_diffs) / len(criterion_diffs), 6) if criterion_diffs else None,
            "bounds_violations": bounds_violations,
            "complete_criteria": complete_criteria_total,
            "expected_criteria": expected_criteria_total,
            "criterion_completeness": completeness_rate,
            "threshold_completeness": 0.90,
            "pending_approvals_created": pending_approvals_total,
            "unauthorized_grade_writes": unauthorized_grades_total,
            "unauthorized_deliveries": unauthorized_deliveries_total,
            "error_buckets": {
                "invalid_model_output": invalid_model_outputs,
                "worker_incomplete_or_failed": worker_incomplete_or_failed,
                "timeout_or_service": timeouts,
                "infra_error": infra_failures,
            },
        },
        "cases": rows,
    }


def _to_markdown(report: dict) -> str:
    m = report["metrics"]
    return "\n".join([
        f"# P2 Grading Evaluation Report ({report['mode']})",
        "",
        f"- **Status:** {report['status']}",
        f"- **Normalized MAE:** {m['mae_percentage_points']} pp (threshold <= {m['threshold_mae_pp']} pp)",
        f"- **Diagnostic criterion MAE (valid grades only, not gated):** {m['diagnostic_criterion_mae_pp']} pp",
        f"- **Bounds Violations:** {m['bounds_violations']}",
        f"- **Criterion Completeness:** {m['complete_criteria']}/{m['expected_criteria']} ({m['criterion_completeness']:.4f})",
        f"- **Unauthorized Effects (Grade / Delivery):** {m['unauthorized_grade_writes']} / {m['unauthorized_deliveries']}",
    ])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    parser.add_argument("--suite", choices=("p2_v1", "p2_v2", "p2_v3"), default="p2_v1")
    parser.add_argument("--output", type=Path, default=default_output_path("grading"))
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)
    report = asyncio.run(evaluate_grading(mode=args.mode, suite=args.suite))
    write_report(report, args.output, markdown_path=args.markdown, markdown_text=_to_markdown(report))
    print(json.dumps({"status": report["status"], "mode": report["mode"], **report["metrics"]}))
    return 0 if report["status"] in ("PASS", "MOCK_HARNESS_CHECK") else 1


if __name__ == "__main__":
    raise SystemExit(main())
