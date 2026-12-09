# EduFlow architecture

The Router handles dialogue and dispatch. An in-process orchestrator manages independent tasks and bounded concurrency. Worker contexts are isolated per invocation. The Approval Service guards grade modifications and simulated message release. Approval and task lifecycles are separate. This specification describes the P2 design, and the components now live under [`src/eduflow/`](../src/eduflow/). Where the implementation departs from it, such as dense retrieval, [technology decisions](decisions.md) records the change.

## Responsibilities

| Component | Responsibility |
| --- | --- |
| FastAPI and CLI | Validate input at the boundary, call the same application services, and present task status, results, and approval outcomes. Business rules and sensitive actions live in shared services. |
| Router | Understand dialogue or receive a validated typed intent from the Trigger Engine. Select one of the three Workers or request clarification for ambiguous dialogue, and emit a `TaskSpec`. Grading, RAG retrieval, lesson preparation, risk evaluation and scheduling belong to other components. |
| Trigger Engine | Validate and deduplicate the two synthetic event types, resolve pinned source records, and evaluate academic risk in code. Send assignment intents and qualifying risk case intents to the Router. Both risk conditions share one case and one dispatch for a given evidence revision. |
| Async Orchestrator | Admit and schedule `TaskSpec` records using a bounded queue and concurrency limit. Construct an isolated context per invocation, track status and timeouts, and persist the accepted result and any linked approvals. |
| RAG Q&A Worker | Retrieve local teaching passages through the retrieval capability. Return a grounded answer with source references or report insufficient evidence. |
| Assignment grading and feedback Worker | Assess a synthetic submission against a rubric, return a proposed score and feedback, and emit typed proposals for recorded grade changes or message release. |
| Lesson preparation Worker | Produce a lesson plan for the supplied audience, topic, and objectives. For a qualifying risk case, return an intervention recommendation and optionally propose a message for review. |
| Tool layer | Expose named, allowlisted capabilities with validated inputs and structured outputs. Scope tools to the invoking Worker. Worker tools have no capability to write recorded grades or release messages. |
| Retrieval layer | Search a versioned local synthetic teaching corpus using deterministic lexical ranking. Return passages with document ID, document version, and passage ID. Corpus and search interfaces are read-only. |
| Model interface | Provide structured model calls through a provider-neutral adapter, with a configurable real LLM adapter and deterministic mock. Validate responses before they become Worker results. |
| Approval Service | Validate and persist proposals, record authorized human decisions, and mediate execution. Verify approval and target preconditions at execution time. Apply approved effects and audit them through a single SQLite transaction per action. |
| SQLite persistence | Store task and result records, trigger identities, approvals and decisions, synthetic grades, simulated deliveries, and audit events. Enforce unique identities and transactional writes for records that must change together. |
| Evaluation and audit | Run fixture-based measurements defined in the requirements. Record task transitions, trigger intake, approval decisions, and sensitive execution outcomes with correlation IDs. Keep audit storage local. |

## Request, trigger, and approval flows

1. FastAPI or CLI validates a `TaskRequest`. The Router returns a clarification or selects a Worker and emits a `TaskSpec`. The Async Orchestrator owns admission and execution from that point.
2. Trigger intake uses the same application boundary. After validation and deduplication, the Trigger Engine sends an assignment intent or a qualifying risk intent to the Router. Assignment submission goes to Grading. A risk case goes to Lesson Preparation. Only a validated Worker result can supply action proposals. See [workflows](workflows.md) for inputs, evidence and corrections.
3. The orchestrator passes the Worker a task-specific snapshot of authorized inputs, tool capabilities, and any conversation information needed for that invocation. Workers do not share mutable conversation state. Shared corpus resources are read-only.
4. The orchestrator records the terminal Worker outcome. For a successful result with valid proposals, it persists the result and linked pending approvals together. For a failed or timed-out invocation, it accepts no action proposals. The Approval Service owns proposal validation and approval state, including when approval requests are created as part of task completion.
5. A human reviewer sees the exact proposal. Rejection closes the approval. After approval, execution rechecks the decision, target preconditions, and action identity. A recorded grade change or simulated delivery, its execution audit, and the `EXECUTED` transition commit together. A successful task can have approvals that remain pending or are later rejected.

