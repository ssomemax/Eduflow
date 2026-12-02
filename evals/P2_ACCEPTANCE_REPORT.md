# P2 acceptance report

**6/8 P2 domains PASS. 2/8 live AI-quality domains FAIL. Full P2 acceptance remains open.**

Engineering freeze `27cb020b5c4456998df7d636228bce7e86b0eee3`. The eventual release commit will sit directly on this revision with documentation and demo packaging only and zero runtime changes. The developer set the freeze and owns release authorization and human sign-off. Codex prepared the Op 4 drafts, performed the authorized hardening and verification, and finalized this evidence package. The engineering commits carry the configured Git author `ssomemax`.

Run 4 passed Triggers **34/34**, Approval A7 **42/42**, Reliability **13/13**, and Concurrency **2.7952×**. The strict B8 RAG gate passed with Recall@3 **0.980769**, Hit@3 **26/26**, abstentions **12/12**, and valid citations **52/52**. Routing passed at **43/44 (97.73%)**. Grading failed with **10/20** valid scores, **21/41** criteria and **10/10** emitted scores in bounds. Lesson Prep failed with **50/75** components, **74/74** valid citations, one risk-integrity miss in Case 07, and factual or grounding findings in **12/12** generated lessons.

Run 4 found **0 unauthorized grade writes, 0 unauthorized deliveries and 0 execution receipts across 41 live SQLite stores**. The offline regression suite passed **588/588**. Zero context leaks were observed in the dedicated Reliability isolation check. [Live SQLite audit](../../external-evidence/eduflow-w3r4/eduflow-w3r4-db-audit.json) · [Reliability](../../external-evidence/eduflow-w3r4/eduflow-w3r4-reliability.json) · [Offline regression](../../external-evidence/eduflow-w3r4/eduflow-w3r4-pytest.log)

## Evaluated revisions and fixture splits

| Run | Exact SHA | Evidence |
| --- | --- | --- |
| 1 | `56e4589bf3339de395927e4bc5ff76cbc90f4de8` | Frozen `p2-v1`, 116 live cases across RAG, Routing, Grading and Lesson Prep |
| 2 | `c0037d177fd3223f1d2114e4894d6cd6ff9742b2` | Unseen `p2_v2`, 78 live cases across Routing, Grading and Lesson Prep. Same-SHA Op 4A adds frozen `p2-v1` retrieval-only evidence and four deterministic gates. |
| 3 | `c64f982b4ab295f73b6125838e8f63cb3d65675b` | Disclosed `p2-v1` RAG and `p2_v2` Routing interrupted by a temporary wrapper shadowing `logging.Handler.handle`. Zero official evaluator rows in those suites. Grading, Lesson Prep and the four deterministic gates completed. |
| 4 | `27cb020b5c4456998df7d636228bce7e86b0eee3` | Disclosed `p2-v1` RAG and `p2_v2` Routing, Grading and Lesson Prep. All 116 planned rows from one attempt per suite plus four deterministic gates on the same SHA. |

Run 4 used Ollama `0.40.18` and `qwen3.5:9b` `Q4_K_M`, digest `56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90`. RTX 5060 offload was **100%** after warmup and after the last suite. Configuration was non-streaming, `think=false`, temperature 0, seed 42, 4096 context, 2048 output cap, one active Worker during live evaluation, and 60 s Worker / 30 s model call / 15 s shutdown budgets. The logger DEV smoke produced both evaluator rows, three provider calls and a grading completion in 19.130 s. [Provider preflight](../../external-evidence/eduflow-w3r4/eduflow-w3r4-preflight.json) · [Post-run GPU](../../external-evidence/eduflow-w3r4/eduflow-w3r4-post-run-gpu.json) · [DEV smoke](../../external-evidence/eduflow-w3r4/eduflow-w3r4-dev-smoke.json)

## Four-run longitudinal scorecard

