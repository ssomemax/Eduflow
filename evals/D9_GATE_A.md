# D9 Gate A1/A2 checkpoint and approval handoff

The implementation stops at the A2 review boundary. The two-process interrupt
test is a persistence probe with synthetic data, independent of business
approval. A3–A8 acceptance remains pending.

## A1 checkpoint foundation

Set `EDUFLOW_CHECKPOINT_DB` to a local SQLite file to enable the lifespan-owned
graph. Its business database path comes from `EDUFLOW_BUSINESS_DB` and defaults
to `data/eduflow.db`. Keep the two paths distinct. With checkpointing disabled,
the existing application and graph behavior is preserved. The checkpointed
`invoke_graph` entry point takes an explicit `thread_id` from its caller.
Workflow ownership, resume authorization and thread allocation are later
application service responsibilities.

`open_checkpointer` manages an async SQLite connection and uses
`AsyncSqliteSaver`. The state serializer allows the application graph record
classes needed by the current topology. Pickle fallback is disabled. The
retriever and EvidenceAuthority remain dependencies outside the graph state.

The lock adds `langgraph-checkpoint-sqlite 3.1.3`, `aiosqlite 0.22.1` and
`sqlite-vec 0.1.9`. The first two are declared dependencies because the
lifecycle constructs the async connection and passes the serializer explicitly.
LangGraph `1.2.24` and checkpoint core `4.3.2` keep their previous lock records.
Every other pre-existing third-party lock record was also preserved.

## A2 physical schema

The initializer adds the following tables atomically to the existing business
database. It leaves historical Worker ledger rows intact.

| Table | Identity and storage |
| --- | --- |
| `proposed_actions` | Primary `action_id`, unique `(origin_type, origin_id, proposal_key)`, canonical proposal JSON with matching indexed fields. Update and delete are blocked. |
| `approval_requests` | Primary `approval_id`, unique `action_id`, stable indexed `thread_id`, correlation and creation time. A thread may hold sequential approvals. State, decision link and execution time have structural checks. |
| `approval_decisions` | Primary `decision_id`, one row per approval, unique `(reviewer_id, idempotency_key)` and scoped approval/action/correlation foreign key. Rejection requires a reason. Records are immutable. |
| `approval_execution_receipts` | Primary `action_id`, one row per approval, exact decision and approval/action/correlation foreign key, typed effect reference serialized to JSON. Receipts are immutable. |
| `approval_audit` | Append-only events linked to approval/action/correlation, with optional safe error code. |

Enable `PRAGMA foreign_keys=ON` on **each** service connection before beginning
transactions. Typed input supports only `CHANGE_RECORDED_GRADE` and
`RELEASE_MESSAGE`. It binds grade effects to submission/rubric versions and
expected grade revision or absence. Message preconditions distinguish grading
feedback, pinned risk and an ordinary reviewed lesson draft. Exact text
remains in the immutable proposal. The public decision model excludes reviewer
identity. Only a trusted boundary should construct the reviewer principal.

## A3 transaction handoff

`ApprovalService(db_path)` provides these intentionally unimplemented functions:

- `accept_proposal(proposal, *, thread_id) -> ApprovalRequest`
- `get_approval(approval_id, *, principal) -> ApprovalRequest`
- `record_decision(command, *, principal) -> ApprovalDecision`
- `execute_action(action_id, *, principal) -> ExecutionReceipt`

Suggested sequence for the student-owned service:

1. Resolve proposal provenance against a completed, authorized task, including
   Worker type and source scope. Create the immutable proposal, pending approval
   and creation audit in one transaction. Canonical identical replay returns
   the original request. For A5, expose this write through the result-completion
   transaction so the result and all pending approvals commit together.
2. Authenticate the principal at intake. In a write transaction, check
   the reviewer/idempotency key and exact approved proposal before any state
   transition. Insert one decision, update the matching pending request and
   append the transition audit in the same commit. Keep effect execution separate.
3. For execution, check the existing receipt first after authorization. If
   absent, verify the approved decision and current target revisions while
   holding the same transaction used to write the effect. Commit the effect,
   receipt, execution audit and `EXECUTED` state together. A stale or failed
   attempt leaves `APPROVED` and has no business effect. Resolve an uncertain
   commit by querying the original action ID before claiming failure or retrying.

