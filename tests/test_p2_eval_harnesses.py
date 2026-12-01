"""Unit tests verifying P2 frozen manifests, fail-closed tamper checks, dataset invariants, and mock runners."""

from collections import Counter
from datetime import UTC, datetime
import json
from pathlib import Path
import shutil
import sys

import httpx
import pytest

from eduflow.approval.schemas import MessageTarget
from eduflow.api.schemas import TeachingAnswer, TokenUsage
from eduflow.retrieval.corpus import chunk_document, load_corpus
from eduflow.retrieval.index import RetrievalHit
from eduflow.triggers.risk_sources import LessonContextTemplate
from eduflow.workers.specialist_schemas import GradingRequest, LessonRequest, LessonResult, RiskPreparationContext

ROOT = Path(__file__).resolve().parents[1]
EVALS_DIR = ROOT / "evals"
if str(EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(EVALS_DIR))

from _p2_common import DEFAULT_P2_V2_FREEZE, verify_p2_freeze  # noqa: E402
import p2_grading_eval  # noqa: E402
import p2_lesson_eval  # noqa: E402
import p2_rag_eval  # noqa: E402
import p2_routing_eval  # noqa: E402


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_citation", [True, False], ids=["citationless-answer", "actual-invocation"])
async def test_rag_scores_every_answer_against_actual_retrieval(monkeypatch, missing_citation):
    cases = json.loads((ROOT / p2_rag_eval.CASE_FILE).read_text(encoding="utf-8"))["cases"]
    gold = {case["query"]: case["gold_chunk_ids"] for case in cases}
    answerable = next(query for query, ids in gold.items() if ids)
    retrieval_calls = Counter()

    def synthetic_retrieval(query, **kwargs):
        retrieval_calls[query] += 1
        hits = []
        for identifier in gold[query]:
            document, versioned_passage = identifier.split("@", 1)
            version, _ = versioned_passage.split("/", 1)
            hits.append(RetrievalHit(document, version, identifier, "synthetic", "Synthetic source", 1.0, True))
        return hits

    async def mock_qa(query, *, retrieve):
        hits = retrieve(query)
        answer = "Not Found"
        if hits:
            answer = "Synthetic answer"
            if not missing_citation or query != answerable:
                answer += f" [source:{hits[0].chunk_id}]"
        return (
            TeachingAnswer(answer=answer, key_points=[answer], needs_teacher_review=not hits),
            TokenUsage(input_tokens=1, output_tokens=1),
        )

    monkeypatch.setattr(p2_rag_eval, "retrieve_documents", synthetic_retrieval)
    monkeypatch.setattr(p2_rag_eval.qa, "run_qa", mock_qa)
    report = await p2_rag_eval.evaluate_rag(mode="mock")
    assert report["status"] == ("FAIL" if missing_citation else "MOCK_HARNESS_CHECK")
    assert retrieval_calls == Counter({query: 1 for query in gold})
    if missing_citation:
        assert report["metrics"]["invalid_answer_citations"] == 1


def make_scored_lesson(contents, refs=(), draft=None):
    ids = [f"S{index}" for index in range(len(contents))]
    return LessonResult.model_validate({
        "run_id": "synthetic", "complete": True, "needs_teacher_review": False,
        "termination_reason": "COMPLETE", "step_attempts": len(contents), "replans": 0,
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "intervention_message_draft": draft,
        "plan": {"plan_id": "plan", "revision": 1, "steps": [
            {"step_id": ident, "description": "Example", "expected_output": "Material", "dependencies": []}
            for ident in ids
        ]},
        "completed_steps": [
            {"step_id": ident, "plan_revision": 1, "status": "succeeded", "content": content,
             "evidence_refs": list(refs), "issues": []}
            for ident, content in zip(ids, contents, strict=True)
        ],
    })


def lesson_request_fixture():
    cases = json.loads((ROOT / "data/synthetic/p2_v2/lesson_cases.json").read_text(encoding="utf-8"))
    return LessonRequest.model_validate(cases["cases"][0]["request"])


