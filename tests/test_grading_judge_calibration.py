"""Labeled offline controls for the criterion-level judge contract."""

from copy import deepcopy
import json

import pytest

from eduflow.api.model_client import InvalidModelResponseError
from eduflow.api.schemas import TokenUsage
from eduflow.workers import specialist_runtime
from eduflow.workers.grading import run_grading
from eduflow.workers.specialist_schemas import GradingRequest


@pytest.fixture
def pinned_request():
    return GradingRequest.model_validate({
        "student_id": "student", "course_id": "SYN101", "assignment_id": "assignment",
        "submission_id": "submission", "submission_revision": 1,
        "submission_evidence": {"method": "I add equal groups.", "reason": "Each group contains the same count."},
        "rubric": {
            "rubric_id": "rubric", "version": "v1", "course_id": "SYN101", "assignment_id": "assignment",
            "criteria": [
                {"criterion_id": "method", "description": "Show the method and check the result", "maximum": 8.0},
                {"criterion_id": "reason", "description": "Explain why the method works", "maximum": 2.0},
            ],
        },
    })


def labeled_draft(*, score=8.0, wording="Adds equal groups."):
    return {
        "submission_id": "submission", "submission_revision": 1, "rubric_id": "rubric", "rubric_version": "v1",
        "rubric_assessments": [
            {"criterion_id": "method", "score": score, "evidence_refs": ["method"], "explanation": wording},
            {"criterion_id": "reason", "score": 2.0, "evidence_refs": ["reason"], "explanation": "Group counts match."},
        ],
        "feedback_draft": wording, "uncertainty": [], "needs_teacher_review": True,
    }


def labeled_judgment(*, score=8.0):
    deductions = [] if score == 8.0 else [{
        "rubric_anchor": "check the result", "points": 8.0 - score,
        "evidence": {"kind": "absence", "refs": ["method", "reason"]},
    }]
    return {
        "passed": True, "issues": [], "evidence_refs": ["method", "reason"], "suggested_corrections": [],
        "reflection_summary": "Matches the supplied work.",
        "criterion_judgments": [
            {"criterion_id": "method", "score": score, "evidence": {"kind": "observed", "refs": ["method"]},
             "deductions": deductions},
            {"criterion_id": "reason", "score": 2.0, "evidence": {"kind": "observed", "refs": ["reason"]},
             "deductions": []},
        ],
    }


def set_replies(monkeypatch, *replies):
    received = []
    messages = iter(replies)
    monkeypatch.setenv("EDUFLOW_MODEL", "offline-grading-fixture")
    monkeypatch.setenv("EDUFLOW_OLLAMA_URL", "http://127.0.0.1:1")

    async def provider(client, **kwargs):
        received.append(kwargs)
        return (
            {"message": {"role": "assistant", "content": json.dumps(next(messages))}},
            TokenUsage(input_tokens=10, output_tokens=3),
        )

    monkeypatch.setattr(specialist_runtime, "request_model_turn", provider)
    return received


@pytest.mark.asyncio
@pytest.mark.parametrize(("score", "wording"), [
    (8.0, "Adds equal groups and verifies the count."),
    (8.0, "Checks the total after summing groups of the same size."),
    (6.0, "Shows the sum. Add a check of the result."),
], ids=["full-credit", "alternative-wording", "partial-with-pinned-absence"])
async def test_labeled_valid_drafts_are_accepted(tmp_path, monkeypatch, pinned_request, score, wording):
    calls = set_replies(monkeypatch, labeled_draft(score=score, wording=wording), labeled_judgment(score=score))
    outcome = await run_grading(pinned_request, db_path=tmp_path / "grade.sqlite", max_attempts=1)
    assert (outcome.status, outcome.result.proposed_score) == ("proposed", score + 2.0)
    assert len(calls) == 2
    messages = calls[1]["messages"]
    assert [message["role"] for message in messages] == ["system", "user"]
    payload = json.loads(messages[1]["content"])
    assert payload["draft"]["feedback_draft"] == wording
    assert "previous_valid_draft" not in payload and "corrections" not in payload
    keys = calls[1]["response_schema"]["$defs"]["JudgeEvidence"]["properties"]["refs"]["items"]["enum"]
    assert keys == ["method", "reason"]


