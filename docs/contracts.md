# EduFlow logical data contracts

These contracts define application behavior for review. Field names describe logical records. HTTP serialization, CLI arguments, Python types, and physical database schema are open implementation details.

## Shared rules

- Use opaque, nonempty IDs, stable references to synthetic records, and UTC timestamps. Validate type, length, allowed values, and cross-record references before accepting a record. Server-owned identifiers, timestamps, actor identities, and states are assigned or verified by the owning service.
- `correlation_id` links records produced by the same request or trigger. It supports tracing and is not a deduplication key. A downstream record inherits the original value. Origin fields identify the immediate cause.
- Idempotent operations compare validated payloads. A replay with the same key and same payload returns the existing result or status. Reuse of the same key with different content returns `IDEMPOTENCY_CONFLICT`. Distinct operations use distinct identities.
- A structured error includes `code`, a safe `message`, and the `correlation_id` when assigned. Optional `field_errors` identify invalid fields. Never return a stack trace or include unnecessary record content. The interface adapters present the same application errors.

## TaskRequest

**Owner and purpose.** Shared application intake validates an operator's dialogue request and supplies it to the Router.

- **Required fields.** `request_id`, `correlation_id`, `actor_id`, `idempotency_key`, `text`, and `received_at`. Optional `conversation_id` and explicitly supplied synthetic record references.
- **Validation and status.** The actor must be recognized by the interface boundary, text must be nonempty and within a configured limit, and record references must resolve within the permitted synthetic dataset. This record has no lifecycle status. A clarification is a normal response and creates no task.
- **Errors and identity.** Use `INVALID_INPUT` for malformed requests, `FORBIDDEN` for an unauthorized caller, and `NOT_FOUND` for missing permitted references. Intake deduplicates by `(actor_id, idempotency_key)` and retains the original request and any associated task identity.

## TaskSpec

**Owner and purpose.** The Router supplies a normalized dispatch for a dialogue request or a typed intent from the Trigger Engine. The Async Orchestrator owns admission and task state.

