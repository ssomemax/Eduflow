# Proposed P1 architecture

The Router handles dialogue and dispatch. An in-process orchestrator manages independent tasks and bounded concurrency. Worker contexts are isolated per invocation. An approval service guards grade modifications and message release. Workers may propose actions but cannot bypass approval. Approval and task lifecycles are separate.

Directories are placeholders for contracts and implementation, not evidence that features exist. Define lifecycle transitions, task contracts, timeout and failure behavior, trigger deduplication, persistence, and evaluation before implementation. SQLite and a bounded queue are proposals, pending architecture review.

Limitations of the proposed in-process scheduler, including restart and multiple-process behavior, must be documented before implementation is accepted.
