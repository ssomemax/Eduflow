# D8.1 student implementation map

Baseline: 998cad5. This is frozen data, field/interface scaffolding and intentionally
failing tests, not an implemented Evidence Gate. No provider calls were made.

## Ownership and current results

The student owns evidence validators, authority comparison, deterministic
counting, result invariants and Worker gate control flow. Codex prepared the
fictional data, field declarations, interfaces, failing tests and this map.
Codex did not implement those core functions or migrate live callers.

Baseline regression: 208 passed in 8.33s with tests/test_evidence_gate.py excluded.
New scaffold suite: 43 failed, 8 passed in 0.69s. The failures are deliberate:
LessonRequest still rejects the new fields, cross-field validators are absent,
LessonResult still requires a plan, authority/gate/diagnostic methods are stubs,
and the Worker/Graph do not accept the new dependency yet. Passing scaffold
cases cover frozen hashes, strict revision/bounds checks and existing no-plan
rejection; they do not establish Evidence Gate implementation.

## Frozen validation data

- data/synthetic/d8_1/authority.json: application-owned canonical scopes,
  cohort memberships, snapshot versions, record contents and pinned risk case.
- data/synthetic/d8_1/invocations.json: 16 explicitly typed invocations and
  expected outcomes. The authority was authored separately before the request
  copies and mutations; it is not constructed from incoming evidence.
- data/synthetic/d8_1/freeze.json: SHA256 values, baseline, encoding, provenance,
  validation policy and historical file hashes. UTF-8/LF is explicit for new data.

Authority SHA256: e42780e6fb1282b70071d45c8881da9a37251744158b7d057b2cbc2f84764eec
Invocation SHA256: 03e7516aeb94027fd307f4dcacf70f6cd6b3ad02d331f23114be3f526c9115f1

Coverage includes supported count 2/3 (A and C), missing snapshot, incomplete
cohort, modified outcome, stale record/snapshot/cohort revisions, tampered
expected membership, wrong scope/criterion version, canonical UNASSESSED,
ordinary preparation, fictional examples and DEV-RISK-01. The unknown-outcome
fixture has its own canonical authority entry. A caller changing MET to
UNASSESSED in the original fixture instead expects RECORD_CONTENT_MISMATCH.
Record revisions 3, 5 and 2 deliberately differ from snapshot revision 8.

DEV-RISK-01 pins three finalized unexcused sessions and scores 9/10, 16/20,
7/10 and 14/20, as documented in P1. Both reason literals and versioned refs
are retained. This fixture is not an implemented Trigger or proof of full P1
risk acceptance. The Worker must consume the pinned decision, not recompute it.

## Student implementation order

### 1. specialist_schemas.py: evidence and request validators

The new field declarations are before LessonRequest and reuse StrictRecord/Text,
so no circular schema imports or unrelated primitive refactor is needed.

Implement validators for:

- AttainmentQuery: unique expected IDs and consistent query fields.
- EvidenceSnapshot: unique record IDs/student IDs; no duplicate/conflicting rows.
- CanonicalAssessment: coherent canonical scope, membership, snapshot and records.
- RiskPreparationContext: UTC cutoff, unique reason codes and versioned refs.
- AttainmentCountResult: count equals unique MET IDs, bounded by cohort size;
  MET IDs belong to expected cohort; unique support refs cover the full cohort.
- EvidenceDecision: verified with no issues OR issues with no verified value.

Add required LessonRequest.operation: LessonOperation, with no default; add
attainment_query, evidence_snapshot and risk_context optional typed fields.
ATTAINMENT_COUNT requires a query. A missing snapshot remains valid input for an
audited gate rejection. Other operations reject incompatible query/snapshot
fields. Risk context belongs to generation paths. PREPARE may include examples.

The tests intentionally assign evidence scope/currentness comparisons to the
Gate, returning fixed issue codes. Do not accidentally reject the frozen
wrong_scope case as a structural parse failure before the Gate. Structural
malformation, invalid enums, invalid revisions and duplicate input identities
are validation errors. Trusted semantic comparisons belong at the Gate.

### 2. evidence_gate.py: ManifestEvidenceAuthority

