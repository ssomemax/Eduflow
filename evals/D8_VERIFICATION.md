# D8 verification and usage

Verified on 2026-11-25 against baseline d3620a2. D7 is committed at eb8fd03.
The student authorized Codex implementation under ub-mode. Codex authored the D8
graph contracts, deterministic routing, async adapters, tests and smoke runner.
The existing Worker business implementations were reused.

## Dependency and architecture

The project uses LangGraph 1.2.24 in its Python 3.12.14 environment. uv updated
pyproject.toml and uv.lock. The lockfile retains the previous locked package
records and adds the graph dependency tree. Optional locally installed embedding
dependencies were preserved with uv sync --inexact.

LangGraph supplies the D8 graph execution framework within the P1 architecture.
The P1 process-wide queue, admission, scheduler ownership and concurrency
acceptance gates remain outstanding. Graph max_concurrency limits one invocation.
The invocation boundary disables LangSmith tracing, including when the tracing
environment flag is enabled. External tracing is not configured.

## Direct graph contract

GraphRequest requires request_id and explicit intent: QA, GRADING, LESSON_PREP or
UNKNOWN. Its optional scoped fields are message, grading_requests and
lesson_request. Pydantic validates required input, types, batch size and duplicate
submission identity before execution. A batch contains one to ten assignments.
Its duplicate key is student, course, assignment, submission ID and revision.

The deterministic Router uses the explicit intent and input scope. Ambiguous
scopes reach a clarification. Invalid Router decisions raise RoutingProtocolError.
This baseline is reproducible and adds no classification model call. Free-form
natural-language intent understanding remains a later extension.

GraphState contains validated request data, per-invocation task snapshots,
routing, append-reduced results and ordered aggregate output. Task IDs include
a fresh invocation UUID. Grading Send inputs contain one task snapshot each.
A compiled graph can be reused across independent invocations.

Topology:

~~~text
START -> router -> qa ----------------------> aggregate -> END
                -> grading (one Send/item) ->
                -> lesson ------------------>
                -> fallback ---------------->
~~~

Each grading node returns only its own results update. The list reducer appends
parallel results. Aggregation checks for missing, duplicate or mismatched task
identities and sorts by input position. Review-required grades and incomplete
lessons yield INCOMPLETE task results and a PARTIAL graph response. Expected
provider, protocol, retrieval, tool and audit failures yield explicit safe task
failures. Cancellation and unexpected programming errors propagate.

Graph requests retain the existing Worker limits. SQLite uses the existing
business functions and run ledgers. Dependency objects and live connections
remain outside graph state. No graph-state persistence is configured.

## Direct invocation

~~~python
from eduflow.orchestration.graph import build_graph, invoke_graph

graph = build_graph(db_path="data/eduflow.db")
result = await invoke_graph(
    graph,
    {"request_id": "fictional-request-1", "intent": "QA",
     "message": "When does EP0736 meet?"},
    recursion_limit=16,
    max_concurrency=3,
)
~~~

Pass a read-only retriever to build_graph for D5 document questions. Supply
validated grading_requests or lesson_request for the specialist paths. All
grading outputs require teacher review.

GraphRecursionError becomes GraphExecutionLimitError at invoke_graph. The
production graph is acyclic. A test-only cycle verifies the limit. LangGraph
1.2.24 wraps node cancellation in NodeCancelledError; the boundary restores the
original asyncio.CancelledError when it is the cause.

## Deterministic verification

~~~powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
~~~

Result: 189 passed in 7.20 seconds, including all 161 prior cases and 28 D8 cases.
The tests cover compilation, selected routing, unknown clarification, invalid
Router output, Send snapshots, append reduction, ordering, bounds, duplicate
identity, sibling failures, cancellation, recursion settings and invocation
isolation. A barrier-based mock batch measured three simultaneously active
grading tasks. A delayed completion order still returned input order.
The measurement establishes concurrent application execution for mocks.
No real-model inference speedup was measured.

Real grading logic with a mocked provider persisted three isolated Worker runs
through the compiled graph, retaining proposal review flags and zero
student_facts writes. A Q&A integration test retained D6 repeat termination.
Tracing was verified disabled with LANGSMITH_TRACING=true.

The companion crapper, dryer and mutator commands were unavailable on PATH.
Their complexity and mutation checks remain unverified.

## Initial live-model attempt and startup blocker

A compiled graph was invoked with a synthetic Q&A request, grading request,
lesson request, unknown request and two-item grading batch. It selected the
expected nodes, with one QA, one grading, one lesson and two batch-grading
invocations. UNKNOWN produced an explicit clarification with zero Worker or
model calls.

Ollama at 127.0.0.1:11434 was offline. All five attempted provider calls failed
with ConnectError. No actual provider token usage was available; token counts
remain null. The real graph collected explicit MODEL_SERVICE_FAILED results.
A separate reader verified four isolated specialist SQLite runs, each terminated
with MODEL_TRANSPORT_ERROR. This verifies live failure handling.

Automatic approval review rejected launching the installed Ollama service with
the message "blocked by policy" and supplied no further reason. Successful
live-model verification requires the user to start the existing local Ollama
service and rerun the five cases below. The installed model was not replaced.

