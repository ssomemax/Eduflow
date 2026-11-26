# EduFlow handoff from Codex to Antigravity

Prepared 2026-11-25. The D8.1 engineering checkpoint is ready to carry forward.
Full P2 release acceptance remains open.

## Start here

- Open the existing checkout at `D:\Projects\Eduflow` in Antigravity and give
  the agent this file. Read [AGENTS.md](AGENTS.md) and the repo's
  [ub-mode workflow](.agents/skills/ub-mode/SKILL.md) before making code changes.
- Start from `b032cc0e00cc61826f7b7403c88026ffc9e1d569` on `main`. At handoff,
  the only new working-tree file is this handoff. The Git index is empty.
  The local `origin/main` tracking ref is `d3620a2`, two commits behind:
  `998cad5` (D8 LangGraph integration) and `b032cc0` (D8.1 Evidence Gate
  and scoped risk citations). A checkout from that tracking ref alone omits
  both checkpoints. For a different machine, explicitly transfer the local
  commits, such as with a Git bundle, or obtain authorization to push them.
- Treat the root README status line as historical. It still describes the P1
  scaffold. Use the commits and verification records below for current status.
- The user owns project design and scope. The user defined requirements,
  acceptance criteria and approvals. Codex implemented the authorized D8/D8.1
  changes, synthetic fixtures, tests, verification runners and documentation.
  Ask for the next operation before starting D9 or widening scope. Commit or
  push only when explicitly authorized.

## Codex operations completed

| Checkpoint | Work and location |
| --- | --- |
| `d5b480b` through `52228bf` | Ollama chat, structured responses, Q&A tools, SQLite storage, document retrieval and the D5 schedule-path repair. |
| `827e2cb`, `eb8fd03` | Bounded Q&A execution with repeated-tool detection. Added grading and lesson-preparation Workers. |
| `998cad5` | Typed LangGraph routing, scoped Worker adapters, batch grading and ordered results. Lesson Planner/Executor repairs and structured failure handling. D8 engineering and positive integration passed. Both historical live unsupported-evidence cases failed. |
| `b032cc0` | D8.1 explicit lesson operation, independent synthetic authority, query-bound verified receipts, deterministic counts, provider-free terminal outcomes, Graph injection, sanitized rejection events and the shared citation catalog. |

