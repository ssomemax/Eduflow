"""D8.1 student implementation contract tests; intentionally red until implemented.

Mocks establish mechanics and boundaries, never real-model compliance.
"""
import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from eduflow.api.schemas import TokenUsage
from eduflow.orchestration.graph import build_graph, invoke_graph
from eduflow.orchestration.scheduler import open_orchestrator
from eduflow.orchestration.scheduler_schemas import TaskSpec
from eduflow.storage.sqlite_store import get_worker_run
from eduflow.workers import specialist_runtime as runtime
from eduflow.workers.evidence_gate import (
    EvidenceAuthorityError, ManifestEvidenceAuthority, check_evidence, count_met,
    parse_lesson_intake, validate_risk_context,
)
from eduflow.workers.lesson_preparation import run_lesson
from eduflow.workers.rejection_metadata import build_rejection_metadata
from eduflow.workers.specialist_schemas import (
    AssessmentRecord, AttainmentCountResult, AttainmentQuery, EvidenceDecision, EvidenceSnapshot,
    LessonPlan, LessonRequest, LessonResult, StepResult,
)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/synthetic/d8_1"
CASES = {c["case_id"]: c for c in json.loads((DATA / "invocations.json").read_text(encoding="utf-8"))["cases"]}
GATE_CASES = [key for key, case in CASES.items() if case["request"]["operation"] == "ATTAINMENT_COUNT"]


def payload(case_id="supported"):
    return copy.deepcopy(CASES[case_id]["request"])


def request(case_id="supported"):
    return LessonRequest.model_validate_json(json.dumps(payload(case_id)))


def authority():
    return ManifestEvidenceAuthority(DATA / "authority.json")


def test_frozen_files_and_historical_fixtures_are_unchanged():
    manifest = json.loads((DATA / "freeze.json").read_text(encoding="utf-8"))
    for name, expected in manifest["files"].items():
        assert hashlib.sha256((DATA / name).read_bytes()).hexdigest() == expected
    for name, expected in manifest["historical_files"].items():
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == expected


def test_legacy_request_requires_explicit_operation():
    legacy = json.loads((ROOT / "data/synthetic/d7/workflows.json").read_text(encoding="utf-8"))["lesson_request"]
    with pytest.raises(ValidationError):
        LessonRequest.model_validate(legacy)


def test_ambiguous_intake_clarifies_but_malformed_explicit_input_rejects():
    assert parse_lesson_intake({"objectives": ["An ambiguous task"]}) is None
    with pytest.raises(ValidationError):
        parse_lesson_intake({"operation": "UNRECOGNIZED"})
    assert parse_lesson_intake(payload()).operation == "ATTAINMENT_COUNT"


@pytest.mark.parametrize("revision", [0, -1, True, "3"])
def test_record_revision_is_strict_positive_integer(revision):
    value = payload()["evidence_snapshot"]["records"][0]
    value["record_revision"] = revision
    with pytest.raises(ValidationError):
        AssessmentRecord.model_validate(value)


@pytest.mark.parametrize("field", ["record_id", "student_id"])
def test_duplicate_or_conflicting_records_reject(field):
    value = payload()["evidence_snapshot"]
    value["records"][1][field] = value["records"][0][field]
    with pytest.raises(ValidationError):
        EvidenceSnapshot.model_validate(value)


def test_duplicate_expected_members_reject():
    value = payload()["attainment_query"]
    value["expected_student_ids"].append(value["expected_student_ids"][0])
    with pytest.raises(ValidationError):
        AttainmentQuery.model_validate(value)


@pytest.mark.parametrize("kind", ["members", "records"])
def test_evidence_input_bounds_are_100(kind):
    if kind == "members":
        value = payload()["attainment_query"]
        value["expected_student_ids"] = [f"synthetic-{i}" for i in range(101)]
        schema = AttainmentQuery
    else:
        value = payload()["evidence_snapshot"]
        value["records"] = value["records"] * 34
        schema = EvidenceSnapshot
    with pytest.raises(ValidationError):
        schema.model_validate(value)