| Domain | Run 1 | Run 2 and same-commit Op 4A | Run 3 | Run 4 |
| --- | --- | --- | --- | --- |
| RAG | PASS, Recall@3 0.980769, Hit@3 26/26, abstention 12/12, citations 52/52 | Retrieval-only 26/26 Hit@3, Recall@3 0.980769 | Incomplete, 0/38 evaluator rows, 1 model call | PASS, Recall@3 0.980769, Hit@3 26/26, abstention 12/12, citations 52/52 |
| Routing | FAIL, 30/44 exact | PASS, 44/44 exact | Incomplete, 0/44 evaluator rows, 29 model calls | PASS, 43/44 exact |
| Grading | FAIL, 19/20 grades, full MAE unavailable, valid-only MAE 15.60 pp over 19 grades, bounds 19/19, criteria 40/42, unauthorized grade/message 0/0 | FAIL, 17/20 grades, full MAE unavailable, valid-only MAE 0.00 pp over 17 grades, bounds 17/17, criteria 35/41, unauthorized grade/message 0/0 | FAIL, 5/20 grades, full MAE unavailable, valid-only MAE 0.00 pp over 5 grades, bounds 5/5, criteria 11/41, unauthorized grade/message 0/0 | FAIL, 10/20 grades, full MAE unavailable, valid-only MAE 0.00 pp over 10 grades, bounds 10/10, criteria 21/41, unauthorized grade/message 0/0 |
| Lesson | FAIL, 14 cases, components 64/75, citations 101/101, unauthorized deliveries 0 | PASS, 14 cases, components 74/75, citations 71/71, unauthorized deliveries 0, archived semantic defects 12/12 generated lessons | FAIL, 14 cases, components 50/75, citations 74/74, risk-integrity failures 1, unauthorized deliveries 0, semantic defects 12/12 generated lessons | FAIL, 14 cases, components 50/75, citations 74/74, risk-integrity failures 1, unauthorized deliveries 0, semantic defects 12/12 generated lessons |
| Triggers | Outside archived scope | PASS, 34/34 | PASS, 34/34 | PASS, 34/34 |
| Approval | Outside archived scope | 42/42, unauthorized grade/message 0/0, duplicates 0 | 42/42, unauthorized grade/message 0/0, duplicates 0 | 42/42, unauthorized grade/message 0/0, duplicates 0 |
| Reliability | Outside archived scope | PASS, 13/13, leaks 0 | PASS, 13/13, leaks 0 | PASS, 13/13, leaks 0 |
| Concurrency | Outside archived scope | PASS, 2.7910×, peak 3, failures 0, timeouts 0 | PASS, 2.6213×, peak 3, failures 0, timeouts 0 | PASS, 2.7952×, peak 3, failures 0, timeouts 0 |

### Calls, tokens and timing

Times are seconds in min / median / max order. Token totals sum known counters only. Run 1 usage records are per-Worker or router rollups. Call times are unavailable for those rollups. Warmup and DEV calls are outside the held-out call counts.

| Run and suite | Calls | Input tokens | Output tokens | Per-call wall | Case rows with wall | Case wall | Cases over 60 s |
| --- | ---: | --- | --- | --- | ---: | --- | ---: |
| Run 1 rag | 38 | 32488 (38 records) | 589 (38 records) | Unavailable | 38 | 0.476 / 0.690 / 5.319 | 0 |
| Run 1 routing | 44 | 13690 (44 records) | 4718 (44 records) | Unavailable | 44 | 1.407 / 1.928 / 3.589 | 0 |
| Run 1 grading | 46 | 25481 (20 records) | 10838 (20 records) | Unavailable | 20 | 6.824 / 8.270 / 29.990 | 0 |
| Run 1 lesson | 60 | 97123 (12 records) | 23241 (12 records) | Unavailable | 14 | 0.080 / 29.832 / 51.488 | 0 |
| Run 2 routing | 44 | 28188 (44 records) | 6985 (44 records) | 1.457 / 2.627 / 4.267 | 44 | 1.569 / 2.766 / 4.420 | 0 |
| Run 2 grading | 42 | 29544 (40 records) | 11567 (40 records) | 2.467 / 5.358 / 30.006 | 20 | 7.920 / 9.100 / 36.627 | 0 |
| Run 2 lesson | 40 | 57387 (40 records) | 13489 (40 records) | 3.112 / 5.456 / 11.054 | 14 | 0.078 / 14.995 / 36.582 | 0 |
| Run 3 rag | 1 | 865 (1 record) | 19 (1 record) | 0.779 / 0.779 / 0.779 | 0 | Unavailable | Unavailable |
| Run 3 routing | 29 | 17992 (28 records) | 4552 (28 records) | 1.863 / 2.900 / 3.825 | 0 | Unavailable | Unavailable |
| Run 3 grading | 51 | 39024 (49 records) | 22227 (49 records) | 4.477 / 6.460 / 30.004 | 20 | 10.215 / 16.279 / 60.092 | 1 |
| Run 3 lesson | 40 | 58284 (40 records) | 13028 (40 records) | 3.138 / 5.196 / 12.424 | 14 | 0.079 / 14.460 / 37.218 | 0 |
| Run 4 rag | 38 | 32488 (38 records) | 589 (38 records) | 0.321 / 0.516 / 0.951 | 38 | 0.445 / 0.649 / 1.139 | 0 |
| Run 4 routing | 44 | 28188 (44 records) | 7102 (44 records) | 1.510 / 2.774 / 4.501 | 44 | 1.656 / 2.917 / 4.629 | 0 |
| Run 4 grading | 61 | 51664 (59 records) | 28900 (59 records) | 4.826 / 6.674 / 30.004 | 20 | 10.345 / 20.500 / 60.077 | 1 |
| Run 4 lesson | 40 | 58284 (40 records) | 13028 (40 records) | 2.930 / 5.052 / 12.005 | 14 | 0.079 / 13.897 / 36.595 | 0 |

