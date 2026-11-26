# EduFlow Resume Handoff

Prepared `2026-11-26` before an OS reinstall. This is the **primary resume entry point** for continuing EduFlow on a fresh machine or new conversation, superseding the older checkpoint handoffs ([ANTIGRAVITY_HANDOFF.md](ANTIGRAVITY_HANDOFF.md) from D8.1, [D9_GATE_A_HANDOFF.md](D9_GATE_A_HANDOFF.md) from Gate A, and [D9_GATE_B_HANDOFF.md](D9_GATE_B_HANDOFF.md) from unstaged Gate B2).

> [!NOTE]
> Treat the status line in [README.md](README.md) ("Status: P1 planning scaffold") and the "unstaged Gate B2" note in [D9_GATE_B_HANDOFF.md](D9_GATE_B_HANDOFF.md) as historical. Gate B implementation and tests were committed on `main` and pushed to `origin/main` at `9c40589`.

---

## 1. Start Here (Mandatory Agent Rules)

1. **Read workflow rules first**: [AGENTS.md](AGENTS.md) and [.agents/skills/ub-mode/SKILL.md](.agents/skills/ub-mode/SKILL.md) before proposing or making any code changes.
2. **Read authoritative specifications before editing**:
   - [docs/requirements.md](docs/requirements.md)
   - [docs/contracts.md](docs/contracts.md)
   - [docs/architecture.md](docs/architecture.md)
   - [docs/workflows.md](docs/workflows.md)
   - [docs/evaluation.md](docs/evaluation.md)
   - [docs/acceptance.md](docs/acceptance.md)
   - [docs/decisions.md](docs/decisions.md)
3. **Preserve user ownership**: The user owns project design, scope, and Git commit/push authorization. Ask for the next authorized operation before starting Gate C, D10, widening scope, committing, or pushing.
4. **Keep sensitive or machine-local artifacts out of Git**: Never commit `.env*`, credentials, `.venv/`, runtime SQLite databases (`*.db`), or unapproved external run logs. All learner data and deliveries must remain synthetic/simulated.

---

## 2. Repository Checkpoint

- **Remote**: `https://github.com/ssomemax/Eduflow.git`
- **Branch**: `main` (pushed and synced with `origin/main`)
- **Committed code baseline**: `9c405898f1bbac157717392557e89f5937251ce9` (`feat: add assignment submission trigger intake, dispatch, and interfaces`), followed by the docs-only commit adding the root handoff records (`ANTIGRAVITY_HANDOFF.md`, `D9_GATE_B_HANDOFF.md`, `RESUME_HANDOFF.md`).

| Commit(s) | Milestone | Summary of what is committed |
| --- | --- | --- |
| `d5b480b`–`52228bf` | D1–D5 | Ollama chat API, structured responses, Q&A tools, SQLite storage, local document retrieval, and schedule-path repair. |
| `827e2cb`, `eb8fd03`, `d3620a2` | D6–D7 & Workflow | Bounded Q&A execution, grading and lesson-preparation Workers, `AGENTS.md`, and `ub-mode` skill tracking. |
| `998cad5` | D8 | Typed LangGraph orchestration, scoped Worker adapters, batch grading, and Lesson Planner/Executor. |
| `b032cc0` | D8.1 | Deterministic evidence gate (`ATTAINMENT_COUNT`), independent synthetic authority, query-bound receipts, and scoped risk citations. |
| `35878c9` | D9 Gate A | Persistent human approval, immutable proposals, idempotent action execution, `ReviewWorkflow`, FastAPI & CLI approval interfaces, and frozen A7 adversarial evaluation (30/30 adversarial, 5/5 positive, 7/7 HTTP/CLI parity, 0 unauthorized/duplicate effects). |
| `9c40589` | D9 Gate B | Assignment submission Trigger: strict intake transaction & identity/alias deduplication (`intake.py`, `schemas.py`, `errors.py`), trusted synthetic source authority/revision resolution (`sources.py`, `trigger_schema.py`), atomic reservation claim & `AssignmentDispatcher` / `LocalAssignmentDispatcher` seam (`dispatch.py`), shared `TriggerApplication` (`application.py`), FastAPI routes (`POST /triggers/assignment-submissions` -> HTTP 202 + `BackgroundTasks`, `GET /triggers/events/{event_id}` in `api/triggers.py`), CLI commands (`python -m eduflow.cli trigger submit\|status\|recover`), and deterministic test suites (`tests/test_assignment_*.py`). |

---

## 3. Reproduce & Verify on a Fresh OS

### 3.1 Clone with exact line endings (Windows)