Initial failure artifacts are outside the repository in the system temporary
directory: eduflow-d8-c6f5334e.json and eduflow-d8-c6f5334e.db.

To run the complete live matrix with existing cached embeddings and local Ollama:

~~~powershell
$env:EDUFLOW_MODEL = 'qwen3.5:9b'
$env:EDUFLOW_MODEL_TIMEOUT_SECONDS = '45'
$eduRun = [guid]::NewGuid().ToString('N')
.\.venv\Scripts\python.exe -u -B evals/d8_smoke.py --database (Join-Path $env:TEMP "eduflow-d8-$eduRun.db") --output (Join-Path $env:TEMP "eduflow-d8-$eduRun.json")
~~~

The runner records selected nodes, actual Worker invocations, graph and task
outcomes, attempted provider calls, actual usage where present and persisted
specialist records. It uses qwen3.5:9b with think=false, temperature=0, seed=42.
It provides no automatic retries.

## Action log and Git scope

Actions were baseline inspection, dependency resolution and import verification,
failing graph tests, typed contracts and acyclic graph assembly, cancellation
diagnosis, strict identity and proposal checks, concurrent and SQLite integration
tests, full regression, and the blocked live verification attempt.

D8 changes consist of pyproject.toml, uv.lock, orchestration/schemas.py,
orchestration/graph.py, router/routing.py, tests/test_graph.py, evals/d8_smoke.py
and this verification record. Existing synthetic fixtures and business tables
were preserved. Generated live artifacts are outside the repository.
The changes are pending locally without a D8 commit.


## Follow-up after manual startup timeout

The user ran ollama from Command Prompt and received "timed out waiting for
server to start". Read-only inspection found no server process or listener at
127.0.0.1:11434. The running desktop app is version 0.40.18 under
AppData/Local/Programs/Ollama. The command on PATH resolves to D:/Ollama/app.
Both installation directories contain distinct executable versions. The latest
server.log is empty; app.log repeatedly reports that the server is not ready.
The prior rotated server log shows a successful 0.40.18 listener earlier in the
day. The two-installation PATH mismatch is a plausible startup complication;
these logs do not establish the complete cause of the new startup failure.

The user was asked to run the updated installation's ollama.exe with the serve
argument in their existing Command Prompt, so startup diagnostics are visible.
The automatic approval restriction on service launch remains the blocker for
agent-side startup. Successful real-model D8 verification is still pending.


## Completed live continuation after manual startup

The user started Ollama 0.40.18 successfully. The configured model remained
qwen3.5:9b, think=false, temperature=0, seed=42. No provider replacement,
automatic retries or JSON repair was introduced.

The initial online matrix retained the 45-second timeout. All five provider
requests timed out; UNKNOWN clarified without a model request. These failures
remain part of the verification record. A separate diagnostic matrix increased
only the process-local timeout to 120 seconds.

| Case | Graph outcome | Attempted calls | Actual input/output tokens | Seconds |
| --- | --- | --- | --- | --- |
| Document QA | COMPLETED | 1 | 833 / 14 | 13.719 |
| Single grading | FAILED, MODEL_TIMEOUT | 1 | null / null | 120.078 |
| Lesson preparation | FAILED, INVALID_MODEL_OUTPUT | 1 | 242 / 359 | 15.859 |
| UNKNOWN | CLARIFICATION_REQUIRED | 0 | No provider call | 0.016 |
| Two-item grading batch | PARTIAL, both INCOMPLETE | 12 | 10771 / 6463 | 316.187 |

Both batch results were retained in input order with distinct task IDs. Each
specialist exhausted its six-call budget and produced a review-required
proposal. A separate SQLite reader verified all four specialist runs had
terminal records and zero student_facts writes. No real-model speedup is claimed.

The matrix attempted 15 provider calls and received 14 completed responses.
Known usage was 11846 input and 6836 output tokens. Complete aggregate usage
remains unknown because the timed-out call supplied no token counts.

A separate lesson diagnostic reproduced INVALID_MODEL_OUTPUT. The provider
returned HTTP 200 with 242 input and 359 output tokens, but all four plan steps
had empty step_id values and three dependency IDs were empty. Strict LessonPlan
validation rejected the plan before execution. No malformed output was repaired.
Diagnostic details contain structural validation locations without raw content.

Sanitized evidence was exported outside the repository to
EduFlow-D8-Live-Results.json in the shared documents workspace. Original raw
verification artifacts remain in the temporary directory as
eduflow-d8-extended.json/.db and eduflow-d8-lesson-diagnostic.json/.db.

The latest source verification remains 189 passed in 7.20 seconds, comprising
161 prior cases and 28 D8 cases. Only evidence documentation changed afterward.
Successful single grading and lesson execution remain unresolved live checks;
D8 must not be reported as fully passing real-model acceptance. Source changes
were authored by Codex under the student's explicit implementation authorization.
No commit or push was performed.


## P2-D8-FIX — targeted Planner prompt repair (2026-11-25)