The DDL guards identity and record shape. Authentication, provenance, transition
eligibility, current-version checks and effect tables/writes belong to A3. Later
graph integration must bind the current interrupt to the ledger approval
and recover checkpoint progress from the durable decision without executing an
effect. Edits create a replacement proposal and a new approval.

## Verification and authorship

- Full run: **283 passed, 2 expected failures** in 13.85s. All 272 baseline
  tests passed. New passing cases cover checkpoint recovery, fan-out state,
  database separation and approval schema/record invariants.
- Two strict A3 specifications fail with `NotImplementedError` under
  `--runxfail`: canonical proposal acceptance and separate approval/execution
  replay. Both currently stop at proposal acceptance. Seed authoritative task,
  submission, rubric and grade records when implementing their business path,
  then remove the expected-failure markers as those operations become available.
- The D8.1 frozen hashes and the untracked handoff file matched their originals.
  No live model calls, approval effects, Trigger work, commits or pushes occurred.

The student defined the frozen contracts and approved A1/A2 scope. Codex
resolved the dependencies, authored the checkpoint foundation, typed records,
additive DDL, service stubs and tests, then ran the verification above.

## A3 Approval Service implementation

The student supplied the P1 requirements, defined the stage boundaries and
authorized Codex to implement A3. Codex authored the domain schema, service,
target checks, tests and this verification record.

`accepted_approval_tasks` is an application-owned record of a completed,
accepted task. It binds Worker type, correlation, thread and the exact
proposals. A3 tests seed this boundary from synthetic authority fixtures.
Future result collection will populate it after validating a successful
Worker result. Task provenance is checked independently of the submitted
proposal. Versions and scope are resolved through the current submission,
immutable rubric-version, recorded-grade, approved-recipient and reviewed
draft tables. Simulated deliveries are local rows with a unique action ID.
Risk-message proposals fail closed until Gate C supplies live authoritative
risk freshness checks.

The service implements `authenticate_reviewer`, `accept_proposal`,
`get_approval`, `record_decision` and `execute_action`. A configured demo
credential issues an in-process principal. A freely constructed principal or
a principal issued by another service instance cannot access approvals.
Credentials are neither stored in SQLite nor included in decisions.

Each mutation uses a fresh connection with foreign keys enabled. Proposal,
pending approval and acceptance audit commit together. The internal proposal
helper requires a caller-owned open write transaction so later result
collection can share it. A decision commits with its guarded business outcome
and audit. Grade or message execution is a separate authorized transaction.
The write transaction checks the canonical receipt before checking current
target revisions. A new effect, receipt, EXECUTED state and audit commit
together. On a pre-commit failure the effect rolls back and APPROVED stays in
place. An uncertain commit is resolved through a fresh read of the original
action ID. With storage unavailable, the result remains explicitly unknown.

The full suite passed **313 tests** in **15.92 seconds**. All **37 approval
tests** passed under `--runxfail`, including both former expected failures
with their original assertions plus authoritative fixtures and effect checks.
Temporary on-disk SQLite tests verified exact proposal and decision replay,
conflicts, untrusted reviewer rejection, zero effects before approval,
separate feedback authorization, exact message body retention, grade revision
4 advancing to 5 once, stale targets, rollback after either effect write,
lost commit acknowledgement, and unresolved acknowledgement with safe replay.
Barrier-based concurrency tests left one decision or one grade effect and
receipt. A separate process opened the ledger and left pending and approved
actions untouched. No live model calls or external deliveries were made.

A4 edited proposals and A5 graph review integration remain pending, as do
API adapters, triggers and the global scheduler. The pinned risk fixture
cannot establish current evidence freshness for message execution.

## A4 replacement contract and student transaction handoff

`ReplaceFeedbackInput` contains only `original_approval_id`,
`original_action_id`, `edited_body` and `idempotency_key`. It preserves the
exact body, including surrounding whitespace, and rejects blank, oversized
and non-string bodies. Caller-supplied reviewer, target, recipient and
precondition fields are rejected. The proposed service signature is
`replace_feedback(command, *, principal) -> ApprovalRequest`.