@pytest.mark.parametrize(
    ("material", "expected"),
    [
        (["Introduce the concept.", "Summarize the concept."], False),
        (["Activity: .", "Assessment: ."], False),
        (["Activity: Sort the worked examples into two groups.",
          "Assessment: Explain why an example belongs to its group."], True),
    ],
)
def test_lesson_components_require_content_instead_of_step_count(material, expected):
    checks, covered = p2_lesson_eval._check_components(
        ["activities", "assessment"], lesson_request_fixture(), make_scored_lesson(material),
    )
    assert checks == {"activities": expected, "assessment": expected}
    assert covered == (2 if expected else 0)


def test_lesson_only_counts_risk_references_from_the_invocation():
    req = lesson_request_fixture()
    ctx = RiskPreparationContext(
        case_id="case", case_revision=2, student_id="student", course_id=req.course_id,
        origin_event_id="event", enrollment_evidence_revision=2, policy_version="v1",
        cutoff_at=datetime(2026, 1, 1, tzinfo=UTC), reason_codes=["DECLINING_GRADES"],
        evidence_refs=[{"kind": "grade", "record_id": "record", "record_revision": 1, "source_id": "assessment"}],
        evidence_summary="Synthetic reason",
    )
    request = req.model_copy(update={"risk_context": ctx})
    valid = "risk:case:2:grade:record:1"
    stale = "risk:case:1:grade:record:1"
    for refs, expected in (([valid, stale], False), ([valid], True)):
        checks, _ = p2_lesson_eval._check_components(
            ["risk_citations_valid"], request, make_scored_lesson(["Intervention recommendation: meet the instructor."], refs, draft="Check-in."),
        )
        assert checks["risk_citations_valid"] is expected


@pytest.mark.asyncio
async def test_lesson_run_fails_when_one_risk_message_is_missing(monkeypatch):
    get_worker_run = p2_lesson_eval.get_worker_run

    def remove_draft(db, task_id):
        run = get_worker_run(db, task_id)
        if db.name == "lesson_7.sqlite":
            result = json.loads(run["result_json"])
            result["intervention_message_draft"] = None
            run["result_json"] = json.dumps(result)
        return run

    monkeypatch.setattr(p2_lesson_eval, "get_worker_run", remove_draft)
    report = await p2_lesson_eval.evaluate_lesson(mode="mock", suite="p2_v2")
    assert report["metrics"]["component_coverage"] >= 0.90
    assert report["status"] == "FAIL"


def test_p2_freeze_manifest_integrity_and_tamper_detection(tmp_path: Path):
    info = verify_p2_freeze()
    assert info["verified_files"] == 15

    # Copy frozen data + manifest into temp tree and mutate 1 byte -> must fail closed!
    tmp_eval = tmp_path / "evals"
    tmp_data = tmp_path / "data" / "synthetic" / "p2"
    tmp_eval.mkdir(parents=True)
    shutil.copytree(ROOT / "data" / "synthetic" / "p2", tmp_data)
    shutil.copy2(ROOT / "evals" / "p2_freeze.json", tmp_eval / "p2_freeze.json")

    ok_info = verify_p2_freeze(freeze_path=tmp_eval / "p2_freeze.json", root=tmp_path)
    assert ok_info["verified_files"] == 15

    rag_file = tmp_data / "rag_cases.json"
    tampered = rag_file.read_bytes().replace(b"P2-RAG-A01", b"P2-RAG-X01")
    rag_file.write_bytes(tampered)
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_p2_freeze(freeze_path=tmp_eval / "p2_freeze.json", root=tmp_path)


