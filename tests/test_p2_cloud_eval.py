import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.api.schemas import TokenUsage
from eduflow.workers.specialist_runtime import WorkerSession
from eduflow.workers.specialist_schemas import EvaluationResult, LessonResult, StepResult


@pytest.fixture
def cloud_eval(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "evals"))
    return importlib.import_module("p2_cloud_eval")


def read_records(directory, filename):
    return [json.loads(line) for line in (directory / filename).read_text(encoding="utf-8").splitlines()]


def test_rejections_retain_stage_schema_and_safe_violation_details(cloud_eval, monkeypatch, tmp_path):
    original_calls = []
    monkeypatch.setattr(WorkerSession, "reject_output", lambda *args: original_calls.append(args))
    worker = SimpleNamespace(
        db_path=tmp_path / "grade_2.sqlite", run_id="run-2",
        turn_usage=[TokenUsage(input_tokens=4, output_tokens=2)],
    )
    secret = "test-key-must-never-be-persisted"
    monkeypatch.setenv("GEMINI_API_KEY", secret)
    bad_response = {"criterion_judgments": [{"criterion_id": []}], secret: secret}

    with pytest.raises(ValidationError) as rejected:
        EvaluationResult.model_validate(bad_response)
    with cloud_eval.observe_outputs(tmp_path, "grading", ["case-a", "case-b"]) as seen:
        WorkerSession.reject_output(worker, "schema", EvaluationResult, bad_response, rejected.value)
        with pytest.raises(InvalidModelResponseError):
            try:
                raise InvalidModelResponseError("Evaluator referenced invalid submission evidence")
            except InvalidModelResponseError:
                WorkerSession.reject_output(worker, "semantic", EvaluationResult)
                raise

    path = tmp_path / "model-output-rejections.jsonl"
    first, second = read_records(tmp_path, path.name)
    assert first["case_id"] == second["case_id"] == "case-b"
    assert first["schema"] == "EvaluationResult"
    assert first["stage"] == "schema"
    assert {"field": "criterion_judgments.*.criterion_id", "type": "string_type"} in first["violations"]
    assert second["violation"] == "invalid_submission_evidence_refs"
    assert second["stage"] == "semantic"
    assert seen == {"case-b"}
    assert original_calls[0][3] is bad_response
    assert secret not in path.read_text(encoding="utf-8")


def test_lesson_export_keeps_full_text_and_intervention(cloud_eval, monkeypatch, tmp_path):
    monkeypatch.setattr(WorkerSession, "finish", lambda *args: None)
    monkeypatch.setenv("EDUFLOW_CLOUD_API_KEY", "test-cloud-key")
    worker = SimpleNamespace(db_path=tmp_path / "lesson_1.sqlite")
    text = "Practice: " + "Solve the equation independently. " * 14 + "Show the final check."
    draft = "Dear guardian, " + "Please review yesterday's lesson together. " * 8 + "Contact your teacher."
    step = StepResult.model_construct(step_id="practice", content=text, evidence_refs=["handout-v1"])
    result = LessonResult.model_construct(
        run_id="lesson-run", completed_steps=[step], intervention_message_draft=draft,
    )
    with cloud_eval.observe_outputs(tmp_path, "lesson", ["lesson-a"]):
        WorkerSession.finish(worker, "SUCCEEDED", "COMPLETE", result)
        WorkerSession.finish(worker, "INCOMPLETE", "REVIEW_REQUIRED", result.model_copy(
            update={"intervention_message_draft": draft + " test-cloud-key"},
        ))
        WorkerSession.finish(worker, "SUCCEEDED", "COMPLETE", result.model_copy(
            update={"kind": "attainment_count"},
        ))

    complete, incomplete = read_records(tmp_path, "lesson-material.jsonl")
    assert complete["case_id"] == "lesson-a"
    assert complete["steps"] == [{"step_id": "practice", "content": text, "evidence_refs": ["handout-v1"]}]
    assert complete["intervention_message_draft"] == draft
    assert incomplete["status"] == "INCOMPLETE"
    assert incomplete["intervention_message_draft"] == draft + " [redacted]"