The additive `approval_feedback_replacements` table links one original to
one successor and scopes both ends to the same correlation ID. The original
link references the supersession decision and the successor link references
the new approval. Link rows are immutable. The link is the durable operation
marker for replay. The edited text itself lives only in the replacement
proposal.

Implement the transaction in this order:

1. Authenticate the supplied principal using the existing boundary and
   revalidate the typed command. Under one `BEGIN IMMEDIATE`, resolve
   `(reviewer_id, idempotency_key)` in the existing decision table. A recorded
   supersession plus matching original identities and exact stored successor
   body returns the existing successor. All other same-key uses return
   `IDEMPOTENCY_CONFLICT`. Update ordinary decision replay to reject a key
   linked to a supersession even if a normal rejection command has identical
   fields.
2. Load the original approval and require the supplied action ID,
   `PENDING_APPROVAL` and grading feedback. Reuse live target verification.
   Derive the replacement from the stored proposal and change only the body,
   proposal key and action ID. Preserve target, preconditions, provenance,
   thread and correlation. Give the successor a new pending approval ID.
3. Extract a transaction-aware insert helper from ordinary proposal
   acceptance. Both paths can use it after verifying provenance. For an edit,
   provenance flows through the authenticated original and immutable lineage.
   The successor body will not match the original Worker-proposal snapshot,
   so do not call the ordinary exact-provenance lookup or rewrite that
   snapshot to make it match.
4. Use the existing decision writer to store `REJECT` with
   `SUPERSEDED_BY_REPLACEMENT` for the original, keyed by the editing
   reviewer's idempotency key. Insert the lineage and
   `FEEDBACK_REPLACEMENT_CREATED` audit before committing. Keep all writes on
   the same connection. A competing replacement or ordinary original approval
   serializes under the same write lock. If a write fails, neither the
   rejection nor the successor may survive.
5. Use the existing decision and execution operations for the successor.
   Approval must name the new action. The separate execution checks
   current target revisions and writes only the exact approved message
   body. The edit and approval paths have no grade or message effects.

Verification at this checkpoint: 313 baseline tests passed before scaffolding.
The post-scaffold suite reported **322 passed, 11 expected failures**. The nine
new passing cases cover strict command validation and text preservation.
Targeted `--runxfail` confirmed all eleven transaction specifications stop
at the intentional service stub. They cover immutable lineage, exact
delivery after fresh approval, replay, conflicting keys, concurrency,
authorization, ineligible actions, rollback and current target checks.
Those transaction outcomes remain unverified.

### A5 read-only integration review

Graph aggregation checks task/result identity and ordering and returns an
in-memory result. The Worker ledger records run diagnostics in its own
transactions. Neither owns the authoritative result-completion transaction.
For A5, introduce a result-completion service with an existing write
connection. For each accepted result, persist the terminal accepted result
and its trusted task/proposal snapshot, then call
`_accept_proposal(conn, proposal, thread_id=...)` for its canonical pending
approvals before committing. The helper participates without a separate
commit. This gives D10 the same boundary to call when it owns task completion.
Incomplete and failed results must not create approvals.

The current synthetic task authority is fixture-fed. A5 still needs a
durable accepted result and provenance write, stable task/correlation/thread
ownership, and server-built action inputs from validated Worker drafts and
authoritative domain rows. Grading returns an advisory score and feedback
draft, while Lesson returns preparation material. Neither currently emits
typed approval candidates. Risk-message freshness also remains gated on
Gate C. Pause and resume integration belongs after the business transaction
and outside the existing Worker fan-out.

The student owns the replacement transaction implementation. Codex inspected
the existing code, added the command, lineage schema, service stub and tests,
and documented the transaction and A5 integration seams.

### A4 implementation and verification

After the student authorized implementation, Codex implemented
`ApprovalService.replace_feedback` and converted all eleven pending
transaction specifications to ordinary tests. The service authenticates the
editor before replay lookup. One write transaction verifies the pending
original and live target, writes the new immutable proposal and pending
approval, rejects the original with `SUPERSEDED_BY_REPLACEMENT`, and records
lineage and audit. The accepted Worker snapshot is unchanged. Ordinary
decisions and replacement requests share the same reviewer idempotency key
scope, and cross-operation key reuse conflicts in either direction.

