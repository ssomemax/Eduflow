# D7 verification record

Verified on 2026-11-24 against committed D5 repair 52228bf plus the staged D6
checkpoint. The pre-D7 suite had 123 passing cases.

## Authorship and implementation

The student approved Codex implementation under ub-mode and retains project
design ownership. Codex authored the D7 specialist models, grading checks and
reflection loop, lesson execution and replan loop, additive SQLite ledger,
shared specialist runtime, fixtures, tests, smoke runner and this record.
The fixture assignment, reference grade and teaching context are fictional.

The existing model client gained an optional response_schema argument. Existing
callers keep the TeachingAnswer default. The D6-staged client edit remains in the
index. The D7 schema argument is an additional unstaged change in that same file.

## Contracts and loop decisions

Grading has at most three draft attempts, each with at most one evaluator call.
Every draft must contain the supplied submission and rubric identities, exactly
one score per criterion, finite bounded scores, and submission-owned references.
The application calculates the total using Decimal addition. All returned grades
are advisory and require teacher review.

A structurally valid rule violation records correction feedback and consumes an
attempt, without an evaluator call. Malformed model output is a protocol failure.
A normal evaluator rejection records a brief reflection for the next attempt.
Contradictory approval with unresolved issues or corrections cannot pass.
On exhaustion, the latest rule-valid draft is retained for review. If none
exists, the incomplete outcome contains no result or fabricated total.

Lesson preparation supports at most four steps, one replan and six step attempts,
for at most eight model calls. Each versioned plan is committed before steps run.
Dependencies must refer to earlier unique steps. Compatible completed work
survives a replan only if the full step requirements remain equal and its
dependencies were also retained. Execution counters span all plan revisions.
Budget exhaustion returns completed materials with complete=false and teacher
review required. Transport, timeout and protocol failures terminate explicitly.
Cancellation propagates even if recording termination fails.

## SQLite ledger

The D4 schema initializer adds worker_runs, worker_plans and worker_events.
The existing conversation_messages and student_facts records remain intact.
Run IDs isolate work, plans have composite run/revision keys, and events have
composite run/event-number keys. Appends preserve history. Plan insertion and its
event are atomic, as are run termination and its termination event.

Every dynamic SQL value is parameter-bound. Connections close on success and
failure. Writes use short transactions and close before model awaits. A ledger
failure aborts execution and cannot return a fully recorded success. A run may
remain RUNNING if storage becomes unavailable; it requires operator inspection.
D7 provides no automatic restart or replay of that run.

## Deterministic checks

~~~powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
~~~

Result: 161 passed in 6.07 seconds, including all 123 D1-D6 cases and 38 D7 cases.
Coverage includes invalid and missing criteria, bounds, evidence references,
calculated totals, evaluator revisions and contradictions, malformed responses,
maximal lesson budgets, replan compatibility, input budgets, persistence faults,
rollback, connection closure, model-boundary transaction checks, cancellation,
cross-process evaluation history and plan-revision persistence.

The first D7 test run failed during collection because specialist modules had not
yet been implemented. The first implemented slice passed 23 specialist cases.
The fault and regression slices brought the full suite to 161 passing cases.
Both Git whitespace checks passed at final review.

## Live local-model evidence

Model: qwen3.5:9b, non-streaming, think=false, 45-second per-call timeout.
The controlled transport uses the existing configured provider. No retries,
repair calls, additional evaluator passes or alternate models are used.

One grading workflow returned review_required at MAX_ATTEMPTS_REACHED. It made
four real model calls and reported 2,557 input and 1,609 output tokens. Attempt 1
failed the exact criterion-set rule. Attempt 2 produced a rule-valid 80/100 draft;
its evaluator rejected the evidence explanation and recorded a reflection.
Attempt 3 referenced evidence outside the submission and was rejected by the
deterministic check. The ledger retained the rule-valid 80/100 proposal and all
drafts and evaluations. This live run did not obtain evaluator approval.

One lesson workflow completed an initial plan and two sequential steps in three
real model calls, reporting 1,213 input and 427 output tokens. The ledger status
was SUCCEEDED with COMPLETE and one persisted plan revision. Replanning was
verified with mocks. Total live provider usage across both runs was 3,770 input
and 2,036 output tokens. The local cost estimate remains null.

A separate Python reader reopened the on-disk database and checked both runs,
their termination events, the evaluation/reflection history, plan revision 1,
two step results and the final 80/100 proposal. student_facts contained zero rows.

The live database used the system temporary directory:
eduflow-d7-verification.db. The live runner output was eduflow-d7-live.json in
that directory. These generated files are outside the repository.

To reproduce with fresh run identities and the configured local backend:

~~~powershell
$env:EDUFLOW_MODEL = 'qwen3.5:9b'
$env:EDUFLOW_MODEL_TIMEOUT_SECONDS = '45'
$eduRun = 'd7-' + [guid]::NewGuid().ToString('N')
.\.venv\Scripts\python.exe -u -B evals/d7_smoke.py --database (Join-Path $env:TEMP 'eduflow-d7-verification.db') --output (Join-Path $env:TEMP 'eduflow-d7-live.json') --run-prefix $eduRun
~~~

## Limits and action log

Schema validity and evidence-ID ownership do not prove the evaluator's semantic
judgment or the scientific/educational quality of lesson material. These require
human review. The reference grade is an example, not an independent accuracy
benchmark. The broader P2 quality gates remain open.

The crapper, dryer and mutator tools were unavailable on PATH. Their checks have
not been claimed as passing.

Actions were to inspect the baseline and staged files, add failing tests, define
the data contracts, extend the model-call schema parameter, add atomic ledger
operations, implement and test each bounded loop, exercise persistence failures,
run the full regression suite, run both real workflows, and read their committed
records in another process. No D6 files were restaged, committed or pushed.
