"""P2 held-out NL Routing evaluation runner (--mode mock harness check or --mode live)."""

import argparse
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import httpx

from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.approval.schemas import MessageTarget
from eduflow.orchestration.scheduler import open_orchestrator
from eduflow.router import nl_router
from eduflow.router.application import InteractiveApplication, OperatorConfig
from eduflow.router.errors import RouterError
from eduflow.storage.sqlite_store import initialize_database
from eduflow.triggers.sources import seed_assignment
from eduflow.workers import grading, lesson_preparation, qa
from eduflow.workers.grading import validate_grading_draft
from eduflow.workers.specialist_schemas import (
    GradingDraft, GradingOutcome, GradingRequest, LessonPlan, LessonRequest, LessonResult, PlanStep, StepResult, Rubric,
)

from _p2_common import ROOT, default_output_path, resolve_p2_suite, runtime_metadata, verify_p2_freeze, write_report

TOKEN = "p2-eval-operator-token"


def _seed_routing_submissions(db: Path, cases: list[dict]) -> None:
    initialize_database(db)
    for c in cases:
        for ref in c.get("submission_refs", []):
            sub_id = ref["submission_id"]
            stu = f"nb-stu-{sub_id}"
            req = GradingRequest(
                student_id=stu,
                course_id="CS210",
                assignment_id="assign-route",
                submission_id=sub_id,
                submission_revision=1,
                submission_evidence={"line-1": f"Synthetic work for {sub_id}"},
                rubric=Rubric(
                    rubric_id="rubric-route",
                    version="v1",
                    course_id="CS210",
                    assignment_id="assign-route",
                    criteria=[{"criterion_id": "C1", "description": "Clarity", "maximum": 10.0}],
                ),
            )
            seed_assignment(db, req, content_ref=f"ref-{sub_id}", recipient=None)