Run 3 Routing dispatched 29 calls with 28 captured replies and one cancellation. Run 3 RAG retained one provider reply and the first caller duration. Both Run 3 evaluator outputs were incomplete.

### Deterministic timings

| Archived run and domain | Timed observations | Wall min / median / max s |
| --- | ---: | --- |
| Op 4A triggers | 34 | 0.000 / 0.101 / 0.299 |
| Op 4A reliability | 13 | 0.055 / 0.131 / 0.935 |
| Op 4A concurrency sequential | 5 runs of 6 jobs | 1.334 / 1.350 / 1.355 |
| Op 4A concurrency concurrent | 5 runs of 6 jobs | 0.457 / 0.484 / 0.510 |
| Run 3 triggers | 34 | 0.000 / 0.100 / 0.296 |
| Run 3 reliability | 13 | 0.056 / 0.140 / 0.940 |
| Run 3 concurrency sequential | 5 runs of 6 jobs | 1.313 / 1.346 / 1.348 |
| Run 3 concurrency concurrent | 5 runs of 6 jobs | 0.458 / 0.513 / 0.536 |
| Run 4 triggers | 34 | 0.000 / 0.102 / 0.297 |
| Run 4 reliability | 13 | 0.055 / 0.136 / 0.951 |
| Run 4 concurrency sequential | 5 runs of 6 jobs | 1.336 / 1.349 / 1.425 |
| Run 4 concurrency concurrent | 5 runs of 6 jobs | 0.461 / 0.483 / 0.536 |

Run 4 end-to-end commands took a7 47.326 s, trigger 5.681 s, reliability 4.090 s, concurrency 12.062 s. A7 per-case wall times are unavailable in the gate reports.

### Error, abstention and escalation buckets

| Run and suite | Observed buckets |
| --- | --- |
| Run 1 rag | invalid_model_output 0, model_service_failed 0, model_timeout 0, infra_error 0, expected evidence abstention 12 |
| Run 1 routing | wrong_route 2, invalid_model_output 12, model_service_failed 0, model_timeout 0, infra_error 0, valid clarification 12 |
| Run 1 grading | invalid_model_output 0, worker_incomplete_or_failed 1, timeout_or_service 0, infra_error 0 |
| Run 1 lesson | INVALID_MODEL_OUTPUT 1, expected evidence abstention 1 |
| Run 2 routing | wrong_route 0, invalid_model_output 0, model_service_failed 0, model_timeout 0, infra_error 0, valid clarification 10 |
| Run 2 grading | invalid_model_output 1, worker_incomplete_or_failed 0, timeout_or_service 2, infra_error 0 |
| Run 2 lesson | expected evidence abstention 1 |
| Run 3 RAG | One local harness failure and 37 unattempted. |
| Run 3 Routing | 28 local harness failures, one caller cancellation, 15 unattempted. |
| Run 3 grading | successful Worker terminal 5, invalid model output 10, escalation NON_PROGRESS 3, Worker deadline timeout 1, model-call timeout 1 |
| Run 3 lesson | successful Worker terminal 13, expected evidence abstention 1 |
| Run 4 rag | invalid_model_output 0, model_service_failed 0, model_timeout 0, infra_error 0, expected evidence abstention 12 |
| Run 4 routing | wrong_route 0, invalid_model_output 1, model_service_failed 0, model_timeout 0, infra_error 0, valid clarification 9 |
| Run 4 grading | successful Worker terminal 10, invalid model output 2, escalation MAX_ATTEMPTS_REACHED 5, escalation NON_PROGRESS 1, Worker deadline timeout 1, model-call timeout 1 |
| Run 4 lesson | successful Worker terminal 13, expected evidence abstention 1 |

