# EduFlow

EduFlow orchestrates AI agents for educational operations and keeps a human in the loop. Each Worker gets an isolated context, the scheduler caps concurrency, transactional approval gates hold back grade changes and messages, and the evaluations are reproducible.

**Models only advise.** Application code validates inputs, routes work, and enforces policy. The application commits a grade change or message release only after a human reviewer authorizes it.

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
git clone --config core.autocrlf=false https://github.com/ssomemax/Eduflow-Portfolio.git
Set-Location Eduflow-Portfolio
uv sync --frozen
uv run python scripts/p2_demo.py
```

The demo runs offline with synthetic fixtures. It shows a cited RAG answer and an abstention, both triggers, reviewer decisions, an approved grade change and a simulated delivery. The JSON transcript includes the resulting audit receipts. For interactive Swagger UI, CLI commands, and manual approval examples, see the [demo runbook](docs/DEMO_RUNBOOK.md).

Run the full suite from the Windows PowerShell checkout. The D5 evaluation regression imports the optional dense-retrieval runtime, which includes PyTorch, so install those dependencies from the runbook first.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
```

## Browser demo

```powershell
uv run python scripts/workspace_demo.py
```

Open [the local workspace](http://127.0.0.1:8000/workspace). The guide opens in Chinese and has an English switch. Submit a built-in synthetic assignment and inspect its AI grading draft. Then switch to the reviewer role, approve the draft, and execute it as a separate step. Replay the operation and you get the same receipt. The launcher prints the demo role credentials, creates a disposable SQLite database, and answers with deterministic model replies. The top bar marks every page as an offline replay. Free text outside the built-in examples gets that notice instead of an answer. The built-in assignment earns partial credit on two criteria. The Judge's first answer fails the real `deduction_score_mismatch` check and its single arithmetic re-answer passes. The run page lists each model call and its token count. [Demo runbook](docs/DEMO_RUNBOOK.md)

## Verification snapshot

| Check | Result |
| --- | --- |
| Offline regression and freezes | **690 tests passed** and **42/42** frozen file hashes verified, including the audited `p2_v3` grading cases |
| Local Run 4, `qwen3.5:9b` | **6/8**. Grading and lesson preparation failed. |
| Cloud Run 5, `gemini-3.8-flash` with `low` and strict Schema | **6/8**. Grading and lesson preparation failed. |
| Cloud Run 5, `gemini-3.5-flash-lite` with default effort and strict Schema, grading on `p2_v2` cases | **7/8**. Grading emitted **18/20** scores, with **2.50 pp** MAE on emitted scores. Lesson preparation passed at **71/75** checklist items and **44/44** valid citation occurrences. Human semantic sign-off is pending. |
| Cloud Run 6, same model, one bounded arithmetic re-answer per grading run, grading on `p2_v2` cases | **7/8**. Grading emitted **17/20** valid scores and **35/41** criteria. Seven judge outputs failed `deduction_score_mismatch`, and three cases were lost after the single re-answer. Lesson preparation covered **73/75** items with **53/53** valid citations. |
| Cloud Run 7, `gemini-3.5-flash-lite`, grading on audited `p2_v3` cases | **8/8**. Grading emitted **20/20** valid scores with **4.05 pp** MAE and **57/57** criteria. Lesson preparation covered **73/75** items with **56/56** valid citations. Human semantic sign-off of lesson content is pending. |
| Unauthorized effects, Runs 4, 5 and 7 | **0** unauthorized grade writes and **0** unauthorized deliveries. Run 6 has no separate count on record. |

Runs 4 to 7 trace the live gates from 6/8 to 8/8. Run 4 used local `qwen3.5:9b`. Runs 5 and 6 used `gemini-3.5-flash-lite` and passed seven gates, with grading still failing on the `p2_v2` cases. Run 7 moved grading to the audited `p2_v3` cases, while routing and lesson preparation stayed on `p2_v2`, and passed all eight gates: the four deterministic gates plus RAG, routing, grading, and lesson preparation. Packet.ai coverage is a four-case smoke and one successful tool round trip. See the [cloud evaluation report](evals/CLOUD_EVAL_RUN5.md) for Runs 5–7, the locked candidate, failure details, and review checklist, and the [historical acceptance report](evals/P2_ACCEPTANCE_REPORT.md) for Runs 1–4.

## Repository map

| Path | Contents |
| --- | --- |
| [`src/eduflow/`](src/eduflow/) | API, CLI, natural-language router, async orchestrator, Workers, triggers, approval ledger, retrieval, and SQLite storage |
| [`docs/`](docs/) | Requirements, architecture, contracts, workflows, decisions, evaluation specification, and demo runbook |
| [`evals/`](evals/) | Frozen benchmarks, deterministic gates, and acceptance report |
| [`scripts/`](scripts/) | Deterministic end-to-end walkthrough |
| [`tests/`](tests/) | Unit, integration, reliability, calibration, and demo tests |
| [`data/synthetic/`](data/synthetic/) | Synthetic-only fixtures with zero real student data |

## Cloud evaluation

The application defaults to local Ollama. The cloud evaluator selects a provider through `EDUFLOW_CLOUD_PROVIDER`, with an optional `EDUFLOW_CLOUD_MODEL` and `EDUFLOW_CLOUD_BASE_URL` override. `EDUFLOW_MODEL` names the Ollama model only; under a cloud provider a different value stops startup and asks for `EDUFLOW_CLOUD_MODEL`. Keep credentials in the process environment.

| Provider | Default model | Chat Completions base URL | Credential |
| --- | --- | --- | --- |
| `gemini` | `gemini-3.5-flash-lite` | `https://generativelanguage.googleapis.com/v1beta/openai/` | `GEMINI_API_KEY` |
| `packet` | `deepseek-ai-deepseek-v4-1-flash-1017` | `https://api.packet.ai/v1` | `PACKET_API_KEY` |
| Other HTTPS-compatible endpoint | Set `EDUFLOW_CLOUD_MODEL` | Set `EDUFLOW_CLOUD_BASE_URL` | `EDUFLOW_CLOUD_API_KEY` |

Each credential is bound to its host: the `gemini` and `packet` default endpoints accept only `GEMINI_API_KEY` and `PACKET_API_KEY`, and `EDUFLOW_CLOUD_API_KEY` works only with a custom `EDUFLOW_CLOUD_BASE_URL`. A built-in provider refuses a base URL on any other host. To reach another endpoint, name a custom `EDUFLOW_CLOUD_PROVIDER`. A service that names `EDUFLOW_MODEL_PROVIDER` refuses to start when `EDUFLOW_CLOUD_PROVIDER` names any other provider, built-in or custom. Select a custom provider with `EDUFLOW_CLOUD_PROVIDER` alone. Set `EDUFLOW_CLOUD_REASONING_EFFORT` only when selecting a supported effort, and unset it for the final Run 5 Lite configuration. Gemini uses strict `json_schema` for explicit response schemas. Packet uses `json_object` for structured requests. The evaluator writes artifacts outside the repository, and a full run requires a matching 4/4 smoke report. [Windows setup and evaluator commands](docs/DEMO_RUNBOOK.md#gemini-benchmark)