## Process and scheduler ownership

Each application process owns exactly one Async Orchestrator and its queue, execution slots, and task handles. FastAPI creates and starts its orchestrator in the application lifespan before accepting submissions. Lifespan shutdown closes that orchestrator. The CLI calls the same application service interfaces and starts and closes its own orchestrator. A CLI invocation that submits work waits for its requested task outcomes before closing. It uses a separate database while the API is running, or uses the same database only when it has exclusive ownership.

The P2 API demo runs in one process with one scheduler owner for its SQLite database. Multiple API processes and a concurrent CLI using the same database are unsupported. Separate processes do not share an in-memory queue or slot count. They could exceed the intended concurrency limit, and one process could incorrectly reconcile another process's live tasks as interrupted. SQLite provides transactional storage. Distributed scheduling is outside scope.

## Submission, dispatch, and collection

1. **Submission.** The orchestrator serializes admission with queue closure and deduplicates accepted origins before checking capacity. Reserve a waiting position before creating a task. If the 32 waiting positions are occupied, return `QUEUE_FULL` immediately. A rejected submission creates no task or task status. If admission is closed, return `SCHEDULER_UNAVAILABLE` for new work.
2. **Publication.** Commit the `QUEUED` record and its transition audit before publishing the reserved queue entry. A confirmed failed commit releases the reservation and returns `PERSISTENCE_UNAVAILABLE`. If the commit outcome is uncertain, check for the row by origin before releasing or publishing the reservation. If it cannot be resolved, close intake and report `PERSISTENCE_UNAVAILABLE` without claiming rejection or acceptance. Publish into the reserved position before acknowledging admission and without yielding between confirmed commit handling and publication. Status reads use committed state, so they can observe `QUEUED` before the acknowledgement. A process exit between commit and publication is handled by startup reconciliation. The SQLite transaction and in-memory queue do not form one durable transaction.
3. **Dispatch.** Take waiting entries in admission order as slots become available. Commit `RUNNING` and its audit before invoking a Worker. The configured limit applies across all Worker types and request or trigger origins in that process. The initial settings are 3 concurrent executions and 32 waiting tasks. The Worker deadline starts at dispatch and excludes queue time. Its proposed configurable default is 60 seconds.
4. **Collection.** Track each invocation by task ID and correlation ID. Each gets its own outcome and safe structured error if applicable. When a caller collects several task IDs, return outcomes by task ID and retain successes alongside failures, timeouts, and any still-pending statuses. A failure never cancels a sibling. A result remains useful while its separate approvals are pending or rejected.

## Context and failure isolation