See [D6 verification](evals/D6_VERIFICATION.md),
[D7 verification](evals/D7_VERIFICATION.md),
[D8 verification](evals/D8_VERIFICATION.md), and the
[D8.1 engineering checkpoint](evals/D8_1_IMPLEMENTATION.md#d81-engineering-checkpoint).

## Where to work

| Area | Entry point |
| --- | --- |
| Chat API | [api.py](src/eduflow/api/api.py), FastAPI `POST /chat` |
| Graph and Router | [graph.py](src/eduflow/orchestration/graph.py), [routing.py](src/eduflow/router/routing.py) |
| Worker contracts | [specialist_schemas.py](src/eduflow/workers/specialist_schemas.py) |
| Evidence authority and gate | [evidence_gate.py](src/eduflow/workers/evidence_gate.py) |
| Lesson dispatch and citations | [lesson_preparation.py](src/eduflow/workers/lesson_preparation.py) |
| Model calls and rejection audit | [specialist_runtime.py](src/eduflow/workers/specialist_runtime.py), [rejection_metadata.py](src/eduflow/workers/rejection_metadata.py) |
| SQLite ledger | [sqlite_store.py](src/eduflow/storage/sqlite_store.py) |
| D8.1 fixtures and tests | [freeze.json](data/synthetic/d8_1/freeze.json), [authority.json](data/synthetic/d8_1/authority.json), [invocations.json](data/synthetic/d8_1/invocations.json), [test_evidence_gate.py](tests/test_evidence_gate.py) |

The application supplies the authority independently of request and model data.
`ATTAINMENT_COUNT` accepts only the supported verified count operation. Its
success and rejection paths persist terminal outcomes without a provider client,
token measurements, plans or replans. Provider and storage failures propagate
separately. Risk preparation uses an authority-verified pinned case. The Planner,
Executor and replan calls share the same exact citation catalog. The Worker
validates membership and keeps rejection diagnostics bounded and sanitized.

The graph is a separate programmatic entry point. The existing chat route,
worker ledger and graph integration establish only part of the end-to-end P2
architecture. See [requirements](docs/requirements.md),
[workflows](docs/workflows.md), [contracts](docs/contracts.md), and
[acceptance](docs/acceptance.md) before extending those boundaries.

## Reproduce the local baseline

Use Python 3.12 and the committed `uv.lock`. The handoff check ran under
Python 3.12.14. For an existing working checkout, run the test command directly.
For a fresh Windows environment, create the project environment first.

```powershell
uv sync --locked --python 3.12
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
git diff --check
git diff --cached --check
```

The complete suite passed **272 tests in 9.91s** at the handoff, including
the guard for all **22 frozen and historical file hashes**. The prior closeout
also checked staged fixture bytes and historical Git blobs. The suite uses
synthetic fixtures and mocks and does not require Ollama.

For live chat on the existing local provider, configure the model in the shell:

```powershell
$env:EDUFLOW_MODEL = 'qwen3.5:9b'
$env:EDUFLOW_OLLAMA_URL = 'http://127.0.0.1:11434'
.\.venv\Scripts\python.exe -m uvicorn eduflow.api.api:app --host 127.0.0.1 --port 8000
```

Check Ollama's model availability before live tests. The controlled D8.1
runs used `qwen3.5:9b`, non-streaming, `think=false`, temperature 0, seed 42
and a 120-second per-call timeout. The verification runner applied these
controls to live requests. Treat them as recorded evaluation settings.
Optional BGE retrieval needs local weights and extra embedding dependencies
outside the core lockfile. See [D8 verification](evals/D8_VERIFICATION.md)
for the host setup. Historical D7/D8 smoke runners are frozen artifacts.
Use the D8.1 typed invocation manifest for current-contract verification.

## Verification evidence to carry forward

- **12/12** frozen attainment cases passed. The supported case counted **2/3**
  with references covering the entire cohort. The other 11 produced audited
  insufficient-evidence outcomes. **4/4** Direct/Graph comparisons matched.
  Deterministic cases ran with model configuration removed, zero model calls,
  zero HTTP clients and null input/output token counts.
- The first D8.1 live matrix preserved four connection failures. After Ollama
  returned, three generation workflows completed. `DEV-RISK-01` failed on
  semantic evidence-reference validation. The historical rejected values were
  not retained.
- After the citation repair, `DEV-RISK-01` and ordinary preparation both
  completed once, with four accepted steps and zero replans each. The risk
  result cited all seven pinned records and addressed attendance and grade
  recovery. It took 72.406s and used 9,950 input / 1,943 output tokens over
  five calls. Ordinary preparation took 45.719s and used 5,114 / 1,282 tokens
  over five calls. No authoritative student facts, grades or feedback changed.
- Detailed run JSONs are outside Git in the shared EduFlow documents folder:
  `EduFlow-D8.1-Final-Verification.json`,
  `EduFlow-D8.1-Live-Resume.json` and
  `EduFlow-D8.1-Citation-Repair.json`. Copy them separately if another machine
  needs the audit evidence. Preserve historical failures and hashes. Keep
  `.env`, credentials, `.venv`, runtime databases and generated runs out of
  source control. Use only synthetic learner data.

## Open acceptance work

1. **P1 Trigger end-to-end.** The verified risk path consumed an already
   pinned decision. Trigger dispatch, event deduplication, downstream approval
   and simulated delivery still need implementation and end-to-end evidence
   under the P1 contracts. CLI and the complete P2 interface/approval acceptance
   are also open.
2. **Reliability.** The historical grading timeout remains unresolved. The
   lesson limit remains four plan steps, up to six step attempts and one
   replan. Targeted live success used zero replans. Live replan reliability
   and compatibility with future orchestrator deadlines remain unverified.
3. **Educational quality.** The earlier false treatment of `1/3 = 3/9`
   did not recur in the targeted replay. The replay still offered `3/6` and
   `4/8` as two correct answers in a single-answer item, and the attendance
   pledge was inflexible. Ordinary preparation overstated the guarantees of
   private fields and public methods.
4. **P2 release evidence.** Follow the full
   [acceptance specification](docs/acceptance.md), including concurrency,
   shutdown/restart, approval and real-model evaluation gates. Record the
   exact revision, settings, failures and scope of every reported result.
