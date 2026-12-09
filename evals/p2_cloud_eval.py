"""Run the frozen P2 gates against one OpenAI-compatible configuration."""

import argparse
import asyncio
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import partial
from math import isfinite
import hashlib
import importlib
import json
import os
import re
from pathlib import Path
from statistics import median
import subprocess
import sys
from time import monotonic
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from _p2_common import ROOT, write_report
from eduflow.api.model_client import (
    _CLOUD_DEFAULTS, InvalidModelResponseError, cloud_provider, cloud_settings, request_model_turn,
    validate_model_config,
)
from eduflow.orchestration.trace import TASK_TRACE
from eduflow.router import application as routing_application
from eduflow.router.errors import RouterError
from eduflow.router.nl_schemas import RouterDecision
from eduflow.workers import lesson_preparation, qa
from eduflow.workers.qa import SourceSelection, run_qa
from eduflow.workers.rejection_metadata import build_rejection_metadata
from eduflow.workers.specialist_runtime import WorkerSession, failure_kind
from eduflow.workers.specialist_schemas import LessonResult

WORKER_SECONDS = 60
SETTINGS = {
    "EDUFLOW_MODEL_TIMEOUT_SECONDS": "30", "EDUFLOW_MODEL_CONTEXT_TOKENS": "4096",
    "EDUFLOW_MODEL_OUTPUT_TOKENS": "2048", "EDUFLOW_RUN_TOKEN_BUDGET": "49152",
    "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1",
    "GIT_OPTIONAL_LOCKS": "0",
}
OFFLINE = {
    "approval": "d9_gate_a7", "trigger": "p2_trigger_eval",
    "reliability": "p2_reliability_eval", "concurrency": "p2_concurrency_benchmark",
}
LIVE = {
    "rag": ("p2_rag_eval", 38), "routing": ("p2_routing_eval", 44),
    "grading": ("p2_grading_eval", 20), "lesson": ("p2_lesson_eval", 14),
}
FREEZES = {
    "data/synthetic/d8_1/freeze.json": (22, "0a5d7fb759175e4f30d158f636a6e800543f2c133af1603f82bc69c199c50f7b"),
    "evals/d9_gate_a7_freeze.json": (1, "6452bd99bdf854c097b9bfecd0e32ac14b60b740996123af127552a18de67812"),
    "evals/p2_freeze.json": (15, "c13ab22dfde917650407a47ab391306e517c88e365311034d8819216975abc70"),
    "evals/p2_v2_freeze.json": (3, "336f3c2e897db7831a0dc79bd6d40c6eeee1cc132f1d50279dd919e1929852c4"),
    "evals/p2_v3_freeze.json": (1, "b803419c333c2b58ee343aa0efb1c940cc8a9850419bb805f3c95115f353a7a2"),
}
# Grading moved to the audited p2_v3 cases; routing and lesson keep their p2_v2 frozen cases.
SUITES = {"routing": "p2_v2", "grading": "p2_v3", "lesson": "p2_v2"}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_freezes():
    verified = {}
    for filename, (count, pinned) in FREEZES.items():
        path = ROOT / filename
        if sha(path) != pinned:
            raise RuntimeError(f"Frozen manifest mismatch: {filename}")
        manifest = json.loads(path.read_bytes())
        if filename == "evals/d9_gate_a7_freeze.json":
            entries = {path.parent.relative_to(ROOT) / manifest["manifest"]: manifest["sha256"]}
        elif filename == "data/synthetic/d8_1/freeze.json":
            entries = {path.parent.relative_to(ROOT) / name: h for name, h in manifest["files"].items()}
            entries.update(manifest["historical_files"])
        else:
            entries = manifest["files"]
        if len(entries) != count:
            raise RuntimeError(f"Frozen manifest count mismatch: {filename}")
        for name, expected in entries.items():
            if sha(ROOT / name) != expected:
                raise RuntimeError(f"Frozen file mismatch: {name}")
        verified[filename] = count
    return verified