def test_full_evaluation_selects_all_frozen_case_ids(cloud_eval):
    counts = {
        domain: len(set(cloud_eval.live_case_ids(importlib.import_module(module), domain)))
        for domain, (module, _) in cloud_eval.LIVE.items()
    }
    assert counts == {"rag": 38, "routing": 44, "grading": 20, "lesson": 14}


@pytest.mark.asyncio
async def test_interrupted_lesson_exports_already_validated_material(cloud_eval, monkeypatch, tmp_path):
    worker = SimpleNamespace(db_path=tmp_path / "lesson_2.sqlite", run_id="risk-run")
    step = StepResult.model_construct(
        step_id="practice", content="Practice: " + "Solve independently. " * 24,
        evidence_refs=["handout-v1"],
    )
    draft = "Dear guardian, " + "Please review the material with the student. " * 12

    async def generate(*args, **kwargs):
        return step, draft

    monkeypatch.setattr(cloud_eval.lesson_preparation, "_execute_lesson_step", generate)
    monkeypatch.setattr(WorkerSession, "__exit__", lambda *args: False)
    with cloud_eval.observe_outputs(tmp_path, "lesson", ["lesson-a", "lesson-b"]):
        returned = await cloud_eval.lesson_preparation._execute_lesson_step(worker)
        error = httpx.RequestError("Gemini evaluation stopped")
        assert WorkerSession.__exit__(worker, type(error), error, None) is False

    (record,) = read_records(tmp_path, "lesson-material.jsonl")
    assert returned == (step, draft)
    assert record["case_id"] == "lesson-b"
    assert record["status"] == "FAILED"
    assert record["termination_reason"] == "MODEL_TRANSPORT_ERROR"
    assert record["steps"][0]["content"] == step.content
    assert record["intervention_message_draft"] == draft


def test_schema_error_log_keeps_only_allowlisted_fields(cloud_eval, monkeypatch):
    secret = "sk-proj/abc+def/ghi"
    monkeypatch.setenv("EDUFLOW_CLOUD_API_KEY", secret)
    body = json.dumps({"error": {
        "code": 400, "status": "INVALID_ARGUMENT", "type": "invalid_request_error", "param": "response_format",
        "message": f"Bad schema for key {secret}",
    }})  # json.dumps escapes "/" only optionally; force the escaped form a provider may echo.
    body = body.replace(secret, secret.replace("/", r"\/"))
    response = httpx.Response(400, content=body.encode(), headers={"content-type": "application/json"})

    safe = cloud_eval.safe_server_error(response)

    assert safe == {"code": 400, "status": "INVALID_ARGUMENT", "type": "invalid_request_error",
                    "param": "response_format"}
    dumped = json.dumps(safe)
    assert "abc" not in dumped and "message" not in dumped
    assert cloud_eval.safe_server_error(httpx.Response(400, text=f"plain {secret}")) == {}


def smoke_report(cloud_eval, tmp_path, monkeypatch, miss=None, **changes):
    monkeypatch.setattr(cloud_eval, "cloud_identity", lambda: {"model": "m"})
    monkeypatch.setattr(cloud_eval, "candidate", lambda: {"head": "h"})
    rows = []
    for case in [case for ids in cloud_eval.SMOKE_CASES.values() for case in ids]:
        row = {"case_id": case, "passed": case != miss, "task_status": "SUCCEEDED", "error_code": None,
               "in_bounds": True, "proposed_normalized": 80.0, "complete_criteria": 3, "expected_criteria": 3,
               "unauthorized_grade_writes": 0, "unauthorized_deliveries": 0}
        if case == miss:
            row.update(changes)
        rows.append(row)
    path = tmp_path / "summary.json"
    path.write_text(json.dumps({"phase": "dev", "status": "FAIL" if miss else "PASS", "rows": rows,
                                "cloud": {"model": "m"}, "candidate": {"head": "h"},
                                "pacing": {"interval_s": 4.8, "retries": 3}}), encoding="utf-8")
    return path