Frozen inputs are hashed as exact bytes. On Windows, clone with `core.autocrlf=false` so LF-encoded frozen manifests do not fail SHA-256 checks:

```powershell
git clone --config core.autocrlf=false https://github.com/ssomemax/Eduflow.git
cd Eduflow
```

### 3.2 Install prerequisites and locked environment

- **Prerequisites**: Git, `uv` (manages Python `>=3.12,<3.13` per [pyproject.toml](pyproject.toml)), and optionally Ollama (`qwen3.5:9b`) for live-model runs.
- **Sync dependencies**:

```powershell
uv sync --locked --python 3.12
```

### 3.3 Run deterministic verification (no Ollama required)

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
.\.venv\Scripts\python.exe -B evals/d9_gate_a7.py --output (Join-Path $env:TEMP ("EduFlow-D9-A7-" + [guid]::NewGuid().ToString("N") + ".json"))
git diff --check
git diff --cached --check
```

**Verified test inventory on commit `9c40589`**:
- `--collect-only` verified **457 tests collected** across the repository, including **92 assignment-trigger tests** across [tests/test_assignment_event_foundation.py](tests/test_assignment_event_foundation.py), [tests/test_assignment_dispatch.py](tests/test_assignment_dispatch.py), [tests/test_assignment_trigger_api.py](tests/test_assignment_trigger_api.py), and [tests/test_assignment_trigger_cli.py](tests/test_assignment_trigger_cli.py).
- **Important note on execution**: Full pytest execution was **not** completed during handoff creation because `tests/test_assignment_trigger_api.py::test_real_loopback_http_202_returns_before_blocked_worker_and_completes_to_gate_a_review` binds a real `127.0.0.1` loopback socket via `uvicorn` + `httpx` (which stalls/blocks inside a network-restricted sandbox). Run the full pytest command above directly on the host (or with loopback port binding allowed) as your first sanity check after restoring on the new OS.

### 3.4 Optional live-model & D5 BGE retrieval setup

- **Live Ollama chat/evals**:
  ```powershell
  ollama pull qwen3.5:9b
  $env:EDUFLOW_MODEL = 'qwen3.5:9b'
  $env:EDUFLOW_OLLAMA_URL = 'http://127.0.0.1:11434'
  .\.venv\Scripts\python.exe -m uvicorn eduflow.api.api:app --host 127.0.0.1 --port 8000
  ```
  Recorded D8.1 live runs used `qwen3.5:9b`, non-streaming, `think=false`, temperature `0`, seed `42`, and `120`s timeout.
- **Optional BGE local retrieval**: Requires CPU dependencies outside [uv.lock](uv.lock) (`torch==2.15.0+cpu`, `transformers==4.57.6`) and cached HuggingFace weights (`BAAI/bge-small-en-v1.5` or `BAAI/bge-small-zh-v1.5`). See [evals/README.md](evals/README.md) for the exact install and cache commands.

---

## 4. Architecture Map, Interfaces & Runtime Configuration

### 4.1 Codebase entry points

| Area | Entry points |
| --- | --- |
| FastAPI server & lifespan | [src/eduflow/api/api.py](src/eduflow/api/api.py), [approvals.py](src/eduflow/api/approvals.py), [triggers.py](src/eduflow/api/triggers.py), [model_client.py](src/eduflow/api/model_client.py), [schemas.py](src/eduflow/api/schemas.py) |
| Unified local CLI | [src/eduflow/cli/__main__.py](src/eduflow/cli/__main__.py) (`approval` and `trigger` subcommand groups) |
| LangGraph orchestration & review | [src/eduflow/orchestration/graph.py](src/eduflow/orchestration/graph.py), [checkpointing.py](src/eduflow/orchestration/checkpointing.py), [completion.py](src/eduflow/orchestration/completion.py), [review.py](src/eduflow/orchestration/review.py), [schemas.py](src/eduflow/orchestration/schemas.py) |
| Deterministic typed router | [src/eduflow/router/routing.py](src/eduflow/router/routing.py) |
| Human approval & effects | [src/eduflow/approval/application.py](src/eduflow/approval/application.py), [service.py](src/eduflow/approval/service.py), [targets.py](src/eduflow/approval/targets.py), [schemas.py](src/eduflow/approval/schemas.py), [errors.py](src/eduflow/approval/errors.py) |
| Assignment submission Trigger | [src/eduflow/triggers/application.py](src/eduflow/triggers/application.py), [intake.py](src/eduflow/triggers/intake.py), [dispatch.py](src/eduflow/triggers/dispatch.py), [sources.py](src/eduflow/triggers/sources.py), [schemas.py](src/eduflow/triggers/schemas.py), [errors.py](src/eduflow/triggers/errors.py) |
| Workers & evidence gate | [src/eduflow/workers/qa.py](src/eduflow/workers/qa.py), [grading.py](src/eduflow/workers/grading.py), [lesson_preparation.py](src/eduflow/workers/lesson_preparation.py), [evidence_gate.py](src/eduflow/workers/evidence_gate.py), [specialist_runtime.py](src/eduflow/workers/specialist_runtime.py), [specialist_schemas.py](src/eduflow/workers/specialist_schemas.py), [rejection_metadata.py](src/eduflow/workers/rejection_metadata.py) |
| SQLite ledger & schemas | [src/eduflow/storage/sqlite_store.py](src/eduflow/storage/sqlite_store.py), [approval_schema.py](src/eduflow/storage/approval_schema.py), [approval_domain.py](src/eduflow/storage/approval_domain.py), [completion_schema.py](src/eduflow/storage/completion_schema.py), [trigger_schema.py](src/eduflow/storage/trigger_schema.py) |
| Local retrieval | [src/eduflow/retrieval/bge.py](src/eduflow/retrieval/bge.py), [corpus.py](src/eduflow/retrieval/corpus.py), [index.py](src/eduflow/retrieval/index.py) |
| Frozen evals & reports | [evals/README.md](evals/README.md), [d9_gate_a7.py](evals/d9_gate_a7.py), [D9_GATE_A.md](evals/D9_GATE_A.md), [D9_GATE_A7_REPORT.md](evals/D9_GATE_A7_REPORT.md), [D8_1_IMPLEMENTATION.md](evals/D8_1_IMPLEMENTATION.md) |

### 4.2 HTTP & CLI surface summary

- **Approval HTTP** (bearer reviewer token) & **CLI** (`python -m eduflow.cli approval ...`):
  - `GET /approvals/{approval_id}` <-> `get APPROVAL_ID`
  - `POST /approvals/{approval_id}/decision` <-> `decide APPROVAL_ID` (JSON body on stdin)
  - `POST /approvals/{approval_id}/replacement` <-> `replace APPROVAL_ID` (JSON body on stdin)
  - `POST /approvals/{approval_id}/review/recover` <-> `recover APPROVAL_ID`
  - `POST /actions/{action_id}/execute` <-> `execute ACTION_ID`
- **Trigger HTTP** (`X-EduFlow-Event-Token` header) & **CLI** (`python -m eduflow.cli trigger ...`):
  - `POST /triggers/assignment-submissions` (HTTP `202` + `BackgroundTasks`) <-> `submit [--no-dispatch]` (JSON event on stdin)
  - `GET /triggers/events/{event_id}` <-> `status EVENT_ID`
  - Manual reservation recovery: `recover --event-id EVENT_ID | --dispatch-id DISPATCH_ID`

### 4.3 Runtime environment variables

| Variable | Purpose |
| --- | --- |
| `EDUFLOW_BUSINESS_DB` | Business ledger SQLite path (defaults to `data/eduflow.db` in API lifespan). |
| `EDUFLOW_CHECKPOINT_DB` | Separate LangGraph `AsyncSqliteSaver` SQLite path. |
| `EDUFLOW_REVIEWER_ID`, `EDUFLOW_REVIEWER_TOKEN` | Enables reviewer authentication for approval API/CLI. |
| `EDUFLOW_CLI_REVIEWER_TOKEN` | Reviewer token for non-interactive CLI calls (falls back to hidden `getpass` prompt on TTY). |
| `EDUFLOW_EVENT_SOURCE_ID`, `EDUFLOW_EVENT_SOURCE_TOKEN` | Enables assignment Trigger event intake & status routes/CLI. |
| `EDUFLOW_CLI_EVENT_SOURCE_TOKEN` | Event-source token for non-interactive Trigger CLI calls (falls back to hidden `getpass` prompt on TTY). |
| `EDUFLOW_MODEL`, `EDUFLOW_OLLAMA_URL`, `EDUFLOW_MODEL_TIMEOUT_SECONDS` | Local model configuration (`api.py` requires `EDUFLOW_MODEL` to be nonblank on startup). |
| `EDUFLOW_RETRIEVAL_INDEX`, `EDUFLOW_RETRIEVAL_MANIFEST` | Optional prebuilt `.npz` retrieval index and corpus manifest (defaults to `data/synthetic/d5/manifest.json`). |

**Operational rules**:
- Keep `EDUFLOW_BUSINESS_DB` and `EDUFLOW_CHECKPOINT_DB` separate.
- Enforce **one process per SQLite store pair**: stop the API before running CLI commands against the same databases, or point the CLI to separate database files.
- **Separate credentials**: `EDUFLOW_EVENT_SOURCE_TOKEN` must never equal `EDUFLOW_REVIEWER_TOKEN` (enforced at API lifespan and CLI startup).

### 4.4 Core invariants to preserve

- **Ledger vs. Checkpointer**: The business SQLite ledger owns admitted task snapshots, accepted results, proposals, approvals, decisions, execution receipts, canonical trigger events, dispatch reservations/claims/outcomes, and audit rows. The LangGraph checkpoint DB owns graph pause/resume state only.
- **Capability isolation**: Workers never hold direct grade-mutation or message-release capabilities.
- **Two-step approval & freshness**: Reviewer approval never applies an effect. Execution requires a separate `execute` call that rechecks live authoritative target versions (`STALE_TARGET`) and commits the effect, receipt, state transition, and audit atomically.
- **Trusted grading dispatch**: `LocalAssignmentDispatcher` builds `GraphRequest(intent="GRADING", ...)` directly from the stored `TaskSnapshot` without LLM routing.
- **No hidden automation**: Recovery of unstarted reservations is manual only. Do not add a watchdog, automatic replay loop, durable outbox, or scheduler inside Gate B.
- **Frozen hashes**: Preserve all 22 historical hashes checked via [data/synthetic/d8_1/freeze.json](data/synthetic/d8_1/freeze.json) and the Gate A7 manifest in [evals/d9_gate_a7_freeze.json](evals/d9_gate_a7_freeze.json).

---

## 5. Remaining Open Work (Where to Resume Next)

1. **Gate B verification on fresh OS (optional closeout)**: Run the full 457-test suite (including the loopback HTTP 202 test) locally and confirm with the user whether a formal frozen Gate B evaluation artifact or live-model assignment-trigger check is desired before Gate C.
2. **D9 Gate C — Academic-Risk Trigger (not started)**:
   - Evaluate frozen attendance and declining-grade rules strictly from committed authoritative records.
   - Persist evidence fingerprints, versioned risk-case lineage, and deduplicated dispatch into Lesson Preparation via `EvidenceAuthority`.
   - Keep risk-message release gated on live authoritative risk freshness checks at execution time (`approval/targets.py`).
3. **D10 — `AsyncOrchestrator`, Concurrency & Lifecycle (not started)**:
   - Implement process-wide concurrency cap (`<= 3`), queue capacity (`32` waiting), and deterministic saturation rejection without phantom tasks behind the `AssignmentDispatcher` seam.
   - Add per-task timeouts/deadlines with late-output discard, slot retention until cleanup, clean shutdown, and restart reconciliation.
4. **Full P2 Release Acceptance & Demo ([docs/acceptance.md](docs/acceptance.md))**:
   - Complete functional gates `F1`–`F8` and safety gates `S1`–`S4`.
   - Run declared real-model AI quality evaluations and the relative concurrency benchmark (`>= 1.8x` median speedup over sequential).
   - Address or document open D8.1 educational quality findings (listed in [ANTIGRAVITY_HANDOFF.md](ANTIGRAVITY_HANDOFF.md)) and produce the recorded demonstration tied to a pushed GitHub commit.

---

## 6. External Evidence & Portable Handoff Folder

Non-reproducible local artifacts intentionally kept outside Git are packaged in the user's separate `EduFlow-Portable-Handoff` folder (if provided alongside this repository):

- **`external-evidence/`**: Historical verification evidence and staged closeout patches from the shared EduFlow documents workspace (`EduFlow-D5-*`, `EduFlow-D8-*`, `EduFlow-D8.1-*`, and `EduFlow-D9-A7-Results.json`, SHA-256 `1553d34219269c984a76e98ef954dbc8276e05958e49cf1a5aba319d4f9bf70b`). Keep these outside Git as external audit evidence.
- **`handoffs/`**: Copies of the repository handoff docs plus the earlier `EduFlow_Gemini_Planning_Handoff.md`.
- **`local-databases/`**: Pre-reinstall `data/eduflow.db` and `data/record.db` SQLite snapshots (ignored by Git via `*.db`).
- **`git-backup/eduflow.bundle`**: Full offline Git bundle (`git bundle create ... --all`) as a fallback if GitHub is unreachable.
- **`START_HERE_AGENT.md` & `MANIFEST_SHA256.txt`**: Entry-point instructions and SHA-256 integrity manifest for verifying restored files.