The targeted suite passed **22 A4 tests**. The full suite passed **335 tests**
in 16.15s, preserving all 313 prior passing tests. On-disk tests verified
replay from a newly constructed service, one successor with competing
edits, and a single winner between replacement and original approval.
Injecting an audit-write fault after the lineage insert rolled back the
successor, original rejection, audit and lineage. A retry with the original
key succeeded after the fault was removed. A stale original was rejected
at edit time, and a stale replacement was rejected at execution time.

The fresh approval test produced one local delivery with the exact edited
body and original recipient after one separate execution. Replacement and
approval produced zero deliveries and no recorded grade changes. No live
model calls were made. The A5 read-only integration findings still apply:
the result-completion transaction, authoritative proposal ingestion and
graph review wiring remain future work.

## A5 authoritative completion and persistent review

The student approved the Phase 1 design and delegated A5 implementation.
Codex implemented the completion schema and service, optional graph wiring,
review controller and tests. The existing non-A5 graph and FastAPI routes
remain on their original path.

**Authoritative completion.** The trusted fixture entry point
`CompletionService.admit_fixture` pins task, request, correlation, thread,
Worker input and any explicitly authorized synthetic feedback recipient. Grade
preconditions capture the current grade revision or explicit absence. The
graph binds routed tasks to those rows and claims the thread once before
Worker dispatch. Grading proposals derive from validated Worker criteria,
score and draft, with authoritative submission, rubric, grade and recipient
checks. Q&A and Lesson outcomes create no approval proposals in this slice.
The existing Worker run tables remain internal telemetry.

`CompletionService.complete` uses one `BEGIN IMMEDIATE` per task. It compares
a replay fingerprint with the immutable result, verifies result and proposal
scope, then writes the authoritative terminal result, accepted proposal
provenance, pending approvals and completion audit on one connection.
`_accept_proposal` uses that connection without committing. Invalid proposals
roll back acceptance. The graph can separately record a safe terminal
failure. Incomplete outcomes map to P1 terminal failure at this boundary and
retain the original diagnostic outcome in the Worker ledger. A result
database or checkpoint failure does not authorize an effect.

**Persistent review.** Build the opt-in graph with a `CompletionService` and
`AsyncSqliteSaver`, then use its single application-owned `ReviewWorkflow`
instance. The graph completes before reviewing and pauses once per action.
The controller validates the pending thread, approval, action, and interrupt
against the checkpoint and immutable ledger, commits the authenticated
decision, then resumes using a decision reference. The node verifies the
persisted decision and the controller's ephemeral resume context. A4
supersession consumes the original rejection and reviews the new action
independently. The controller serializes resumes per thread in one process.
All execution remains in the separately authorized A3 service.

**Recovery evidence.** The tests fail the real saver writes in both directions:
after completion has committed and after a decision has committed. Recovery
loads committed rows and moves only review. For a lost checkpoint with all
task results committed, it seeds state after the completion node on the
original thread and opens a new durable pause. It rejects an interrupted
thread whose Worker results are missing. Replay of a consumed interrupt is
recognized while its checkpoint receipt remains. With a discarded checkpoint,
the caller recovers the current review before submitting another decision.
Two separate Python processes opened the same databases and advanced the
actual EduFlow grading approval from grade to feedback; the Worker tally was
one. Concurrent resumes yielded one accepted decision. All review, restart
and fault tests recorded zero grade rows, deliveries and execution receipts.

**Verification.** 19 targeted A5 tests passed. The full suite passed **354 tests
in 21.35s**, including all 335 prior tests. No live model calls were made.

**Limits.** This is a fixture-fed internal service seam. Production admission
and lifecycle wiring are pending. The controller assumes one process owns
review, and does not introduce a scheduler or an automatic replay policy.
A6 public authorization adapters and A7 consolidated acceptance remain
pending. Gate C must supply authoritative risk freshness before risk-message
execution can be enabled.

## A6 HTTP and CLI approval interfaces

The student authorized the bounded A6 adapters. Codex implemented the shared
application boundary, lifecycle and shutdown ownership, server-resolved
decision continuation, HTTP/CLI translation and interface tests.