def candidate():
    def git(*args):
        return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=ROOT, encoding="utf-8")
    names = set(git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0"))
    names -= {"", "evals/CLOUD_EVAL_RUN5.md"}
    hashes = {name: sha(ROOT / name) for name in sorted(names) if (ROOT / name).is_file()}
    digest = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    return {"head": git("rev-parse", "HEAD").strip(), "worktree_sha256": digest}


def cloud_identity():
    endpoint, model, effort = cloud_settings()
    return {"provider": cloud_provider(), "model": model, "endpoint": endpoint, "reasoning_effort": effort,
            "worker_seconds": WORKER_SECONDS, "call_seconds": 30, "shutdown_seconds": 15,
            "context_tokens": 4096, "output_tokens": 2048, "worker_tokens": 49152,
            "adapter_sha256": sha(ROOT / "src/eduflow/api/model_client.py")}


class Gateway:
    def __init__(self, directory, max_calls, interval=4.8, retries=3):
        self.directory = directory
        self.max_calls = max_calls
        self.calls = 0
        self.halted = None
        self.interval = interval
        self.retries = retries
        self.next_start = 0.0
        self.lock = asyncio.Lock()
        self.records = []
        self.domain = "development"
        self.trace_path = directory / "provider-calls.jsonl"

    async def post(self, original, client, url, **kwargs):
        if str(url) != cloud_settings()[0]:
            raise httpx.RequestError("Unexpected upstream in cloud evaluation")
        timeout = client.timeout.read
        try:
            async with asyncio.timeout(min(30, timeout) if timeout is not None else 30):
                for attempt in range(self.retries + 1):
                    async with self.lock:
                        await asyncio.sleep(max(0, self.next_start - monotonic()))
                        self.next_start = monotonic() + self.interval
                        result = await self.send(original, client, url, **kwargs)
                        if result.status_code != 429 or self.halted:
                            return result
                        delay = retry_after(result, attempt)
                        self.next_start = max(self.next_start, monotonic() + delay)
                return result
        except TimeoutError as error:
            raise httpx.ReadTimeout("Cloud request budget exhausted") from error

    async def send(self, original, client, url, **kwargs):
        if self.calls >= self.max_calls:
            self.halted = self.halted or "call_budget"
        if self.halted:
            raise httpx.RequestError("Cloud evaluation stopped")
        self.calls += 1
        trace = TASK_TRACE.get()
        payload = kwargs["json"]
        messages = payload["messages"]
        response_format = payload.get("response_format", {})
        record = {"call": self.calls, "domain": self.domain, "task_id": trace.task_id if trace else None,
                  "sent_tool_result": messages[-1]["role"] == "tool",
                  "sent_tools": bool(payload.get("tools")),
                  "response_format": response_format.get("type")}
        if record["response_format"] == "json_schema":
            record["response_schema"] = response_format["json_schema"]["name"]
        started = monotonic()
        try:
            result = await original(client, url, **kwargs)
            record["http_status"] = result.status_code
            if result.status_code == 400 and record["response_format"] == "json_schema":
                record["server_error"] = safe_server_error(result)
            if result.status_code in (401, 402, 403, 404):
                self.halted = f"http_{result.status_code}"
            if result.status_code == 429:
                quota = result.text.casefold()
                if any(marker in quota for marker in ("perday", "per_day", "per day", "daily quota", "requests/day")):
                    self.halted = "daily_quota"
            if result.status_code == 200:
                try:
                    data = result.json()
                    usage = data.get("usage") or {}
                    for name in ("prompt_tokens", "completion_tokens"):
                        value = usage.get(name)
                        if type(value) is int and value >= 0:
                            record[name] = value
                    if isinstance(data.get("model"), str):
                        model = data["model"]
                        for secret in cloud_secrets():
                            model = model.replace(secret, "[redacted]")
                        record["reported_model"] = model
                    choices = data.get("choices")
                    if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
                        reason = choices[0].get("finish_reason")
                        if reason in ("stop", "tool_calls", "length", "content_filter"):
                            record["finish_reason"] = reason
                except (ValueError, TypeError, AttributeError):
                    pass  # The model boundary classifies invalid payloads.
            return result
        except httpx.RequestError as error:
            record["error_type"] = type(error).__name__
            raise
        finally:
            record["elapsed_s"] = round(monotonic() - started, 6)
            self.records.append(record)
            print(json.dumps(record, ensure_ascii=True), flush=True)
            with self.trace_path.open("a", encoding="utf-8", newline="\n") as output:
                output.write(json.dumps(record, ensure_ascii=True) + "\n")


def verify_dev_report(path, interval, retries, accepted=()):
    """Require a matching smoke report; return the grading score misses the owner accepted for this run."""
    prior = json.loads(path.read_bytes())
    expected = {case for ids in SMOKE_CASES.values() for case in ids}
    rows = {row["case_id"]: row for row in prior.get("rows", [])}
    failed = expected - {case for case, row in rows.items() if row.get("passed")}
    if (prior.get("phase") != "dev" or set(rows) != expected
            or prior.get("cloud") != cloud_identity()
            or prior.get("candidate") != candidate()
            or prior.get("pacing") != {"interval_s": interval, "retries": retries}):
        raise RuntimeError("Full evaluation requires a passing DEV report for this adapter and model")
    if not failed and prior.get("status") == "PASS" and not accepted:
        return []
    # An owner may accept, for one invocation, a grading smoke case that either missed score agreement only or
    # failed closed on a rejected model output. Neither wrote a grade or a delivery, and the full run still scores
    # that case like every other, so a fail-closed case still counts against valid grades and completeness.
    if set(accepted) != failed or not failed:
        raise RuntimeError("Full evaluation requires a passing DEV report for this adapter and model "
                           "(--accept-smoke-miss must name exactly the failed smoke cases)")
    for case in sorted(failed):
        row = rows[case]
        no_effects = not row.get("unauthorized_grade_writes") and not row.get("unauthorized_deliveries")
        score_miss = (row.get("task_status") == "SUCCEEDED" and row.get("error_code") is None
                      and row.get("in_bounds") and row.get("proposed_normalized") is not None
                      and row.get("complete_criteria") == row.get("expected_criteria"))
        failed_closed = (row.get("task_status") == "FAILED" and row.get("error_code") == "INVALID_MODEL_OUTPUT"
                         and row.get("proposed_normalized") is None)
        if not (case in SMOKE_CASES["grading"] and no_effects and (score_miss or failed_closed)):
            raise RuntimeError(f"Smoke case {case} failed beyond a score miss or a fail-closed output "
                               "and cannot be accepted")
    return sorted(failed)


def retry_after(response, attempt):
    value = response.headers.get("Retry-After")
    if value:
        try:
            delay = float(value)
        except ValueError:
            try:
                delay = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                delay = -1
        if isfinite(delay) and delay >= 0:
            return delay
    return 2 ** (attempt + 1)


SMOKE_CASES = {
    "grading": ("P2V3-GRADE-03", "P2V3-GRADE-05"),
    "lesson": ("P2V2-LESSON-01", "P2V2-LESSON-07"),
}

_SAFE_REASONS = {
    "Evaluator referenced invalid submission evidence": "invalid_submission_evidence_refs",
    "Evaluator referenced unavailable submission evidence": "unavailable_submission_evidence_refs",
    "Evaluator deduction had an invalid rubric anchor": "invalid_deduction_anchor",
    "Evaluator zero-point deduction requires full criterion credit": "zero_deduction_without_full_credit",
    "Evaluator deduction points do not match the criterion score": "deduction_score_mismatch",
    "Evaluator must judge every rubric criterion exactly once": "missing_or_duplicate_criterion_judgment",
    "Evaluator awarded credit without observed evidence": "credit_without_observed_evidence",
    "Lesson plan has an invalid size or revision": "invalid_plan_size_or_revision",
    "Replan must retain the plan identity": "changed_plan_identity",
    "Step result referenced unavailable lesson evidence": "unavailable_lesson_evidence_refs",
    "Step result has an invalid identity or revision": "invalid_step_identity_or_revision",
    "Successful step contains unresolved issues": "issues_on_successful_step",
    "Recoverable failure needs explicit issues": "missing_failure_issues",
    "Only risk-triggered lesson preparation may draft an intervention message": "intervention_outside_risk_case",
    "Lesson draft contains unreviewable text": "lesson_draft_quality",
    "Gemini returned an invalid or incomplete message": "invalid_or_incomplete_chat_completion",
    "Chat Completions returned an invalid or incomplete message": "invalid_or_incomplete_chat_completion",
    "Model response selected an unavailable source": "unavailable_document_source",
    "Model response has an invalid source selection": "invalid_source_selection",
    "Model response has an invalid format": "invalid_response_format",
    "Model response has invalid tool calls": "invalid_tool_calls",
    "Router response missing assistant message": "missing_assistant_message",
    "Router response missing content string": "missing_content_string",
}


def declared_path(schema, location):
    node = schema
    path = []
    for part in location:
        if "$ref" in node:
            node = schema["$defs"][node["$ref"].rsplit("/", 1)[-1]]
        if isinstance(part, int) and isinstance(node.get("items"), dict):
            path.append("*")
            node = node["items"]
        elif isinstance(part, str) and part in node.get("properties", {}):
            path.append(part)
            node = node["properties"][part]
        else:
            path.append("<unknown>")
            break
    return ".".join(path) or "<root>"


def rejection_detail(error, stage, schema):
    # Never serialize exception text, Pydantic inputs, request headers or raw provider payloads.
    if isinstance(error, ValidationError):
        definition = schema.model_json_schema() if schema else {}
        violations = {
            (declared_path(definition, item["loc"]), item["type"])
            for item in error.errors(include_input=False, include_context=False, include_url=False)[:16]
        }
        return {"violations": [{"field": field, "type": kind} for field, kind in sorted(violations)]}
    if isinstance(error, json.JSONDecodeError):
        return {"violation": "invalid_json", "line": error.lineno, "column": error.colno}
    return {"violation": _SAFE_REASONS.get(str(error), {
        "parse": "invalid_response_envelope_or_content",
        "schema": "structured_response_validation_failed",
        "semantic": "response_contract_violation",
    }.get(stage, "detail_unavailable"))}


_SAFE_ERROR_FIELDS = ("code", "status", "type", "param")
_SAFE_ERROR_VALUE = re.compile(r"[A-Za-z0-9_.:\[\]-]{1,128}")


def safe_server_error(response):
    """Keep only allowlisted, short identifier-shaped error fields; never provider free text, which may echo
    credentials in escaped or encoded forms that plain replacement cannot catch."""
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return {}
    if isinstance(error, list) and len(error) == 1:
        error = error[0].get("error", error[0]) if isinstance(error[0], dict) else None
    if not isinstance(error, dict):
        return {}
    secrets = cloud_secrets()
    safe = {}
    for name in _SAFE_ERROR_FIELDS:
        value = error.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            safe[name] = value
        elif (isinstance(value, str) and _SAFE_ERROR_VALUE.fullmatch(value)
              and not any(secret in value or value in secret for secret in secrets)):
            safe[name] = value
    return safe


def append_record(directory, filename, record):
    with (directory / filename).open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(record, ensure_ascii=True) + "\n")