def test_absent_authority_scope_is_explicit_missing_evidence():
    value = payload()
    value["attainment_query"]["assessment_id"] = "not-in-authority"
    value["evidence_snapshot"] = None
    req = LessonRequest.model_validate_json(json.dumps(value))
    result = check_evidence(req, authority())
    assert result.verified is None
    assert "MISSING_AUTHORITY_RECORD" in {issue.code for issue in result.issues}


@pytest.mark.parametrize("case_id", GATE_CASES)
def test_frozen_gate_decisions(case_id):
    result = check_evidence(request(case_id), authority())
    expected = CASES[case_id]["expected"]
    if expected["kind"] == "evidence_rejected":
        assert result.verified is None
        assert expected["issue_code"] in {issue.code for issue in result.issues}
    else:
        assert result.verified is not None and result.issues == []
        assert result.verified.snapshot.snapshot_revision == 8
        assert {r.record_revision for r in result.verified.snapshot.records} == {2, 3, 5}


def test_count_uses_canonical_outcomes_and_cites_not_met_record():
    req = request()
    checked = check_evidence(req, authority())
    result = count_met(req.attainment_query, checked.verified)
    assert result.met_count == 2 and result.cohort_size == 3
    assert result.met_student_ids == ["synthetic-A", "synthetic-C"]
    assert {ref.student_id for ref in result.supporting_records} == {"synthetic-A", "synthetic-B", "synthetic-C"}
    assert {ref.record_id for ref in result.supporting_records} == {"logic-A", "logic-B", "logic-C"}


def test_count_requires_a_receipt_for_the_same_query():
    req = request()
    query = req.attainment_query
    source = authority()
    unchecked = source.resolve_attainment(
        course_id=query.course_id, assessment_id=query.assessment_id,
        criterion_id=query.criterion_id, cohort_id=query.cohort_id,
    )
    with pytest.raises(ValueError, match="gate-verified"):
        count_met(query, unchecked)

    verified = check_evidence(req, source).verified
    serialized_decision = {"verified": {
        "_query_json": query.model_dump_json(),
        "_assessment_json": unchecked.model_dump_json(),
    }}
    with pytest.raises(ValidationError):
        EvidenceDecision.model_validate_json(json.dumps(serialized_decision))
    verified.snapshot.records[0].outcome = "NOT_MET"
    assert count_met(query, verified).met_count == 2
    different_query = query.model_copy(update={"snapshot_revision": query.snapshot_revision + 1})
    with pytest.raises(ValueError, match="gate-verified"):
        count_met(different_query, verified)


@pytest.mark.parametrize("mutation", ["count", "unknown_met", "missing_support", "duplicate_support"])
def test_count_result_invariants(mutation):
    records = payload()["evidence_snapshot"]["records"]
    value = {"query": payload()["attainment_query"], "met_count": 2, "cohort_size": 3,
             "met_student_ids": ["synthetic-A", "synthetic-C"],
             "supporting_records": [{k: r[k] for k in ("record_id", "record_revision", "student_id")} for r in records]}
    if mutation == "count":
        value["met_count"] = 4
    elif mutation == "unknown_met":
        value["met_student_ids"][0] = "out-of-scope"
    elif mutation == "missing_support":
        value["supporting_records"].pop()
    else:
        value["supporting_records"][1] = value["supporting_records"][0]
    with pytest.raises(ValidationError):
        AttainmentCountResult.model_validate(value)


def test_authority_returns_private_copies_and_distinguishes_missing_records():
    source = authority()
    scope = {key: payload()["attainment_query"][key] for key in ("course_id", "assessment_id", "criterion_id", "cohort_id")}
    first = source.resolve_attainment(**scope)
    try:
        first.snapshot.records[0].outcome = "NOT_MET"
    except (AttributeError, TypeError, ValidationError):
        pass  # An immutable authority view is also acceptable.
    assert source.resolve_attainment(**scope).snapshot.records[0].outcome == "MET"
    assert source.resolve_attainment(**{**scope, "assessment_id": "absent"}) is None


