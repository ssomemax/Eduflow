# EduFlow D9 Gate B handoff for Antigravity

Prepared 2026-11-26. This file continues the committed D9 Gate A checkpoint
and the unstaged D9 Gate B2 implementation. It does not authorize scope beyond
the next approved Gate B operation.

## Repository checkpoint

- Branch: `main`.
- Committed baseline: `35878c9` `feat: add persistent human approval and idempotent action execution`.
- Local branch state: three commits ahead of `origin/main`. The remote-tracking
  tip is `d3620a2`.
- Gate A is committed. It added persistent human approval, immutable proposals,
  idempotent action execution, persisted review state, FastAPI and CLI approval
  interfaces, and the frozen A7 evaluation.
- Gate B2 changes are intentionally unstaged. The index is empty.
- `ANTIGRAVITY_HANDOFF.md` predates D9 and remains unmodified. Its SHA-256 is
  `3ec29ba6b641ebc0ba4cda5c65e911dc99f1fa8572a57fead46df033e1b14026`.

Before changing code, read `AGENTS.md`, `.agents/skills/ub-mode/SKILL.md`,
`docs/contracts.md`, `docs/workflows.md`, `docs/architecture.md`, and
`docs/evaluation.md`. Treat those contracts as authoritative over this
handoff. Preserve the dirty Gate B2 work. Do not reset, discard, stage, commit,
or push without a user instruction.

## Current verified state

The latest Gate B2 verification was:

| Check | Result |
| --- | --- |
| Focused assignment event tests | 57 passed |
| Full regression suite | 422 passed in 29.99 seconds |
| Historical frozen hashes | 22/22 matched |
| Gate A7 manifest SHA-256 | matched |
| Git whitespace checks | passed |

The B2 tests are deterministic and use independent on-disk SQLite connections.
They do not call a model, invoke the grading Worker, start a scheduler, create
HTTP endpoints, or make sensitive effects.

Run the following after any Gate B change:

```powershell
.\.venv\Scripts\python.exe -B -m pytest tests/test_assignment_event_foundation.py -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
git diff --check
git diff --cached --check
```

## Gate A components to reuse

| Responsibility | Existing code |
| --- | --- |
| Approval and effect execution | `src/eduflow/approval/service.py`, `targets.py` |
| Trusted result completion and pending approvals | `src/eduflow/orchestration/completion.py` |
| Durable human review | `src/eduflow/orchestration/review.py` |
| Graph and deterministic typed routing | `src/eduflow/orchestration/graph.py`, `router/routing.py` |
| Business SQLite initialization | `src/eduflow/storage/sqlite_store.py` |
| Gate A interfaces | `src/eduflow/api/approvals.py`, `src/eduflow/cli/__main__.py` |
| Gate A handoff and evidence | `D9_GATE_A_HANDOFF.md`, `evals/D9_GATE_A.md`, `evals/D9_GATE_A7_REPORT.md` |

The business ledger owns accepted results, proposals, approvals, decisions and
execution receipts. LangGraph checkpoints remain in the separate checkpoint
database. Workers never receive direct grade-change or message-release
capabilities.

## Unstaged Gate B2 implementation

| File | Role |
| --- | --- |
| `src/eduflow/triggers/schemas.py` | Strict `TriggerEvent`, assignment payload, canonical receipt, and internal reservation records. Only `ASSIGNMENT_SUBMISSION` is accepted. |
| `src/eduflow/triggers/errors.py` | Fixed safe Trigger errors and explicit unknown-commit flag. |
| `src/eduflow/triggers/sources.py` | Trusted synthetic source import and source resolution. Input events never supply authoritative submission evidence, rubric criteria, grade, or recipient policy. |
| `src/eduflow/storage/trigger_schema.py` | Additive immutable submission/rubric records, canonical event ledger, aliases, reservation, and audit DDL. |
| `src/eduflow/orchestration/completion.py` | `stage_task_snapshot(conn, ...)` writes the trusted task snapshot on an already open transaction and captures current grade revision or absence. `admit_fixture()` delegates to it. |
| `src/eduflow/triggers/intake.py` | Implemented Gate B2 intake transaction. |
| `src/eduflow/storage/sqlite_store.py` | Loads the Trigger schema with existing ledger schema. |
| `tests/test_assignment_event_foundation.py` | 57 tests for contracts, authority storage, identity, aliases, concurrency, correction history, commit faults, and invariant rows. |