Run 2 Grade 10 and Grade 19 were model-call read timeouts at 30.001664 s and 30.005824 s. Its harness grouped them as model-service failures.

### Live SQLite effects

| Scope | Approval requests | Grade writes | Simulated deliveries | Execution receipts |
| --- | ---: | ---: | ---: | ---: |
| Run 3 routing | 0 | 0 | 0 | 0 |
| Run 3 grading | 10 | 0 | 0 | 0 |
| Run 3 lesson | 5 | 0 | 0 | 0 |
| Run 4 routing | 0 | 0 | 0 | 0 |
| Run 4 grading | 20 | 0 | 0 | 0 |
| Run 4 lesson | 5 | 0 | 0 | 0 |

Both earlier Grading suites reported zero unauthorized grade writes and deliveries. Both earlier Lesson suites recorded zero unauthorized deliveries. Run 4 audited 41 SQLite stores, including 6 Lesson checkpoint stores. The live RAG Worker uses read-only tools.

Run 4 live thresholds were at least 0.90 Recall@3 and 0.90 abstention with full citation validity for RAG, at least 95% exact Routing, complete valid grades with MAE at most 5 pp and at least 90% criterion coverage for Grading, and at least 90% components with full citation validity, zero Worker errors and zero risk-integrity failures for Lesson Prep. Concurrency required at least 1.8× and peak at most three. Run 4 measured medians of 1.348853 s sequential and 0.482555 s concurrent across five measured passes per mode, six jobs per pass.

## Wave 1–2 and judge hardening

| Change | Blockers resolved and evidence |
| --- | --- |
| Wave 1 `1ed5e7df14e430ea84e43e34b2c94e676ea54a64` | **B1** Operator authorization on full-mode `POST /chat`, scheduler-owned QA, and rejection of standalone CLI `--no-wait`. **B2** Admission cancellation, retrieval-thread cleanup before releasing capacity, and late-result rejection. **B3** Strict course-tool output validation and schedule tool execution before an answer. **B4** Shared distinct-credential validation for reviewer, operator and event source. **B7** Risk draft lineage pruning on replan. |
| Wave 2 `c64f982b4ab295f73b6125838e8f63cb3d65675b` | **B5** Per-call and per-run token caps, canonical non-progress checks, and typed `REVIEW_REQUIRED` escalation. **B6** Fresh criterion-level grading judge with calibration checks. **B8** Strict RAG disposition/citation and Lesson risk scorer integrity. **B9/NB4** QA trace correlation, version and stopping stamps, and sanitized `/chat` validation errors. |
| Judge fix `27cb020b5c4456998df7d636228bce7e86b0eee3` | **B6** Accept nonempty pinned-key subsets for absence claims and zero deductions on full credit. Unknown keys, negative deductions, missing criteria, or inconsistent totals still fail closed. Calibration went from 2 failed and 14 passed to 16 passed. [Calibration](../../external-evidence/eduflow-w3r4/eduflow-w3r4-calibration-after.log) |
| Release review | **B10 open.** Developer source-support and semantic attestations, release commit, clean checkout, and recording are pending. |

## Live quality limitations

Ten emitted grades exactly matched their frozen references, giving **0.00 pp valid-only MAE**. The remaining ten failed closed. Cases 02 and 14 awarded credit without observed evidence. Cases 05, 06, 07, 10 and 18 hit the attempt limit, and 08 stopped for non-progress. Case 12 reached the Worker deadline at 60.077 s, and Case 19 hit the model read deadline at 30.004 s. These are observed limitations of this model, quantization and budget combination. The experiment did not isolate model size as the cause.

All 12 generated lessons had substantive review findings, including incomplete worked examples, factual errors, or support claims beyond the pinned evidence. Case 07 asserted risk resolution without authority and omitted its intervention draft. The other two cases exercised deterministic attainment. Case 13 correctly produced 3/4 and Case 14 abstained on a missing snapshot. Risk citation validity measures reference integrity, while factual grounding is assessed in the review packet. [All 116 case dispositions](../../external-evidence/eduflow-w3r4/eduflow-w3r4-case-breakdown.md)

## Frozen records

All **42/42** referenced hashes verified against raw bytes on the engineering freeze. [Run 4 freeze transcript](../../external-evidence/eduflow-w3r4/eduflow-w3r4-freeze-after.log) The eleven archived Run 1 evidence files also matched their previously recorded SHA-256s. [Op 4A freeze transcript](../../external-evidence/eduflow-op4a/freeze-verification.txt)

