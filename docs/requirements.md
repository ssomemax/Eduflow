# EduFlow requirements

This document records the approved P1 scope and the criteria for accepting P2. The P2 application is built, and the [README](../README.md#verification-snapshot) records its current verification results. P2 operators work with synthetic records and self-authored teaching material.

| User | Use case |
| --- | --- |
| Instructor or teaching assistant | Ask questions about teaching material, review assignment scores and feedback, and prepare lessons. |
| Training institution staff | Review a follow-up proposed after repeated absence or declining grades. |
| Authorized human reviewer | Inspect a proposed grade change or student or parent message and approve or reject the specific action. |

Students and parents are synthetic subjects or intended recipients. They do not need accounts in P2.

## Frozen scope

- **Interfaces.** FastAPI and a CLI expose the same application services, validation, and approval rules.
- **Router.** Understand dialogue and dispatch requests to a supported Worker. Ask for clarification when required information is missing or the request is ambiguous. The Router has no responsibility for task execution or scheduling.
- **Exactly three Workers.** RAG Q&A retrieves relevant local teaching documents and grounds answers in them. Assignment grading and feedback uses a rubric to assess a synthetic submission and return a proposed score and feedback. Lesson preparation produces a lesson plan from the requested topic, audience, and objectives.
- **Exactly two Triggers.** Assignment submission initiates the grading and feedback Worker. Repeated absence or declining grades is one student risk Trigger with two qualifying conditions. It records the signal and may create a simulated follow-up proposal for review. Thresholds and observation windows need supervisory review.
- **Tools and retrieval.** Demonstrate structured tool calls with validated arguments and bounded capabilities. Use a local corpus of synthetic teaching documents for retrieval, return source references for grounded answers, and report insufficient evidence when the corpus does not support an answer.
- **Execution.** Run independent Worker invocations concurrently up to a configured limit. Give each invocation an isolated input context and surface failures and timeouts independently.
- **Approval.** A human must approve each proposed modification to a recorded grade and each proposed release of a student or parent message. Approval covers the exact target and payload. Rejection has no action effect. Replaying an approved action must have at most one effect. Worker output is advisory until a separate approval permits execution.
- **Data and delivery.** Use synthetic student data and teaching content throughout. A released message is represented by a local simulated delivery record.
- **Out of scope.** Watchdog services, real messaging or notifications, multichannel integration, and production-grade distributed infrastructure.

## P2 acceptance criteria

Use versioned synthetic fixtures with expected outcomes. Report counts and denominators alongside scores. Separate deterministic checks from model-dependent quality measurements. Require every deterministic case in the designated suite to pass. Fixture sizes and quality thresholds are review items in [technology decisions](decisions.md).

| Area | Required P2 evidence |
| --- | --- |
| Dispatch and interfaces | Cover all three Workers plus an ambiguous request. Report correct dispatch or clarification counts over total fixtures. Verify FastAPI and CLI enforce the same validation and approval behavior. |
| Retrieval and tool calls | Demonstrate a valid structured call and rejection of invalid arguments. Report retrieval hit rate at a stated k using labeled relevant sources and report source support and abstention outcomes, including at least one unanswerable question. |
| Grading and lesson preparation | Report mean absolute score error against human-authored synthetic rubric scores and feedback criterion coverage. Score lesson plans against a predefined checklist for objectives, audience, activities, and assessment. |
| Concurrency and isolation | Exercise at least two overlapping invocations and a queue with more jobs than available slots. Record peak active tasks and require it to stay within the configured limit. Report context leak count using distinct markers, with zero leaks required. Show that a failure and a timeout leave an independent task able to succeed. |
| Trigger behavior | Cover a qualifying and nonqualifying case for each risk condition, an assignment submission, and duplicate input. Record emitted events and resulting tasks or proposals. Require zero duplicate effects for replayed source events. |
| Approval and audit | For both sensitive actions, exercise pending, rejected, approved, stale target, and duplicate execution cases. Require zero effects before approval, after rejection, or on a stale target, and exactly one local effect after successful execution and replay. Verify that task, event, approval, and effect records can be correlated where applicable. |

See [architecture](architecture.md) for component boundaries and [contracts](contracts.md) for validation and lifecycle rules.