Implement __init__, resolve_attainment and resolve_risk. Strictly load and check
the configured authority.json, validate its assessment and pinned-risk entries,
reject ambiguous duplicate lookup keys, and keep independent private snapshots.
Return deep independent copies (or an equivalent immutable view). Returning
None means no canonical scope/case exists. A missing/malformed manifest or
runtime failure raises EvidenceAuthorityError; never convert infrastructure
failure into evidence rejection. Do not load paths supplied in a request.

Attainment lookup uses course/assessment/criterion/cohort IDs, excluding caller
versions. This allows the Gate to report stale versions rather than treating
an old version as a missing authority entry. Verify contents as well as IDs and
versions; a shared record ID/revision does not authenticate modified outcomes.

### 3. evidence_gate.py: intake, comparison and counting

Implement parse_lesson_intake: missing operation means clarification (None),
while malformed explicitly typed input raises validation errors. The caller
turns None into explicit UNKNOWN/clarification; no text classification is used.

Implement check_evidence: resolve canonical scope, compare course/query/snapshot
scope, exact expected membership, cohort/criterion versions, snapshot identity
and revision, record IDs/revisions and full canonical record contents. Return
only bounded fixed EvidenceIssue codes with scoped references. Authority lookup
absence uses MISSING_AUTHORITY_RECORD. Check canonical consistency before
classifying unknown outcomes, so tampered UNASSESSED cannot pass as genuine.

Implement count_met only after successful verification. Use canonical outcomes,
count MET, treat NOT_MET as assessed evidence, and retain support refs for every
cohort member. Missing/UNASSESSED is insufficient; it is never equivalent to
NOT_MET. No LLM, grade calculation or risk detection is involved.

Implement validate_risk_context: compare incoming pinned context with the
configured authority, reject tampered identity/revision/reasons/scope/refs,
and return the verified context. Do not calculate attendance/grade rules.

### 4. specialist_schemas.py: LessonResult invariants

Add required kind: preparation / attainment_count / evidence_rejected.
Make plan nullable; add attainment_result and evidence_issues. Do not create a
placeholder plan. Implement mutually exclusive fields and invariants:

- preparation requires a plan. Completed IDs must be valid and unique; complete
  requires all required outputs. Preserve compatible results retained from
  older revisions by the existing replan rules.
- attainment_count has no plan, a validated count, complete=true, teacher review,
  no preparation steps/replans and zero model usage.
- evidence_rejected has no plan/count, nonempty fixed issues, complete=false,
  teacher review, zero steps/replans/model usage and INSUFFICIENT_EVIDENCE.

Do not put P1 QUEUED/RUNNING/task-state fields in LessonResult.

### 5. lesson_preparation.py: run_lesson boundary integration

Accept application-owned evidence_authority. Validate the request and branch
before provider-client creation. Deterministic counting must also work when
EDUFLOW_MODEL is absent: WorkerSession currently reads model configuration in
__init__, so the no-model branch needs a ledger-only lifetime using existing
store helpers, or an explicitly separated session initialization path.

Persist start and terminal outcomes through the existing ledger. Record gate
rejection as INCOMPLETE / INSUFFICIENT_EVIDENCE and calculation success with a
calculation-specific reason. Finish real infrastructure errors as failures or
propagate them under existing persistence policy. Never swallow cancellation.

Generation retains Planner/Executor budgets, strict output checks, ordinary
replans, plan identity, execution-time failure_code, and short transactions.
Validate risk context against authority without demanding attainment records or
unrelated optional learning context. Preserve all ordinary preparation behavior.

### 6. Graph dependency and explicit caller migration

Extend build_graph(..., evidence_authority=...) and pass that dependency only to
the Lesson adapter. Keep the authority outside graph state and model-owned input.
Direct and Graph must call the same Worker gate. Do not change grading/Q&A logic.

Migrate tests and eval callers explicitly: tests/test_specialist_workers.py,
tests/test_graph.py, evals/d7_smoke.py and evals/d8_smoke.py contain legacy lesson
inputs. Update constructor/helper inputs without weakening assertions. Preserve
historical JSON files: use new typed invocation manifests or explicit caller-side
adaptations for known preparation calls. Never infer operation from arbitrary
text, case-ID keyword rules, or an implicit PREPARE default. Record each migration.
The new frozen invocations already contain explicit operation fields.

### 7. rejection_metadata.py and validation hooks

