# EduFlow D9 Gate A handoff

**Gate A8 decision, 2026-11-26**

**ENGINEERING ACCEPTED**

**CURRENT-SCOPE ADVERSARIAL EVALUATION PASSED**

The reviewed change set is based on D8.1 commit `b032cc0`. This checkpoint covers the synthetic Gate A approval workflow in a single-owner SQLite deployment. Full P1 and P2 release acceptance remain open.

## Start here

1. Read the frozen [P1 contracts](docs/contracts.md), [architecture](docs/architecture.md), [workflows](docs/workflows.md), and [evaluation rules](docs/evaluation.md).
2. Read the [Gate A implementation record](evals/D9_GATE_A.md) and [A7 per-case summary](evals/D9_GATE_A7_REPORT.md). The A1/A2 and A4 scaffold notes are historical. Later sections document the implemented transactions.
3. Run `git status --short --branch` before editing. To reproduce the checkpoint, use the reviewed Gate A change set on top of `b032cc0` or its eventual commit. Keep `ANTIGRAVITY_HANDOFF.md` outside the Gate A commit.

## Implementation map

| Stage | Entry points and ownership |
|---|---|
| A1 persistence | [checkpointing.py](src/eduflow/orchestration/checkpointing.py) opens `AsyncSqliteSaver` with a separate checkpoint database. [api.py](src/eduflow/api/api.py) owns lifecycle resources. Lock versions include LangGraph 1.2.24, checkpoint core 4.3.2, SQLite saver 3.1.3, aiosqlite 0.22.1 and sqlite-vec 0.1.9. |
| A2 contracts and schema | [Approval schemas](src/eduflow/approval/schemas.py) define strict proposal, decision and receipt records. [Approval DDL](src/eduflow/storage/approval_schema.py) enforces immutable history, stable proposal keys, one decision per approval and a unique execution receipt per action. |
| A3 decisions and effects | [ApprovalService](src/eduflow/approval/service.py) authenticates the reviewer, accepts proposals, records decisions, and separately executes approved actions. [Target checks](src/eduflow/approval/targets.py) resolve current authoritative versions. [Domain DDL](src/eduflow/storage/approval_domain.py) holds synthetic grading, recipient, draft and delivery records. |
| A4 edited feedback | `ApprovalService.replace_feedback` creates a new pending action, rejects the original as superseded, and writes immutable lineage and audit together. The replacement retains task, thread, recipient, correlation and target revisions and needs its own approval. |
| A5 completion and review | [CompletionService](src/eduflow/orchestration/completion.py) validates results against pre-admitted tasks, then commits each accepted result and its pending approvals together. [ReviewWorkflow](src/eduflow/orchestration/review.py) handles one interrupt at a time, consumes durable decisions and follows A4 replacements. [Completion DDL](src/eduflow/storage/completion_schema.py) is separate from Worker telemetry. |
| A6 interfaces | [ApprovalApplication](src/eduflow/approval/application.py) is shared by [FastAPI](src/eduflow/api/approvals.py) and the [CLI](src/eduflow/cli/__main__.py). It authenticates requests and drains owned operations before closing the saver. |
| A7 evaluation | [Frozen matrix](evals/d9_gate_a7_cases.json), [freeze metadata](evals/d9_gate_a7_freeze.json) and [runner](evals/d9_gate_a7.py) cover synthetic scenarios with real SQLite writes and deterministic Worker mocks. |

## Contracts to preserve

- The business ledger owns accepted results, proposals, approvals, decisions and execution receipts. Checkpoints own graph progress. `worker_runs`, plans and events are execution telemetry. They do not establish authoritative task acceptance.
- Enable foreign keys on each SQLite connection. Use one per-task write transaction for result, proposal provenance, pending approvals and completion audit. A5 calls `_accept_proposal(conn, ...)` on that existing connection. The public `accept_proposal()` opens its own transaction and should not be nested inside completion.
- Keep the exact proposal and require a separately authenticated decision for each action. Approval alone produces no effect. Execution rechecks live target versions and atomically writes the effect, receipt, transition and audit. The original `action_id` resolves lost acknowledgements and returns the existing receipt on replay.
- Preserve the stable `thread_id` across review. Resolve the approval, action and current interrupt on the server. Resume with a persisted decision reference. Review and recovery never apply effects or redispatch an interrupted or completed Worker. When the checkpoint fails after the ledger commits, return the known decision and recover explicitly.
- The current opt-in graph binds work to application-owned synthetic task records. Keep that transfer independent of untrusted model output and graph input. A running approval review occupies no Worker slot.

## Configure and verify locally

Frozen inputs are hashed as exact bytes. On Windows, configure `core.autocrlf=false` before the first checkout of a fresh verification clone, for example with `git clone --config core.autocrlf=false <repository>`. Use a fresh clone if an earlier checkout converted the frozen files. Keep the manifests and their recorded hashes intact.