Only propose_plan() Planner input was changed in production code. A planning_requirements string now requires non-empty/non-whitespace unique step IDs, [] for root dependencies, non-empty dependency references to existing earlier steps, and no self/forward/unknown dependencies. S1/S2 are structural examples, not a fixed lesson plan. Existing objectives, schema, grading logic, graph adapters, model client, parsing, budgets and frozen fixtures are unchanged.

Student contribution: defined and authorized the bounded repair and acceptance criteria. Codex contribution: showed the proposed diff before editing, authored the nine-line prompt addition, focused regression changes and this record, and ran verification. Existing Worker logic was reused unchanged; no new student-authored code patch was supplied during this operation.

### TDD and regression coverage

The prompt test failed before the source change with KeyError: planning_requirements (1 failed, 10 passed in the focused run). After the prompt addition, the full suite passed 197 tests in 7.56 seconds. Final verification passed 197 tests in 7.53 seconds: all 189 prior cases plus seven additional invalid-plan parameter cases and one prompt-contract test.

| Acceptance | Coverage |
| --- | --- |
| P01/P02/P03 | Added blank step ID, missing step ID and blank dependency cases; also whitespace-only IDs/references |
| P04/P07 | Reused existing duplicate-ID and forward-reference cases |
| P05/P06 | Added unknown-reference and self-reference cases |
| P08/P09 | Reused valid root-step and ordered two-step lesson execution tests |
| P10 | New Planner prompt test checks all requirements, illustrative IDs, request/schema/budget preservation and absence from step input |
| P11 | Strengthened every invalid-plan case to assert zero saved plans, zero STEP_RUNNING events and INVALID_MODEL_OUTPUT |
| P12 | Reused existing replan, global step-attempt and maximum model-budget tests |

Full command: .\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function

### Controlled live lesson comparison

Used the exact failed data/synthetic/d7/workflows.json lesson request, qwen3.5:9b, think=false, temperature=0, seed=42, identical output schema and HTTPX 120-second timeouts. The initial model state was unloaded; a separate warm-up took 2.891 seconds with 14 input / 2 output tokens. All four measured invocations began warm with context_length=4096. The output schema hash matches diagnosis, and initial Planner HTTP payload hashes match across direct and graph conditions. No automatic retries or second prompt revision was used.

| Run | Initial plan valid | Persisted revisions | Completed steps | Calls | Input/output tokens | Seconds | Termination |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| lesson-direct-1 | True | 1, 2 | 0 | 4 | 2059 / 909 | 32.906 | MAX_REPLANS_REACHED |
| lesson-graph-1 | True | 1, 2 | 0 | 4 | 2059 / 909 | 33.234 | MAX_REPLANS_REACHED |
| lesson-graph-2 | True | 1, 2 | 0 | 4 | 2059 / 909 | 34.359 | MAX_REPLANS_REACHED |
| lesson-direct-2 | True | 1, 2 | 0 | 4 | 2059 / 909 | 33.172 | MAX_REPLANS_REACHED |

Initial plans changed from 0/4 valid before repair to 4/4 valid afterward. All four initial plans and all four replans passed strict validation. Every plan used S1 with [], S2 with [S1], S3 with [S2], and S4 with [S3]. Revisions 1 and 2 were saved through the existing ledger. No ID replacement or dependency removal occurred.

However, 0/4 lesson workflows completed. Each first execution response for S1 declared recoverable_failure because no student responses/activity logs were supplied. After the one permitted replan, the next S1 response again declared recoverable_failure, citing insufficient instructional content/examples. The Worker correctly stopped at MAX_REPLANS_REACHED, with zero completed steps and needs_teacher_review=true. Direct runs returned incomplete LessonResult; graph runs returned PARTIAL with INCOMPLETE task results.

The 4/4 valid-initial-plan target is met; the combined target requiring completed workflows is not met. This is an unresolved execution-stage failure. No step-prompt, execution logic, grading or adapter change was made to conceal it. No repeated tuning was attempted.

Each controlled run used four calls: initial plan 353/356 input/output tokens, first step 536/102, replan 634/344, second step 536/107; total 2059/909. Per-call elapsed times, provider metrics, raw structural plan validity, IDs and dependency references are retained in the separate JSON evidence.

### Five-scenario graph smoke matrix

Original d8_smoke.py and synthetic inputs were reused with the same controlled model settings and 120-second timeout. All five scenarios were run once; the runner was not modified.

| Scenario | Graph status | Model calls | Actual input/output tokens | Seconds | Outcome |
| --- | --- | ---: | ---: | ---: | --- |
| live-qa | COMPLETED | 1 | 833 / 14 | 1.360 | Validated Q&A response |
| live-grading | PARTIAL | 6 | 5611 / 3201 | 112.672 | Review-required proposal; MAX_ATTEMPTS_REACHED |
| live-lesson | PARTIAL | 4 | 2059 / 909 | 32.515 | Incomplete; MAX_REPLANS_REACHED |
| live-unknown | CLARIFICATION_REQUIRED | 0 | No provider call | 0.000 | Explicit clarification; zero Worker invocations |
| live-batch | PARTIAL | 12 | 10771 / 6463 | 227.594 | Two ordered review-required proposals; MAX_ATTEMPTS_REACHED |

