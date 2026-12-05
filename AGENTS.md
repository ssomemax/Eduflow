# EduFlow

## Tech Stack

- Python 3.12 (`>=3.12,<3.13`), FastAPI and Uvicorn for HTTP, LangGraph for worker graphs, and Pydantic v2 for validation.
- SQLite with aiosqlite and LangGraph SQLite checkpoints. uv manages dependencies via `uv.lock`, and Hatchling builds the package.

## Verification Commands

- Install locked dependencies with `uv sync --frozen`.
- Run the full suite in PowerShell with `.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function`. The D5 regression also needs the optional dense-retrieval dependencies in [the demo runbook](docs/DEMO_RUNBOOK.md).
- Run the risk-rule unit tests with `.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function tests/test_risk_rules.py`. Append `::test_repeating_fractions_evaluated_with_exact_rational_arithmetic` to select that test alone.
- Lint and typecheck have no configured project commands.
- Build the source distribution and wheel with `uv build`.

## Architecture Map

- `src/eduflow/api/` and `src/eduflow/cli/` expose FastAPI and CLI entry points.
- `src/eduflow/router/` routes requests, and `src/eduflow/orchestration/` owns scheduling, worker graphs, budgets, and checkpoints.
- `src/eduflow/workers/`, `retrieval/`, and `tools/` under `src/eduflow/` provide Q&A, grading, lesson preparation, evidence retrieval, and scoped course tools.
- `src/eduflow/triggers/`, `approval/`, and `storage/` under `src/eduflow/` handle event intake, reviewer decisions, idempotent effects, and SQLite persistence.
- `tests/` holds regressions, `evals/` holds acceptance harnesses and frozen benchmarks, and `data/synthetic/` holds synthetic fixtures.
- `docs/` holds system contracts and runbooks, and `scripts/` holds demo entry points.

## Hard Constraints

- Grade changes and simulated message deliveries require human reviewer approval. Approved effects execute idempotently through the SQLite approval ledger.
- Operator, reviewer, and event-source tokens must be distinct.
- Academic-risk grade comparisons use exact `fractions.Fraction` arithmetic.
- Shared fixtures contain synthetic data only. Preserve LF line endings for frozen fixtures that are hashed byte for byte.

## Skill Routing

- 需求模糊时，优先调用 `grill-with-docs` 与 `to-tickets`。
- 准备发布上线前，调用 `vibe-check-skill`。