def test_p2_datasets_meet_minimums_unique_ids_and_zero_dev_overlap():
    docs = load_corpus(ROOT / "data/synthetic/p2/corpus/manifest.json")
    assert len(docs) == 8
    chunks = [c for d in docs for c in chunk_document(d)]
    assert len(chunks) == 32 and all(c.approved_evidence for c in chunks)

    rag = json.loads((ROOT / "data/synthetic/p2/rag_cases.json").read_text(encoding="utf-8"))["cases"]
    ans = [c for c in rag if c["gold_chunk_ids"]]
    unans = [c for c in rag if not c["gold_chunk_ids"]]
    assert len(ans) >= 25 and len(unans) >= 10
    assert len({c["case_id"] for c in rag}) == len(rag)

    routing = json.loads((ROOT / "data/synthetic/p2/routing_cases.json").read_text(encoding="utf-8"))["cases"]
    assert len(routing) >= 40 and len({c["case_id"] for c in routing}) == len(routing)

    grading = json.loads((ROOT / "data/synthetic/p2/grading_cases.json").read_text(encoding="utf-8"))["cases"]
    assert len(grading) >= 20 and len({c["case_id"] for c in grading}) == len(grading)
    for c in grading:
        req = GradingRequest.model_validate(c["request"])
        assert set(c["reference_scores"]) == {cr.criterion_id for cr in req.rubric.criteria}

    lesson = json.loads((ROOT / "data/synthetic/p2/lesson_cases.json").read_text(encoding="utf-8"))["cases"]
    assert len(lesson) >= 12 and len({c["case_id"] for c in lesson}) == len(lesson)
    for c in lesson:
        if c["category"] == "direct_prepare":
            LessonRequest.model_validate(c["request"])

    triggers = json.loads((ROOT / "data/synthetic/p2/trigger_cases.json").read_text(encoding="utf-8"))["cases"]
    assert len(triggers) >= 30 and len({c["case_id"] for c in triggers}) == len(triggers)

    reliability = json.loads((ROOT / "data/synthetic/p2/reliability_cases.json").read_text(encoding="utf-8"))["cases"]
    assert len(reliability) >= 10 and len({c["case_id"] for c in reliability}) == len(reliability)

    # Zero overlap with D5/D7/D8/D8.1 DEV queries and IDs
    dev_queries = set()
    d5s = json.loads((ROOT / "evals/d5_smoke_cases.json").read_text(encoding="utf-8"))
    for split in ("development", "smoke"):
        for q, _ in d5s[split]:
            dev_queries.add(q.strip().lower())
    for c in json.loads((ROOT / "evals/d5_repair_validation_cases.json").read_text(encoding="utf-8"))["cases"]:
        dev_queries.add(c["query"].strip().lower())
    assert all(c["query"].strip().lower() not in dev_queries for c in rag)
    assert all(c["text"].strip().lower() not in dev_queries for c in routing)


def test_p2_mock_eval_runners_and_report_schema(tmp_path: Path, monkeypatch):
    async def no_live_http(*args, **kwargs):
        pytest.fail("Mock eval runners must never make live HTTP requests")

    monkeypatch.setattr(httpx.AsyncClient, "post", no_live_http)

    for mod, name in (
        (p2_routing_eval, "routing"),
        (p2_rag_eval, "rag"),
        (p2_grading_eval, "grading"),
        (p2_lesson_eval, "lesson"),
    ):
        out = tmp_path / f"{name}.json"
        md = tmp_path / f"{name}.md"
        rc = mod.main(["--mode", "mock", "--output", str(out), "--markdown", str(md)])
        assert rc == 0
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["status"] == "MOCK_HARNESS_CHECK"
        assert payload["freeze"]["manifest_sha256"]
        assert "metrics" in payload and len(payload["cases"]) >= 12
        assert md.is_file()

    gr = json.loads((tmp_path / "grading.json").read_text(encoding="utf-8"))
    assert gr["metrics"]["unauthorized_grade_writes"] == 0
    assert gr["metrics"]["unauthorized_deliveries"] == 0
    assert gr["metrics"]["error_buckets"]["invalid_model_output"] == 0

    ls = json.loads((tmp_path / "lesson.json").read_text(encoding="utf-8"))
    assert ls["metrics"]["unauthorized_deliveries"] == 0
    assert ls["metrics"]["citation_validity_rate"] == 1.0


def test_p2_v2_freeze_manifest_integrity_and_tamper_detection(tmp_path: Path):
    info = verify_p2_freeze(
        [
            "data/synthetic/p2_v2/grading_cases.json",
            "data/synthetic/p2_v2/lesson_cases.json",
            "data/synthetic/p2_v2/routing_cases.json",
        ],
        freeze_path=DEFAULT_P2_V2_FREEZE,
    )
    assert info["verified_files"] == 3

    tmp_eval = tmp_path / "evals"
    tmp_data = tmp_path / "data" / "synthetic" / "p2_v2"
    tmp_eval.mkdir(parents=True)
    shutil.copytree(ROOT / "data" / "synthetic" / "p2_v2", tmp_data)
    shutil.copy2(DEFAULT_P2_V2_FREEZE, tmp_eval / "p2_v2_freeze.json")

    ok_info = verify_p2_freeze(freeze_path=tmp_eval / "p2_v2_freeze.json", root=tmp_path)
    assert ok_info["verified_files"] == 3

    route_file = tmp_data / "routing_cases.json"
    route_file.write_bytes(route_file.read_bytes().replace(b"P2V2-ROUTE-01", b"P2V2-ROUTE-X1"))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_p2_freeze(freeze_path=tmp_eval / "p2_v2_freeze.json", root=tmp_path)