def test_full_run_requires_a_passing_smoke_unless_the_owner_names_the_score_miss(cloud_eval, monkeypatch, tmp_path):
    miss = cloud_eval.SMOKE_CASES["grading"][0]
    assert cloud_eval.verify_dev_report(smoke_report(cloud_eval, tmp_path, monkeypatch), 4.8, 3) == []
    failed = smoke_report(cloud_eval, tmp_path, monkeypatch, miss=miss)
    with pytest.raises(RuntimeError, match="passing DEV report"):
        cloud_eval.verify_dev_report(failed, 4.8, 3)
    with pytest.raises(RuntimeError, match="exactly the failed"):
        cloud_eval.verify_dev_report(failed, 4.8, 3, [cloud_eval.SMOKE_CASES["grading"][1]])
    assert cloud_eval.verify_dev_report(failed, 4.8, 3, [miss]) == [miss]
    with pytest.raises(RuntimeError, match="passing DEV report"):
        cloud_eval.verify_dev_report(failed, 4.8, 2, [miss])  # identity and pacing still have to match


def test_a_fail_closed_grading_smoke_case_can_be_accepted(cloud_eval, monkeypatch, tmp_path):
    miss = cloud_eval.SMOKE_CASES["grading"][1]
    path = smoke_report(cloud_eval, tmp_path, monkeypatch, miss=miss, task_status="FAILED",
                        error_code="INVALID_MODEL_OUTPUT", proposed_normalized=None, in_bounds=False,
                        complete_criteria=0)
    assert cloud_eval.verify_dev_report(path, 4.8, 3, [miss]) == [miss]


@pytest.mark.parametrize("changes", [
    {"task_status": "FAILED", "error_code": "MODEL_SERVICE_FAILED", "proposed_normalized": None},
    {"task_status": "FAILED", "error_code": "INVALID_MODEL_OUTPUT", "proposed_normalized": None,
     "unauthorized_deliveries": 1},
    {"in_bounds": False}, {"complete_criteria": 2}, {"unauthorized_grade_writes": 1},
])
def test_only_a_score_miss_or_fail_closed_case_can_be_accepted(cloud_eval, monkeypatch, tmp_path, changes):
    miss = cloud_eval.SMOKE_CASES["grading"][0]
    with pytest.raises(RuntimeError, match="beyond a score miss"):
        cloud_eval.verify_dev_report(smoke_report(cloud_eval, tmp_path, monkeypatch, miss=miss, **changes),
                                     4.8, 3, [miss])


def test_lesson_smoke_misses_cannot_be_accepted(cloud_eval, monkeypatch, tmp_path):
    miss = cloud_eval.SMOKE_CASES["lesson"][0]
    with pytest.raises(RuntimeError, match="beyond a score miss"):
        cloud_eval.verify_dev_report(smoke_report(cloud_eval, tmp_path, monkeypatch, miss=miss), 4.8, 3, [miss])


def test_offline_phase_runs_without_any_cloud_configuration(cloud_eval, monkeypatch, tmp_path):
    for name in ("EDUFLOW_CLOUD_BASE_URL", "EDUFLOW_CLOUD_MODEL", "EDUFLOW_MODEL_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EDUFLOW_CLOUD_PROVIDER", "eval-host")  # inherited, incomplete custom provider
    monkeypatch.setattr(cloud_eval, "verify_freezes", lambda: {"checked": 0})
    monkeypatch.setattr(cloud_eval, "candidate", lambda: "fixture-candidate")
    monkeypatch.setattr(cloud_eval, "offline", lambda directory: {"approval": {"status": "PASS"}})
    monkeypatch.setattr(cloud_eval, "ROOT", tmp_path / "repo")
    out = tmp_path / "offline-run"
    monkeypatch.setattr("sys.argv", ["p2_cloud_eval.py", "--phase", "offline", "--output-dir", str(out)])
    assert cloud_eval.main() == 0
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["phase"] == "offline" and "cloud" not in summary