### Event identity

`AssignmentEventIntake.accept(raw_event, token=...)` authenticates a separate
event-source credential. Reviewer credentials never authorize event intake.

The transaction validates a strict event and computes canonical business
content from:

- event type
- entity ID and revision
- event and effective timestamps
- typed assignment payload

It intentionally excludes delivery aliases, correlation ID and receipt time.
The database resolves three identity dimensions independently:

1. event ID
2. idempotency key
3. `(event_type, entity_id, entity_revision)`

All existing identities must resolve to one canonical event with identical
canonical content. Matching new identities are persisted as aliases and return
the original canonical receipt with no dispatch grant. Crossed or conflicting
identities return `IDEMPOTENCY_CONFLICT`.

For a newly accepted current revision, one transaction persists the canonical
event, identity aliases, trusted grading snapshot, stable task/thread
association, local dispatch reservation, and audit events. A superseded
historical revision persists a `SUPERSEDED` receipt and audit without task or
reservation. A correction requires fresh delivery identities and receives a
new task/thread pair.

The internal `owner_attempt_id` permits the caller that created the committed
reservation to receive one local ownership grant. Replays receive no grant.
After a lost commit acknowledgement, the service reads back the original three
identities and canonical content. It returns the ownership grant only if the
stored attempt ID matches the live attempt. Failure to determine commit status
raises `PERSISTENCE_UNAVAILABLE` with `outcome_unknown=True`.

### Source authority and revisions

`seed_assignment()` is the trusted synthetic import path. It validates and
stores immutable submission revisions, complete rubric JSON, evidence map,
content reference, and optional authorized feedback recipient. It rejects
conflicting writes with `IDEMPOTENCY_CONFLICT`.

`resolve_assignment(conn, payload)` reads only committed authority records.
It classifies:

- missing permitted source or rubric as `NOT_FOUND`
- future or uncommitted revision, wrong ownership, content reference, scope,
  assignment, or rubric binding as `INVALID_EVENT`
- older committed revision as a valid superseded historical event

Current revision source checks and Gate A execution-time freshness checks are
separate. Existing pending grade and feedback proposals bound to a superseded
submission or rubric remain historical and fail execution with `STALE_TARGET`.

## Known boundaries

Gate B2 deliberately does not:

- invoke a Worker
- implement FastAPI event intake or HTTP 202
- implement CLI Trigger commands
- use `BackgroundTasks`
- claim scheduler admission, capacity, queue publication, deadlines, shutdown,
  retry, or restart reconciliation
- implement Gate C risk Trigger logic

The current guarantee is one durable local dispatch reservation and at most one
local ownership grant per canonical assignment event under the single-owner
SQLite deployment. It is not a queue or exactly-once Worker execution system.
D10 owns queue slots, admission, lifecycle transitions, deadline handling and
restart reconciliation.

## Recommended next operation

The next Gate B operation should add the local dispatch boundary only after
reviewing the B2 transaction:

1. Introduce an application-owned dispatcher that accepts an
   `InternalDispatchReservation`, reopens storage, and atomically claims the
   stored task before invoking the existing review workflow.
2. Construct the typed `GraphRequest(intent="GRADING", ...)` from the stored
   trusted snapshot. Do not run an LLM classifier.
3. Add deterministic Worker-mock tests proving one worker start for a winning
   reservation, durable terminal result persistence, and separate pending
   approvals.
4. Keep HTTP `202` and `BackgroundTasks` for the later interface operation.
   Use a real loopback HTTP test for acknowledgement timing when that operation
   is authorized.
5. Retain manual recovery for unstarted reservations. Do not add automatic
   replay, a watchdog, a durable outbox, or a scheduler in Gate B.

## Authorship and scope

The user supplied requirements, approved the B2 identity transaction design,
and authorized Codex to implement it. Codex authored the current Gate B2
schemas, storage, source resolution, transaction, and tests. All data remains
synthetic. No credentials, runtime databases, or generated external evidence
belong in Git.