Implement build_rejection_metadata. Emit at most 4096 encoded bytes with the
allowlisted keys used in tests: run_id, call_number, schema_version, stage,
error_code, field_paths, status, failure_code and usage. Stages are parse,
schema and semantic. Mask unknown keys/enums and normalize collection paths;
do not stringify arbitrary exceptions or retain validation input values.

Wire the helper into specialist_runtime.WorkerSession.call for parsing/schema
rejections and into semantic validate_step/validate_plan rejection boundaries.
Emit MODEL_OUTPUT_REJECTED exactly once for the failing call; retain actual
provider usage. No raw text, headers, thinking/reasoning, arbitrary exception
messages or real student data may be persisted. The integration tests inspect
SQLite, not merely the helper's returned dictionary.

## Verification commands

~~~powershell
.\.venv\Scripts\python.exe -B -m pytest -q tests/test_evidence_gate.py --tb=short -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
git diff --check
git diff --cached --check
~~~

The complete proposed collection currently contains 259 cases (208 baseline plus
51 scaffold cases). This is a test count, not a passing result. The baseline was
run separately and passed; the new suite is deliberately red until your changes.

Real-model checks for normal preparation, fictional labels and P1 pinned risk
preparation remain pending student implementation. Mock generation cases prove
scoping and ledger behavior only. Frozen development cases must not be tuned
until they happen to pass; report actual failed outcomes.

## Action and scope record

Codex inspected baseline/contracts, authored the independent fictional authority,
froze invocation cases and hashes, added field/protocol/stub scaffolding and
failing contract tests, ran the unchanged baseline and red suite, checked
whitespace and historical hashes, and documented the student-owned functions.
No core comparison/calculation/gate/result validators were implemented. No model
calls, grade/student-fact writes, release, Trigger service, stage, commit, push or
D9 development were performed. Historical fixtures/reports remain unchanged.

## Implemented core slice

The earlier scaffold status describes the starting point. The student defined the
contracts and scope and delegated this slice to Codex. Codex implemented the request
and result validators, manifest authority, intake, evidence verification, count
calculation and pinned risk comparison. The count accepts an internal verification
receipt bound to the checked query. The receipt stores immutable serialized copies
and cannot be populated from an incoming decision payload.

Existing specialist and graph test builders now declare their operations explicitly.
The historical negative still exercises the old Executor under preparation before
gate integration. Historical smoke scripts are preserved by the freeze manifest and
remain baseline runners. Use a new typed runner for D8.1 when integrating the Worker.
Legacy preparation results retain a preparation kind default for existing producers
and readers. Requests have no operation default.

Verification progressed from 43 failing scaffold cases to 15 passing targeted schema
cases and then 247 passing tests in the full collection, including all 208 baseline
tests. The 13 remaining failures cover seven Worker and Graph cases, three diagnostic
helper cases and three rejection-audit cases. They remain in the suite. The frozen
hash test passed, and no live model calls were made. The repository has no available
crapper, dryer or mutator commands. Both Git whitespace checks pass.

The Worker and Graph still need integration. Do not submit typed attainment requests
to those entry points until the gate runs before provider initialization. The pinned
risk comparison validates the supplied decision against the configured synthetic
authority and does not recalculate risk or establish P1 Trigger acceptance.

## Worker, Graph and diagnostics integration

The student approved the integration and the no-model usage correction. Codex
implemented this slice and its verification. Deterministic results now report
null input and output token counts because there is no provider measurement.
The exact assertion changed from zero tokens to null tokens. The independent
forbidden-client, absent-model-configuration and absent-model-call-event
checks stayed in place. Existing generation usage accounting is unchanged.

The Lesson Worker writes an audited run before checking attainment evidence.
A verified receipt yields SUCCEEDED / ATTAINMENT_COUNT_COMPLETE. Rejected
evidence yields INCOMPLETE / INSUFFICIENT_EVIDENCE. Both results require teacher
review and have no plan, preparation steps or replans. The ledger must commit
before a result is returned. Infrastructure failures are surfaced separately.
The Graph closes over the supplied authority and passes it only to the Lesson
Worker. Pinned risk context is verified before model configuration or client
initialization. Preparation and replanning retain their existing behavior.

