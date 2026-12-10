# EduFlow technology decisions

The table below is the P1 baseline that went to supervisory review. P1 added no dependencies or runtime configuration. Later sections record decisions made during P2.

| Area | Proposed baseline | Alternative and trade-off |
| --- | --- | --- |
| Runtime | Python 3.12 in a project-managed environment | A different supported Python version could be considered for dependency compatibility. Align on one minor release for reproducible development and evaluation. |
| Dependencies | uv for environment and dependency management, with a future manifest and lockfile | pip with venv is widely available but requires a separate decision for locking. Use a project environment so dependencies remain separate from host Python and the Kaggle CLI environment. |
| Concurrency | asyncio with one orchestrator per process, initially 3 concurrent Worker executions and 32 waiting tasks. Proposed configurable defaults are a 60-second Worker deadline and 15-second shutdown grace. Reject new submissions when the queue is full. | Sequential execution cannot demonstrate concurrency. An external job queue falls outside P2. Cancellation is cooperative, and these timing defaults have yet to be validated experimentally. |
| Interfaces | One FastAPI process for the P2 demo, with scheduler ownership tied to the application lifespan. The CLI uses the same application services and owns a separate lifecycle. | Sharing one SQLite database across active schedulers would make capacity limits and restart reconciliation unsafe. Use separate databases for concurrent API and CLI runs, or use the same database sequentially. |
| Persistence | SQLite for local domain state, approval, task metadata, and audit records | Flat files make transactional grade updates and deduplication harder. A database service adds deployment overhead. SQLite supports local atomic effects, with limited write concurrency and no durable scheduling by itself. |
| Reviewer authorization | A demo token supplied through configuration establishes an authorized reviewer principal for FastAPI and CLI. Reviewer identities in payloads cannot grant authority. | A production identity system is outside this local demo. |
| Retrieval | Deterministic lexical search over versioned local synthetic passages, with stable source references and frozen evaluation inputs. Use the baseline passage policy below. | Embeddings add model and indexing dependencies. The baseline requires no external vector database. |
| Model interface | A provider-neutral abstraction with structured response validation. Require a deterministic mock for offline engineering and at least one configurable real LLM adapter for the P2 AI demonstration. Candidate model-call timeout is 30 seconds, capped by the Worker's remaining budget. | A provider-specific interface couples services to one model backend. Choose the provider through configuration and supply credentials externally. Provider availability remains to be verified. |
| Tests and eval | pytest and pytest-asyncio for deterministic checks and asynchronous fixtures. Report quality metrics separately on versioned synthetic cases. | unittest and IsolatedAsyncioTestCase reduce dependencies. pytest fixtures can make shared synthetic cases and concurrency assertions easier to organize. |

## Configurable trigger defaults

- **Repeated absence.** Three consecutive unexcused absences.
- **Declining grades.** The average of the latest two normalized assessment scores is at least 15 percentage points below the average of the preceding two normalized scores.

