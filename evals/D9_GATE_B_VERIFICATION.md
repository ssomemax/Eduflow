# EduFlow D9 Gate B verification

**Summary:** Deterministic Gate B intake, dispatch, HTTP/CLI interfaces, real loopback HTTP `202` acknowledgement timing, and frozen-fixture checks all passed on baseline `ecaadc2` (`457` tests). A single declared live-model run against local Ollama `qwen3.5:9b` verified HTTP `202` intake (`125.0 ms`), alias deduplication, `409 IDEMPOTENCY_CONFLICT`, asynchronous `BackgroundTasks` dispatch (`CLAIMED` -> `FAILED`), and fail-closed `INCOMPLETE` -> `WORKER_FAILED` completion (`0` approvals, `0` effects); live downstream Gate A approval/execution was not reached because the grading Worker hit `MAX_ATTEMPTS_REACHED` (`5` model calls) while its LLM evaluator rejected valid `80.0/100.0` drafts.

- **Git baseline:** `ecaadc25b906b0a29ba9ae72e908a3ac9be19947` (`ecaadc2`, `main`, `core.autocrlf=false`)
- **Host environment:** `Windows-11-10.0.22631-SP0`, CPython `3.12.10`, `uv 0.13.10`, `torch==2.15.0+cpu`, `transformers==4.57.6`
- **Live model environment:** Ollama `0.40.18`, `qwen3.5:9b` (`9.0B`, `Q4_K_M`, digest `56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90`), `EDUFLOW_MODEL_TIMEOUT_SECONDS=120`, `think=false`, `EDUFLOW_RETRIEVAL_INDEX` unset
- **External live run evidence:** `EduFlow-D9-GateB-Live-Results.json` outside Git (SHA-256 `79b23aaed19a59afc0d588553848160b218082af781ef574bf5a7a87d0b495c3`)

---

## Deterministic verification (host)

| Check | Command / Scope | Observed result |
| --- | --- | --- |
| Full `pytest` suite | `.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function` | **457 passed in 82.15s** (`0` failed, `0` skipped), including all **92** assignment-trigger tests and real loopback `test_real_loopback_http_202_returns_before_blocked_worker_and_completes_to_gate_a_review` |
| Frozen Gate A7 matrix | `.\.venv\Scripts\python.exe -B evals/d9_gate_a7.py --output ...` | **PASSED** (`exit 0`): `30/30` adversarial, `5/5` positive, `7/7` HTTP/CLI parity, `0` unauthorized grade/message effects, `0` duplicate effects; manifest SHA-256 `68c634cf2768a871b8a8d85a7288e61295f9bd9fbfd07727aba71875405b98e3` |
| Frozen fixture integrity | `data/synthetic/d8_1/freeze.json` (`tests/test_evidence_gate.py`) | **22/22** hashes matched (`historical_files` aligned to canonical `998cad5` LF Git blobs in `ecaadc2`) |
| Git hygiene | `git diff --check`, `git diff --cached --check` | **PASSED** (`exit 0`) |

---

## Live-model Gate B -> Gate A end-to-end check (`qwen3.5:9b`)

Executed once against a fresh temporary `business.sqlite` + `checkpoint.sqlite` store pair and real `uvicorn` loopback HTTP server (`127.0.0.1:58223`) seeded from `data/synthetic/d7/workflows.json#grading_request` (`fictional-submission-1` rev `1`, `fictional-counter-rubric` v`1`, reference score `80/100`) plus an approved synthetic `PARENT` recipient.

| Stage | Stimulus | Observed HTTP / State | Timing / Telemetry |
| --- | --- | --- | --- |
| Primary intake | `POST /triggers/assignment-submissions` (`event-gate-b-live-1`) | HTTP `202`, `DURABLE_EVENT_RECEIPT`, `dispatch_scheduled=true`, `disposition="RESERVED"`, `0` effects, no credentials leaked | `125.0 ms` HTTP response |
| Alias duplicate replay | `POST /triggers/assignment-submissions` (`event-gate-b-live-1-alias`, new `event_id`/`idempotency_key`, identical canonical content) | HTTP `202`, `dispatch_scheduled=false`, canonical `event_id`, `task_id` (`2e175011-dd3d-4b56-848f-8c1c3c5449d9`), `thread_id` (`39a09742-e66e-4387-9f6a-f840782e36e3`) | Synchronous intake replay |
| Idempotency conflict | `POST /triggers/assignment-submissions` (reused `key-gate-b-live-1`, changed `submission_content_ref`) | HTTP `409`, `error.code="IDEMPOTENCY_CONFLICT"` | Synchronous conflict rejection |
| Async dispatch & Worker | `GET /triggers/events/event-gate-b-live-1` polled until terminal status | Observed `CLAIMED` -> `FAILED`; `task_status="FAILED"`, `error_code="WORKER_FAILED"` (`"Worker output was incomplete"`), `approval_ids=[]`, `audit_events=["EVENT_RECEIVED", "DISPATCH_RESERVED", "DISPATCH_CLAIMED", "ALIASES_REGISTERED", "DISPATCH_FAILED"]` | `107.516 s` post-to-terminal (`107.062 s` worker run); `5` model calls; `3,453` input / `2,515` output tokens |
| Worker diagnostic trace | `worker_runs` + `worker_events` (`run_id=2e175011-dd3d-4b56-848f-8c1c3c5449d9`) | Attempt 1: `GRADING_DRAFT` -> `RULE_FAILURE`; Attempts 2 & 3: valid `GradingResult` matching reference `80.0/100.0` (`correctness: 40.0`, `design: 25.0`, `errors: 0.0`, `readability: 15.0`) with `line-*` citations, each rejected at `EVALUATION` -> `REFLECTION`; ended `INCOMPLETE` (`MAX_ATTEMPTS_REACHED`, `status="review_required"`) | Fail-closed boundary created `0` `approval_requests`, `0` `recorded_grades`, `0` `simulated_deliveries`, `0` `approval_execution_receipts` |
| Live Gate A downstream | Approval & execution of returned `approval_ids` | Not executed (`gate_a_executed=false`, `approval_ids=[]`) because live Worker terminated `INCOMPLETE` -> `FAILED` | Deterministic mock-worker Gate B -> Gate A flow verified separately in `tests/test_assignment_trigger_api.py` and `evals/d9_gate_a7.py` |

---

## Boundaries and open follow-on work

- **Gate B boundaries preserved:** Single-owner SQLite intake, canonical identity/alias deduplication, atomic reservation claim, `AssignmentDispatcher` / `LocalAssignmentDispatcher` seam, manual-only recovery, and zero automatic replay, watchdog, outbox, or scheduler.
- **Open live-model finding:** `qwen3.5:9b` produced a rubric-valid `80.0/100.0` draft on attempts 2 and 3, yet its evaluator step withheld approval across both reflection rounds (`MAX_ATTEMPTS_REACHED`). Address live grading evaluator convergence when evaluating P2 grading MAE/completeness (`docs/evaluation.md`, `docs/acceptance.md`).
- **Remaining milestones:** D9 Gate C (`STUDENT_RISK` Trigger), D10 (`AsyncOrchestrator`, concurrency cap `<= 3`, queue `32`, timeouts, shutdown, restart reconciliation), and P2 acceptance & demo.
