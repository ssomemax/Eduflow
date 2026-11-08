# EduFlow

A lightweight AI Agent orchestration system for training institutions, designed around context isolation, controlled concurrency, human approval, and measurable evaluation.

**Status: P1 planning scaffold.** No application functionality is implemented yet.

Scope: exactly three workers (RAG Q&A, assignment grading and feedback, lesson preparation); two triggers (assignment submission and repeated absence or declining grades); FastAPI and CLI; synthetic data only. Changes to grades and release of messages to students or parents require human approval. All message delivery is simulated. No watchdog, multichannel integration, or real parent notifications.

Review the [requirements and P2 acceptance criteria](docs/requirements.md), [proposed architecture](docs/architecture.md), [logical contracts](docs/contracts.md), [Worker and Trigger workflows](docs/workflows.md), and [technology decisions](docs/decisions.md). The specifications are P1 planning work for supervisory review.

See the [evaluation plan](docs/evaluation.md) and [P2 acceptance specification](docs/acceptance.md) for the proposed thresholds and evidence required to complete P2.