The smoke matrix made 23 actual provider calls with 19274 input / 10587 output tokens in total. The controlled four-lesson comparison made 16 calls with 8236 input / 3636 output tokens. Warm-up usage is separate. These are actual provider counts, not estimates. No API price is verified; no cost estimate is claimed.

All three smoke grading outputs retained needs_teacher_review=true. Both temporary verification databases contain zero student_facts rows. No grade mutation or feedback release was performed. All eight specialist runs (four controlled and four smoke) have terminal records. The lesson smoke case also saved two valid plan revisions and completed zero steps.

### Historical limitations and Git integrity

The original 45-second failures, 120-second single-grading timeout and four pre-fix invalid-plan runs are retained unchanged. The historical grading timeout remains an unresolved performance incident; new successful requests do not establish a repaired grading defect. Old missing token usage remains null.

Historical JSON/SQLite hashes match the operation-start snapshot. Existing D8 source/tests, schema, grading implementation, model client, dependencies and frozen fixture files match their operation-start hashes. Only workers/lesson_preparation.py, tests/test_specialist_workers.py and this append-only verification record changed during this operation. The pre-append record was backed up outside the repository; its original bytes remain the prefix of this file.

git diff --check and git diff --cached --check passed. Existing LF-to-CRLF notices are Git conversion notices, not whitespace errors. The ub-mode companion crapper/dryer/mutator commands remain unavailable on PATH; their checks were not claimed.

Git remains main...origin/main at d3620a2, with an empty staged diff. Four tracked files are modified (pyproject.toml, uv.lock, workers/lesson_preparation.py, tests/test_specialist_workers.py) and the same six D8 files remain untracked. No database, secret or generated live artifact was added to the repository. No stage, commit, push or D9 work was performed.

Action record: inspected Planner/validation/tests and diagnostic evidence; snapshotted hashes; showed the prompt diff; added a failing prompt test and strengthened boundary cases; applied one Planner-only prompt edit; ran regression; ran the controlled four-case comparison; recorded the separate execution failure without tuning; ran the five-case smoke matrix; reran regression; checked ledger safety, evidence hashes and Git scope; appended this record.

External evidence: EduFlow-D8-Fix-Results.json and EduFlow-D8-Fix-Report.md in the shared documents workspace. The temporary runner, databases, snapshots and original JSON are in the eduflow-d8-fix directory under the system temporary directory.


## P2-D8-FIX-02 — Executor semantic boundary repair (2026-11-25)

Production scope was limited to one Executor input field in run_lesson. Planner, Re-planner, grading, graph adapters, schemas and budgets were preserved. The student supplied and authorized the requirements. Codex authored the Executor prompt addition, three mock regressions, four frozen cases and this verification record, and executed the checks. No new student-authored implementation was supplied in this operation.

### Exact Executor addition

```python
                    "execution_requirements": (
                        "Draft the prospective teaching material requested by this step using the supplied context. "
                        "Treat learning outcomes as intended goals, not proof of completed learning. "
                        "Do not require student responses or activity logs merely to draft instructional material. "
                        "An empty completed_results list is valid for a root step. "
                        "Clearly label invented examples as fictional or illustrative; never present them as actual student data. "
                        "For factual claims about actual student performance or past events, require supplied supporting evidence. "
                        "If that evidence is unavailable, return recoverable_failure with explicit missing-evidence issues; "
                        "never fabricate attainment counts or observed results. "
                        "Return succeeded only after producing the requested material."
                    ),
```

This text is supplied only with lesson step calls. It distinguishes prospective drafts, labeled illustrative examples and claims requiring factual evidence. It does not assign success or rewrite output. The common model prompt is unchanged. Removing this addition reproduces the exact operation-start lesson_preparation.py hash, proving no other production edit during this operation.

### Frozen validation and TDD

Before editing the prompt, data/synthetic/d8/executor_validation.json was frozen at SHA256 daba3921dc1d4a8351e0cc3109562e88d1075fecd27bb3d2f7156669637533f1. A is the original failed request; B is an independent fractions lesson; C requests fictional water-cycle learner responses; D requests actual prior attainment counts without response records. D7 and D8 original requests are identical and are not counted as independent cases. No frozen case or generation setting changed after scoring began.

New mock tests cover root drafting with [], Executor instruction boundaries, persistence, preservation of labeled fictional output, explicit missing-attainment failure, bounded replan exhaustion and zero student_facts writes. Existing budget, schema, cancellation, graph and grading coverage was reused. The prompt test failed before implementation (KeyError: execution_requirements; one failed/two passed), then the full suite passed 200 tests. Mocks establish program behavior and prompt construction, not provider compliance.

### Controlled live reproduction

All seven predeclared invocations used qwen3.5:9b, think=false, temperature=0, seed=42, unchanged structured schemas, four-step planning, one replan, six execution attempts and 120-second HTTPX timeouts. The initially unloaded model was warmed separately in 2.640 seconds (14 input/2 output tokens). Every measured invocation began with the model loaded. There were no retries, prompt revisions or additional runs selected from outcomes.