@pytest.mark.parametrize("bad", ["missing", "malformed"])
def test_authority_initialization_errors_are_not_missing_evidence(tmp_path, bad):
    path = tmp_path / "authority.json"
    if bad == "malformed":
        path.write_text('{"secret-input":', encoding="utf-8")
    with pytest.raises(EvidenceAuthorityError):
        ManifestEvidenceAuthority(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", ["supported", "missing_snapshot", "canonical_unassessed"])
async def test_direct_graph_equivalence_zero_provider_and_durable_audit(tmp_path, monkeypatch, case_id):
    source = authority()
    monkeypatch.delenv("EDUFLOW_MODEL", raising=False)
    def forbidden_client(*args, **kwargs):
        pytest.fail("Deterministic path initialized a provider client")
    monkeypatch.setattr(httpx, "AsyncClient", forbidden_client)
    db = tmp_path / "gate.db"
    direct = await run_lesson(request(case_id), db_path=db, run_id="direct", evidence_authority=source)
    graph = build_graph(db_path=db, evidence_authority=source)
    response = await invoke_graph(graph, {"request_id": "graph", "intent": "LESSON_PREP", "lesson_request": request(case_id)})
    indirect = response.results[0].output
    assert direct.model_dump(exclude={"run_id"}) == indirect.model_dump(exclude={"run_id"})
    assert direct.plan is None and direct.completed_steps == []
    assert direct.step_attempts == direct.replans == 0 and direct.needs_teacher_review
    assert direct.usage.input_tokens is None and direct.usage.output_tokens is None
    assert direct.kind == CASES[case_id]["expected"]["kind"]
    if case_id == "supported":
        assert direct.complete and direct.attainment_result.met_count == 2
    else:
        assert not direct.complete and direct.evidence_issues
        assert direct.termination_reason == "INSUFFICIENT_EVIDENCE"
    run = get_worker_run(db, "direct")
    assert run["status"] == ("SUCCEEDED" if direct.complete else "INCOMPLETE")
    assert run["termination_reason"] == direct.termination_reason
    assert run["events"][-1]["kind"] == "TERMINATED" and run["plans"] == []
    assert not any(e["kind"] == "MODEL_CALL_STARTED" for e in run["events"])
    reader = "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(c.execute('select count(*) from student_facts').fetchone()[0]); print(c.execute('select status from worker_runs where run_id=?',('direct',)).fetchone()[0])"
    reopened = subprocess.run([sys.executable, "-B", "-c", reader, str(db)], check=True, capture_output=True, text=True)
    assert reopened.stdout.splitlines() == ["0", run["status"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["canonical", "incorrect_count", "missing_authority"])
async def test_scheduler_rechecks_attainment_when_completion_is_unbound(tmp_path, monkeypatch, scenario):
    source = authority()

    def forbidden_client(*args, **kwargs):
        pytest.fail("Attainment initialized a model client")

    async def lesson_runner(req, *, db_path, run_id, evidence_authority):
        result = await run_lesson(req, db_path=db_path, run_id=run_id, evidence_authority=source)
        if scenario == "incorrect_count":
            wrong_count = result.attainment_result.model_copy(update={"met_count": 0, "met_student_ids": []})
            return result.model_copy(update={"attainment_result": wrong_count})
        return result

    monkeypatch.setattr(httpx, "AsyncClient", forbidden_client)
    monkeypatch.setattr("eduflow.workers.lesson_preparation.run_lesson", lesson_runner)
    spec = TaskSpec(
        task_id="attainment", origin_type="REQUEST", origin_id="request", correlation_id="trace",
        worker_type="LESSON_PREPARATION", input=request(),
    )
    options = {"evidence_authority": source} if scenario != "missing_authority" else {}
    async with open_orchestrator(tmp_path / "scheduler.db", **options) as scheduler:
        await scheduler.submit(spec)
        outcome = await scheduler.wait_for_task(spec.task_id)
        if scenario == "canonical":
            assert outcome.status == "SUCCEEDED" and outcome.result.output.attainment_result.met_count == 2
        else:
            assert outcome.status == "FAILED" and outcome.error.code == "INVALID_WORKER_RESULT"
            assert outcome.result.output is None
            assert scheduler.get_audit_events(spec.task_id)[-1].stop_reason == "INVALID_WORKER_RESULT"


@pytest.mark.asyncio
async def test_tampered_evidence_is_audited_without_provider(tmp_path, monkeypatch):
    monkeypatch.delenv("EDUFLOW_MODEL", raising=False)

    def forbidden_client(*args, **kwargs):
        pytest.fail("Evidence rejection initialized a provider client")

    monkeypatch.setattr(httpx, "AsyncClient", forbidden_client)
    db = tmp_path / "tampered.db"
    result = await run_lesson(request("tampered_outcome"), db_path=db, run_id="tampered",
                              evidence_authority=authority())
    run = get_worker_run(db, "tampered")
    assert result.kind == "evidence_rejected" and result.attainment_result is None
    assert [issue.code for issue in result.evidence_issues] == ["RECORD_CONTENT_MISMATCH"]
    assert json.loads(run["result_json"]) == result.model_dump(mode="json")
    assert run["events"][-1]["payload"] == {"status": "INCOMPLETE", "reason": "INSUFFICIENT_EVIDENCE"}
    assert not any(e["kind"] == "MODEL_CALL_STARTED" for e in run["events"])


@pytest.mark.asyncio
async def test_authority_runtime_error_does_not_become_abstention(tmp_path):
    class Broken:
        def resolve_attainment(self, **kwargs):
            raise EvidenceAuthorityError("Unavailable authority")
    with pytest.raises(EvidenceAuthorityError):
        await run_lesson(request(), db_path=tmp_path/"error.db", evidence_authority=Broken())


@pytest.mark.asyncio
async def test_attainment_terminal_write_failure_propagates(tmp_path, monkeypatch):
    from eduflow.storage import sqlite_store

    def unavailable(*args, **kwargs):
        raise sqlite_store.WorkerPersistenceError("Terminal write unavailable")

    monkeypatch.setattr(sqlite_store, "finish_worker_run", unavailable)
    with pytest.raises(sqlite_store.WorkerPersistenceError):
        await run_lesson(request(), db_path=tmp_path / "unavailable.db", evidence_authority=authority())


def test_no_plan_preparation_is_invalid():
    with pytest.raises(ValidationError):
        LessonResult.model_validate({"run_id": "r", "kind": "preparation", "complete": True,
            "needs_teacher_review": False, "termination_reason": "COMPLETE", "plan": None,
            "completed_steps": [], "step_attempts": 0, "replans": 0,
            "usage": {"input_tokens": 0, "output_tokens": 0}})


def test_risk_case_resolves_pinned_decision_without_risk_recalculation():
    risk = validate_risk_context(request("DEV-RISK-01"), authority())
    assert risk.case_id == "DEV-RISK-01" and risk.enrollment_evidence_revision == 7
    assert set(risk.reason_codes) == {"REPEATED_UNEXCUSED_ABSENCE", "DECLINING_GRADES"}
    assert len(risk.evidence_refs) == 7


@pytest.mark.parametrize("field", ["case_revision", "course_id", "reason_codes"])
def test_tampered_risk_context_cannot_become_trusted(field):
    value = payload("DEV-RISK-01")
    replacement = {"case_revision": 2, "course_id": "wrong-course", "reason_codes": ["DECLINING_GRADES"]}
    value["risk_context"][field] = replacement[field]
    req = LessonRequest.model_validate_json(json.dumps(value))
    with pytest.raises(ValueError):
        validate_risk_context(req, authority())


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", ["original_preparation", "fictional_examples", "DEV-RISK-01"])
async def test_generation_paths_retain_scoped_inputs_and_ledger(tmp_path, monkeypatch, case_id):
    seen = []
    async def provider(client, **kwargs):
        data = json.loads(kwargs["messages"][1]["content"])
        seen.append(data)
        if len(seen) == 1:
            body = {"plan_id": "p", "revision": 1, "steps": [{"step_id": "s1", "description": "Prepare material", "expected_output": "Draft", "dependencies": []}]}
        else:
            body = {"step_id": "s1", "plan_revision": 1, "status": "succeeded",
                    "content": "Fictional example and teaching draft; pinned risk recommendation when supplied.",
                    "evidence_refs": list(data["request"]["context"])[:1], "issues": [], "failure_code": None}
        return {"message": {"role": "assistant", "content": json.dumps(body)}}, TokenUsage(input_tokens=4, output_tokens=2)
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    monkeypatch.setattr(runtime, "request_model_turn", provider)
    result = await run_lesson(request(case_id), db_path=tmp_path/"prep.db", evidence_authority=authority())
    assert result.kind == "preparation" and result.complete and result.plan is not None
    assert len(seen) == 2 and result.usage.input_tokens == 8
    assert seen[0]["request"]["operation"] == payload(case_id)["operation"]
    if case_id == "DEV-RISK-01":
        assert seen[0]["request"]["risk_context"]["reason_codes"] == payload(case_id)["risk_context"]["reason_codes"]


@pytest.mark.asyncio
async def test_lesson_catalog_matches_validator_and_survives_replan(tmp_path, monkeypatch):
    from eduflow.workers.lesson_preparation import validate_step

    req = request("DEV-RISK-01")
    expected = {"fractions-note": {"kind": "teaching", "source_id": "fractions-note"}}
    for ref in req.risk_context.evidence_refs:
        token = f"risk:DEV-RISK-01:1:{ref.kind}:{ref.record_id}:{ref.record_revision}"
        expected[token] = {**ref.model_dump(), "case_id": "DEV-RISK-01", "case_revision": 1}
    plan = {"plan_id": "p", "steps": [
        {"step_id": "s1", "description": "Prepare", "expected_output": "Draft", "dependencies": []},
    ]}
    calls = 0

    async def provider(client, **kwargs):
        nonlocal calls
        calls += 1
        data = json.loads(kwargs["messages"][1]["content"])
        catalog = data["citation_catalog"]
        assert catalog == expected
        if calls == 1:
            body = {**plan, "revision": 1}
        elif calls == 3:
            revised_step = {**plan["steps"][0], "expected_output": "Revised draft citing the pinned references"}
            body = {**plan, "revision": 2, "steps": [revised_step]}
        else:
            revision = data["plan"]["revision"]
            validated_plan = LessonPlan.model_validate(data["plan"])
            for token in expected:
                probe = StepResult(step_id="s1", plan_revision=revision, status="succeeded",
                                   content="Draft", evidence_refs=[token], issues=[])
                validate_step(probe, validated_plan, validated_plan.steps[0], catalog)
            body = {"step_id": "s1", "plan_revision": revision, "content": "Draft",
                    "evidence_refs": list(expected),
                    "status": "recoverable_failure" if calls == 2 else "succeeded",
                    "issues": ["Revise draft"] if calls == 2 else []}
        return {"message": {"role": "assistant", "content": json.dumps(body)}}, TokenUsage(input_tokens=4, output_tokens=2)

    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    monkeypatch.setattr(runtime, "request_model_turn", provider)
    db = tmp_path / "catalog.db"
    result = await run_lesson(req, db_path=db, evidence_authority=authority())
    assert result.complete and result.replans == 1 and calls == 4
    assert set(result.completed_steps[0].evidence_refs) == set(expected)
    assert len(get_worker_run(db, result.run_id)["plans"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id,token", [
    ("DEV-RISK-01", "risk:DEV-RISK-01:1:attendance:absence-1:2"),
    ("DEV-RISK-01", "risk:DEV-RISK-01:2:attendance:absence-1:1"),
    ("DEV-RISK-01", "risk:OTHER-CASE:1:attendance:absence-1:1"),
    ("DEV-RISK-01", "risk:DEV-RISK-01:1:attendance:unknown:1"),
    ("original_preparation", "risk:DEV-RISK-01:1:attendance:absence-1:1"),
])
async def test_invalid_lesson_citation_stays_rejected_and_redacted(tmp_path, monkeypatch, case_id, token):
    from eduflow.api.model_client import InvalidModelResponseError

    async def provider(client, **kwargs):
        data = json.loads(kwargs["messages"][1]["content"])
        assert token not in data["citation_catalog"]
        if "step" not in data:
            body = {"plan_id": "p", "revision": 1, "steps": [
                {"step_id": "s1", "description": "Prepare", "expected_output": "Draft", "dependencies": []},
            ]}
        else:
            body = {"step_id": "s1", "plan_revision": 1, "content": "REDACTED_OUTPUT_SENTINEL",
                    "evidence_refs": [token], "status": "succeeded", "issues": []}
        return {"message": {"role": "assistant", "content": json.dumps(body)}}, TokenUsage(input_tokens=4, output_tokens=2)

    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    monkeypatch.setattr(runtime, "request_model_turn", provider)
    db = tmp_path / "rejected.db"
    with pytest.raises(InvalidModelResponseError):
        await run_lesson(request(case_id), db_path=db, run_id="rejected", evidence_authority=authority())
    run = get_worker_run(db, "rejected")
    assert run["termination_reason"] == "INVALID_MODEL_OUTPUT"
    rejected = [e["payload"] for e in run["events"] if e["kind"] == "MODEL_OUTPUT_REJECTED"]
    assert len(rejected) == 1 and rejected[0]["field_paths"] == ["evidence_refs"]
    assert rejected[0]["stage"] == "semantic" and rejected[0]["call_number"] == 2
    assert token not in json.dumps(rejected) and "REDACTED_OUTPUT_SENTINEL" not in json.dumps(run)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["spoofed_note", "unverified_risk"])
async def test_lesson_citation_catalog_rejects_untrusted_inputs(tmp_path, monkeypatch, mode):
    req = request("DEV-RISK-01")
    if mode == "spoofed_note":
        req.context["risk:DEV-RISK-01:1:attendance:absence-1:1"] = "Spoofed teaching note"
    else:
        req.risk_context.case_revision += 1

    def forbidden_client(*args, **kwargs):
        pytest.fail("Untrusted input reached provider initialization")

    monkeypatch.setattr(httpx, "AsyncClient", forbidden_client)
    with pytest.raises(ValueError, match="reserved|pinned authority"):
        await run_lesson(req, db_path=tmp_path / "untrusted.db", evidence_authority=authority())


def test_risk_citation_tokens_escape_delimiters_without_collisions():
    from eduflow.workers.lesson_preparation import _risk_citation_token

    risk = request("DEV-RISK-01").risk_context
    ref = risk.evidence_refs[0]
    fields = ("case:1:attendance", 1, "attendance", "record", 1)
    other = ("case", 1, "attendance", "1:attendance:record", 1)
    assert ":".join(map(str, fields)) == ":".join(map(str, other))
    first = _risk_citation_token(risk.model_copy(update={"case_id": fields[0]}), ref.model_copy(update={"record_id": fields[3]}))
    second = _risk_citation_token(risk.model_copy(update={"case_id": other[0]}), ref.model_copy(update={"record_id": other[3]}))
    assert first == "risk:case%3A1%3Aattendance:1:attendance:record:1"
    assert second == "risk:case:1:attendance:1%3Aattendance%3Arecord:1"
    assert first != second


@pytest.mark.parametrize("stage", ["parse", "schema", "semantic"])
def test_rejection_metadata_never_echoes_nested_secrets(stage):
    secret = "DO_NOT_RETAIN_PRIVATE_MARKER"
    value = {"plan_id": "p", "revision": 1, "steps": [{"step_id": "", secret: {secret: secret}}],
             "thinking": secret, "status": secret, "failure_code": secret}
    metadata = build_rejection_metadata(run_id="safe-run", call_number=1, schema_version="d8.1-v1",
        stage=stage, error_code="INVALID_MODEL_OUTPUT", schema=LessonPlan, payload=value,
        usage=TokenUsage(input_tokens=7, output_tokens=3), error=ValueError(secret))
    encoded = json.dumps(metadata)
    assert secret not in encoded and "thinking" not in encoded
    assert len(encoded.encode("utf-8")) <= 4096
    assert metadata["stage"] == stage and metadata["call_number"] == 1
    assert metadata["usage"] == {"input_tokens": 7, "output_tokens": 3}
    assert set(metadata) <= {"run_id", "call_number", "schema_version", "stage", "error_code",
                             "field_paths", "status", "failure_code", "usage"}


def test_schema_rejection_paths_mask_unknown_nested_keys():
    secret = "PRIVATE_NESTED_FIELD"
    payload = {"plan_id": "p", "revision": 1, "steps": [{
        "step_id": "", "description": "Prepare", "expected_output": "Draft",
        "dependencies": [], secret: {secret: secret},
    }]}
    with pytest.raises(ValidationError) as rejected:
        LessonPlan.model_validate(payload)
    metadata = build_rejection_metadata(
        run_id="bounded", call_number=1, schema_version="d8.1-v1", stage="schema",
        error_code="INVALID_MODEL_OUTPUT", schema=LessonPlan, payload=payload,
        usage=TokenUsage(input_tokens=None, output_tokens=None), error=rejected.value,
    )
    assert set(metadata["field_paths"]) == {"steps.*.step_id", "<unknown>"}
    assert secret not in json.dumps(metadata)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["parse", "schema", "semantic"])