Set `EDUFLOW_REVIEWER_ID` and `EDUFLOW_REVIEWER_TOKEN` through trusted
configuration to enable approval. Both are required when configured, as is
`EDUFLOW_CHECKPOINT_DB`. Configure `EDUFLOW_BUSINESS_DB` to select the
separate business ledger. FastAPI uses `data/eduflow.db` if that variable is
unset. With both reviewer settings absent, approval operations fail closed
and the prior chat and optional checkpoint behavior stays available.

FastAPI owns one approval application and review controller per process.
It authenticates each call with a bearer credential, including replays.
The adapters derive the reviewer from trusted configuration. Shutdown
closes admission to the approval boundary, drains tracked operations
(including operations whose request was cancelled), then closes the saver.
Neither credentials nor live handles are inserted into graph state.

The CLI uses `python -m eduflow.cli approval <command> <id>` with explicit
business/checkpoint paths. It uses `EDUFLOW_CLI_REVIEWER_TOKEN` or a hidden
interactive prompt. There is no credential argument. Decision and edit
commands read one strict JSON object from stdin, with the same fields as
their HTTP bodies. The CLI owns its store pair for the duration of the
command. Use a separate pair while FastAPI is active, or the same pair only
after FastAPI has stopped. This is the existing single-owner P1 rule.

| HTTP | Equivalent CLI command | Contract |
| --- | --- | --- |
| `GET /approvals/{approval_id}` | `get APPROVAL_ID` | Exact stored proposal and current approval. |
| `POST /approvals/{approval_id}/decision` | `decide APPROVAL_ID` | Body: `action_id`, `idempotency_key`, `decision` and optional `reason`/`comment`. Rejection requires a reason. The server verifies the current pause and commits a decision before advancing review. |
| `POST /approvals/{approval_id}/replacement` | `replace APPROVAL_ID` | Body: `original_action_id`, `edited_body`, `idempotency_key`. Returns the new pending approval. |
| `POST /approvals/{approval_id}/review/recover` | `recover APPROVAL_ID` | No body. Resolve the ledger's thread and explicitly recover the pending review, including a superseded action's successor where applicable. |
| `POST /actions/{action_id}/execute` | `execute ACTION_ID` | No body. Execute the authorized action via Approval Service or return its canonical receipt. |

Decision input contains no graph thread, interrupt or resume fields. The
controller resolves those from the ledger and checkpoint under the thread
lock. Review responses return only the thread and pending approval/action
IDs. Read the exact proposal using the authenticated lookup operation.

| HTTP status | Meaning |
| --- | --- |
| 200 | Successful operation, including a known receipt or identical replay. |
| 403 | `FORBIDDEN` |
| 404 | `NOT_FOUND` |
| 409 | Business conflict, including `INVALID_PROPOSAL`, `APPROVAL_REQUIRED`, `INVALID_APPROVAL_STATE`, `IDEMPOTENCY_CONFLICT`, `STALE_TARGET` and `INVALID_REVIEW_RESUME`. |
| 422 | `INVALID_INPUT`, with no request input echoed. |
| 503 | Unavailable storage or continuation, or `EXECUTION_OUTCOME_UNKNOWN`. Retry resolution of an unknown effect by the original action ID. |

Both transports return safe JSON. Errors include the ledger correlation ID
when the authenticated operation can resolve it. The CLI exits zero on
success and one on error or incomplete continuation. A decision failure
before commit returns the ordinary error envelope. A known decision commit
followed by a failed resume returns the canonical decision with
`decision_committed: true` and `continuation_error`, using HTTP 503 or CLI
exit one. Recover explicitly. A lost effect acknowledgement with successful
readback returns the original receipt and normal success.

**Verification.** All **11 interface tests** and **365 total tests** passed.
Tests ran the actual FastAPI lifespan and switched ownership from FastAPI
to separate CLI processes and back. Parity covered the exact proposal,
decision, replacement, review recovery and receipt. Concurrent HTTP
requests left one decision or one grade revision and receipt. Approved
replacement feedback produced one local delivery containing the exact
edited text. Rejection, stale targets, restart, review and approval alone
produced no new effects. Fault injection covered pre-commit rollback,
a committed decision with a failed checkpoint, and both resolved and
unresolved effect acknowledgements. The shutdown test verifies that a
disconnected request's owned operation completes before saver closure.
Frozen hashes and both whitespace checks passed. No live model calls were
made and no public task-start or Trigger endpoints were added.