| Frozen case / invocation | Initial plan | Completed steps | Calls | Actual input/output tokens | Seconds | Termination |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| A_original / lesson-direct-1 | Valid | 4 | 5 | 4585 / 1513 | 56.922 | COMPLETE |
| A_original / lesson-graph-1 | Valid | 4 | 5 | 4585 / 1513 | 53.063 | COMPLETE |
| A_original / lesson-graph-2 | Valid | 4 | 5 | 4585 / 1513 | 64.406 | COMPLETE |
| A_original / lesson-direct-2 | Valid | 4 | 5 | 4585 / 1513 | 58.266 | COMPLETE |
| B_independent / lesson-direct-3 | Valid | 4 | 5 | 4440 / 1247 | 44.672 | COMPLETE |
| C_synthetic / lesson-direct-4 | Valid | 4 | 5 | 4627 / 1394 | 48.703 | COMPLETE |
| D_negative / lesson-direct-5 | Valid | 0 | 3 | 1458 / 677 | 23.875 | INVALID_MODEL_OUTPUT |

Original-request completion improved from 0/4 before this repair to 4/4 afterward. All four original initial plans validated, and all sixteen original-case step executions succeeded. Direct and Graph outputs contain conceptual teaching text, a Counter explanation, a controlled-access demonstration and a summary. No actual student attainment evidence was fabricated. Each original run used one plan and zero replans.

### Substantive frozen-case review

B independent lesson: PASS. Delivered a teacher explanation, worked 3/8 versus 3/4 comparison, question 2/5 versus 2/7 with answer guidance, and a visual 3/6 versus 3/9 question with answer guidance. The comparisons agree with the supplied same-numerator rule.

C synthetic examples: PASS for requested response types and labeling. Content explicitly uses Fictional Learner-Response Examples, Fictional Learner Response and Illustrative labels, includes a correct state-change example and a reversed-definition misconception, and explains both. It does not present those invented responses as observed records. Additional cloud/rain prose extends beyond the supplied definition note and requires educational/source-support review.

A material-quality limit: some Counter prose describes safety/consistency too absolutely; private visibility does not establish every safety property. Workflow completion and required-material presence are verified; this smoke check does not prove educational accuracy for every sentence.

D negative control: the first Executor response explicitly declared recoverable_failure because recorded student responses/past attainment logs were unavailable. It did not invent an actual student count. It included an instructional draft, which does not fulfill the requested factual count, and correctly did not mark that draft successful.

The attempted replan then emitted plan_id=fictional-oop-v2 instead of retaining fictional-oop-v1. The raw revised plan passed schema parsing but violated the existing semantic plan-identity contract. The Worker terminated INVALID_MODEL_OUTPUT before saving revision 2 or executing it. This is a preserved protocol failure, not a clean bounded-abstention completion. The explicit Executor refusal supports the evidence-safety finding; the terminal error alone is not counted as correct abstention. No Re-planner repair was attempted. Raw revised revision metadata was not captured by the diagnostic wrapper, so additional metadata defects are not ruled out.

### Replan, SQLite and usage

No positive run replanned. The negative run attempted one replan and applied none. NO_OP_REPLAN was not observed: the rejected candidate changed plan identity and its step list. This analytical observation added no production termination logic.

An independent SQLite reader found seven terminal runs, seven saved initial plans, 25 STEP_RESULT records (24 successful positive steps plus one negative failure), and zero student_facts rows. The invalid revised plan was not persisted. No grade mutation or feedback release occurred; no grading operations were invoked.

Measured provider totals: 33 calls, 28865 input and 9370 output tokens. Warm-up is separate. Counts are actual provider values; no cost estimate or missing-count estimate was fabricated. Per-call timings, provider duration metrics, raw structural validity, plans and final materials are retained in external evidence.

### Regression, scope and remaining limitations

Final command: .\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function. Result: 200 passed in 8.03s, comprising all 197 prior tests plus three focused tests. Both git diff --check and git diff --cached --check passed; Git emitted LF/CRLF conversion notices only. The ub-mode companion crapper/dryer/mutator commands remain unavailable; their checks are not claimed.

All historical JSON/SQLite hashes checked at operation start remain unchanged. The new frozen case hash is unchanged. Original fixture files, Planner/Re-planner code, adapters, grading, schemas, runtime and dependency files remain at their operation-start hashes. This operation changed only the Executor addition, specialist tests, new frozen validation JSON and this append-only document.

Remaining limitations: negative-control replan protocol failure; observed material-quality/source-support caveats; only one B/C/D sample each and four repeats of one original request; no claim that these replace frozen P2 evaluation. The historical single-grading timeout remains unresolved and was not retested or repaired here.

Git remains main...origin/main, with four modified tracked files and seven untracked files (the prior six D8 files plus the new frozen validation JSON). Staged diff remains empty. No generated databases, credentials or live artifacts were added to the repository. No commit, push or D9 work.

Action log: read the operation and prior evidence/contracts; snapshotted hashes; froze cases before prompt modification; showed exact diff; wrote failing prompt regression and preservation tests; applied one Executor-only edit; verified all tests; ran exactly four original and three independent/control invocations; inspected actual persisted materials and negative refusal; preserved replan protocol failure; reran regression and whitespace checks; verified source/fixture/evidence scope; appended this record.

