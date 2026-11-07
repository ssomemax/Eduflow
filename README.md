# EduFlow

A lightweight AI Agent orchestration system for training institutions, designed around context isolation, controlled concurrency, human approval, and measurable evaluation.

**Status: P1 planning scaffold.** No application functionality is implemented yet.

Scope: exactly three workers (RAG Q&A, assignment grading and feedback, lesson preparation); two triggers (assignment submission and repeated absence or declining grades); FastAPI and CLI; synthetic data only. Changes to grades and release of messages to students or parents require human approval. All message delivery is simulated. No watchdog, multichannel integration, or real parent notifications.

See `docs/architecture.md` for the proposed structure. Component boundaries and implementation details remain subject to P1 review.
