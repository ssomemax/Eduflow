"""Run the frozen P2 gates against one explicit Gemini configuration."""

import argparse
import asyncio
from datetime import UTC, datetime
import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic
from unittest.mock import patch

import httpx

from _p2_common import ROOT, write_report
from eduflow.api.model_client import GEMINI_CHAT_URL, validate_model_config
from eduflow.orchestration.trace import TASK_TRACE
from eduflow.router.nl_router import classify_natural_language_request
from eduflow.router.nl_schemas import TaskRequest
from eduflow.storage.sqlite_store import initialize_database
from eduflow.workers.grading import run_grading
from eduflow.workers.lesson_preparation import run_lesson
from eduflow.workers.qa import run_qa
from eduflow.workers.specialist_schemas import GradingRequest, LessonRequest

MODEL = "gemini-3.8-flash"
WORKER_SECONDS = 60
SETTINGS = {
    "EDUFLOW_MODEL_PROVIDER": "gemini", "EDUFLOW_MODEL": MODEL,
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
}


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
    return {"provider": "gemini", "model": MODEL, "endpoint": GEMINI_CHAT_URL, "reasoning_effort": "low",
            "worker_seconds": WORKER_SECONDS, "call_seconds": 30, "shutdown_seconds": 15,
            "context_tokens": 4096, "output_tokens": 2048, "worker_tokens": 49152,
            "adapter_sha256": sha(ROOT / "src/eduflow/api/model_client.py")}


class Gateway:
    def __init__(self, directory, max_calls):
        self.directory = directory
        self.max_calls = max_calls
        self.calls = 0
        self.halted = None
        self.tool_results = 0
        self.domain = "development"
        self.trace_path = directory / "provider-calls.jsonl"

    async def post(self, original, client, url, **kwargs):
        if str(url) != GEMINI_CHAT_URL:
            raise httpx.RequestError("Unexpected upstream in Gemini evaluation")
        if self.calls >= self.max_calls:
            self.halted = self.halted or "call_budget"
        if self.halted:
            raise httpx.RequestError("Gemini evaluation stopped")
        self.calls += 1
        trace = TASK_TRACE.get()
        messages = kwargs["json"]["messages"]
        record = {"call": self.calls, "domain": self.domain, "task_id": trace.task_id if trace else None,
                  "sent_tool_result": messages[-1]["role"] == "tool"}
        self.tool_results += int(record["sent_tool_result"])
        started = monotonic()
        try:
            result = await original(client, url, **kwargs)
            record["http_status"] = result.status_code
            if result.status_code in (401, 402, 403, 404, 429):
                self.halted = f"http_{result.status_code}"
            if result.status_code == 200:
                try:
                    data = result.json()
                    usage = data.get("usage") or {}
                    for name in ("prompt_tokens", "completion_tokens"):
                        value = usage.get(name)
                        if type(value) is int and value >= 0:
                            record[name] = value
                    if isinstance(data.get("model"), str):
                        record["reported_model"] = data["model"]
                except (ValueError, TypeError, AttributeError):
                    pass  # The model boundary classifies invalid payloads.
            return result
        except httpx.RequestError as error:
            record["error_type"] = type(error).__name__
            raise
        finally:
            record["elapsed_s"] = round(monotonic() - started, 6)
            with self.trace_path.open("a", encoding="utf-8", newline="\n") as output:
                output.write(json.dumps(record, ensure_ascii=True) + "\n")


def verify_dev_report(path):
    prior = json.loads(path.read_bytes())
    if prior.get("status") != "PASS" or prior.get("cloud") != cloud_identity():
        raise RuntimeError("Full evaluation requires a passing DEV report for this adapter and model")


