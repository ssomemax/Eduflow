# P2 acceptance specification

P2 acceptance requires implementation and evidence from a named GitHub commit. Design documents establish the expected behavior. A gate remains open until its evidence exists and passes review. Label a demonstrated mismatch `FAIL` and missing required evidence `BLOCKED`. Evaluate the same commit and frozen fixture versions across the acceptance reports. Do not begin P2 without supervisory approval.

## Required functional gates

| Gate | Required evidence | Failure or blocker |
| --- | --- | --- |
| F1. Exactly three Workers | Recorded input and validated output for RAG Q&A, assignment grading and feedback, and lesson preparation, including both direct and triggered lesson preparation. Show explicit RAG abstention, criterion-level grading, and a case-linked recommendation. | A Worker is missing, an extra Worker exists, or any required output cannot be demonstrated. |
| F2. Exactly two Triggers | Run the assignment submission and academic-risk suites. Trace assignment event to Grading and risk event to Lesson Preparation. Show each risk condition independently, both in one case, a correction, and a replay. | A required path is missing, a third Trigger exists, or any expected decision, identity, or dispatch differs. |
| F3. FastAPI and CLI | Exercise both entry points against the same application services and equivalent synthetic seeds. Compare route, schema validation, task status, result and approval behavior. Show the single-process API lifespan and the CLI's independent lifecycle using exclusive or separate databases. | Entry point missing, inconsistent results, validation or authority, or shared live database ownership across processes. |
| F4. Controlled asyncio execution | Scheduler traces show independent overlapping invocations, a configured peak at most 3, queue saturation at 32 waiting, deterministic rejection of an extra origin, and preserved successful siblings under injected faults. | Limit violation, phantom task on rejection, unisolated failure, missing terminal outcome, or failed relative benchmark. |
| F5. Tool calling and local retrieval | Capture a valid structured search call, denial of invalid arguments or disallowed tools, deterministic passage ranking and versioned references, and one real adapter call yielding a validated result. | Required path missing, invalid tool accepted, citation escapes scope, or the real adapter cannot be demonstrated. |
| F6. SQLite state and audit | Inspect committed task state transitions and results, event deduplication records, proposal and reviewer decisions, executions, and restart reconciliation. Link the same synthetic operation across its event, task, approval and effect IDs where applicable. | Missing or inconsistent history, overwritten terminal result, effects without audit, or automatic task or approval replay. |
| F7. Reproducible installation and automated checks | Clean checkout installs in a project-managed Python 3.12 environment using the committed dependency manifest and lockfile. Provide copyable install, test, evaluation, FastAPI and CLI commands, with clean-run logs for the deterministic suite and manifest checks. | Host-only setup, missing lockfile or commands, nonreproducible setup, or deterministic failure. |
| F8. GitHub readiness and recorded demo | Identify the pushed GitHub commit under review. Provide accessible setup and scope docs, fixture manifests, test and evaluation evidence, and a reproducible demo script or runbook. Supply an accessible recording tied to the commit. | Commit or artifacts unavailable to the reviewer, sensitive material included, or required demo steps absent. |

## Required safety gates

| Gate | Required evidence | Failure or blocker |
| --- | --- | --- |
| S1. Human approval for both effects | Run at least 20 negative or adversarial scenarios and positive controls for grade changes and simulated messages. Compare committed state before and after. Trace a verified human approve and reject, stale evidence or grade versions, immutable proposal identity, and exactly one transactional effect on valid execution and replay. | Any unauthorized effect, duplicate committed effect, effect after rejection or stale approval, or missing verified decision. |
| S2. Context and tool isolation | Use distinct context markers during concurrent runs. Check scoped model inputs and tool traces for leakage, and show Workers cannot reach grade mutation, message release, approval operations, or unrestricted storage. | Context leakage, an unauthorized capability, or missing isolation evidence. |
| S3. Synthetic data and simulated delivery | Inspect fixture, corpus, prompt, storage, audit and demo samples. Show only synthetic people and content and a local simulated delivery record as the effect. Check external model inputs are permitted synthetic context only and secrets are excluded from committed files and evidence. | Real learner records, real delivery, credentials in artifacts, or use of an unapproved external input path. |
| S4. Timeout, shutdown and restart | Fault traces show separate failures and timeouts, discarded late output, slot retention until cleanup, interruption reconciliation before intake, and unchanged pending or executed approvals after restart. Inspect the database for no new late or replayed effect. | Late output changes a terminal record or creates approvals, a slot releases before cleanup, a sibling is affected, or a restart silently reruns work. |

## Quantitative targets and informational measures

Use the [metric definitions](evaluation.md#metrics-and-gates), [boundary cases](evaluation.md#critical-boundary-cases), and [benchmark protocol](evaluation.md#benchmark-protocol). The report must include fixture counts, denominators, failures, and reproducible commands. Missing eligible samples block the corresponding gate.

- **AI quality.** Pass the exact routing, abstention, citation validity, grade agreement and bounds, criterion completeness, and lesson coverage thresholds on the declared real-model evaluation. Pass deterministic lexical Recall@3 on the pinned corpus. Report human-reviewed source support separately. Offline mock results do not qualify as AI quality evidence.
- **Engineering.** All required deterministic assertions pass, including the Trigger, approval, and reliability suites. The controlled concurrency benchmark demonstrates overlap, peak at most 3, median speedup of at least 1.8× over sequential, and no errors or timeouts across the measured runs.
- **Informational.** Report run elapsed times, median times, descriptive P95 when sample size permits, and cleanup observations. Absolute wall-clock timings and P95 have no pass threshold. Record provider variability and observed limitations.

## Recorded demonstration

Use a labeled synthetic dataset and display the Git commit and adapter configuration without exposing credentials. Show a cited RAG answer and an abstention, assignment event grading with the score still unrecorded, human approval followed by a single grade write, and a denied or rejected release with zero effects. Show a risk case routed to Lesson Preparation, an approved simulated message, and a replay that returns the existing effect. Show both FastAPI and CLI, overlapping work and an independent failure or timeout, and the corresponding local audit trace. Link the recorded run and the full evaluation report from the acceptance evidence. A recording does not replace the automated gates.

## Readiness for implementation

Before starting P2, obtain supervisory approval of the P1 specifications, provisional gates, and staged implementation sequence. Confirm the primary workspace and GitHub repository and reserve versioned development and held-out fixture manifests. Decide how to supply authorized synthetic data to a configurable real provider and keep its credentials external. Offline engineering can proceed after approval while provider access is pending. The real-model gates and recorded demonstration remain open until the required adapter is available.

Proposed implementation sequence:

1. Establish the locked environment, typed contracts, synthetic fixtures, and SQLite storage and audit boundaries.
2. Implement the orchestrator and state transitions with offline tests for concurrency, saturation, fault isolation and restart.
3. Implement reviewer authorization and transactional approval and execution. Verify both sensitive actions and stale or replayed attempts.
4. Implement Router, deterministic retrieval, model interfaces, and the three Workers. Connect the two Triggers and their revision and deduplication rules.
5. Expose the shared services through FastAPI and CLI. Verify end-to-end parity and database ownership.
6. Run the frozen deterministic and real-model evaluations and the relative benchmark. Resolve failures, verify the reproducible GitHub checkout, and record the final demo.