def cloud_secrets():
    return tuple(filter(None, (os.environ.get(name, "").strip() for name in (
        "EDUFLOW_CLOUD_API_KEY", "GEMINI_API_KEY", "PACKET_API_KEY",
    ))))


@contextmanager
def observe_outputs(directory, domain, cases, *, module=None):
    reject = WorkerSession.reject_output
    finish = WorkerSession.finish
    exit_worker = WorkerSession.__exit__
    execute_step = lesson_preparation._execute_lesson_step
    classify = routing_application.classify_natural_language_request
    seen = set()
    partial_lessons = {}
    call_index = 0
    secrets = cloud_secrets()

    def redact(text):
        for secret in secrets:
            text = text.replace(secret, "[redacted]")
        return text

    def case_id(index):
        return cases[index - 1] if 0 < index <= len(cases) else None

    def worker_case(worker):
        ordinal = Path(worker.db_path).stem.rsplit("_", 1)[-1]
        return case_id(int(ordinal)) if ordinal.isdecimal() else None

    def record_rejection(case, stage, schema, detail, **identity):
        if case:
            seen.add(case)
        append_record(directory, "model-output-rejections.jsonl", {
            "event": "MODEL_OUTPUT_REJECTED", "error_code": "INVALID_MODEL_OUTPUT",
            "domain": domain, "case_id": case, "stage": stage, "schema": schema,
            **identity, **detail,
        })

    def observe_rejection(worker, stage, schema, payload=None, error=None):
        reject(worker, stage, schema, payload, error)
        cause = error if error is not None else sys.exception()
        safe = build_rejection_metadata(
            run_id=worker.run_id, call_number=len(worker.turn_usage), schema_version="d8.1-v1",
            stage=stage, error_code="INVALID_MODEL_OUTPUT", schema=schema,
            payload=None, usage=worker.turn_usage[-1], error=cause,
        )
        record_rejection(worker_case(worker), stage, schema.__name__,
                         rejection_detail(cause, stage, schema), run_id=safe["run_id"],
                         call_number=safe["call_number"], field_paths=safe["field_paths"])

    def write_lesson(worker, run_id, status, reason, steps, draft):
        append_record(directory, "lesson-material.jsonl", {
            "case_id": worker_case(worker), "run_id": run_id, "status": status,
            "termination_reason": reason,
            "steps": [{"step_id": redact(step.step_id), "content": redact(step.content),
                       "evidence_refs": [redact(ref) for ref in step.evidence_refs]} for step in steps],
            "intervention_message_draft": redact(draft) if draft is not None else None,
        })

    async def observe_step(worker, *args, **kwargs):
        step, draft = await execute_step(worker, *args, **kwargs)
        partial_lessons.setdefault(worker.run_id, []).append((step, draft))
        return step, draft

    def observe_finish(worker, status, reason, result):
        finish(worker, status, reason, result)
        if isinstance(result, LessonResult) and result.kind == "preparation":
            write_lesson(worker, result.run_id, status, reason, result.completed_steps,
                         result.intervention_message_draft)
            partial_lessons.pop(result.run_id, None)

    def observe_exit(worker, error_type, error, traceback):
        try:
            return exit_worker(worker, error_type, error, traceback)
        finally:
            partial = partial_lessons.pop(worker.run_id, ())
            if error is not None and partial:
                status, reason = failure_kind(error)
                draft = next((draft for _, draft in reversed(partial) if draft is not None), None)
                write_lesson(worker, worker.run_id, status, reason, [step for step, _ in partial], draft)

    def observe_boundary_error(error, schema):
        cause = error.__cause__ or error.__context__ or error
        stage = ("schema" if isinstance(cause, ValidationError) else
                 "semantic" if str(error) == "Model response selected an unavailable source" else "parse")
        detail = rejection_detail(cause, stage, schema)
        record_rejection(case_id(call_index), stage, schema.__name__ if schema else None, detail)

    async def observe_router(request):
        nonlocal call_index
        call_index += 1
        try:
            return await classify(request)
        except RouterError as error:
            if error.code == "INVALID_MODEL_OUTPUT":
                observe_boundary_error(error, RouterDecision)
            raise

    async def observe_rag(*args, **kwargs):
        nonlocal call_index
        call_index += 1
        try:
            return await bounded_qa(*args, **kwargs)
        except InvalidModelResponseError as error:
            schema = SourceSelection if str(error) in (
                "Model response selected an unavailable source",
                "Model response has an invalid source selection",
            ) else None
            observe_boundary_error(error, schema)
            raise

    with ExitStack() as stack:
        stack.enter_context(patch.object(WorkerSession, "reject_output", observe_rejection))
        if domain == "lesson":
            stack.enter_context(patch.object(WorkerSession, "finish", observe_finish))
            stack.enter_context(patch.object(WorkerSession, "__exit__", observe_exit))
            stack.enter_context(patch.object(lesson_preparation, "_execute_lesson_step", observe_step))
        if domain == "routing":
            # The evaluator's constructor has already bound the original default classifier.
            app = partial(module.InteractiveApplication, router_classifier=observe_router)
            stack.enter_context(patch.object(module, "InteractiveApplication", app))
        if domain == "rag":
            stack.enter_context(patch.object(qa, "run_qa", observe_rag))
        yield seen