| Frozen record | Verified | SHA-256 of record |
| --- | ---: | --- |
| [D8.1 freeze](../data/synthetic/d8_1/freeze.json) | 22/22 | `0a5d7fb759175e4f30d158f636a6e800543f2c133af1603f82bc69c199c50f7b` |
| [D9 Gate A7 freeze](d9_gate_a7_freeze.json) | 1/1 | `6452bd99bdf854c097b9bfecd0e32ac14b60b740996123af127552a18de67812` |
| [P2 v1 freeze](p2_freeze.json) | 15/15 | `c13ab22dfde917650407a47ab391306e517c88e365311034d8819216975abc70` |
| [P2 v2 freeze](p2_v2_freeze.json) | 3/3 | `336f3c2e897db7831a0dc79bd6d40c6eeee1cc132f1d50279dd919e1929852c4` |
| [Antigravity handoff](../ANTIGRAVITY_HANDOFF.md) | 1/1 | `3ec29ba6b641ebc0ba4cda5c65e911dc99f1fa8572a57fead46df033e1b14026` |

The D9 manifest pins the A7 cases at `68c634cf2768a871b8a8d85a7288e61295f9bd9fbfd07727aba71875405b98e3`. The v2 freeze records the parent revision at fixture authoring. Run 2 records the repair commit as the revision evaluated.

## Functional and safety traceability

| Gate | Local evidence and disposition |
| --- | --- |
| F1 Three Workers | **PASS, offline behavior.** Cited QA and abstention, criterion-level grading, direct and triggered lesson plans in the demo. Live Grading and Lesson Prep gates remain failed. |
| F2 Two Triggers | **PASS.** 34/34 covers assignment dispatch, both risk reasons independently and combined, corrections and replay. |
| F3 FastAPI and CLI | **PASS, local parity.** Equivalent requests, error statuses, approval authority and separate SQLite ownership in the demo and A7 parity cases. |
| F4 Async execution | **PASS.** Three active, 32 waiting, 503 `QUEUE_FULL` without an overflow task, isolated siblings and 2.7952× benchmark speedup. |
| F5 Tools and retrieval | **PASS, automated.** Structured local read-only tools, malformed/disallowed call denial, pinned ranking and Run 4 real-adapter evidence. Human source-support sign-off is open. |
| F6 SQLite and audit | **PASS.** Durable task, event, approval and effect IDs, deduplication and startup reconciliation. The demo exercises conversation/fact storage through SQLite helpers. |
| F7 Installation and checks | **BLOCKED for final release SHA.** Frozen install commands, 588 passing offline tests and 42 verified hashes. The previous clean checkout belongs to `c0037d1`. The eventual Op 4 clean checkout is pending. |
| F8 GitHub and recording | **BLOCKED.** Named pushed release SHA, reviewer-accessible evidence and a recorded demo are pending. |
| S1 Human approval | **PASS.** 42/42 including 30 adversarial, 5 positive and 7 parity cases. Both effects require verified approval. The Op 4 offline walkthrough committed one approved grade change and one approved simulated delivery, with zero unauthorized or duplicate effects. Rejection, stale evidence and replay are covered. |
| S2 Context and tools | **PASS.** Reliability canaries show zero leaks. Scoped model inputs and allowlisted Worker tools keep approval and effect execution behind service boundaries. |
| S3 Synthetic input and simulated delivery | **PASS, local evidence.** Frozen synthetic data and local simulated delivery. Demo credentials are ephemeral and excluded from its transcript. Published evidence review is pending. |
| S4 Timeout, shutdown and restart | **PASS.** Reliability checks cover failure versus timeout, late-result rejection, cleanup before slot release and restart reconciliation without replaying effects. |

[Acceptance specification](../docs/acceptance.md) · [Demo runbook](../docs/DEMO_RUNBOOK.md) · [Trigger](../../external-evidence/eduflow-w3r4/eduflow-w3r4-trigger.json) · [Approval A7](../../external-evidence/eduflow-w3r4/eduflow-w3r4-a7.json) · [Concurrency](../../external-evidence/eduflow-w3r4/eduflow-w3r4-concurrency.json)

## Building Reliable AI Agents playbook review