@pytest.mark.asyncio
async def test_absence_deduction_accepts_a_pinned_catalog_subset(tmp_path, monkeypatch, pinned_request):
    judge = labeled_judgment(score=6.0)
    judge["criterion_judgments"][0]["deductions"][0]["evidence"]["refs"] = ["method"]
    calls = set_replies(monkeypatch, labeled_draft(score=6.0), judge)

    outcome = await run_grading(pinned_request, db_path=tmp_path / "subset.sqlite", max_attempts=1)

    assert (outcome.status, outcome.result.proposed_score, len(calls)) == ("proposed", 8.0, 2)


@pytest.mark.asyncio
async def test_full_credit_accepts_a_zero_point_annotation(tmp_path, monkeypatch, pinned_request):
    judge = labeled_judgment()
    judge["criterion_judgments"][0]["deductions"] = [{
        "rubric_anchor": "check the result", "points": 0.0,
        "evidence": {"kind": "observed", "refs": ["method"]},
    }]
    calls = set_replies(monkeypatch, labeled_draft(wording="Shows and checks the sum."), judge)

    outcome = await run_grading(pinned_request, db_path=tmp_path / "full-credit.sqlite", max_attempts=1)

    assert (outcome.status, outcome.result.proposed_score, len(calls)) == ("proposed", 10.0, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(("score", "points"), [
    (8.0, -1.0), (8.0, 1.0), (6.0, 0.0),
], ids=["negative-deduction", "positive-on-full-credit", "zero-on-partial-credit"])
async def test_invalid_deduction_points_fail_closed(tmp_path, monkeypatch, pinned_request, score, points):
    judge = labeled_judgment(score=score)
    judge["criterion_judgments"][0]["deductions"].append({
        "rubric_anchor": "Show the method", "points": points,
        "evidence": {"kind": "observed", "refs": ["method"]},
    })
    set_replies(monkeypatch, labeled_draft(score=score), judge)

    with pytest.raises(InvalidModelResponseError):
        await run_grading(pinned_request, db_path=tmp_path / "invalid-points.sqlite", max_attempts=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["math", "anchor", "coverage", "evidence", "unknown-absence", "legacy-verdict"])
async def test_invalid_judge_approvals_fail_closed(tmp_path, monkeypatch, pinned_request, defect):
    judge = labeled_judgment(score=6.0)
    method = judge["criterion_judgments"][0]
    deduction = method["deductions"][0]
    if defect == "math":
        deduction["points"] = 1.0
    elif defect == "anchor":
        deduction["rubric_anchor"] = "A requirement absent from the rubric"
    elif defect == "coverage":
        judge["criterion_judgments"].pop()
    elif defect == "evidence":
        method["evidence"]["refs"] = ["invented-key"]
    elif defect == "unknown-absence":
        deduction["evidence"]["refs"] = ["invented-key"]
    else:
        del judge["criterion_judgments"]
    set_replies(monkeypatch, labeled_draft(score=6.0), judge)
    with pytest.raises(InvalidModelResponseError):
        await run_grading(pinned_request, db_path=tmp_path / "grade.sqlite", max_attempts=1)


@pytest.mark.asyncio
async def test_judge_rejection_and_score_disagreement_cannot_propose(tmp_path, monkeypatch, pinned_request):
    judge = labeled_judgment(score=6.0)
    judge["passed"] = False
    judge["issues"] = ["The draft claims a check that the work does not show."]
    calls = set_replies(monkeypatch, labeled_draft(), judge)
    outcome = await run_grading(pinned_request, db_path=tmp_path / "reject.sqlite", max_attempts=1)
    assert outcome.status == "review_required" and len(calls) == 2

    ambiguous_pass = deepcopy(judge)
    ambiguous_pass.update(passed=True, issues=[])
    set_replies(monkeypatch, labeled_draft(), ambiguous_pass)
    outcome = await run_grading(pinned_request, db_path=tmp_path / "disagree.sqlite", max_attempts=1)
    assert outcome.status == "review_required"


@pytest.mark.asyncio
async def test_incomplete_draft_is_not_completed_by_the_judge(tmp_path, monkeypatch, pinned_request):
    incomplete = labeled_draft()
    incomplete["rubric_assessments"].pop()
    calls = set_replies(monkeypatch, incomplete)
    outcome = await run_grading(pinned_request, db_path=tmp_path / "incomplete.sqlite", max_attempts=1)
    assert (outcome.status, outcome.result, len(calls)) == ("incomplete", None, 1)