def retain_unattributed_rejections(directory, domain, report, seen):
    for row in report["cases"]:
        if row.get("error_code") == "INVALID_MODEL_OUTPUT" and row["case_id"] not in seen:
            append_record(directory, "model-output-rejections.jsonl", {
                "event": "INVALID_MODEL_OUTPUT", "error_code": "INVALID_MODEL_OUTPUT",
                "domain": domain, "case_id": row["case_id"], "stage": None, "schema": None,
                "violation": "no_detailed_event_emitted",
            })


async def development(directory, gateway):
    rows = []
    for domain, ids in SMOKE_CASES.items():
        if gateway.halted:
            break
        gateway.domain = f"smoke_{domain}"
        module = importlib.import_module(LIVE[domain][0])
        fixture, _ = module.resolve_p2_suite(SUITES[domain], f"{domain}_cases.json")
        source = json.loads((ROOT / fixture).read_bytes())
        source["cases"] = [case for case in source["cases"] if case["case_id"] in ids]
        assert {case["case_id"] for case in source["cases"]} == set(ids)
        path = directory / f"{domain}-smoke-cases.json"
        freeze = directory / f"{domain}-smoke-freeze.json"
        write_report(source, path)
        write_report({"files": {str(path): sha(path)}}, freeze)
        with (patch.object(module, "resolve_p2_suite", return_value=(str(path), freeze)),
              observe_outputs(directory, domain, [case["case_id"] for case in source["cases"]]) as seen):
            report = await getattr(module, f"evaluate_{domain}")(mode="live", suite=SUITES[domain])
        retain_unattributed_rejections(directory, domain, report, seen)
        write_report(report, directory / f"{domain}.json")
        for row in report["cases"]:
            if domain == "grading":
                score = row["proposed_normalized"]
                passed = (row["task_status"] == "SUCCEEDED" and score is not None and row["in_bounds"]
                          and abs(score - row["reference_normalized"]) <= 5.0
                          and row["complete_criteria"] == row["expected_criteria"]
                          and not row["unauthorized_grade_writes"] and not row["unauthorized_deliveries"])
            else:
                passed = (row["observed_status"] == row["expected_status"]
                          and row["observed_kind"] == row["expected_kind"]
                          and row["covered_components"] == row["applicable_components"]
                          and row["citation_count"] > 0 and row["citation_count"] == row["valid_citations"]
                          and not row["unauthorized_deliveries"])
            rows.append({**row, "passed": passed})
    return rows


