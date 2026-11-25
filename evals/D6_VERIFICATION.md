# D6 verification record

Verified on 2026-11-24 in D:/Projects/Eduflow against D5 commit 52228bf.

## Implementation and authorship

The student directed the D6 requirements and approved Codex implementation using
ub-mode. The D1-D5 implementation is the pre-existing project baseline.
Codex authored the D6 changes in workers/qa.py, the optional execution metadata
in api/model_client.py, the termination tests, the two existing-test adjustments,
and this verification record. The student reviewed and accepted the engineering
results. There are no separately student-authored D6 implementation edits in the
reviewed diff.

## Reviewed behavior

- One turn means one attempted model invocation. A successful final response ends
  the invocation immediately, including on the final permitted turn.
- The tool path accepts an integer max_turns from 1 to 4, excluding booleans.
  Each turn still permits at most two tools. The default is four model calls.
- Whole-batch role, name, and argument checks precede execution. Canonical
  signatures use the allowlisted name and validated argument values, case-fold
  string values consistently with the current two tools, and sort JSON keys.
- A signature appearing in consecutive batches stops the entire current batch
  before execution. Different arguments and nonconsecutive reuse remain allowed.
- Counters, signatures, evidence, and termination reason are invocation-local.
- Repetition and turn exhaustion return review-required TeachingAnswer results
  using previous evidence, with an explicit reason. Missing evidence remains
  Not Found. Invalid JSON and invalid answers retain the existing error path.
- Usage summaries add turn_number, model_call_count, tool_execution_count and
  termination_reason. Tool execution count includes attempted executions.
  Existing status values explain timeout, transport, tool failure and cancellation.
  Their termination_reason can be null. Actual usage is aggregated, with null for
  any dimension missing from a model call.
- D5 document execution retains its existing four-call budget and source-selection
  protocol. D6 repeat detection applies to the tool path. Mixed requests continue
  to return clarification before any model invocation.

## Tests and compatibility

Command run using the existing project environment:

~~~powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
~~~

Closeout result: 123 passed in 3.25 seconds, comprising the original 108 cases
and 15 new termination cases. The original exhaustion test now uses distinct
unknown course codes so repetition does not terminate its four-turn scenario.
Its four-model-call and eight-tool-execution assertions remain in place.
The existing usage-log test checks the new fields alongside its original checks.
D5 source-selection, citation, injection-defense and routing tests passed.
Repetition and exhaustion were forced using mocks.

## Live verification evidence retained from D6 implementation

Existing local qwen3.5:9b was checked with think=false, temperature=0, seed=42
and a 45-second timeout.

- Initial schedule request: ReadTimeout before receiving provider output.
  No completed provider usage was available. This failure remains part of the
  record. Model-loading delay was suspected but not established independently.
- Subsequent independent schedule verification: valid answer with Monday and
  15:00, one get_course_schedule proposal followed by a final answer, with actual
  provider totals of 1,025 input and 140 output tokens.
- Document question: validated answer with a source citation, one model call,
  833 input and 14 output tokens.
- Mixed schedule/policy request: validated clarification requiring review, zero
  model calls and null token counts.

The live checks above were performed during D6 implementation and were not
repeated during closeout. The closeout reran the full deterministic test suite.

## Scope and limitations

D5 is committed locally, including its repair at 52228bf. Publication to the
remote is pending separately. AGENTS.md and .agents/skills/ub-mode/SKILL.md are
untracked workflow files outside this staged D6 change. data/eduflow.db remains
ignored by the existing *.db rule. No database, model cache, credentials, or
generated evaluation results belong in the D6 staging set.

The crapper, dryer and mutator companion tools were unavailable on PATH during
D6 work. Their complexity, duplication and mutation checks remain unverified.
The invocation budget is exposed at the Worker boundary. It is not an additional
public /chat request field. Real-model success on these samples does not establish
absence of future timeouts.