Rejected provider output records one bounded MODEL_OUTPUT_REJECTED event at the
parse, schema or lesson semantic boundary. Validation paths are normalized
against a fixed allowlist and unknown keys and enum values are masked. The
event records actual usage when supplied. Invalid outputs still terminate as
INVALID_MODEL_OUTPUT. Prompts and retry behavior are unchanged.

All 13 previously failing cases passed. The complete suite passed 263 tests
in 9.33 seconds (208 baseline and 55 D8.1 cases). Three additional regressions
cover tampered evidence through the Worker, failed terminal persistence, and
redaction of a real nested schema-validation location. Existing invalid-replan
tests also check the new single semantic rejection event. Frozen and historical
hash checks passed. The versioned typed invocation manifest was reused.
Historical runners and previous live evidence were preserved. This operation
used mocks and deterministic fixtures. Live acceptance was not reassessed.

## D8.1 engineering checkpoint

Reviewed against `998cad5` on 2026-11-25. Earlier sections describe the
scaffold and intermediate stages. This checkpoint records the final D8.1
engineering status.

| Check | Status | Evidence |
| --- | --- | --- |
| Deterministic Evidence Gate | Passed | Explicit operations, independent synthetic authority, verified receipts and one supported count operation. The count is derived from verified records. |
| Frozen attainment cases | Passed | 12/12, including the supported 2-of-3 result and 11 controlled rejections. |
| Direct/Graph parity | Passed | 4/4 for supported, missing, canonical unassessed and tampered evidence. |
| Deterministic provider isolation | Passed | Zero provider calls and clients with model configuration absent. Token counts are null and no plan is generated. |
| Risk citation contract | Passed | One catalog supplies the Planner, Executor and replanner and defines exact validator membership. Tests cover mixed citations, stale revisions, cross-case references, namespace spoofing and sanitized rejection events. |
| Worker-level risk preparation | Passed | The targeted `DEV-RISK-01` replay completed, addressed both pinned reasons and cited all seven authorized records. Ordinary preparation also completed. |
| Automated regression | Passed | 272 passed in 9.91 seconds, including 208 original and 64 D8.1 tests. |
| P1 Trigger end-to-end and P2 release | Open | The Worker consumed a pinned case. Trigger dispatch, deduplication and downstream approval acceptance remain unverified. Full P2 release acceptance is not established. |

Risk citations use
`risk:<case_id>:<case_revision>:<kind>:<record_id>:<record_revision>`, with
each component percent-encoded before joining. The catalog adds risk tokens
only after verifying the pinned case against the configured authority. Teaching
keys retain their existing names outside the reserved `risk:` namespace.
Both targeted live runs saved one plan and four accepted steps, with no replans,
rejections or authoritative business mutations. The risk run took 72.406s
and used 9,950 input / 1,943 output tokens across five calls. The ordinary
run took 45.719s and used 5,114 input / 1,282 output tokens across five calls.

Educational review remains open. The earlier false treatment of
`1/3 = 3/9` did not recur in the targeted replay. Its replacement lesson
contains a single-answer item with two correct choices for an equivalent of
`1/2` (`3/6` and `4/8`), and the proposed attendance pledge is inflexible.
The ordinary lesson overstates the guarantees of private fields and public
methods. Workflow completion and citation membership do not establish general
educational accuracy.

The historical grading timeout remains unresolved. Lesson budgets stayed at
four plan steps, up to six execution attempts and one replan. Deterministic
regressions cover the existing budget behavior. The successful targeted live
cases used four steps and no replans, so they do not verify budget compatibility
with future orchestrator deadlines or live replan reliability. Earlier
replan-identity failures remain part of the historical record.

The 22 frozen and historical hashes matched. Existing external evidence files
`EduFlow-D8.1-Final-Verification.json`,
`EduFlow-D8.1-Live-Resume.json` and
`EduFlow-D8.1-Citation-Repair.json` remain in the shared documents workspace.
They distinguish the four connection failures, the subsequent risk citation
failure and the successful targeted repair. The exact values rejected in the
historical risk run remain unknown. The closeout added no model calls.

The student defined requirements and acceptance criteria, directed the staged
reviews and approved the implementation scope and contract changes. Codex
authored the implementation, synthetic fixtures, tests, verification runners
and documentation. The staged checkpoint contains the 13 reviewed project
files. Credentials, runtime databases and generated evidence stay outside it.