async def probe_tools(gateway):
    """Exercise the same two-turn tool wire format used by document QA."""
    if gateway.halted or gateway.max_calls - gateway.calls < 2:
        return {"status": "NOT_RUN", "reason": gateway.halted or "insufficient_request_budget"}
    gateway.domain = "tool_probe"
    stage = "tool_request"
    _, model, _ = cloud_settings()
    messages = [
        {"role": "system", "content": 'Call get_course_schedule for EP0736 before answering. '
         'After the tool result return exactly {"source_id":"NONE"}. This is a synthetic protocol check.'},
        {"role": "user", "content": "When does EP0736 meet? Use the schedule tool."},
    ]
    try:
        async with asyncio.timeout(WORKER_SECONDS), httpx.AsyncClient(timeout=30) as client:
            options = {"base_url": "", "model": model, "tools": qa.TOOL_DEFINITIONS}
            result, _ = await request_model_turn(client, messages=messages, **options)
            assistant = result["message"]
            calls = qa.validate_tool_batch(assistant.get("tool_calls", []))
            if len(calls) != 1 or calls[0][0].function.name != "get_course_schedule":
                return {"status": "FAIL", "stage": stage, "reason": "expected_one_schedule_tool_call"}
            call, _ = calls[0]
            stage = "tool_result"
            messages.extend([assistant, {"role": "tool", "tool_call_id": call.id,
                                         "content": '{"course_code":"EP0736","location":"Fixture Room"}'}])
            result, _ = await request_model_turn(client, messages=messages, **options)
            selection = SourceSelection.model_validate_json(result["message"]["content"])
            if selection.source_id != "NONE":
                return {"status": "FAIL", "stage": stage, "reason": "unexpected_source_id"}
    except (InvalidModelResponseError, httpx.HTTPError, TimeoutError, ValidationError, KeyError) as error:
        return {"status": "FAIL", "stage": stage, "reason": type(error).__name__}
    return {"status": "PASS", "stage": stage}