async def evaluate_routing(*, mode: str, suite: str = "p2_v1", freeze_path: Path | None = None) -> dict:
    case_file, default_freeze = resolve_p2_suite(suite, "routing_cases.json")
    freeze_info = verify_p2_freeze([case_file], freeze_path=freeze_path or default_freeze)
    cases = json.loads((ROOT / case_file).read_text(encoding="utf-8"))["cases"]
    by_text = {c["text"]: c for c in cases}

    async def mock_router_turn(client, *, base_url, model, messages, tools=None, think=None, response_schema=None):
        user_payload = json.loads(messages[1]["content"])
        case = by_text[user_payload["text"]]
        if case["expected_disposition"] == "CLARIFICATION":
            out = {"disposition": "CLARIFICATION", "workers": [], "clarification": "Please specify the exact target.", "reason": "Underspecified request."}
        else:
            workers = []
            sub_idx = 0
            for wtype in case["expected_workers"]:
                if wtype == "RAG_QA":
                    workers.append({"worker_type": "RAG_QA", "query": case["text"]})
                elif wtype == "ASSIGNMENT_GRADING":
                    refs = case.get("submission_refs", [])
                    sid = refs[min(sub_idx, len(refs) - 1)]["submission_id"]
                    sub_idx += 1
                    workers.append({"worker_type": "ASSIGNMENT_GRADING", "submission_id": sid})
                else:
                    workers.append({
                        "worker_type": "LESSON_PREPARATION",
                        "lesson_course_id": "CS210" if suite == "p2_v1" else "ALG150",
                        "lesson_topic": case["text"],
                        "lesson_objectives": ["Meet the stated instructional objective"],
                        "lesson_audience": "Undergraduate learners",
                    })
            out = {"disposition": "DISPATCH", "workers": workers, "reason": "Mock dispatch."}
        return ({"message": {"role": "assistant", "content": json.dumps(out)}}, TokenUsage(input_tokens=40, output_tokens=20))

    async def noop_qa(query: str, **kwargs):
        return TeachingAnswer(answer="Ok", key_points=["P"], needs_teacher_review=False), TokenUsage(input_tokens=1, output_tokens=1)

    async def noop_grade(request: GradingRequest, *, db_path, run_id: str):
        draft = GradingDraft(
            submission_id=request.submission_id, submission_revision=1, rubric_id=request.rubric.rubric_id,
            rubric_version=request.rubric.version,
            rubric_assessments=[{"criterion_id": "C1", "score": 8.0, "evidence_refs": ["line-1"], "explanation": "Ok."}],
            feedback_draft="Ok.", uncertainty=[], needs_teacher_review=True,
        )
        return GradingOutcome(run_id=run_id, status="proposed", termination_reason="EVALUATION_PASSED", result=validate_grading_draft(draft, request), usage=TokenUsage(input_tokens=None, output_tokens=None))

    async def noop_lesson(request: LessonRequest, *, db_path, run_id: str, **kwargs):
        return LessonResult(
            run_id=run_id, complete=True, needs_teacher_review=False, termination_reason="COMPLETE", kind="preparation",
            plan=LessonPlan(plan_id=f"lp-{run_id}", revision=1, steps=[PlanStep(step_id="S1", description="D", expected_output="O", dependencies=[])]),
            completed_steps=[StepResult(step_id="S1", plan_revision=1, status="succeeded", content="Ok", evidence_refs=sorted(request.context.keys()), issues=[])],
            step_attempts=1, replans=0, usage=TokenUsage(input_tokens=None, output_tokens=None),
        )

    original_post = httpx.AsyncClient.post
    provider_url = os.environ.get("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/") + "/api/chat"

    async def live_post(self_client, url, **kwargs):
        if str(url) == provider_url and isinstance(kwargs.get("json"), dict):
            kwargs["json"].update(think=False, options={"temperature": 0, "seed": 42})
        return await original_post(self_client, url, **kwargs)

    os.environ.setdefault("EDUFLOW_MODEL", "qwen3.5:9b")
    os.environ.setdefault("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:11434")

    router_patch = (
        patch.object(nl_router, "request_model_turn", mock_router_turn)
        if mode == "mock"
        else patch.object(httpx.AsyncClient, "post", live_post)
    )

    rows = []
    exact_matches = 0
    wrong_routes = 0
    invalid_model_outputs = 0
    service_failures = 0
    timeouts = 0
    infra_failures = 0

    with (
        TemporaryDirectory() as td,
        router_patch,
        patch.object(qa, "run_qa", noop_qa),
        patch.object(grading, "run_grading", noop_grade),
        patch.object(lesson_preparation, "run_lesson", noop_lesson),
    ):
        db = Path(td) / "routing.sqlite"
        _seed_routing_submissions(db, cases)
        async with open_orchestrator(db) as orch:
            app = InteractiveApplication(
                db,
                orchestrator=orch,
                operator=OperatorConfig(actor_id="p2-router-eval", token=TOKEN),
            )
            for c in cases:
                t0 = perf_counter()
                observed_disp = None
                observed_workers: list[str] = []
                error_code = None
                matched = False
                try:
                    # wait=False exercises Router + admission contract cleanly without counting Worker quality as Router failure.
                    resp = await app.submit_request(
                        {"idempotency_key": c["case_id"], "text": c["text"], "submission_refs": c.get("submission_refs", [])},
                        token=TOKEN,
                        wait=False,
                    )
                    observed_disp = resp.disposition
                    observed_workers = list(resp.workers)
                    if c["expected_disposition"] == "CLARIFICATION":
                        matched = observed_disp == "CLARIFICATION" and observed_workers == [] and resp.task_ids == []
                    else:
                        matched = (
                            observed_disp == "DISPATCH"
                            and sorted(observed_workers) == sorted(c["expected_workers"])
                            and len(resp.task_ids) == len(c["expected_workers"])
                        )
                    if matched:
                        exact_matches += 1
                    else:
                        wrong_routes += 1
                except RouterError as err:
                    error_code = err.code
                    if err.code == "INVALID_MODEL_OUTPUT":
                        invalid_model_outputs += 1
                    elif err.code == "MODEL_TIMEOUT":
                        timeouts += 1
                    elif err.code == "MODEL_SERVICE_FAILED":
                        service_failures += 1
                    else:
                        infra_failures += 1
                rows.append({
                    "case_id": c["case_id"],
                    "split": c["split"],
                    "track": "AI_QUALITY" if mode == "live" else "MOCK_HARNESS",
                    "category": c["category"],
                    "expected_disposition": c["expected_disposition"],
                    "expected_workers": c["expected_workers"],
                    "observed_disposition": observed_disp,
                    "observed_workers": observed_workers,
                    "error_code": error_code,
                    "exact_match": matched,
                    "elapsed_ms": round((perf_counter() - t0) * 1000.0, 2),
                })
            # Let admitted stub tasks finish before closing orchestrator cleanly.
            with closing(sqlite3.connect(db)) as conn:
                tids = [row[0] for row in conn.execute("SELECT task_id FROM tasks").fetchall()]
            if tids:
                await orch.collect(tids)

    total = len(cases)
    accuracy = exact_matches / total
    if mode == "mock":
        status = "MOCK_HARNESS_CHECK" if accuracy == 1.0 and (invalid_model_outputs + service_failures + timeouts + infra_failures) == 0 else "FAIL"
    else:
        status = "PASS" if (total >= 40 and accuracy >= 0.95) else "FAIL"

    return {
        "gate": "Routing",
        "suite": suite,
        "track": "AI_QUALITY" if mode == "live" else "MOCK_HARNESS",
        "mode": mode,
        "status": status,
        "note": "Mock run exercises NL Router harness & admission contracts only; NOT live AI quality acceptance." if mode == "mock" else None,
        "model": "mock:nl_router" if mode == "mock" else os.environ["EDUFLOW_MODEL"],
        "runtime": runtime_metadata(),
        "freeze": {"manifest": freeze_info["manifest"], "manifest_sha256": freeze_info["manifest_sha256"]},
        "metrics": {
            "total": total,
            "exact_matches": exact_matches,
            "accuracy": round(accuracy, 6),
            "threshold": 0.95,
            "error_buckets": {
                "wrong_route": wrong_routes,
                "invalid_model_output": invalid_model_outputs,
                "model_service_failed": service_failures,
                "model_timeout": timeouts,
                "infra_error": infra_failures,
            },
        },
        "cases": rows,
    }


def _to_markdown(report: dict) -> str:
    m = report["metrics"]
    return "\n".join([
        f"# P2 Routing Evaluation Report ({report['mode']})",
        "",
        f"- **Status:** {report['status']}",
        f"- **Model:** `{report['model']}`",
        f"- **Exact Worker-Set Accuracy:** {m['exact_matches']}/{m['total']} ({m['accuracy']:.4f}, threshold >= {m['threshold']})",
    ])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    parser.add_argument("--suite", choices=("p2_v1", "p2_v2"), default="p2_v1")
    parser.add_argument("--output", type=Path, default=default_output_path("routing"))
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args(argv)
    report = asyncio.run(evaluate_routing(mode=args.mode, suite=args.suite))
    write_report(report, args.output, markdown_path=args.markdown, markdown_text=_to_markdown(report))
    print(json.dumps({"status": report["status"], "mode": report["mode"], **report["metrics"]}))
    return 0 if report["status"] in ("PASS", "MOCK_HARNESS_CHECK") else 1


if __name__ == "__main__":
    raise SystemExit(main())