Both conditions belong to one student risk Trigger. Both can contribute reason codes to the same case revision and Lesson Preparation dispatch. See [academic risk](workflows.md#academic-risk) for evidence ordering, normalization, and corrections.

## Candidate execution settings

Use at most 3 active Worker executions across all Worker types within the sole scheduler process and 32 waiting tasks. The configurable Worker timeout is 60 seconds, the model-call timeout is 30 seconds, and shutdown grace is 15 seconds. For each model call, use the lesser of its configured timeout and the remaining Worker budget. Do not start a model call if that budget is exhausted. These are design defaults awaiting measurement. Cancellation is cooperative and cannot guarantee termination of blocking third-party work. The slot remains occupied until cleanup completes.

## Baseline corpus passage policy

Use versioned synthetic teaching documents with explicit section headings and plain-text paragraphs. Normalize line endings and whitespace before counting words. A word is one nonempty whitespace-delimited token. Headings identify sections as metadata. They do not consume the body word budget or carry across section boundaries.

Within a section, combine adjacent whole paragraphs in order until the next would exceed 180 words. Start a new passage at that boundary. For a paragraph longer than 180 words, flush the preceding passage, split the paragraph in order into non-overlapping blocks of at most 180 words, and emit those blocks separately. Skip empty sections. No text span appears in more than one passage. Preserve section and source spans and assign ordinal passage IDs within each document version. Identical inputs reproduce the same IDs and spans. Publish a new document version for any source or segmentation change that affects its passages. Keep the deterministic ranking and tie-breaks defined in [workflows](workflows.md#retrieval-and-model-boundary).

## Open decisions before implementation or acceptance

- Choose a real LLM provider and model, verify access, and confirm the permitted synthetic inputs. Keep deterministic contract tests on the mock.
- Validate the candidate timeouts, shutdown grace, and cleanup behavior with P2 measurements.
- Finalize interface serialization, physical schemas for versioned evidence, the versioned synthetic corpus and held-out fixtures, and local audit retention.
- Require zero unauthorized sensitive actions. Use the provisional [evaluation gates](evaluation.md#metrics-and-gates) and [acceptance evidence](acceptance.md) alongside the approved [requirements](requirements.md).

## P2 retrieval backend ratification

P2 evaluation and runtime retrieval standardize on D5's pinned offline local dense embedding backend ([bge.py](../src/eduflow/retrieval/bge.py) and [index.py](../src/eduflow/retrieval/index.py)) using `BAAI/bge-small-en-v1.5` (weights revision `5c38ec7c405ec4b44b94cc5a9bb96e735b38267a`, `cls-no-query-prefix-v1`, `local_files_only=True`, 384-dimensional normalized cosine similarity with deterministic tie-breaking by `document_id`, `document_version`, and `chunk_id` over `<= 180`-word section-bounded passages). This supersedes the earlier P1 candidate lexical-only wording in [workflows](workflows.md#retrieval-and-model-boundary).

## Stage C3 execution budget lock

Based on Op 3A live calibration against `qwen3.5:9b` (`100% GPU` offload on RTX 5060: `5/5` solo DEV runs passing under `60/30/15`, `3/3` mixed concurrent batch completing in `30.0026s`, and clean `15.0249s` graceful shutdown drain leaving `0` nonterminal tasks), production `SchedulerConfig` defaults in [scheduler_schemas.py](../src/eduflow/orchestration/scheduler_schemas.py) remain locked at `60.0s` Worker deadline, `30.0s` model-call cap, and `15.0s` shutdown grace (`max_active=3`, `max_queued=32`).

Hardware caveat: submitting 3 simultaneous multi-step Lesson Preparation or Grading tasks on a single 8 GiB local GPU serializes Ollama calls and can exceed `60.0s` through GPU queue contention. Held-out P2 AI-quality evaluations run sequentially at `max_active=1`, so single-GPU serialization does not distort the quality measurement.

## P2 v3 grading fixtures

Approved by the project owner on 2026-12-09 after an audit of the frozen `p2_v2` grading cases. In five cloud runs the repeated grading misses came from rubric defects, not model behavior. Cases 07, 14 and 19 stated a component's points and then deducted the same points again for a wrong claim, so a missing component could be subtracted twice. Case 10 credited an explanation absent from the evidence. In Run 6, cases 07 and 14 produced all of the emitted-score error (37.5 pp over 17 grades). Two reference rationales kept generator monologue, cases 04 and 18 contradicted their own evidence, and the evidence was a grader's narration of the deductions rather than student work.

Grading acceptance now uses `data/synthetic/p2_v3/grading_cases.json`, pinned by [p2_v3_freeze.json](../evals/p2_v3_freeze.json). Each criterion lists all-or-nothing components whose points sum to its maximum, with no deduction clauses. Evidence is the student's own work. A per-case `reference_breakdown` that is never sent to the model derives every reference score. [test_p2_v3_grading_data.py](../tests/test_p2_v3_grading_data.py) enforces these rules. Gates and thresholds are unchanged. Routing and lesson preparation keep their `p2_v2` cases, and `p2_v2` stays frozen as the historical record. The grading report adds a diagnostic criterion-level MAE that is not gated.

## Lesson readability guard and cloud spending limits

Recorded 2026-12-09 after the owner's review of the Run 7 lesson material. Five of twelve lessons showed text no teacher or family should read: a visible self-correction, raw risk citation keys, record IDs and reason codes in the parent letter, and the parent letter repeated in the teacher text. [lesson_preparation.py](../src/eduflow/workers/lesson_preparation.py) now rejects such a step as `lesson_draft_quality` and allows one corrective re-answer per run that lists the problems. A second failure fails closed like any invalid output. One retry recovers the common slip and keeps the run bounded inside the step-attempt budget. The guard checks readability. Factual correctness of lesson content still needs the human sign-off. The workspace shows validated risk `evidence_refs` as numbered record labels. It shows the intervention draft verbatim, because that is the exact text a reviewer approves for delivery.

A built-in cloud provider (`gemini`, `packet`) only connects to its own host. A different endpoint needs an explicit custom `EDUFLOW_CLOUD_PROVIDER`, so a gateway URL and key inherited from an evaluation shell cannot receive a service's student evidence. Cloud APIs bill whatever input they accept, unlike Ollama, where `num_ctx` truncates input. Before each cloud send, the application checks the run cost ceiling against the UTF-8 size of the assembled request. No tokenizer emits more tokens than input bytes, so the bound is safe. It runs loose, about three to four times real usage for English JSON. Applied to the token budget it would refuse ordinary Run 7 calls, so it guards the cost ceiling only. A reply without input usage is charged at that bound. The NL Router classifies a request before it is admitted, so it checks a ceiling of its own; otherwise an authorized caller could spend past the limit on classifications alone.

## Workspace visual language

Recorded 2026-12-10. The workspace styles each mark by who made it, so a reviewer can tell at a glance what a person has signed. The system prints in blue-black ink. The AI's proposed score stays in graphite with an "AI draft" tag until a decision exists. A gate waiting for a person is highlighted. Only a reviewer's approval leaves the vermilion seal and the handwritten style, and a rejected score is struck through. The seal animates only when the reviewer's own action changes the status on the page, so a refresh never looks like a new approval. The X-Ray inspector reuses the same color tokens on a dark ground, which keeps engineering telemetry visibly separate from the product view.

Fonts are system stacks: the sans face of each platform, Kaiti for Chinese handwriting and an italic old-style serif for Latin handwriting. Web fonts would break the offline demo on a fresh clone. Serving font files would also need new asset routes and Content Security Policy exceptions. A data-URI ink texture for the seal was dropped for the same reason, because the page CSP blocks `data:` images.

From 1100 px up, the workspace and the inspector scroll on their own below the top bar. Before this change the inspector was sticky at a fixed offset, so a top bar that wrapped to two rows hid the inspector header. Below 1100 px the page scrolls normally and the inspector stays a bottom sheet.