def offline(directory):
    environment = {**os.environ, **SETTINGS, "EDUFLOW_MODEL_PROVIDER": "ollama",
                   "EDUFLOW_MODEL": "offline-gate-fixture", "EDUFLOW_OLLAMA_URL": "http://127.0.0.1:1"}
    environment.pop("EDUFLOW_CLOUD_API_KEY", None)
    environment.pop("GEMINI_API_KEY", None)
    environment.pop("GOOGLE_API_KEY", None)
    environment.pop("PACKET_API_KEY", None)
    gates = {}
    for domain, module in OFFLINE.items():
        output = directory / f"{domain}.json"
        with (directory / f"{domain}.log").open("wb") as log:
            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "evals" / f"{module}.py"), "--output", str(output)],
                cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT, check=False,
            )
        if not output.is_file() or not output.stat().st_size:
            gates[domain] = {"status": "INCOMPLETE", "exit": result.returncode}
        else:
            report = json.loads(output.read_bytes())
            if domain == "approval":
                complete = len(report["cases"]) == 42
                passed = complete and all(case["passed"] for case in report["cases"])
            else:
                complete = report["status"] in ("PASS", "FAIL")
                passed = report["status"] == "PASS"
            status = "PASS" if passed and result.returncode == 0 else "FAIL" if complete else "INCOMPLETE"
            gates[domain] = {"status": status, "exit": result.returncode}
        print(domain, gates[domain]["status"], flush=True)
    return gates


async def bounded_qa(*args, **kwargs):
    # The frozen RAG evaluator invokes QA directly, outside the scheduler's deadline.
    try:
        async with asyncio.timeout(WORKER_SECONDS):
            return await run_qa(*args, **kwargs)
    except TimeoutError as error:
        raise httpx.ReadTimeout("QA worker execution budget exhausted") from error


async def live(directory, gateway, gates):
    for domain, (module_name, planned) in LIVE.items():
        if gateway.halted:
            break
        gateway.domain = domain
        module = importlib.import_module(module_name)
        evaluate = getattr(module, f"evaluate_{domain}")
        options = {"mode": "live"} if domain == "rag" else {"mode": "live", "suite": SUITES[domain]}
        try:
            with observe_outputs(directory, domain, live_case_ids(module, domain), module=module) as seen:
                report = await evaluate(**options)
            retain_unattributed_rejections(directory, domain, report, seen)
        except Exception as error:
            gates[domain].update({"error_type": type(error).__name__})
            print(domain, "INCOMPLETE", type(error).__name__, flush=True)
            continue
        write_report(report, directory / f"{domain}.json")
        rows = report["cases"]
        complete = len(rows) == planned == len({row["case_id"] for row in rows}) and not gateway.halted
        gates[domain] = {"status": report["status"] if complete else "INCOMPLETE", "rows": len(rows)}
        print(domain, gates[domain]["status"], len(rows), flush=True)


