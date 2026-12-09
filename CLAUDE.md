# CLAUDE.md: EduFlow portfolio checkout

@AGENTS.md

This checkout is a portfolio piece. It shows interviewers how to engineer AI agents. It tracks `portfolio/main` in `ssomemax/Eduflow-Portfolio`. The workspace-level `../CLAUDE.md` still applies. Read it first for the checkout map, the first-session checks, and the commit and push rules. This checkout develops independently of `../Eduflow/`. Do not copy changes between them unless the user asks.

## Who reads this code

- Interviewers and engineers who will skim the README, run the browser demo, and open a few files, usually `model_client.py`, the workers, the scheduler, the approval ledger, and `evals/`.
- They are judging whether the author understands agent failure modes: invalid model output, budget and timeout limits, context isolation, side effects behind approval, and honest evaluation. Every change should make that understanding easier to see, not harder.

## Fail fast, not defensively

Defensive code reads as uncertainty about your own design. Show a clear contract and strict validation at the edges instead.

- **Validate at boundaries, trust inside.** Boundaries are HTTP and CLI input, triggers, model output, env and config, and providers. Validate there with Pydantic and specific errors. Internal functions trust their typed inputs, without `if x is None` guards, `getattr`/`.get` defaults, or `try/except` around calls that cannot fail by contract.
- **Classify failures correctly.** A config error (unknown `EDUFLOW_MODEL_PROVIDER`, missing `GEMINI_API_KEY`) is a `RuntimeError` at startup, never an `InvalidModelResponseError`. Model output errors are model errors, and infrastructure errors are infrastructure errors. A reviewer reading a failure code should know which layer broke.
- **No silent fallbacks.** Never turn a missing score into 0, a failed parse into an empty result, or a provider error into a canned reply. The deterministic demo mode is an explicit, opt-in replay, not a fallback when the live model fails.
- **Catch narrowly and keep the cause.** Use `raise ... from error`, never `from None`. Broad `except Exception` is allowed only in top-level per-case or per-task handlers that record the failure and its reason (eval runner, scheduler task wrapper).
- **Fail closed is part of the showcase.** Keep the deduction/score consistency check, evidence gates, rubric bounds, abstentions, and approval ledger. Their precise error codes (`deduction_score_mismatch`, `INVALID_MODEL_OUTPUT`, and others) are evidence of the design. Do not blur them into generic errors.

## Honest evaluation

- README and `evals/*.md` numbers must come from a recorded run with its model, settings, and worktree fingerprint. Update them only from a new recorded run. Keep failed gates and caveats visible (for example "human semantic sign-off pending").
- Do not tune prompts, validators, or thresholds against frozen cases to raise a score. Frozen cases and hashed fixtures are read-only. Preserve their LF bytes.
- Paid provider runs (Gemini) require the user's explicit go-ahead every time.

## Code that reads well in an interview

- Prefer small, named functions and explicit types over clever generality. Delete dead code and unused flags instead of guarding them.
- Name modules and errors after the concept they demonstrate (budget, scheduler, approval, evidence gate) so a reader can map the README architecture to files.
- Record any non-obvious design trade-off in `docs/decisions.md` with a short reason. Interviewers ask "why".
- Keep the bilingual UI consistent. The Chinese-first copy and its English switch change together.

## Demo stays runnable

- `scripts/workspace_demo.py` and `scripts/p2_demo.py` must run offline on a fresh clone, with synthetic data and deterministic replies by default. `--mode live` may need Ollama or a key, and it must fail at startup with a clear message when they are missing.
- Do not ship an unauthenticated route, even in the demo. The demo launcher prints role credentials instead.

## Tests

- Fix code, not tests. Do not loosen assertions, add `skip`/`xfail`, or widen tolerances to get green. For each fail-fast path, assert the specific exception or error code.
- Run the full suite from `AGENTS.md` before handing back work. Then review your own diff for defensive patterns: broad `except`, `from None`, defaults on required fields, per-call config re-checks, and new fallbacks. Report each one you kept and why. Do not commit or push without the user's explicit go-ahead.