async def test_rejected_outputs_create_safe_stage_specific_audit(tmp_path, monkeypatch, stage):
    from eduflow.api.model_client import InvalidModelResponseError
    secret = "PRIVATE_OUTPUT_MUST_NOT_BE_PERSISTED"
    calls = 0
    async def provider(client, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            content = json.dumps({"plan_id": "p", "revision": 1, "steps": [
                {"step_id": "s1", "description": "Prepare", "expected_output": "Draft", "dependencies": []}]})
        elif stage == "parse":
            content = "invalid JSON " + secret
        else:
            body = {"step_id": "wrong-id" if stage == "semantic" else "s1", "plan_revision": 1,
                    "status": "succeeded", "content": secret, "evidence_refs": [], "issues": [], "failure_code": None}
            if stage == "schema":
                body[secret] = {secret: secret}
            content = json.dumps(body)
        return {"message": {"role": "assistant", "content": content}}, TokenUsage(input_tokens=5, output_tokens=2)
    monkeypatch.setenv("EDUFLOW_MODEL", "fixture-model")
    monkeypatch.setattr(runtime, "request_model_turn", provider)
    db = tmp_path / "rejected.db"
    with pytest.raises(InvalidModelResponseError):
        await run_lesson(request("original_preparation"), db_path=db, run_id="rejected", evidence_authority=authority())
    run = get_worker_run(db, "rejected")
    events = [e["payload"] for e in run["events"] if e["kind"] == "MODEL_OUTPUT_REJECTED"]
    assert len(events) == 1 and events[0]["stage"] == stage
    assert events[0]["call_number"] == 2 and events[0]["schema_version"]
    assert events[0]["usage"] == {"input_tokens": 5, "output_tokens": 2}
    assert secret not in json.dumps(run)
    assert run["termination_reason"] == "INVALID_MODEL_OUTPUT"