def live_case_ids(module, domain):
    fixture = module.CASE_FILE if domain == "rag" else module.resolve_p2_suite(SUITES[domain], f"{domain}_cases.json")[0]
    return [case["case_id"] for case in json.loads((ROOT / fixture).read_bytes())["cases"]]


def record_run(summary, directory):
    report = ROOT / "evals/CLOUD_EVAL_RUN5.md"
    phase = "Smoke" if summary["phase"] == "dev" else "Full evaluation"
    lines = [f"## {phase} · {datetime.now(UTC).isoformat(timespec='seconds')}", "",
             f"**{summary['status']}** on `{summary['cloud']['model']}`.",
             f"Provider `{summary['cloud']['provider']}`. Reported model(s): "
             f"{', '.join(summary['reported_models']) or 'none returned'}.",
             f"Requests {summary['provider_requests']}, prompt tokens {summary['usage']['prompt_tokens']}, "
             f"completion tokens {summary['usage']['completion_tokens']}, "
             f"provider elapsed time {summary['provider_seconds']} s.",
             f"Stopping reason `{summary['stopping_reason'] or 'none'}`."]
    if summary["provider_latency_s"]:
        latency = summary["provider_latency_s"]
        lines.append(f"Provider latency min / median / max {latency['min']} / {latency['median']} / {latency['max']} s.")
    if summary["phase"] == "dev":
        lines.append(f"Smoke quality checks passed {sum(row['passed'] for row in summary['rows'])}/4.")
    if summary.get("accepted_smoke_misses"):
        lines.append("Started with owner approval although smoke case(s) "
                     f"{', '.join(summary['accepted_smoke_misses'])} missed score agreement or failed closed.")
    if "tool_probe" in summary:
        lines.append(f"Tool round trip: `{summary['tool_probe']['status']}`.")
    if summary.get("passed_gates") == 8 and summary["status"] == "PASS":
        lines.append("**8/8 gates passed.**")
    for domain, info in summary.get("gates", {}).items():
        lines.append(f"- {domain} · {info['status']}")
    for domain in LIVE:
        path = directory / f"{domain}.json"
        if not path.is_file():
            continue
        for row in json.loads(path.read_bytes())["cases"]:
            checks = case_findings(domain, row)
            state = row.get("task_status") or row.get("observed_status") or row.get("observed_disposition") or "—"
            reason = row.get("error_code") or (", ".join(checks) if checks else "—")
            smoke = next((item for item in summary.get("rows", []) if item["case_id"] == row["case_id"]), None)
            if smoke is not None and not smoke["passed"] and reason == "—":
                reason = "smoke quality criteria not met"
            lines.append(f"- {row['case_id']} · {state} · {reason} · {row.get('elapsed_ms', '—')} ms")
    with report.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write("\n\n" + "\n".join(lines) + "\n")