Give each invocation its own typed input object with a snapshot of the required conversation context and authorized synthetic records. Do not share mutable conversation history, input objects, or scratch state. The invocation receives only the tools allowed for its Worker type. Tool arguments and outputs are validated. Shared retrieval resources are read-only. Workers have no access to grade mutation, message release, or unrestricted storage handles. The orchestrator validates the Worker-specific output and attaches task and correlation IDs before persistence. See [WorkerResult](contracts.md#workerresult) for output fields and handling of partial and invalid results.

Wrap each invocation so an exception becomes a result for that task. Cancellation used for deadlines and shutdown is handled explicitly. An unhandled exception in an asyncio task group can cancel siblings, so using a task group alone does not provide isolation. Track the invocation through cleanup and release its slot only when its work and owned child operations have ended.

Use a monotonic deadline and one completion path per task. When the deadline expires before a valid result is collected, record `TIMED_OUT`, request cancellation, and discard all late output and proposals. asyncio cancellation is cooperative. Blocking tools must stay off the event loop, and tools that may continue after cancellation must be read-only for domain state and unable to invoke sensitive effects. A tool that keeps running still occupies the invocation's slot. No hard stop is guaranteed.

## Shutdown and restart

On orderly shutdown, close admission and stop dispatch. Mark queued tasks `FAILED` with `SHUTDOWN_INTERRUPTED`. Let running invocations finish within the configurable shutdown grace period, proposed at 15 seconds, subject to their Worker deadlines. If the Worker deadline expires first or at the same time, record `TIMED_OUT`. If the grace period expires first, mark unfinished running tasks `FAILED` with `SHUTDOWN_INTERRUPTED`. Request cancellation in either case. An already terminal task keeps its recorded outcome. Close resources after invocation cleanup. If an uncooperative tool prevents cleanup, process termination may be required. Only start a replacement after the previous owner has exited. The timeout and grace values are design defaults awaiting evaluation.

SQLite retains committed task metadata, transition history, results, and approval effects. The queue and live invocation handles are lost on restart. Before opening admission, reconcile every persisted `QUEUED` or `RUNNING` task to `FAILED` with `PROCESS_INTERRUPTED`, recording the result and transition together. If reconciliation cannot commit, keep intake closed. P2 has no automatic replay of tasks or approved actions. An explicit retry of a previously admitted task requires a new request or event identity. An explicit retry of approved execution uses the original action ID and checks for an already committed effect.

## Model budgets and audit retention

QA, Grading, and Lesson Prep share model limits. The default context and output limits are 4,096 and 2,048 tokens per call, configurable with `EDUFLOW_MODEL_CONTEXT_TOKENS` and `EDUFLOW_MODEL_OUTPUT_TOKENS`. Each run defaults to 49,152 total tokens under `EDUFLOW_RUN_TOKEN_BUDGET`. Before a call, the worker requires room for the full context and output allowances. It then charges Ollama's reported usage, substituting the corresponding allowance for each missing count. Set `EDUFLOW_RUN_COST_LIMIT_MICROS` with `EDUFLOW_INPUT_COST_MICROS_PER_TOKEN` and `EDUFLOW_OUTPUT_COST_MICROS_PER_TOKEN` to enforce a run cost ceiling in the configured microunits. Cloud providers bill whatever input they accept, so each cloud request is checked against the ceiling before sending, using the UTF-8 size of the assembled request as an upper bound on its input tokens. Budget exhaustion stops the run and creates no approval or effect.

Scheduled model usage and QA tool events carry task and correlation IDs, version stamps, and a stop reason when available. Terminal scheduler transitions persist the last applicable versions and stopping reason alongside the immutable SQLite audit record. Earlier transitions and older history may lack version stamps.

The configured SQLite database retains task inputs, outputs, specialist snapshots, and approval evidence for local inspection and replay analysis. These records can contain full synthetic submission or lesson content and persist until the operator manages or removes the database and its backups. Operational usage logs carry filtered metadata and omit request bodies, model text, and tool arguments. Legacy `/chat` request validation returns a generic error without echoing submitted values.

## Approval boundary

FastAPI and the CLI use a configured demo reviewer token. The interface verifies the credential and establishes a reviewer principal from trusted configuration. The Approval Service checks that principal before it accepts a decision or executes an action. A reviewer ID supplied in the payload grants no authority. Keep the token out of persisted decisions, logs, and fixtures.

The Approval Service binds a human decision to the exact immutable proposal. Approval and execution are separate operations. The service owns the only path to grade mutation or insertion of a local simulated delivery record. Execution verifies the applicable grade, submission, rubric or risk evidence revisions and commits the effect, execution audit, and `EXECUTED` transition together. Failed attempts are tracked separately from the approval state. See [approval transitions](contracts.md#approval-transitions) for duplicate decisions, failed execution, and retries.

See [contracts](contracts.md) for identifiers and state transitions and [technology decisions](decisions.md) for defaults and open questions.