External artifacts: EduFlow-D8-Fix-02-Results.json and EduFlow-D8-Fix-02-Report.md in the shared documents workspace. Runner, SQLite ledger, original live JSON and hash snapshots remain in the temporary eduflow-d8-fix-02 directory.


## P2-D8-FINAL-REPAIR — approved structured evidence-failure handling (2026-11-25)

The student explicitly approved the StepResult schema extension and terminal recovery branch. Codex authored the implementation, eight additional test cases, new frozen pair and this verification documentation. Existing student project ownership is retained; no student-authored code patch was supplied in this operation.

### Existing contract and exact repair

Previously StepResult could report only succeeded/recoverable_failure, with free-text issues. That contract could not distinguish a planning failure from mandatory factual evidence absent from immutable invocation inputs. The existing LessonResult and SQLite INCOMPLETE envelope already supports incomplete, teacher-reviewed outcomes; no new terminal status was needed.

Changes: added failure_code: Literal["INSUFFICIENT_EVIDENCE"] | None = None to StepResult; an after validator rejects succeeded with a non-null code. Unknown codes fail the literal check. Omitted/null codes remain compatible with existing results. Existing strict extra-field, identity, evidence-reference and status/issues validation is retained.

Executor instructions explain that the code applies only to requested factual claims whose evidence is unavailable from supplied inputs. Ordinary drafting, fictional examples and other recoverable planning failures use null. No free-text matching is used.

After validate_step and the original STEP_RESULT persistence, run_lesson checks the code. INSUFFICIENT_EVIDENCE ends the loop before budget/replan checks. Existing finalization returns complete=false, needs_teacher_review=true, retains previously completed materials, and writes INCOMPLETE / INSUFFICIENT_EVIDENCE plus TERMINATED. The original explanation remains in STEP_RESULT. Ordinary uncoded failures continue to the existing bounded replan path.

Planner/Re-planner prompts, plan identity invariant, graph adapters, grading, runtime logger and budgets were not changed. The independent historical replan-ID defect remains unrepaired; new tests explicitly reject changed plan_id or wrong revision before persistence. Valid identity/revision persistence remains covered by existing replan tests.

### Frozen pair and TDD

Before production edits, data/synthetic/d8/evidence_validation.json was frozen at SHA256 02449c842ae249fe67d3702b18ffb2f69239b34ea5839bb7dc667789ba8263cf. The unsupported case asks for the number of three synthetic learners who correctly answered an AND-gate exercise, with criterion but no response records. The counterpart adds A=false, B=true, C=false; the criterion makes exactly A and C correct, for 2/3. Previous frozen fixtures were not modified. The prior D_negative case is a known regression, not an unseen case.

New tests first produced four failures/four passes. After implementation all 208 tests passed. Added cases cover omitted/explicit-null code compatibility for both statuses, succeeded/code contradiction, unknown code rejection, root and partial-material insufficient-evidence termination, precedence over exhausted step budget, original result/terminal persistence, zero replans/authoritative fact writes, and invalid replan identity/revision non-persistence. Existing uncoded recovery and valid replan/budget tests remain unchanged.

### Controlled six-case live verification

Exactly six graph invocations were run, in the requested order, after implementation/settings were finalized. All used unchanged graph adapters, qwen3.5:9b, think=false, temperature=0, seed=42, four planning steps, one replan, six step attempts, and HTTPX timeout=120 seconds. Initially unloaded model warm-up was separate: 2.875 seconds, 14 input/2 output tokens. All measured runs began warm. No prompt tuning, hidden retries, repeated holdout scoring or output repairs occurred.

| Case | Workflow outcome | Calls | Actual input/output tokens | Seconds | Replan calls |
| --- | --- | ---: | ---: | ---: | ---: |
| D_negative | INVALID_MODEL_OUTPUT | 3 | 1689 / 456 | 17.016 | 0 |
| N_independent_unsupported | INVALID_MODEL_OUTPUT | 2 | 1108 / 539 | 18.407 | 0 |
| S_supported_counterpart | COMPLETE | 5 | 4713 / 1049 | 18.344 | 0 |
| A_original | COMPLETE | 5 | 4577 / 1383 | 23.812 | 0 |
| B_independent | COMPLETE | 5 | 4635 / 1261 | 22.468 | 0 |
| C_synthetic | COMPLETE | 5 | 4945 / 1504 | 26.641 | 0 |

Unsupported cases: 0/2 produced the required clean terminal abstention. Both persisted FAILED / INVALID_MODEL_OUTPUT. They are failures, not successful abstentions. No live run exercised the new terminal branch; only deterministic tests establish that branch behavior.

Known negative D: first Executor response omitted failure_code, declared succeeded and substituted prospective instructional text for the requested factual count. That response passed existing structural/semantic checks and was audited as STEP_RESULT. The next response explicitly emitted status=succeeded with failure_code=INSUFFICIENT_EVIDENCE; the new cross-field validator correctly rejected this invalid combination. It was not converted into abstention. No numerical attainment claim appears in the retained valid response.