async def development(directory, gateway):
    db = directory / "development.sqlite"
    initialize_database(db)
    grade = GradingRequest(
        student_id="dev-student", course_id="ALG101", assignment_id="dev-fractions",
        submission_id="dev-third", submission_revision=1,
        submission_evidence={"line-1": "1/3 = 2/6 because 1 and 3 were both multiplied by 2."},
        rubric={"rubric_id": "dev-rubric", "version": "v1", "course_id": "ALG101",
                "assignment_id": "dev-fractions", "criteria": [{
                    "criterion_id": "C1", "maximum": 10,
                    "description": "Award 10 for a correct equivalence and explanation of the scale factor.",
                }]},
    )
    question = "When and where does EP0736 meet?"
    request = TaskRequest(
        request_id="dev-route", correlation_id="dev-route", actor_id="dev-operator",
        idempotency_key="dev-route", text=question, received_at=datetime.now(UTC),
    )
    lesson = LessonRequest(
        operation="PREPARE", course_id="ALG101", audience="Fictional beginners",
        learning_level="beginner", duration_minutes=20, context_version="dev-v1",
        objectives=["Explain equivalent fractions with one worked example and a short check"],
        context={"dev-note": "Multiplying numerator and denominator by the same nonzero number preserves the value."},
    )
    rows = []
    for domain in ("routing", "qa_tools", "grading", "lesson"):
        if gateway.halted:
            break
        gateway.domain = f"dev_{domain}"
        started, previous = monotonic(), gateway.calls
        try:
            async with asyncio.timeout(WORKER_SECONDS):
                if domain == "routing":
                    decision = await classify_natural_language_request(request)
                    passed = decision.disposition == "DISPATCH" and [w.worker_type for w in decision.workers] == ["RAG_QA"]
                    outcome = decision.disposition
                elif domain == "qa_tools":
                    before = gateway.tool_results
                    answer, _ = await run_qa(question)
                    passed = gateway.tool_results > before and "T12A406" in answer.answer and not answer.needs_teacher_review
                    outcome = "tool_result_round_trip" if passed else "missing_grounded_schedule"
                elif domain == "grading":
                    result = await run_grading(grade, db_path=db, run_id="dev-grading")
                    passed = result.status == "proposed" and result.result is not None and result.result.proposed_score == 10
                    outcome = result.termination_reason
                else:
                    result = await run_lesson(lesson, db_path=db, run_id="dev-lesson")
                    passed = result.complete
                    outcome = result.termination_reason
        except Exception as error:
            passed, outcome = False, type(error).__name__
        rows.append({"case": domain, "passed": passed, "outcome": outcome,
                     "calls": gateway.calls - previous, "elapsed_s": round(monotonic() - started, 3)})
    return rows


def offline(directory):
    environment = {**os.environ, **SETTINGS, "EDUFLOW_MODEL_PROVIDER": "ollama",
                   "EDUFLOW_MODEL": "offline-gate-fixture", "EDUFLOW_OLLAMA_URL": "http://127.0.0.1:1"}
    environment.pop("GEMINI_API_KEY", None)
    environment.pop("GOOGLE_API_KEY", None)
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
        options = {"mode": "live"} if domain == "rag" else {"mode": "live", "suite": "p2_v2"}
        try:
            if domain == "rag":
                with patch.object(module.qa, "run_qa", bounded_qa):
                    report = await evaluate(**options)
            else:
                report = await evaluate(**options)
        except Exception as error:
            gates[domain].update({"error_type": type(error).__name__})
            print(domain, "INCOMPLETE", type(error).__name__, flush=True)
            continue
        write_report(report, directory / f"{domain}.json")
        rows = report["cases"]
        complete = len(rows) == planned == len({row["case_id"] for row in rows}) and not gateway.halted
        gates[domain] = {"status": report["status"] if complete else "INCOMPLETE", "rows": len(rows)}
        print(domain, gates[domain]["status"], len(rows), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", required=True, choices=("dev", "offline", "full"))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--dev-report", type=Path)
    parser.add_argument("--max-calls", type=int, choices=range(1, 241), default=240, metavar="1..240")
    args = parser.parse_args()
    os.environ.update(SETTINGS)
    if args.phase != "offline":
        validate_model_config()
    if args.phase == "full":
        if args.dev_report is None:
            parser.error("--phase full requires --dev-report")
        verify_dev_report(args.dev_report)
    directory = args.output_dir.resolve()
    if directory.is_relative_to(ROOT.resolve()):
        parser.error("Place output outside the repository")
    freezes = verify_freezes()
    identity = candidate()
    directory.mkdir(parents=True, exist_ok=False)
    summary = {"phase": args.phase, "cloud": cloud_identity(), "candidate": identity, "frozen_files": freezes}
    gateway = Gateway(directory, min(args.max_calls, 16 if args.phase == "dev" else 240))
    original = httpx.AsyncClient.post

    async def monitored(client, url, **kwargs):
        return await gateway.post(original, client, url, **kwargs)

    if args.phase == "dev":
        with patch.object(httpx.AsyncClient, "post", monitored):
            rows = asyncio.run(development(directory, gateway))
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
    summary.update({"provider_requests": gateway.calls, "stopping_reason": gateway.halted})
    write_report(summary, directory / "summary.json")
    print(json.dumps(summary, ensure_ascii=True), flush=True)
    return 0 if summary["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