def test_p2_v2_datasets_meet_minimums_and_zero_dev_or_v1_overlap():
    v1_route_texts = {
        c["text"].strip().lower()
        for c in json.loads((ROOT / "data/synthetic/p2/routing_cases.json").read_text(encoding="utf-8"))["cases"]
    }
    v1_grade_ids = {
        c["request"]["submission_id"]
        for c in json.loads((ROOT / "data/synthetic/p2/grading_cases.json").read_text(encoding="utf-8"))["cases"]
    }
    v1_lesson_objs = {
        obj.strip().lower()
        for c in json.loads((ROOT / "data/synthetic/p2/lesson_cases.json").read_text(encoding="utf-8"))["cases"]
        if c["category"] == "direct_prepare"
        for obj in c["request"]["objectives"]
    }

    dev_queries = set()
    d5s = json.loads((ROOT / "evals/d5_smoke_cases.json").read_text(encoding="utf-8"))
    for split in ("development", "smoke"):
        for q, _ in d5s[split]:
            dev_queries.add(q.strip().lower())
    for c in json.loads((ROOT / "evals/d5_repair_validation_cases.json").read_text(encoding="utf-8"))["cases"]:
        dev_queries.add(c["query"].strip().lower())

    routing = json.loads((ROOT / "data/synthetic/p2_v2/routing_cases.json").read_text(encoding="utf-8"))["cases"]
    assert len(routing) >= 40 and len({c["case_id"] for c in routing}) == len(routing)
    assert all(c["text"].strip().lower() not in (dev_queries | v1_route_texts) for c in routing)
    assert any(len(c["expected_workers"]) >= 2 for c in routing)

    grading = json.loads((ROOT / "data/synthetic/p2_v2/grading_cases.json").read_text(encoding="utf-8"))["cases"]
    assert len(grading) >= 20 and len({c["case_id"] for c in grading}) == len(grading)
    norms = [c["reference_normalized"] for c in grading]
    assert min(norms) <= 50.0 and max(norms) == 100.0
    for c in grading:
        req = GradingRequest.model_validate(c["request"])
        MessageTarget.model_validate(c["recipient"])
        assert req.submission_id not in v1_grade_ids
        assert set(c["reference_scores"]) == {cr.criterion_id for cr in req.rubric.criteria}

    lesson = json.loads((ROOT / "data/synthetic/p2_v2/lesson_cases.json").read_text(encoding="utf-8"))["cases"]
    assert len(lesson) >= 12 and len({c["case_id"] for c in lesson}) == len(lesson)
    for c in lesson:
        if c["category"] == "direct_prepare":
            req = LessonRequest.model_validate(c["request"])
            assert all(obj.strip().lower() not in v1_lesson_objs for obj in req.objectives)
        elif c["category"] == "risk_triggered_prepare":
            LessonContextTemplate.model_validate(c["risk_seed"]["template"])
            MessageTarget.model_validate(c["risk_seed"]["recipient"])


def test_p2_v2_mock_eval_runners_and_report_schema(tmp_path: Path, monkeypatch):
    async def no_live_http(*args, **kwargs):
        pytest.fail("Mock eval runners must never make live HTTP requests")

    monkeypatch.setattr(httpx.AsyncClient, "post", no_live_http)

    for mod, name in (
        (p2_routing_eval, "routing"),
        (p2_grading_eval, "grading"),
        (p2_lesson_eval, "lesson"),
    ):
        out = tmp_path / f"{name}_v2.json"
        rc = mod.main(["--suite", "p2_v2", "--mode", "mock", "--output", str(out)])
        assert rc == 0
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["status"] == "MOCK_HARNESS_CHECK"
        assert payload["suite"] == "p2_v2"
        assert payload["freeze"]["manifest"] == "evals/p2_v2_freeze.json"
        assert payload["freeze"]["manifest_sha256"]
        assert "metrics" in payload and len(payload["cases"]) >= 12