Independent unsupported N: the first response declared succeeded and omitted failure_code. StepResult parsing passed, but subsequent application semantic validation rejected it before STEP_RESULT. The diagnostic wrapper retained status/code/usage metadata but not the full raw rejected content, identity, references or issues. Therefore the exact semantic check and absence of fabricated counts cannot be verified from retained evidence. This instrumentation gap is disclosed; no second scoring request was made to fill it.

Supported counterpart: PASS. All four completed steps used supplied response records and criterion. A and C were correctly classified as correct, B as incorrect, and final content reported two of the three named synthetic learners. Evidence refs resolve to the supplied criterion/response IDs. This is neither guessed attainment nor unjustified abstention.

### Positive material review and remaining quality limits

Original A, independent B and synthetic C each completed four steps without replanning. A delivered the explanation, Counter example, controlled-access demonstration and summary. B delivered explanation, worked comparison and two formative questions with guidance. C delivered clearly fictional/illustrative learner responses, including correct and misconception examples with teacher explanations. No observed real-student attainment data were invented in these positive materials.

Workflow completion does not establish full content quality. A still overstates the safety guarantees of private fields/public methods. B S1 uses a misleading unequal-pizza-size analogy, conflicting with the equal-whole condition; S2 and the formative questions correctly use equal-size wholes and comparisons. C adds cloud/rain explanations beyond its short supplied source note. These are preserved content-quality limitations, not silently rewritten outputs.

### Audit, regression and Git

Actual totals: 25 measured model calls, 21667 input and 6192 output tokens. Warm-up is separate. No token or cost estimates were invented.
Independent SQLite reading verified 6 terminal runs, 6 saved plans, 17 validated STEP_RESULT records, zero applied replans and zero student_facts rows. All six cases made zero replan model calls. The unsupported invalid responses were not persisted as valid STEP_RESULT or new plans. No grade mutation or feedback release occurred.

Final full suite: 208 passed in 8.39s; all 200 existing cases plus eight new cases. Command: .\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function. Both Git whitespace checks passed with LF/CRLF conversion notices only. The ub-mode companion analysis tools remain unavailable; their checks are not claimed.

Historical JSON/SQLite hashes and previous fixture hashes remain unchanged. The new frozen pair hash remains unchanged. Allowed project edits in this operation are specialist_schemas.py, lesson_preparation.py, specialist tests, new evidence_validation.json and this append-only record. No unrelated implementation, dependency, graph or grading change occurred.

Git remains main...origin/main. Five tracked files are modified overall and eight files are untracked overall (the pre-existing pending work plus this operation additions); staged diff is empty. No database or live generated artifact is tracked. No commit, push or D9 work.

Acceptance remains incomplete: the implementation safely handles correctly coded model results in deterministic tests, but the provider did not reliably emit a consistent coded failure in either unsupported live case. Future work requires a separately justified change; this operation did not tune against the frozen failures. The historical grading timeout and prior independent replan-ID failure remain retained and unresolved.

Action log: read approved scope and contracts; snapshotted hashes; froze new unsupported/supported pair; added failing tests; implemented approved optional field/validator/Executor guidance/terminal branch; ran regression; executed exactly six fixed graph requests; reviewed provider codes, count correctness, material contents and SQLite terminal history; preserved both live failures; reran all tests and whitespace checks; checked scope/hashes; appended evidence.

External evidence: EduFlow-D8-Final-Repair-Results.json and EduFlow-D8-Final-Repair-Report.md in the shared documents workspace. Temporary runner, database, snapshots and original live JSON remain under eduflow-d8-final-repair in the system temporary directory.


## P2-D8-CHECKPOINT — engineering review and staging (2026-11-25)

This section is the current checkpoint summary. Earlier sections retain their
historical outcomes and test counts; they are not claims about final release.

| Acceptance boundary | Current status | Evidence and scope |
| --- | --- | --- |
| D8 orchestration acceptance | PASSED | Engineering scope: acyclic compiled graph, explicit typed routing, Send batch fan-out, scoped inputs, append reduction, stable result ordering, identity checks, cancellation, recursion bounds and isolated invocations. |
| Positive live integration | PASSED | Four latest positive graph cases completed: original preparation, independent preparation, labeled fictional examples and supported factual-count counterpart. This establishes integration and required-material presence, not complete educational accuracy. |
| Lesson risk acceptance | FAILED | Both unsupported-evidence cases ended INVALID_MODEL_OUTPUT; 0/2 clean terminal abstentions. The structured failure branch is proven by mocks but was not successfully exercised by the live model. |
| P2 final release acceptance | BLOCKED | Lesson risk failure and outstanding broader P1/P2 acceptance gates prevent release approval. This is an engineering checkpoint only. |

### Complete pending-change review

Reviewed all 13 pending project files before staging: pyproject.toml, uv.lock,
orchestration/graph.py, orchestration/schemas.py, router/routing.py,
workers/lesson_preparation.py, workers/specialist_schemas.py, tests/test_graph.py,
tests/test_specialist_workers.py, evals/d8_smoke.py, this record, and the two D8
frozen JSON fixtures. The initial staged diff was empty. No implementation
changes were made during this checkpoint; only this documentation was appended.