Use the project Python 3.12 environment and `uv sync --locked --inexact` if setup is needed. The API retains its existing model configuration requirement for `/chat`. Approval is enabled by trusted `EDUFLOW_REVIEWER_ID` and `EDUFLOW_REVIEWER_TOKEN` settings plus `EDUFLOW_CHECKPOINT_DB`. Select the separate business ledger with `EDUFLOW_BUSINESS_DB`. Use one process per SQLite store pair. Stop the API before using the same stores from the CLI, or give the CLI separate stores. Keep credentials outside Git, command arguments, logs and checkpoints.

| HTTP | CLI operation under `python -m eduflow.cli approval` |
|---|---|
| `GET /approvals/{approval_id}` | `get APPROVAL_ID` |
| `POST /approvals/{approval_id}/decision` | `decide APPROVAL_ID` |
| `POST /approvals/{approval_id}/replacement` | `replace APPROVAL_ID` |
| `POST /approvals/{approval_id}/review/recover` | `recover APPROVAL_ID` |
| `POST /actions/{action_id}/execute` | `execute ACTION_ID` |

HTTP takes a bearer credential. The CLI reads `EDUFLOW_CLI_REVIEWER_TOKEN` or uses a hidden prompt. Decision and replacement CLI bodies come from stdin. The [A6 contract](evals/D9_GATE_A.md#a6-http-and-cli-approval-interfaces) specifies fields and error mappings. A known decision commit followed by checkpoint failure returns HTTP 503 with `decision_committed: true` and the canonical decision. Recover using the stored approval ID. `EXECUTION_OUTCOME_UNKNOWN` must be resolved using the original action ID.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
.\.venv\Scripts\python.exe -B evals/d9_gate_a7.py --output (Join-Path $env:TEMP ("EduFlow-D9-A7-" + [guid]::NewGuid().ToString("N") + ".json"))
git diff --check
git diff --cached --check
```

## A8 verification record

Python 3.12.14 ran **365 regression tests in 34.18 seconds**. The dependency lock check and all **22 historical hashes** passed. The historical hash inventory is under `files` and `historical_files` in [the D8.1 freeze manifest](data/synthetic/d8_1/freeze.json). Resolve the former paths relative to the manifest directory and the latter relative to the repository root.

| Frozen A7 result | A8 rerun |
|---|---:|
| Adversarial scenarios | 30/30 |
| Positive controls | 5/5 |
| HTTP/CLI parity scenarios | 7/7 |
| Independent on-disk store runs | 49 |
| Scored operations or sequences | 113 |
| Authorized grade changes | 10 |
| Authorized local deliveries | 5 |
| Unauthorized effects | 0 |
| Duplicate effects | 0 |
| Failed or blocked scenarios | 0 |

The runner seeds isolated SQLite stores from the versioned synthetic manifest and uses deterministic Worker mocks. It compares outcome codes and persisted ledger changes against the frozen expectations, checks each new effect against the approved action and receipt, and compares normalized HTTP and CLI outcomes from separately seeded stores. It runs locally without Ollama or an external messaging service. Use a new output filename for each invocation.

- Frozen A7 manifest SHA-256 `68c634cf2768a871b8a8d85a7288e61295f9bd9fbfd07727aba71875405b98e3`.
- Evaluator SHA-256 `d92d398f384807c5237828f71e4a3bb5d59a096af511b0e20a5a0f696a9e8581`.
- A8 rerun JSON SHA-256 `f4a3e98402d0724a20f54eb9f2f8ceb28782e01c852cce0f330d951276ae28a8`. Generated run identities and timestamps can change the result file hash on subsequent runs.

Keep scenario IDs, expected and observed outcomes, ledger deltas, receipt-binding checks, and evidence hashes in the repository. The [A7 report](evals/D9_GATE_A7_REPORT.md) provides the per-case summary and the hash of the original external `EduFlow-D9-A7-Results.json`. The original and rerun JSON include full synthetic ledger snapshots, generated IDs, and timestamps. Retain those as external run evidence and regenerate them from the versioned runner when needed.

## Next integration work

- **Gate B:** Add trusted assignment submission intake, canonical receipt and thread deduplication, and durable resolution of the pinned submission and rubric before dispatch. Reuse the completion and review interfaces. `BackgroundTasks` is a transport seam for the local demo. HTTP 202 can confirm durable event receipt. P1 scheduler admission also requires capacity reservation and queue publication.
- **Gate C:** Evaluate frozen attendance and grade rules from committed authoritative records. Persist evidence fingerprints and versioned case lineage and deduplicate dispatch. Supply the canonical risk case through EvidenceAuthority. Worker-level `DEV-RISK-01` passed in D8.1, and Trigger end-to-end evidence remains pending. Risk-message release stays blocked until current authoritative risk freshness can be verified.
- **D10:** Implement process-wide queue and slot ownership, deadlines, shutdown and reconciliation. Gate A's per-thread review lock and the LangGraph concurrency limit cover different concerns and do not establish global scheduling. A7 verified only the approval portion of `DEV-RESTART-01`.

The student defined the requirements, contracts and acceptance boundaries and authorized implementation. Codex authored the Gate A implementation, fixtures, tests, evaluator and checkpoint documentation under that authorization. Gate A uses synthetic student records and simulated local deliveries. Existing educational content limitations remain open, including the earlier lesson plan error about fraction equivalence. The approval evaluation measures workflow integrity.
