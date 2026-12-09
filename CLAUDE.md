# CLAUDE.md: EduFlow product checkout

@AGENTS.md

This checkout is the real EduFlow product for educational institutions. It tracks `origin/main` in `ssomemax/Eduflow`. Write code as if it will run against real student records and grades. The workspace-level `../CLAUDE.md` still applies. Read it first for the checkout map, the first-session checks, and the commit and push rules.

## Who this code serves

- Teachers, reviewers, and administrators who act on grades, academic-risk flags, and messages to students and families.
- A wrong grade or a silently dropped risk flag is worse than a visible error. When a choice comes up, a loud failure that a human can see and retry beats a quiet "best guess".

## Fail fast, not defensively

Put validation at the boundaries. Inside them, trust the types and let bugs surface.

- **Boundaries** are HTTP and CLI input, trigger and event payloads, model output, environment and config, the SQLite schema at startup, and external providers. Validate these strictly with Pydantic or explicit checks, and reject bad input with a specific error.
- **Config fails at startup.** A missing or invalid provider, model, token, or path must stop the process when it starts (`validate_model_config`, token-collision checks). Do not re-check config on every call, and never let a config error turn into a "model output" or "parse" failure.
- **Internal code trusts its callers.** Do not add `if x is None` guards, `getattr(obj, "field", default)`, `dict.get(key, fallback)`, or `try/except` around calls whose contracts already guarantee the value. Redundant defense hides the bug that broke the contract.
- **No silent fallbacks on data that matters.** Never default a missing score to 0, a missing rubric criterion to "met", a missing risk input to "not at risk", or an empty retrieval result to an answer. Missing required data raises an error or takes the documented fail-closed path (abstain, `PENDING_APPROVAL`, reject).
- **Catch narrowly and keep the cause.** Catch only the exception type that you can handle at that layer. Re-raise with `from error`, never `from None`. Do not write `except Exception: pass` or `except Exception: log` and continue, except in top-level per-task handlers that record a failed task and its reason.
- **Fail closed is a product decision, not a reflex.** The existing fail-closed paths are deliberate: the deduction/score mismatch check, evidence gates, rubric bounds, abstentions, and the approval ledger. Keep them, and keep their error codes precise. Do not add new "fail closed" branches that swallow unexpected errors into a generic rejection. Unexpected errors should crash the task with a traceback.

## Production obligations

- **Auth is never optional.** Every route that reads or changes student data requires a role token. If a token is not configured, the server refuses to start; it never serves the route unauthenticated. Operator, Reviewer, and Event Source stay separate.
- **Effects stay behind human approval.** Grade changes and deliveries go through `PENDING_APPROVAL`, then a reviewer decision, then idempotent execution with an audit receipt. Do not add a bypass, a "dev mode" auto-approve, or a retry path that can replay an effect.
- **Exact arithmetic.** Academic risk uses `fractions.Fraction`. Do not introduce floats into comparisons, thresholds, or stored grades.
- **Student data.** Fixtures and tests use synthetic data only. Do not log raw student content, tokens, or model prompts that contain student work at INFO or higher. Keep `.env`, `*.db`, and `external-evidence/` out of Git.
- **Schema and migrations.** Changes to SQLite tables must keep existing ledgers readable and restart reconciliation correct. Add a regression test for an interrupted task across the change.
- **Concurrency.** Keep the scheduler bounds (3 active, 32 queued, timeouts) and the late-result discard. File locks and the approval ledger must stay correct on Windows and POSIX.

## Tests

- Fix a failing test by fixing the code, or by changing the test only when the requirement itself changed and `docs/decisions.md` records why. Do not loosen assertions, add `skip`/`xfail`, or widen tolerances to get green.
- For each fail-fast path you add, add a test that asserts the specific exception or error code, not just "it failed".
- Frozen evaluation cases and hashed fixtures are read-only. Preserve their LF bytes.

## Before you hand back work

Run the full suite from `AGENTS.md`. Then review your own diff for defensive patterns: broad `except`, `from None`, defaults on required fields, per-call config re-checks, and new fallbacks. Report each one you kept and why. Do not commit, push, or run paid evaluations without the user's explicit go-ahead.