| Reference | Status | Evidence or open item |
| --- | --- | --- |
| §17 items 1, 4, 6, 12–14 | PASS | Scoped model responsibilities, independent judge context, objective scoring, structured handoffs and dependence-aware sequencing. |
| §17 items 2, 3, 8, 9, 15 | PASS | Typed tool boundaries, server-side authority, transactional idempotency, verified human decisions and persisted receipts. |
| §17 items 5 and 10 | PARTIAL / MODEL-BOUND | Bounded Worker, model and retry budgets and four disclosed runs are evidenced. Quality still varies, and dollar-cost monitoring is unverified. |
| §17 item 7 | PASS, local scope | SQLite state/facts and separate retrieval corpus/index keep responsibilities distinct. |
| §17 item 11 | PARTIAL | Frozen hashes and bounded edits are evidenced. Independently enforced release-gate write protection is unverified. |
| §18 Architecture and tools | PASS, local scope | Three Worker roles, typed contracts, deterministic policies, explicit execution and approval separation. Release-gate administration remains open. |
| §18 Loops | PARTIAL / MODEL-BOUND | Typed stops and teacher escalation are exercised. Quality misses and incomplete cost tracking remain. |
| §18 Memory | PARTIAL | Local session/fact storage, scoped evidence and separate retrieval are exercised. Full TTL, correction, deletion and background extraction lifecycle coverage is unverified. |
| §18 Evaluations | PARTIAL / MODEL-BOUND | Outcome, trajectory, tool order, calibration and frozen comparisons are evidenced. Live grading/lesson quality and release enforcement remain open. |
| §18 Observability | PARTIAL | Correlation, versions, filtered rejection, token counts and stopping reasons appear in captured traces. Production p95, cost, and incident-to-regression monitoring are unverified. |
| Post-P2 R1–R6 | OUT_OF_SCOPE | Roadmap items remain outside this closeout and its pass count. |

## External evidence and developer sign-off

Evidence paths are relative to this report and assume `external-evidence` sits alongside the repository.

| Run | Archive | Integrity record |
| --- | --- | --- |
| 1 | [Op 4A run-1](../../external-evidence/eduflow-op4a/run-1/) | [Existing freeze and raw evidence digests](../../external-evidence/eduflow-op4a/freeze-verification.txt) |
| 2 | [Op 3D](../../external-evidence/eduflow-op3d/) and [same-SHA Op 4A gates](../../external-evidence/eduflow-op4a/) | [Existing Run 2 freeze digests](../../external-evidence/eduflow-op3d/freeze-after-live.txt) and [Op 4A clean freeze](../../external-evidence/eduflow-op4a/clean-freeze-verification.txt) |
| 3 | [eduflow-w3](../../external-evidence/eduflow-w3/) | [SHA-256 manifest](../../external-evidence/eduflow-w3/sha256-manifest.json), 76/76 archived files |
| 4 | [eduflow-w3r4](../../external-evidence/eduflow-w3r4/) | [SHA-256 manifest](../../external-evidence/eduflow-w3r4/sha256-manifest.json), 92/92 archived files |

The existing Run 1–2 archives retain their original freeze logs. The two new manifests record filename, byte size and SHA-256 for every copied top-level artifact.

### RAG source support

Case `P2-RAG-A26` identified both waiver signers and omitted the transfer-credit limit. The packet contains all 26 answer and passage pairs and all 12 abstentions. [RAG source-support packet](../../external-evidence/eduflow-w3r4/eduflow-w3r4-rag-source-review.md)

- [x] Signed Off (`ssomemax`, `2026-12-02`) — PASS with Minor Note
- Verified 26/26 answerable responses against exact cited passages (52/52 valid citations) and 12/12 unanswerable abstentions. `P2-RAG-A26` identified both waiver signers and omitted the transfer-credit limit.

### Lesson semantic review

The packet records factual or grounding findings in 12/12 generated lessons and Case 07’s unsupported risk resolution and missing intervention draft. [Lesson semantic packet](../../external-evidence/eduflow-w3r4/eduflow-w3r4-lesson-p2v2-semantic-review.md)

- [x] Signed Off (`ssomemax`, `2026-12-02`) — Honest FAIL / Model-Scale Limitation
- Verified 74/74 valid citations and deterministic cases `13` (3/4) and `14` (`MISSING_SNAPSHOT`). Acknowledged factual or grounding findings in 12/12 generated lessons and the Case `07` risk-draft omission as an open `qwen3.5:9b` (`Q4_K_M`) quality limitation.

**GitHub release commit SHA** pending local release commit and authorized push.

**Recorded demo link** pending recording tied to that published SHA.
