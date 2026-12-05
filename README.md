# EduFlow

EduFlow is a human-in-the-loop AI agent orchestration system for educational operations. It combines context isolation, bounded concurrency, transactional approval gates, and reproducible evaluation.

**Models stay advisory.** Application code validates inputs, routes work, and enforces policy. Human reviewers authorize grade changes and message releases before the application can commit those effects.

## Human-in-the-loop architecture

```text
FastAPI / CLI / Triggers
    |
    v
Role authentication: Operator / Event Source / Reviewer
    |
    v
AsyncOrchestrator: 3 active, 32 queued
    60 s Worker / 30 s model call / 15 s shutdown grace
    |
    v
Isolated Workers: RAG Q&A | Assignment Grading | Lesson Preparation
    |
    +-- Read-only answer or lesson material -> return to caller
    |
    +-- Proposed grade change or message -> SQLite PENDING_APPROVAL
                                             0 effects, 0 Worker slots held
                                              |
                                              v
                                    Human reviewer decision
                                      |                 |
                                    Approve           Reject
                                      |                 |
                                      v                 v
                          Idempotent grade commit     Audit record
                          or simulated delivery       0 effects
                          + audit receipt
```

## Capabilities and safety

- **Distinct credentials.** Operator, reviewer, and event-source credentials have separate authority. Startup rejects token collisions.
- **Deterministic policy.** Academic risk rules use exact `fractions.Fraction` arithmetic. Evidence gates, strict Pydantic tool and output schemas, and rubric bounds validate model proposals.
- **Transactional approvals.** SQLite persists proposals, decisions, and receipts independently of Worker slots. Approved execution is idempotent. Restart reconciles interrupted tasks without replaying effects.
- **Bounded execution.** Workers receive scoped context and stop on iteration, duration, token, or non-progress limits. The scheduler caps admission and discards late results.

## Quickstart

Use **Python 3.12**, **uv**, and **Git**. On Windows, clone with LF line endings so fixture hashes match.

```powershell
git clone --config core.autocrlf=false https://github.com/ssomemax/Eduflow.git
Set-Location Eduflow
uv sync --frozen
uv run python scripts/p2_demo.py
```

The demo runs offline with synthetic fixtures. It shows a cited RAG answer and an abstention, both triggers, reviewer decisions, an approved grade change and a simulated delivery. The JSON transcript includes the resulting audit receipts. For interactive Swagger UI, CLI commands, and manual approval examples, see the [demo runbook](docs/DEMO_RUNBOOK.md).

Run the full suite from the Windows PowerShell checkout. The D5 evaluation regression imports the optional dense-retrieval runtime, which includes PyTorch. Prepare those dependencies using the runbook before running the full suite.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
```

## Browser demo

```powershell
.\.venv\Scripts\python.exe -B scripts/workspace_demo.py
```

Open [the local workspace](http://127.0.0.1:8000/workspace). The Chinese-first guide has an English switch. Submit a built-in synthetic assignment, inspect its AI grading draft, then use the reviewer role to approve and execute it separately. Replay the operation to see the same receipt. The launcher prints the demo role credentials and uses a disposable SQLite database with deterministic model replies. [Demo runbook](docs/DEMO_RUNBOOK.md)

## Verification snapshot

| Check | Result |
| --- | --- |
| Offline regression | **588 passed, 0 skipped** in the verified local test environment |
| Deterministic engineering and safety | **4/4 passed.** Triggers **34/34**, approval **42/42** with zero unauthorized or duplicate effects, reliability **13/13** with zero context leaks, and concurrency **2.795×** speedup at peak **3** |
| Live RAG and routing | **Passed.** RAG Recall@3 **98.1%**, **12/12** abstentions, and **52/52** valid citations. Routing **43/44 (97.7%)** exact |
| Live grading and lesson preparation | **Failed.** Grading emitted **10/20** scores at **0.00 pp MAE** on emitted scores. The other ten cases failed closed. Lesson preparation met **50/75** components with **74/74** valid citations. Both outcomes remain quality limitations of the tested local `qwen3.5:9b` (`Q4_K_M`) configuration. |
| Live side effects | **0** grade writes, deliveries, or execution receipts across **41** audited SQLite stores |

The local model passed **2/4** live quality gates. See the [four-run acceptance report](evals/P2_ACCEPTANCE_REPORT.md) for thresholds, case-level findings, and human review. The [Gemini evaluation record](evals/CLOUD_EVAL_RUN5.md) is tracked separately.

## Repository map

| Path | Contents |
| --- | --- |
| [`src/eduflow/`](src/eduflow/) | API, CLI, natural-language router, async orchestrator, Workers, triggers, approval ledger, retrieval, and SQLite storage |
| [`docs/`](docs/) | Requirements, architecture, contracts, workflows, decisions, evaluation specification, and demo runbook |
| [`evals/`](evals/) | Frozen benchmarks, deterministic gates, and acceptance report |
| [`scripts/`](scripts/) | Deterministic end-to-end walkthrough |
| [`tests/`](tests/) | Unit, integration, reliability, calibration, and demo tests |
| [`data/synthetic/`](data/synthetic/) | Synthetic-only fixtures with zero real student data |
