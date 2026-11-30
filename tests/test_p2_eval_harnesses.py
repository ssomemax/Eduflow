"""Unit tests verifying P2 frozen manifests, fail-closed tamper checks, dataset invariants, and mock runners."""

import json
from pathlib import Path
import shutil
import sys

import httpx
import pytest

from eduflow.approval.schemas import MessageTarget
from eduflow.retrieval.corpus import chunk_document, load_corpus
from eduflow.triggers.risk_sources import LessonContextTemplate
from eduflow.workers.specialist_schemas import GradingRequest, LessonRequest

ROOT = Path(__file__).resolve().parents[1]
EVALS_DIR = ROOT / "evals"
if str(EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(EVALS_DIR))

from _p2_common import DEFAULT_P2_V2_FREEZE, verify_p2_freeze  # noqa: E402
import p2_grading_eval  # noqa: E402
import p2_lesson_eval  # noqa: E402
import p2_rag_eval  # noqa: E402
import p2_routing_eval  # noqa: E402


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