- **Required fields.** `task_id`, `correlation_id`, `origin_type` (`REQUEST` or `TRIGGER`), `origin_id`, `worker_type`, typed `input`, positive `timeout` with an explicit unit, `created_at`, and `status` once admitted.
- **Validation and status.** Allow only `RAG_QA`, `ASSIGNMENT_GRADING`, or `LESSON_PREPARATION`. Validate the typed snapshot against the [Worker contracts](workflows.md#worker-contracts). A trigger origin is the canonical assignment event ID or the event ID reserved for a specific risk case revision. Its downstream records inherit that event's correlation ID. Allowed statuses are `QUEUED`, `RUNNING`, `SUCCEEDED`, `FAILED`, and `TIMED_OUT`.
- **Errors and identity.** Use `INVALID_TASK_SPEC` for a malformed dispatch, `QUEUE_FULL` for an admission rejected for lack of capacity, `SCHEDULER_UNAVAILABLE` for closed intake, and `PERSISTENCE_UNAVAILABLE` if admission cannot be confirmed in storage. Capacity rejection creates no task and may be retried with the same origin. Enforce at most one admitted task per `(origin_type, origin_id)` and return its `task_id` on replay, even if intake is full or closed. If commit status is uncertain, resolve by that same origin before retrying admission.

## WorkerResult

**Owner and purpose.** The Worker returns an output for its invocation. The Async Orchestrator validates it and records one terminal result per task. The orchestrator supplies the result for exceptions, timeouts, and interruptions, including tasks that never started.

- **Required fields.** `task_id`, `correlation_id`, `worker_type`, terminal `status`, and `completed_at`. For `SUCCEEDED`, require a typed `output` and a possibly empty `proposed_actions` list. For `FAILED` or `TIMED_OUT`, require a structured `error` and accept no proposals.
- **Validation and status.** Match `task_id`, `correlation_id`, and Worker type. Validate output, citations, and allowed proposals against the [Worker contracts](workflows.md#worker-contracts). RAG abstention after successful retrieval is a valid result. Only valid complete output is accepted for a single successful task. A collection can contain both successes and failures.
- **Errors and identity.** Use `MODEL_SERVICE_FAILED`, `RETRIEVAL_FAILED`, `INVALID_MODEL_OUTPUT`, `INVALID_WORKER_RESULT`, or `WORKER_FAILED` for the applicable failure. Use `TASK_TIMEOUT`, `SHUTDOWN_INTERRUPTED`, or `PROCESS_INTERRUPTED` for orchestrator-owned deadlines or interruptions. See [failure behavior](workflows.md#retrieval-and-model-boundary). The result key is `task_id`. Invalid output, including an invalid proposal, fails the task without publishing partial output or approval requests. A duplicate terminal write cannot replace an accepted result or create new approvals.

## ProposedAction

**Owner and purpose.** A Worker proposes an effect in its result. The Approval Service validates and owns the immutable accepted proposal.

- **Required fields.** `action_id`, `correlation_id`, `origin_type` (`TASK`), `origin_id` (the task ID), stable `proposal_key` within that origin, `action_type` (`CHANGE_RECORDED_GRADE` or `RELEASE_MESSAGE`), typed `target`, typed `payload`, versioned `preconditions`, and `reason`.
- **Validation and status.** Only grading can propose a recorded grade change. Include a synthetic grade target, proposed score and maximum, submission revision, rubric version, and the expected current grade revision or explicit absence precondition. Message release identifies a synthetic student or parent and the exact body. A grading message binds the submission revision and rubric version. A triggered intervention message binds the risk case revision, evidence fingerprint and policy version. An ordinary lesson message binds the reviewed draft and authorized synthetic recipient. Verify provenance and content on proposal intake, and check freshness against current records before execution. The proposal has no separate lifecycle status.
- **Errors and identity.** Use `INVALID_PROPOSAL` for invalid actions or payloads and `STALE_TARGET` for a changed target. Enforce uniqueness of `(origin_type, origin_id, proposal_key)` and bind it to one `action_id`. Any substantive edit requires a new proposal identity and a fresh approval.

## ApprovalRequest

**Owner and purpose.** The Approval Service creates and displays one request per accepted action and tracks its lifecycle.

- **Required fields.** `approval_id`, `action_id`, `correlation_id`, `created_at`, `status`, and the immutable proposal reference. Attach `decision_id` after a decision and `executed_at` only after execution.
- **Validation and status.** Allowed states are `PENDING_APPROVAL`, `APPROVED`, `EXECUTED`, and `REJECTED`. The request must reference an existing valid proposal. The review view must show the exact target, payload, and reason.
- **Errors and identity.** Use `NOT_FOUND` for a missing permitted request and `APPROVAL_REQUIRED` or `INVALID_APPROVAL_STATE` when execution is attempted without a valid approval. Repeated creation for an `action_id` returns the same request.

## ApprovalDecision

**Owner and purpose.** The Approval Service records the decision of a human reviewer whose authority is verified at the application boundary.

- **Required fields.** `decision_id`, `approval_id`, `action_id`, `correlation_id`, `reviewer_id`, `idempotency_key`, `decision` (`APPROVE` or `REJECT`), and `decided_at`. Require a reason for rejection. A comment is optional on approval.
- **Validation and status.** Derive `reviewer_id` from the principal verified using configured demo credentials. Accept a first decision only when the referenced request is `PENDING_APPROVAL` and the action matches the reviewed proposal. The decision is immutable and has no lifecycle of its own.
- **Errors and identity.** Use `FORBIDDEN` for an unauthorized reviewer and `INVALID_APPROVAL_STATE` for a second, distinct decision. Deduplicate identical submissions by `(reviewer_id, idempotency_key)`. Enforce a single accepted decision per `approval_id` even if concurrent requests use different keys.

## Trigger event

**Owner and purpose.** The Trigger Engine records and evaluates a `TriggerEvent` against one of two code-defined rules. Event delivery, Worker admission, and action execution have separate identities.

| Required field | Meaning |
| --- | --- |
| `event_id` | Stable delivery event ID supplied by the trusted event source. The first accepted ID is canonical. |
| `event_type` | `ASSIGNMENT_SUBMISSION` or `STUDENT_RISK`. |
| `entity_id` | Submission ID for assignment events. Stable student/course enrollment ID for risk events. |
| `entity_revision` | Positive, monotonically increasing submission or enrollment evidence revision. For risk, each accepted source change affecting that enrollment is represented in a committed evidence revision. |
| `event_time` | UTC time the source emitted the event. Stable on retries. |
| `effective_time` | UTC business time of the source change. Kept for audit. Attendance and grade order come from the underlying evidence. |
| `payload` | Type-specific source record references defined below. |
| `correlation_id` | Trace ID for the event. The canonical event's value is retained across aliases. |
| `idempotency_key` | Stable key for the submitted operation, unique within the event intake of a single SQLite database. |

**Assignment payload.** Require `student_id`, `course_id`, `assignment_id`, `submission_id`, `submission_revision`, `submission_content_ref`, `rubric_id`, and `rubric_version`. Submission ID and revision must match the envelope. The reference and rubric version must resolve to the pinned synthetic records for that assignment.

**Risk payload.** Require `student_id`, `course_id`, and a nonempty list of `changed_evidence_refs`. Each reference identifies the kind (attendance or committed grade), stable record ID and revision, and session or assessment ID. Verify they belong to the enrollment and its committed evidence revision. Evaluate both conditions using the authoritative snapshot. Caller-supplied reason codes or scores are not authoritative. An event has no task or approval lifecycle status.

**Identity and replay.** Canonicalize validated types, UTC timestamps and payload fields before comparison. Use three uniqueness checks: `event_id`, `idempotency_key`, and `(event_type, entity_id, entity_revision)`. Compare business content using the semantic tuple, both source timestamps and canonical payload. Exclude delivery aliases and correlation ID. If every existing key points to the same canonical event and content matches, return that event and its linked outcome. Record any newly observed ID or key as an alias of that event. If a key maps to different content, or the submitted identities resolve to different events, return `IDEMPOTENCY_CONFLICT` without new work. Serialize the lookup, canonical event or alias write, and dispatch ownership decision with SQLite transactions and uniqueness constraints. A concurrent duplicate returns the winning canonical outcome or its current admission status.

**Corrections and admission.** A correction keeps the entity ID, advances the authoritative revision, and uses a fresh event ID and idempotency key. Keep earlier records and effects in the audit history. A lower revision than the current committed source can be retained as superseded for audit and cannot initiate new work. A replay for an already admitted task returns that historical task even when superseded. A future or uncommitted revision fails validation. Use `INVALID_EVENT` for malformed or mismatched data and `NOT_FOUND` for a missing permitted source reference. A still-current origin rejected with `QUEUE_FULL` can retry admission on explicit resubmission. SQLite keys prevent multiple admitted tasks per origin within the single-owner database. The in-memory queue does not provide durable replay or cross-process exactly-once delivery.

**Risk case identity.** The Trigger Engine stores one case per student/course and one current revision at a time. Pin the rule policy version and ordered evidence references, revisions and missing markers in the case revision. Reuse that revision and its canonical dispatch origin on unchanged evidence. Both reason codes share one case and one dispatch. A superseding revision retains prior history. See [academic risk](workflows.md#academic-risk).

## Task transitions

The Async Orchestrator owns all five task states and every transition, including startup reconciliation. Workers and interface callers cannot set state.

| From | To | Condition |
| --- | --- | --- |
| No task | `QUEUED` | A new submission passes validation, reserves queue capacity, and commits the task record. |
| `QUEUED` | `RUNNING` | The orchestrator claims a slot and commits the transition before invoking the Worker. |
| `QUEUED` | `FAILED` | Shutdown interrupts a waiting task (`SHUTDOWN_INTERRUPTED`), or startup reconciles a task left by the previous process (`PROCESS_INTERRUPTED`). |
| `RUNNING` | `SUCCEEDED` | The orchestrator accepts a valid result before the execution deadline, including validation of any proposed actions. |
| `RUNNING` | `FAILED` | The Worker raises an exception, returns an invalid result, or is interrupted by shutdown or process exit. |
| `RUNNING` | `TIMED_OUT` | The execution deadline expires before the orchestrator collects a valid result. |

`SUCCEEDED`, `FAILED`, and `TIMED_OUT` are terminal. Check the expected source state on each write. Commit the transition and its audit atomically. On a terminal transition, also commit the sole result and any validated proposals and pending approvals in that transaction. A failed or timed-out invocation has no accepted proposals. An exact completion replay returns the stored outcome. A conflicting completion cannot replace it, and late output from an expired or interrupted invocation is discarded. Other disallowed transitions return `INVALID_TASK_TRANSITION` with no state change. Task success can coexist with a pending or rejected approval.

Admission commits `QUEUED` before queue publication and acknowledges only after publication. Queue saturation or scheduler closure creates no task and has no lifecycle state. A storage failure prevents acknowledgement of any uncommitted transition. Startup reconciles committed nonterminal rows to `FAILED` with `PROCESS_INTERRUPTED` before intake opens. No task is replayed automatically. An existing admission key still resolves to its original task, including an interrupted result. Retrying that work requires a new request or event identity. See [submission, dispatch, and collection](architecture.md#submission-dispatch-and-collection).

## Approval transitions

The Approval Service owns every approval state and transition. A configured demo token maps to a trusted reviewer principal at the interface boundary. The service requires that principal to approve, reject, or request execution. It does not accept a reviewer identity solely from a payload. The proposal becomes immutable on acceptance and the review is bound to its exact action ID, target, and payload.

| From | To | Condition |
| --- | --- | --- |
| No approval | `PENDING_APPROVAL` | Create one request for a validated, immutable proposed action. |
| `PENDING_APPROVAL` | `APPROVED` | An authorized human approves the exact action. Commit the decision, transition, and audit together. |
| `PENDING_APPROVAL` | `REJECTED` | An authorized human rejects the exact action and supplies a reason. Commit the decision, transition, and audit together. |
| `APPROVED` | `EXECUTED` | An authorized execution request passes the stored decision, action identity, and target precondition checks. Commit the effect, execution record, transition, and audit together. |

`REJECTED` and `EXECUTED` are terminal. A rejected action has no effect. Revisions require a new proposal and human decision. Exactly one accepted decision is allowed per approval. After authenticating the reviewer, return the stored decision on an identical replay. Reject a conflicting key reuse with `IDEMPOTENCY_CONFLICT` and a distinct second decision with `INVALID_APPROVAL_STATE`. Both approval and rejection retain immutable audit history.

Execution is a separate operation. Only the Approval Service can access the underlying grade mutation or simulated delivery write. Within one SQLite transaction, check for a committed execution record keyed by `action_id` and return its outcome if present. Otherwise verify `APPROVED` and the persisted decision. Verify all versioned preconditions before writing, including current submission and rubric versions, expected grade revision or absence, and current risk case and evidence where applicable. A case check uses current committed evidence even if reevaluation has not run. For message release, validate the synthetic recipient and insert a local simulated delivery record only. Each action has at most one committed effect, including across retries and restarts.

A failed execution attempt leaves the approval `APPROVED` and applies no effect. Track the attempt outcome separately in the audit with action ID, time, and safe error code, once storage permits. Return `STALE_TARGET` when a precondition fails and require a new proposal and approval to change it. A transient write failure returns a structured persistence error and can be retried explicitly with the original action ID. If the outcome of a commit is uncertain, reread the execution record before deciding whether it failed. Until storage confirms the outcome, report it as unknown and use the same action ID on retry. No startup process automatically executes an approved action.