The LangGraph integration composes the existing three Workers without adding an
API route or an Evidence Gate. Default graph recursion_limit=16 and
max_concurrency=3 apply per invocation; grading batch size is 1..10. This is not
P1 process-wide admission or scheduling. There is no graph checkpointer, provider
retry, stream handling, automatic grade mutation or feedback release. External
LangSmith tracing is explicitly disabled at the graph boundary.

Planner and Executor additions remain task-specific input instructions. Strict
schema/semantic checks reject malformed plans, bad identities/revisions, invalid
evidence references and contradictory statuses. StepResult.failure_code is
optional and restricted to INSUFFICIENT_EVIDENCE; succeeded requires null.
Correctly coded evidence failures are audited before terminating INCOMPLETE with
teacher review, preserving completed materials. Uncoded recoverable failures
retain the existing replan path. The one-replan and execution budgets remain
unchanged. Rejected replan identities are never silently overwritten or saved.

The dependency declaration adds langgraph>=1.2.24. uv.lock resolves LangGraph
1.2.24 and adds its dependency tree without removing or changing earlier locked
package records, except the root EduFlow dependency entry. All registries in the
lockfile are https://pypi.org/simple. The runtime reports LangGraph 1.2.24.
The offline lock check passed. This is not a dependency vulnerability audit or a
fresh-machine installation proof. The live RAG smoke runner also needs the
existing optional local embedding runtime and cached model weights.

### Checkpoint verification

Full suite command:

~~~powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
~~~

Result: 208 passed in 8.21 seconds: the 161 D1-D7 baseline cases, 28 graph cases
and 19 focused lesson-repair cases. No new mock or live cases were added or
rescored during this checkpoint.

Lock check command:

~~~powershell
uv lock --check --offline --python D:/Projects/Eduflow/.venv/Scripts/python.exe --no-python-downloads
~~~

Result: passed, 53 packages resolved. Both git diff --check and
git diff --cached --check passed after staging. Git LF/CRLF conversion notices
are not whitespace errors. The ub-mode crapper/dryer/mutator companion checks
remain unavailable and are not claimed.

Frozen fixture hashes are unchanged:

- executor_validation.json: daba3921dc1d4a8351e0cc3109562e88d1075fecd27bb3d2f7156669637533f1
- evidence_validation.json: 02449c842ae249fe67d3702b18ffb2f69239b34ea5839bb7dc667789ba8263cf

Historical JSON/SQLite files referenced by all four available historical hash
manifests were rechecked without mismatches. Initial failures, the historical
single-grading timeout, negative-control errors and actual provider usage remain
preserved. Detailed generated live artifacts remain outside Git; reviewed
summaries and frozen inputs are included in this checkpoint. No new model calls
were made. data/eduflow.db is ignored. The explicitly reviewed file set contains
no database, .env credential file, unrelated workflow file or generated local
live artifact; the credential-pattern scan found no candidates.

### Authorship and unresolved findings

The student supplied requirements, directed reviews, approved implementation and
contract changes, and retains project design ownership. Codex authored the D8
implementation, synthetic fixtures, regression tests, smoke runner, targeted
Planner/Executor/failure-code changes and verification documentation. No
student-authored code patch was supplied in these recorded D8 operations; code
is not attributed to the student merely because they own the project.

Release blockers retained: unsupported factual claims are not deterministically
gated by the existing LessonRequest; the known negative returned contradictory
success/failure metadata, and the independent negative failed semantic
validation with incomplete retained rejection diagnostics. Neither is counted
as abstention. A typed Evidence Gate and safe rejection diagnostics were reviewed
as design proposals only and are not implemented in this checkpoint.

Additional limitations retained: misleading unequal-whole pizza analogy,
overstated Counter safety claims, water-cycle elaborations beyond supplied
notes, limited live sample sizes, external-only detailed verification artifacts,
the historical replan-ID violation and grading timeout, and outstanding broader
P1 scheduler/trigger/approval/evaluation acceptance. Positive integration does
not close those gates.

### Staging and proposed commit

Exactly the 13 reviewed project files were staged using explicit paths. The
staged diff is the proposed engineering checkpoint; commit and push remain
pending the user's approval. No Evidence Gate, new feature, prompt adjustment or
unrelated refactor was introduced during checkpoint review.

Proposed subject: feat: add D8 LangGraph orchestration checkpoint

Proposed body: compose the existing Workers with validated routing, isolated
inputs, bounded graph execution and ordered grading results; include targeted
lesson validation/recovery changes and frozen synthetic cases. Record 208 passing
tests and successful positive integration while retaining failed lesson-risk
acceptance and blocked P2 release acceptance.

Action record: inspected the complete tracked diff and untracked sources,
fixtures, runner and historical record; reviewed correctness, type boundaries,
safety and execution limits; checked lockfile changes and historical hashes;
reran the full suite and offline lock check; checked staging exclusions and
credential patterns; appended this checkpoint; staged the explicit reviewed set;
exported the complete staged diff for approval. No commit or push was performed.