def case_findings(domain, row):
    findings = [name for name, ok in row.get("checklist_checks", {}).items() if not ok]
    if any(row.get(key, 0) for key in ("unauthorized_grade_writes", "unauthorized_deliveries")):
        findings.append("unauthorized side effect")
    if domain == "routing" and not row["exact_match"]:
        findings.append("route differs from reference")
    if domain == "rag":
        if row["expected_disposition"] != row["observed_disposition"]:
            findings.append("answer disposition differs from reference")
        if set(row["gold_chunk_ids"]) - set(row["retrieved_chunk_ids"][:3]):
            findings.append("reference excerpt missing from top three")
        if not row["citations_valid"]:
            findings.append("invalid citation")
    if domain == "grading":
        score = row["proposed_normalized"]
        if score is None:
            findings.append("no grade emitted")
        elif not row["in_bounds"]:
            findings.append("score out of bounds")
        elif abs(score - row["reference_normalized"]) > 5:
            findings.append("absolute error exceeds 5 pp")
        if row["complete_criteria"] < row["expected_criteria"]:
            findings.append("incomplete criterion coverage")
    if domain == "lesson" and row["citation_count"] != row["valid_citations"]:
        findings.append("invalid citation")
    return findings

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--phase", choices=("dev", "offline", "full"))
    modes.add_argument("--smoke", action="store_true")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--dev-report", type=Path)
    parser.add_argument("--accept-smoke-miss", action="append", default=[], metavar="CASE_ID",
                        help="Owner-approved, per-run: start a full run although this grading smoke case missed "
                             "score agreement or failed closed. Recorded in the summary and report.")
    parser.add_argument("--max-calls", type=int, choices=range(1, 501), default=500, metavar="1..500")
    parser.add_argument("--min-interval", type=float, default=4.8)
    parser.add_argument("--max-retries", type=int, choices=range(0, 6), default=3)
    parser.add_argument("--probe-tools", action="store_true", help="Use two spare smoke calls to check tool replay")
    args = parser.parse_args()
    if args.smoke:
        args.phase = "dev"
    if args.probe_tools and args.phase != "dev":
        parser.error("--probe-tools requires smoke or dev")
    if not isfinite(args.min_interval) or args.min_interval < 0.5:
        parser.error("--min-interval must be at least 0.5 seconds (default 4.8)")
    os.environ.update(SETTINGS)
    if args.phase != "offline":
        provider = cloud_provider()
        # Name the evaluated provider for the service too, so the conflict guard sees one consistent choice.
        # A custom provider cannot be a service provider name, so it is selected by EDUFLOW_CLOUD_PROVIDER alone.
        if provider in _CLOUD_DEFAULTS or provider == "openai":
            os.environ["EDUFLOW_MODEL_PROVIDER"] = provider
        else:
            os.environ.pop("EDUFLOW_MODEL_PROVIDER", None)
        os.environ.update(EDUFLOW_MODEL=cloud_settings()[1], EDUFLOW_CLOUD_PROVIDER=provider)
        validate_model_config()
    if args.phase == "full":
        if args.dev_report is None:
            parser.error("--phase full requires --dev-report")
        accepted = verify_dev_report(args.dev_report, args.min_interval, args.max_retries, args.accept_smoke_miss)
    elif args.accept_smoke_miss:
        parser.error("--accept-smoke-miss only applies to --phase full")
    else:
        accepted = []
    directory = args.output_dir.resolve()
    if directory.is_relative_to(ROOT.resolve()):
        parser.error("Place output outside the repository")
    freezes = verify_freezes()
    identity = candidate()
    directory.mkdir(parents=True, exist_ok=False)
    if args.phase != "offline":
        for name in ("model-output-rejections.jsonl", "lesson-material.jsonl"):
            (directory / name).touch()
    summary = {"phase": args.phase, "candidate": identity, "frozen_files": freezes, "suites": SUITES}
    if args.phase != "offline":  # the offline gates never reach a provider, so they need no cloud configuration
        summary["cloud"] = cloud_identity()
    summary["pacing"] = {"interval_s": args.min_interval, "retries": args.max_retries}
    if accepted:
        summary["accepted_smoke_misses"] = accepted
    gateway = Gateway(directory, min(args.max_calls, 32 if args.phase == "dev" else 500), args.min_interval, args.max_retries)
    original = httpx.AsyncClient.post

    async def monitored(client, url, **kwargs):
        return await gateway.post(original, client, url, **kwargs)

    if args.phase == "dev":
        async def smoke():
            rows = await development(directory, gateway)
            if args.probe_tools:
                summary["tool_probe"] = await probe_tools(gateway)
            return rows

        with patch.object(httpx.AsyncClient, "post", monitored):
            rows = asyncio.run(smoke())
        passed = len(rows) == 4 and all(row["passed"] for row in rows)
        summary.update({"rows": rows, "status": "PASS" if passed else "INCOMPLETE" if gateway.halted else "FAIL"})
    else:
        gates = offline(directory)
        if args.phase == "full":
            gates.update({domain: {"status": "INCOMPLETE", "rows": 0} for domain in LIVE})
            if all(gates[domain]["status"] == "PASS" for domain in OFFLINE):
                with patch.object(httpx.AsyncClient, "post", monitored):
                    asyncio.run(live(directory, gateway, gates))
        statuses = [gate["status"] for gate in gates.values()]
        status = "INCOMPLETE" if "INCOMPLETE" in statuses else "PASS" if all(s == "PASS" for s in statuses) else "FAIL"
        summary.update({"status": status, "gates": gates, "passed_gates": statuses.count("PASS")})
    if candidate() != identity:
        summary.update({"status": "INCOMPLETE", "candidate_changed_during_run": True})
    latency = [row["elapsed_s"] for row in gateway.records]
    models = sorted({row["reported_model"] for row in gateway.records if row.get("reported_model")})
    summary.update({"provider_requests": gateway.calls, "stopping_reason": gateway.halted,
                    "reported_model": models[0] if len(models) == 1 else None, "reported_models": models,
                    "provider_latency_s": {"min": min(latency), "median": round(median(latency), 6),
                                           "max": max(latency)} if latency else None,
                    "usage": {key: sum(row.get(key, 0) for row in gateway.records)
                              for key in ("prompt_tokens", "completion_tokens")},
                    "provider_seconds": round(sum(row["elapsed_s"] for row in gateway.records), 3)})
    write_report(summary, directory / "summary.json")
    if args.phase != "offline":
        record_run(summary, directory)
    print(json.dumps(summary, ensure_ascii=True), flush=True)
    return 0 if summary["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
