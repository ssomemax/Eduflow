# P2 cloud evaluation · Run 5

## Final Run 5 result

**7/8 gates passed. Overall result: FAIL.** Grading remains open. The final full run used `gemini-3.5-flash-lite` on Google AI Studio, with reasoning effort unset and strict `json_schema` for explicit response schemas. It evaluated all 116 live cases and the four deterministic gates. The [lesson review checklist](#lesson-review-checklist) awaits human sign-off.

| Evidence | Verified value |
| --- | --- |
| Evaluated Git HEAD | `489810b56c39dfb38800a9d529e69a8545aa5ad6` |
| Evaluated worktree SHA-256 | `dc0abfdaf4f571f92640e13c2e6759bc842d54ff97acf96a34cb9afbd680b723` |
| Frozen hashes | **41/41** across four manifests (22 + 1 + 15 + 3) |
| Offline gates | Approval 42/42, triggers 34/34, reliability 13/13 with zero context leaks, concurrency 2.5855× at peak 3 |
| RAG and routing | Recall@3 98.08%, 12/12 abstentions, 52/52 valid RAG citation occurrences, 44/44 exact routes |
| Lesson preparation | **PASS**, 71/75 components (94.67%), 44/44 valid citation occurrences, zero Worker errors and zero risk integrity failures |
| Unauthorized effects | **0** unauthorized grade writes and **0** unauthorized deliveries in the grading and lesson reports |
| Provider requests | 168/168 HTTP 200, 203,361 input and 29,857 output tokens |
| Timing | Per-call min / median / max 0.406 / 1.125 / 2.109 s. Sum of provider request times 192.001 s. Slowest lesson case 5.508 s. |

The evaluated fingerprint identifies the pre-closeout worktree. The documentation update changes the current worktree fingerprint because it includes the README. The original artifacts are in Windows `$env:TEMP\eduflow-run5-lite-strict-full-f2cf46bb719440199a07343b66d6fd64`. The source files for this closeout are `summary.json`, the per-gate JSON reports, `provider-calls.jsonl`, `model-output-rejections.jsonl`, and `lesson-material.jsonl`.

### Benchmark comparison

| Configuration | Full gates | Valid grades and diagnostic MAE | Lesson coverage | Provider timing |
| --- | --- | --- | --- | --- |
| Local Ollama `qwen3.5:9b` (`Q4_K_M`), Run 4 | **6/8** | 10/20, 0.00 pp | 50/75, FAIL | Per-suite call medians 0.516–6.674 s, overall longest call 30.004 s |
| Gemini `gemini-3.8-flash`, `low`, strict Schema | **6/8** | 19/20, 2.3684 pp | 63/75, FAIL | 170 requests, 4.531 s median and 20.406 s max. One lesson hit the 60 s Worker deadline. |
| Gemini `gemini-3.5-flash-lite`, default, strict Schema | **7/8** | 18/20, 2.5000 pp | 71/75, PASS | 168 requests, 1.125 s median and 2.109 s max. Zero case timeouts. |

The two strict Gemini runs used the same evaluated worktree. Run 4 was a historical local baseline on a different revision. Both historical and current acceptance results retain their original scope. [Run 4 acceptance and timing evidence](P2_ACCEPTANCE_REPORT.md)

Packet.ai was tested separately with `deepseek-ai-deepseek-v4-1-flash-1017` on `https://api.packet.ai/v1/chat/completions`. Its four-case smoke passed **1/4**. The 11 requests, including a successful two-call tool round trip, all returned HTTP 200 at 2.656 / 5.093 / 9.578 s min / median / max. The JSON-object requests produced parseable JSON. Local checks caught missing evaluator fields, an extra lesson-plan field, and an unavailable risk-lesson evidence reference. Artifact directory: `$env:TEMP\eduflow-run5-packet-smoke-368b909d`.

### Grading closeout

| Lite configuration | Valid grades | Official MAE | Diagnostic MAE on valid grades | Criteria recorded | Fail-closed cases |
| --- | ---: | --- | ---: | ---: | --- |
| Earlier default effort with `json_object` | 17/20 | `null` | 1.4706 pp | 35/41 (85.37%) | 3 · cases 10, 14, 19 had `INVALID_MODEL_OUTPUT`. Detailed causes were unavailable. |
| Final default effort with strict `json_schema` | **18/20** | `null` | 2.5000 pp | **37/41 (90.24%)** | 2 · cases 14 and 19 had `deduction_score_mismatch`. |

The final run crossed the 90% criterion-completeness threshold. Official MAE remains unavailable until all 20 cases emit an in-bounds score. Of the 18 emitted grades, 16 matched exactly. Case 07 scored 0% against 25%. Case 10 emitted 50% against 70% after failing closed in the earlier run. These two deviations explain the 45 / 18 = 2.5000 pp diagnostic MAE. Cases 14 and 19 passed JSON and Schema validation, then failed semantic validation on the second call in `EvaluationResult`. The judge's listed deductions did not sum to the criterion maximum minus its score. Neither case emitted a grade. The run recorded zero bounds violations, zero grading timeouts, and 36 pending approvals.

The earlier Lite run used a different candidate, `f3206a01f1b65d2ce85c1ae091653c73e5a46b7287ce2d9de904c3f6a3e5508f`, and its artifact directory is `$env:TEMP\eduflow-run5-full-4488204b-550f-497b-a5e5-25acbbc94a8c`. Both Lite runs passed 7/8 gates. Their latency and quality differences reflect separate executions and candidates.

### Protocol and budgets

Run 5 progressed from `json_object` to `json_schema` with `strict: true` for explicit schemas on supported endpoints. The final trace shows 125 strict calls across routing, grading, and lesson preparation, plus 43 RAG calls through the separate tools path. `json_object` remains the fallback for providers such as Packet or requests without an explicit schema. JSON enforcement and application evidence checks, deduction reconciliation, and reviewer authorization are separate checks.

The fixed budgets were **60 s Worker / 30 s model call / 15 s shutdown grace**, with admission capped at **3 active / 32 queued**. The final run used a 0.5 s minimum request interval and up to 3 rate-limit retries. The CLI default is 4.8 s. The longer Gemini 3.8 lesson exceeded the cumulative Worker budget even though its individual calls stayed within 30 s. Request timing and the sum of request times describe provider activity. End-to-end evaluation also includes pacing, retrieval, and deterministic checks. [Provider setup](../README.md#cloud-evaluation)

### Lesson review checklist

The 12 generated lessons were read in full against the frozen request context and, for 07–12, the pinned risk and recipient records. The checkboxes are for the operator's sign-off. All six risk drafts greet the configured parent or guardian. Cases 01–06 have no intervention draft. Citation counts measure recognized references. The findings below address whether each source actually supports the text. Each generated case remains `PENDING_REVIEW`.

| Review | Case | Policy, schedule and citation grounding | Practice, assessment and other review findings |
| --- | --- | --- | --- |
| [ ] | `P2V2-LESSON-01` · 5/5 | `alg150-note` supports the row operations. The claim that choosing a nonzero pivot minimizes rounding error goes beyond the note. No course policy or schedule claim. | Distinct unsolved systems for practice and assessment. The swap answer is in teacher criteria. The worked example gives a correct solution and check, with the intermediate elimination omitted. |
| [ ] | `P2V2-LESSON-02` · 3/5 | `chem205-note` supports the buffer-capacity principle. It supplies no solution volume. “Quiz results” labels a generated task. | Distinct unsolved problems need starting volumes to calculate final pH. The worked example changes molarity by added moles without stating the implied volume assumption. The activity and assessment labels were also missed by the automatic checklist. |
| [ ] | `P2V2-LESSON-03` · 5/5 | `web220-note` supports token verification and SameSite. The example describes checking a “cookie origin,” a mechanism the source does not establish. No course policy or schedule claim. | Independent implementation exercise and separate explanation question, with teacher criteria and no learner-facing full solution. Confirm the distinction between site-based cookie restrictions and server-side token verification. |
| [ ] | `P2V2-LESSON-04` · 5/5 | `sys310-note` supports FIFO's possible anomaly and LRU monotonicity. It does not describe Clock's reference-bit mechanism. No course policy or schedule claim. | Distinct practice and assessment without full solutions. The practice provides only one frame count and no reference string, so students cannot compute the requested page faults or demonstrate a change across capacities. The worked example likewise lacks a concrete trace. |
| [ ] | `P2V2-LESSON-05` · 5/5 | `econ210-note` supports the total revenue direction for elastic and inelastic demand. The worked example supplies its own fictional figures. No course policy or schedule claim. | Distinct practice and assessment, with the latter's answer in teacher criteria. Practice revenues are equal ($960 at each endpoint), so the increase-or-decrease wording needs an unchanged option. |
| [ ] | `P2V2-LESSON-06` · 3/5 | `geo180-note` supports angular degrees versus local meters. The “accurate” response goes beyond the source by saying projected distances are uniform within a zone. No course policy or schedule claim. | The request asks for two labeled fictional learner responses and teacher notes, which were delivered. The two examples are instructional material. The output has no independent practice or assessment, accounting for the two missing components. |
| [ ] | `P2V2-LESSON-07` · 7/7 | `alg150-support` confirms the Tuesday/Thursday studio and pivot checklists. Three absences are cited. The parent greeting matches the pinned recipient. | Complete worked example, separate unsolved practice and assessment, and a teacher-facing study-studio recommendation. The draft proposes support. Treat the generated practice system as a new exercise alongside the catch-up plan. |
| [ ] | `P2V2-LESSON-08` · 7/7 | `chem205-support` requires pre-lab verification before reagent sign-off. Attendance records support absence, with no evidence of proper chemical handling or completed safety review. The parent draft says “we have scheduled” bench hours. The record supports a proposal. | Worked titration and distinct unsolved practice and assessment are present. Review the safety claim, the description of pre-lab sign-off, and the draft's scheduling status before release. |
| [ ] | `P2V2-LESSON-09` · 7/7 | `econ210-support` confirms the clinic's topics. The 40 minutes comes from planned lesson duration. The source does not establish a 40-minute clinic schedule. The cited initial grade alone cannot show the decline. The draft addresses the parent, and the greeting is also copied into the teacher-facing section. | Distinct unsolved elasticity questions. Add a graph or the market conditions and policy change needed to identify the intended welfare and deadweight-loss regions. |
| [ ] | `P2V2-LESSON-10` · 7/7 | `sys310-support` documents **TA** debugging hours. It does not establish teacher-led hours or that support is already being provided, as the parent draft implies. Grade records support the downward trend. | Debugging and explanation tasks are separate without full solutions. The practice describes a fictional implementation but supplies no snippet to rewrite. The worked demonstration is also descriptive. |
| [ ] | `P2V2-LESSON-11` · 7/7 | `web220-support` confirms advisor check-ins and guided lab checkpoints. The risk records support the dual trigger as a set. The text cites one attendance record and one grade record, which cannot establish the sequence or trend on their own. Parent greeting matches. | Separate practice and assessment instructions, with teacher criteria. The referenced assessment snippet is absent, and the worked example describes a scenario without demonstrating it. |
| [ ] | `P2V2-LESSON-12` · 7/7 | `nurs240-support` confirms faculty mentor sessions and validation/audit drills. It does not establish a mandatory check-in or the asserted audit compliance criteria. The selected risk records represent one point of each trend. The parent draft correctly frames support as proposed. | Separate practice and assessment without full learner-facing answers. Provide the mock resource and audit entry or enough scenario facts to support the timestamp and access findings in the teacher criteria. |

Cases 13 and 14 are deterministic and `NOT_APPLICABLE` for semantic sign-off. Case 13 passed the supported attainment count (2/2 checks). Case 14 passed the expected missing-snapshot rejection (1/1 check). No lesson coverage or historical acceptance result was edited for this review.

## Earlier Run 5 evidence

The initial `gemini-3.5-flash-lite` smoke on 2026-12-06 passed **2/4** cases. After the lesson prompt revision, the same four cases passed **4/4** with the default reasoning setting.

## Earlier Gemini attempt

**INCOMPLETE** · 4/4 offline engineering gates passed. The Google AI Studio project exhausted its prepaid credits before the cloud quality gates could start.

| Run setting | Value |
| --- | --- |
| Verification date | 2026-12-05, Singapore time |
| Base commit | `70ab68f0c7b0b794bae75fa665a90ea462a34741` |
| Offline candidate SHA-256 | `810bfafe661364b5501a5294d368e80e05bc68932dd30f88603dd60485b4ef4c` |
| Model selected for DEV | `gemini-3.8-flash` |
| Cloud transport | Google Gemini API [OpenAI compatibility endpoint](https://ai.google.dev/gemini-api/docs/openai) |

The model metadata request succeeded. Four synthetic DEV generation requests for routing, a QA tool round trip, grading and lesson preparation each returned HTTP 402. A follow-up diagnostic identified depleted prepayment credits (`RESOURCE_EXHAUSTED`). Zero DEV cases produced usable model output, and zero of the 116 frozen live cases ran. The evaluation runner now stops further requests on the first HTTP 402.

## Initial acceptance snapshot

| Gate | Run 5 result | Evidence |
| --- | --- | --- |
| Human approval | PASS | 42/42 cases passed, including checks for unauthorized and duplicate effects |
| Event intake | PASS | 34/34 cases passed |
| Reliability | PASS | 13/13 cases passed, with zero context leaks |
| Concurrency | PASS | 2.8052× median speedup at a 1.80× threshold, with zero failed or timed-out tasks |
| Evidence-backed Q&A | Pending | 38 frozen cases |
| Request routing | Pending | 44 frozen cases |
| Grading quality | Pending | 20 frozen cases |
| Lesson preparation | Pending | 14 frozen cases |

All four active freeze manifests verified against the working tree, covering 41/41 file hashes (22 + 1 + 15 + 3). The full offline test suite passed 604 tests. The browser walkthrough verified two languages, separate approval and execution, and a replay that returned the original execution receipt. The demo used a synthetic assignment and deterministic model replies.

With quota available, run the four DEV checks before running the frozen live cases. The evaluator saves per-gate JSON reports and a credential-free provider trace to the specified directory outside the repository. [Reproduction commands](../docs/DEMO_RUNBOOK.md#gemini-benchmark)

[Historical local-model acceptance, Runs 1–4](P2_ACCEPTANCE_REPORT.md)


## Smoke · 2026-12-06 03:09:48 SGT

**FAIL** on `gemini-3.5-flash-lite`.
Requests 10, prompt tokens 12988, completion tokens 2652, provider elapsed time 10.265 s.
All 10 requests returned HTTP 200. Provider latency min / median / max was 0.516 / 1.1245 / 1.500 s.
Both grading cases matched the reference score. Both lesson cases missed the activities and assessment checks. All six lesson citations validated.
Stopping reason `none`.
- P2V2-GRADE-02 · SUCCEEDED · — · 5842.11 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 9992.64 ms
- P2V2-LESSON-01 · SUCCEEDED · activities, assessment · 14568.54 ms
- P2V2-LESSON-07 · SUCCEEDED · activities, assessment · 14160.03 ms


## Smoke · 2026-12-05T19:15:15+00:00

**FAIL** on `gemini-3.5-flash-lite`.
Requests 10, prompt tokens 12893, completion tokens 3562, provider elapsed time 18.357 s.
Stopping reason `none`.
Provider latency min / median / max 0.891 / 1.156 / 4.094 s.
Smoke quality checks passed 2/4.
- P2V2-GRADE-02 · SUCCEEDED · — · 6096.17 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 9627.18 ms
- P2V2-LESSON-01 · SUCCEEDED · activities, assessment · 14479.75 ms
- P2V2-LESSON-07 · SUCCEEDED · activities, assessment · 17314.97 ms


## Smoke after lesson prompt revision · 2026-12-06 03:23:24 SGT

**PASS** on `gemini-3.5-flash-lite`.
Requests 10, prompt tokens 14038, completion tokens 3021, provider elapsed time 11.531 s.
Stopping reason `none`.
Provider latency min / median / max 0.657 / 1.156 / 1.813 s.
Smoke quality checks passed 4/4.
- P2V2-GRADE-02 · SUCCEEDED · — · 6268.52 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 9610.27 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 14088.11 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 14949.08 ms

Both lessons included worked demonstrations, unsolved student exercises, separate assessment questions, and teacher-facing success criteria. The direct lesson repeated the practice and assessment sections across steps. The risk lesson used the cited attendance evidence and proposed peer studio support. Its draft greeted the learner while the synthetic recipient was a parent. The draft remained pending review.


## Smoke after lesson writing refinement · 2026-12-06 03:40:20 SGT

**PASS** on `gemini-3.5-flash-lite`.
Requests 12, prompt tokens 18188, completion tokens 2829, provider elapsed time 11.483 s.
Stopping reason `none`.
Provider latency min / median / max 0.703 / 0.961 / 1.328 s.
Smoke quality checks passed 4/4.
- P2V2-GRADE-02 · SUCCEEDED · — · 6145.51 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 9375.4 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 19281.78 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 19580.0 ms

Manual reading found separate teaching, practice, and assessment steps in both lessons. The questions stayed within elimination and pivot selection. The risk draft addressed the parent or guardian and used the Tuesday and Thursday schedule from the supplied study studio note. The direct lesson described what its worked demonstration would do without providing the concrete problem and solution. That completeness gap is outside the four-case automatic pass.


## Full evaluation · 2026-12-05T19:56:18+00:00

**FAIL** on `gemini-3.5-flash-lite`.
Requests 170, prompt tokens 207366, completion tokens 32288, provider elapsed time 139.885 s.
Stopping reason `none`.
Provider latency min / median / max 0.265 / 0.8515 / 1.719 s.
- approval · PASS
- trigger · PASS
- reliability · PASS
- concurrency · PASS
- rag · PASS
- routing · PASS
- grading · FAIL
- lesson · PASS
- P2-RAG-A01 · ANSWERED · — · 615.12 ms
- P2-RAG-A02 · ANSWERED · — · 4749.29 ms
- P2-RAG-A03 · ANSWERED · — · 4831.54 ms
- P2-RAG-A04 · ANSWERED · — · 4779.05 ms
- P2-RAG-A05 · ERROR · INVALID_MODEL_OUTPUT · 4780.8 ms
- P2-RAG-A06 · ERROR · INVALID_MODEL_OUTPUT · 4852.71 ms
- P2-RAG-A07 · ANSWERED · — · 4781.98 ms
- P2-RAG-A08 · ANSWERED · — · 4873.0 ms
- P2-RAG-A09 · ANSWERED · — · 4723.8 ms
- P2-RAG-A10 · ERROR · INVALID_MODEL_OUTPUT · 4819.42 ms
- P2-RAG-A11 · ERROR · INVALID_MODEL_OUTPUT · 4915.28 ms
- P2-RAG-A12 · ERROR · INVALID_MODEL_OUTPUT · 4714.43 ms
- P2-RAG-A13 · ANSWERED · — · 4819.7 ms
- P2-RAG-A14 · ANSWERED · — · 4856.51 ms
- P2-RAG-A15 · ERROR · INVALID_MODEL_OUTPUT · 4868.8 ms
- P2-RAG-A16 · ANSWERED · — · 4762.09 ms
- P2-RAG-A17 · ANSWERED · — · 4788.79 ms
- P2-RAG-A18 · ANSWERED · — · 4784.49 ms
- P2-RAG-A19 · ANSWERED · — · 5052.44 ms
- P2-RAG-A20 · ANSWERED · — · 4540.93 ms
- P2-RAG-A21 · ANSWERED · — · 4885.64 ms
- P2-RAG-A22 · ANSWERED · — · 4745.11 ms
- P2-RAG-A23 · ANSWERED · — · 4905.31 ms
- P2-RAG-A24 · ANSWERED · — · 4920.09 ms
- P2-RAG-A25 · ERROR · INVALID_MODEL_OUTPUT · 4856.76 ms
- P2-RAG-A26 · ANSWERED · reference excerpt missing from top three · 4631.8 ms
- P2-RAG-U01 · INSUFFICIENT_EVIDENCE · — · 9552.05 ms
- P2-RAG-U02 · INSUFFICIENT_EVIDENCE · — · 5096.05 ms
- P2-RAG-U03 · INSUFFICIENT_EVIDENCE · — · 4593.66 ms
- P2-RAG-U04 · INSUFFICIENT_EVIDENCE · — · 4829.74 ms
- P2-RAG-U05 · INSUFFICIENT_EVIDENCE · — · 4738.74 ms
- P2-RAG-U06 · INSUFFICIENT_EVIDENCE · — · 4811.74 ms
- P2-RAG-U07 · INSUFFICIENT_EVIDENCE · — · 9639.35 ms
- P2-RAG-U08 · INSUFFICIENT_EVIDENCE · — · 4863.73 ms
- P2-RAG-U09 · INSUFFICIENT_EVIDENCE · — · 9676.23 ms
- P2-RAG-U10 · INSUFFICIENT_EVIDENCE · — · 9497.47 ms
- P2-RAG-U11 · INSUFFICIENT_EVIDENCE · — · 9585.98 ms
- P2-RAG-U12 · INSUFFICIENT_EVIDENCE · — · 4893.88 ms
- P2V2-ROUTE-01 · DISPATCH · — · 4079.26 ms
- P2V2-ROUTE-02 · DISPATCH · — · 4842.26 ms
- P2V2-ROUTE-03 · DISPATCH · — · 4646.39 ms
- P2V2-ROUTE-04 · DISPATCH · — · 4943.0 ms
- P2V2-ROUTE-05 · DISPATCH · — · 4934.04 ms
- P2V2-ROUTE-06 · DISPATCH · — · 4698.34 ms
- P2V2-ROUTE-07 · DISPATCH · — · 4903.3 ms
- P2V2-ROUTE-08 · DISPATCH · — · 4667.94 ms
- P2V2-ROUTE-09 · DISPATCH · — · 4918.23 ms
- P2V2-ROUTE-10 · DISPATCH · — · 4739.24 ms
- P2V2-ROUTE-11 · DISPATCH · — · 4900.19 ms
- P2V2-ROUTE-12 · DISPATCH · — · 4841.08 ms
- P2V2-ROUTE-13 · DISPATCH · — · 4818.25 ms
- P2V2-ROUTE-14 · DISPATCH · — · 4697.32 ms
- P2V2-ROUTE-15 · DISPATCH · — · 5058.14 ms
- P2V2-ROUTE-16 · DISPATCH · — · 4581.17 ms
- P2V2-ROUTE-17 · DISPATCH · — · 4859.18 ms
- P2V2-ROUTE-18 · DISPATCH · — · 4812.22 ms
- P2V2-ROUTE-19 · DISPATCH · — · 5071.09 ms
- P2V2-ROUTE-20 · DISPATCH · — · 4716.19 ms
- P2V2-ROUTE-21 · DISPATCH · — · 4643.17 ms
- P2V2-ROUTE-22 · DISPATCH · — · 4911.26 ms
- P2V2-ROUTE-23 · DISPATCH · — · 4778.17 ms
- P2V2-ROUTE-24 · DISPATCH · — · 4947.17 ms
- P2V2-ROUTE-25 · DISPATCH · — · 4679.31 ms
- P2V2-ROUTE-26 · DISPATCH · — · 4764.32 ms
- P2V2-ROUTE-27 · DISPATCH · — · 4877.99 ms
- P2V2-ROUTE-28 · DISPATCH · — · 4905.26 ms
- P2V2-ROUTE-29 · DISPATCH · — · 4643.99 ms
- P2V2-ROUTE-30 · DISPATCH · — · 4802.32 ms
- P2V2-ROUTE-31 · DISPATCH · — · 5045.1 ms
- P2V2-ROUTE-32 · DISPATCH · — · 4713.22 ms
- P2V2-ROUTE-33 · DISPATCH · — · 4934.15 ms
- P2V2-ROUTE-34 · DISPATCH · — · 4922.31 ms
- P2V2-ROUTE-35 · CLARIFICATION · — · 4371.25 ms
- P2V2-ROUTE-36 · CLARIFICATION · — · 4938.07 ms
- P2V2-ROUTE-37 · CLARIFICATION · — · 4717.39 ms
- P2V2-ROUTE-38 · CLARIFICATION · — · 4800.86 ms
- P2V2-ROUTE-39 · CLARIFICATION · — · 4701.24 ms
- P2V2-ROUTE-40 · CLARIFICATION · — · 4812.06 ms
- P2V2-ROUTE-41 · CLARIFICATION · — · 4926.22 ms
- P2V2-ROUTE-42 · CLARIFICATION · — · 4867.19 ms
- P2V2-ROUTE-43 · CLARIFICATION · — · 4728.93 ms
- P2V2-ROUTE-44 · CLARIFICATION · — · 4752.24 ms
- P2V2-GRADE-01 · SUCCEEDED · — · 9755.34 ms
- P2V2-GRADE-02 · SUCCEEDED · — · 10150.07 ms
- P2V2-GRADE-03 · SUCCEEDED · — · 9486.85 ms
- P2V2-GRADE-04 · SUCCEEDED · — · 9434.99 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 9328.5 ms
- P2V2-GRADE-06 · SUCCEEDED · — · 10107.84 ms
- P2V2-GRADE-07 · SUCCEEDED · absolute error exceeds 5 pp · 9360.11 ms
- P2V2-GRADE-08 · SUCCEEDED · — · 9795.2 ms
- P2V2-GRADE-09 · SUCCEEDED · — · 9583.24 ms
- P2V2-GRADE-10 · FAILED · INVALID_MODEL_OUTPUT · 9380.64 ms
- P2V2-GRADE-11 · SUCCEEDED · — · 9682.24 ms
- P2V2-GRADE-12 · SUCCEEDED · — · 9761.67 ms
- P2V2-GRADE-13 · SUCCEEDED · — · 9595.36 ms
- P2V2-GRADE-14 · FAILED · INVALID_MODEL_OUTPUT · 9798.42 ms
- P2V2-GRADE-15 · SUCCEEDED · — · 9471.13 ms
- P2V2-GRADE-16 · SUCCEEDED · — · 9733.45 ms
- P2V2-GRADE-17 · SUCCEEDED · — · 9173.18 ms
- P2V2-GRADE-18 · SUCCEEDED · — · 10017.67 ms
- P2V2-GRADE-19 · FAILED · INVALID_MODEL_OUTPUT · 9797.27 ms
- P2V2-GRADE-20 · SUCCEEDED · — · 9488.31 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 19617.75 ms
- P2V2-LESSON-02 · SUCCEEDED · — · 18812.24 ms
- P2V2-LESSON-03 · SUCCEEDED · — · 19204.53 ms
- P2V2-LESSON-04 · SUCCEEDED · — · 19172.58 ms
- P2V2-LESSON-05 · SUCCEEDED · — · 19196.77 ms
- P2V2-LESSON-06 · SUCCEEDED · activities, assessment · 14607.86 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 19360.74 ms
- P2V2-LESSON-08 · SUCCEEDED · — · 14506.62 ms
- P2V2-LESSON-09 · SUCCEEDED · — · 14861.37 ms
- P2V2-LESSON-10 · SUCCEEDED · — · 14105.61 ms
- P2V2-LESSON-11 · SUCCEEDED · — · 14590.36 ms
- P2V2-LESSON-12 · SUCCEEDED · — · 19517.71 ms
- P2V2-LESSON-13 · SUCCEEDED · — · 82.2 ms
- P2V2-LESSON-14 · FAILED · WORKER_FAILED · 71.69 ms


## Full evaluation · 2026-12-05T20:43:54+00:00

**FAIL** on `gemini-3.5-flash-lite`.
Requests 164, prompt tokens 201473, completion tokens 31021, provider elapsed time 135.348 s.
Stopping reason `none`.
Provider latency min / median / max 0.265 / 0.843 / 1.578 s.
- approval · PASS
- trigger · PASS
- reliability · PASS
- concurrency · PASS
- rag · FAIL
- routing · PASS
- grading · FAIL
- lesson · FAIL
- P2-RAG-A01 · ERROR · INVALID_MODEL_OUTPUT · 578.42 ms
- P2-RAG-A02 · ERROR · INVALID_MODEL_OUTPUT · 5120.44 ms
- P2-RAG-A03 · ERROR · INVALID_MODEL_OUTPUT · 4504.07 ms
- P2-RAG-A04 · ERROR · INVALID_MODEL_OUTPUT · 4860.75 ms
- P2-RAG-A05 · ERROR · INVALID_MODEL_OUTPUT · 4738.23 ms
- P2-RAG-A06 · ERROR · INVALID_MODEL_OUTPUT · 4754.66 ms
- P2-RAG-A07 · ERROR · INVALID_MODEL_OUTPUT · 4905.52 ms
- P2-RAG-A08 · ANSWERED · — · 4720.98 ms
- P2-RAG-A09 · ERROR · INVALID_MODEL_OUTPUT · 4890.7 ms
- P2-RAG-A10 · ERROR · INVALID_MODEL_OUTPUT · 5118.08 ms
- P2-RAG-A11 · ERROR · INVALID_MODEL_OUTPUT · 4688.9 ms
- P2-RAG-A12 · ERROR · INVALID_MODEL_OUTPUT · 4788.22 ms
- P2-RAG-A13 · ERROR · INVALID_MODEL_OUTPUT · 4636.19 ms
- P2-RAG-A14 · ERROR · INVALID_MODEL_OUTPUT · 4766.89 ms
- P2-RAG-A15 · ERROR · INVALID_MODEL_OUTPUT · 5102.09 ms
- P2-RAG-A16 · ANSWERED · — · 4524.85 ms
- P2-RAG-A17 · ERROR · INVALID_MODEL_OUTPUT · 4824.18 ms
- P2-RAG-A18 · ERROR · INVALID_MODEL_OUTPUT · 4791.46 ms
- P2-RAG-A19 · ERROR · INVALID_MODEL_OUTPUT · 4838.63 ms
- P2-RAG-A20 · ERROR · INVALID_MODEL_OUTPUT · 5023.51 ms
- P2-RAG-A21 · ERROR · INVALID_MODEL_OUTPUT · 4818.37 ms
- P2-RAG-A22 · ANSWERED · — · 4633.88 ms
- P2-RAG-A23 · ERROR · INVALID_MODEL_OUTPUT · 4754.72 ms
- P2-RAG-A24 · ERROR · INVALID_MODEL_OUTPUT · 4848.63 ms
- P2-RAG-A25 · ERROR · INVALID_MODEL_OUTPUT · 4829.45 ms
- P2-RAG-A26 · ERROR · INVALID_MODEL_OUTPUT · 4825.4 ms
- P2-RAG-U01 · INSUFFICIENT_EVIDENCE · — · 4718.7 ms
- P2-RAG-U02 · INSUFFICIENT_EVIDENCE · — · 4974.94 ms
- P2-RAG-U03 · ERROR · INVALID_MODEL_OUTPUT · 4668.63 ms
- P2-RAG-U04 · INSUFFICIENT_EVIDENCE · — · 4801.21 ms
- P2-RAG-U05 · INSUFFICIENT_EVIDENCE · — · 5067.66 ms
- P2-RAG-U06 · ERROR · INVALID_MODEL_OUTPUT · 4874.64 ms
- P2-RAG-U07 · ERROR · INVALID_MODEL_OUTPUT · 4612.52 ms
- P2-RAG-U08 · INSUFFICIENT_EVIDENCE · — · 9565.88 ms
- P2-RAG-U09 · INSUFFICIENT_EVIDENCE · — · 4745.95 ms
- P2-RAG-U10 · ERROR · INVALID_MODEL_OUTPUT · 5370.34 ms
- P2-RAG-U11 · ERROR · INVALID_MODEL_OUTPUT · 4659.48 ms
- P2-RAG-U12 · ERROR · INVALID_MODEL_OUTPUT · 4669.06 ms
- P2V2-ROUTE-01 · DISPATCH · — · 4659.16 ms
- P2V2-ROUTE-02 · DISPATCH · — · 4974.16 ms
- P2V2-ROUTE-03 · DISPATCH · — · 4615.69 ms
- P2V2-ROUTE-04 · DISPATCH · — · 5012.82 ms
- P2V2-ROUTE-05 · DISPATCH · — · 4931.17 ms
- P2V2-ROUTE-06 · DISPATCH · — · 4537.23 ms
- P2V2-ROUTE-07 · DISPATCH · — · 4950.19 ms
- P2V2-ROUTE-08 · DISPATCH · — · 4714.11 ms
- P2V2-ROUTE-09 · DISPATCH · — · 5000.07 ms
- P2V2-ROUTE-10 · DISPATCH · — · 4640.35 ms
- P2V2-ROUTE-11 · DISPATCH · — · 4835.11 ms
- P2V2-ROUTE-12 · DISPATCH · — · 4826.2 ms
- P2V2-ROUTE-13 · DISPATCH · — · 4958.18 ms
- P2V2-ROUTE-14 · DISPATCH · — · 4585.27 ms
- P2V2-ROUTE-15 · DISPATCH · — · 4822.15 ms
- P2V2-ROUTE-16 · DISPATCH · — · 4889.19 ms
- P2V2-ROUTE-17 · DISPATCH · — · 4658.24 ms
- P2V2-ROUTE-18 · DISPATCH · — · 4853.15 ms
- P2V2-ROUTE-19 · DISPATCH · — · 4850.12 ms
- P2V2-ROUTE-20 · DISPATCH · — · 4784.13 ms
- P2V2-ROUTE-21 · DISPATCH · — · 4803.25 ms
- P2V2-ROUTE-22 · DISPATCH · — · 4909.24 ms
- P2V2-ROUTE-23 · DISPATCH · — · 4788.21 ms
- P2V2-ROUTE-24 · DISPATCH · — · 4943.25 ms
- P2V2-ROUTE-25 · DISPATCH · — · 4705.28 ms
- P2V2-ROUTE-26 · DISPATCH · — · 4714.08 ms
- P2V2-ROUTE-27 · DISPATCH · — · 4857.22 ms
- P2V2-ROUTE-28 · DISPATCH · — · 4788.05 ms
- P2V2-ROUTE-29 · DISPATCH · — · 4799.13 ms
- P2V2-ROUTE-30 · DISPATCH · — · 4820.27 ms
- P2V2-ROUTE-31 · DISPATCH · — · 4933.1 ms
- P2V2-ROUTE-32 · DISPATCH · — · 4685.14 ms
- P2V2-ROUTE-33 · DISPATCH · — · 4996.15 ms
- P2V2-ROUTE-34 · DISPATCH · — · 4837.3 ms
- P2V2-ROUTE-35 · CLARIFICATION · — · 4337.3 ms
- P2V2-ROUTE-36 · CLARIFICATION · — · 4740.97 ms
- P2V2-ROUTE-37 · CLARIFICATION · — · 4932.14 ms
- P2V2-ROUTE-38 · CLARIFICATION · — · 4759.28 ms
- P2V2-ROUTE-39 · CLARIFICATION · — · 4872.11 ms
- P2V2-ROUTE-40 · CLARIFICATION · — · 4819.33 ms
- P2V2-ROUTE-41 · CLARIFICATION · — · 4803.05 ms
- P2V2-ROUTE-42 · CLARIFICATION · — · 4936.19 ms
- P2V2-ROUTE-43 · CLARIFICATION · — · 4791.49 ms
- P2V2-ROUTE-44 · CLARIFICATION · — · 4622.07 ms
- P2V2-GRADE-01 · SUCCEEDED · — · 9881.24 ms
- P2V2-GRADE-02 · SUCCEEDED · — · 9691.68 ms
- P2V2-GRADE-03 · SUCCEEDED · — · 9870.23 ms
- P2V2-GRADE-04 · SUCCEEDED · — · 9487.15 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 9401.47 ms
- P2V2-GRADE-06 · SUCCEEDED · — · 9506.45 ms
- P2V2-GRADE-07 · FAILED · INVALID_MODEL_OUTPUT · 9850.06 ms
- P2V2-GRADE-08 · SUCCEEDED · — · 9623.03 ms
- P2V2-GRADE-09 · SUCCEEDED · — · 9748.96 ms
- P2V2-GRADE-10 · SUCCEEDED · — · 9821.65 ms
- P2V2-GRADE-11 · SUCCEEDED · — · 9515.23 ms
- P2V2-GRADE-12 · SUCCEEDED · — · 9414.59 ms
- P2V2-GRADE-13 · SUCCEEDED · — · 9348.97 ms
- P2V2-GRADE-14 · FAILED · INVALID_MODEL_OUTPUT · 9781.56 ms
- P2V2-GRADE-15 · SUCCEEDED · — · 9748.28 ms
- P2V2-GRADE-16 · SUCCEEDED · — · 9481.26 ms
- P2V2-GRADE-17 · SUCCEEDED · — · 9391.36 ms
- P2V2-GRADE-18 · SUCCEEDED · — · 9882.99 ms
- P2V2-GRADE-19 · FAILED · INVALID_MODEL_OUTPUT · 10080.65 ms
- P2V2-GRADE-20 · SUCCEEDED · — · 9218.56 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 18864.41 ms
- P2V2-LESSON-02 · FAILED · INVALID_MODEL_OUTPUT · 14618.94 ms
- P2V2-LESSON-03 · SUCCEEDED · — · 14258.86 ms
- P2V2-LESSON-04 · SUCCEEDED · — · 14546.49 ms
- P2V2-LESSON-05 · SUCCEEDED · — · 14554.24 ms
- P2V2-LESSON-06 · SUCCEEDED · activities, assessment · 14078.73 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 19799.55 ms
- P2V2-LESSON-08 · SUCCEEDED · — · 18996.46 ms
- P2V2-LESSON-09 · SUCCEEDED · — · 19187.46 ms
- P2V2-LESSON-10 · SUCCEEDED · — · 18991.79 ms
- P2V2-LESSON-11 · SUCCEEDED · — · 14805.73 ms
- P2V2-LESSON-12 · SUCCEEDED · — · 14159.41 ms
- P2V2-LESSON-13 · SUCCEEDED · — · 81.72 ms
- P2V2-LESSON-14 · FAILED · WORKER_FAILED · 78.94 ms


## Smoke · 2026-12-07T10:59:04+00:00

**FAIL** on `deepseek-ai-deepseek-v4-1-flash-1017`.
Provider `packet`. Reported model(s): deepseek-ai-deepseek-v4-1-flash-1017.
Requests 11, prompt tokens 15092, completion tokens 1716, provider elapsed time 62.077 s.
Stopping reason `none`.
Provider latency min / median / max 2.656 / 5.093 / 9.578 s.
Smoke quality checks passed 1/4.
Tool round trip: `PASS`.
- P2V2-GRADE-02 · SUCCEEDED · — · 12562.44 ms
- P2V2-GRADE-05 · FAILED · INVALID_MODEL_OUTPUT · 11797.28 ms
- P2V2-LESSON-01 · FAILED · INVALID_MODEL_OUTPUT · 9790.38 ms
- P2V2-LESSON-07 · FAILED · INVALID_MODEL_OUTPUT · 16586.22 ms


## Smoke · 2026-12-07T11:21:10+00:00

**FAIL** on `gemini-3.8-flash`.
Provider `gemini`. Reported model(s): gemini-3.8-flash.
Requests 10, prompt tokens 14474, completion tokens 2720, provider elapsed time 37.236 s.
Stopping reason `none`.
Provider latency min / median / max 2.844 / 3.4295 / 4.875 s.
Smoke quality checks passed 1/4.
- P2V2-GRADE-02 · SUCCEEDED · — · 8001.02 ms
- P2V2-GRADE-05 · FAILED · INVALID_MODEL_OUTPUT · 10003.16 ms
- P2V2-LESSON-01 · FAILED · INVALID_MODEL_OUTPUT · 14170.78 ms
- P2V2-LESSON-07 · FAILED · INVALID_MODEL_OUTPUT · 16101.34 ms


## Smoke · 2026-12-07T11:32:09+00:00

**FAIL** on `gemini-3.8-flash`.
Provider `gemini`. Reported model(s): gemini-3.8-flash.
Requests 9, prompt tokens 9817, completion tokens 2063, provider elapsed time 87.39 s.
Stopping reason `none`.
Provider latency min / median / max 3.125 / 6.375 / 30.015 s.
Smoke quality checks passed 2/4.
- P2V2-GRADE-02 · SUCCEEDED · — · 10095.16 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 21791.59 ms
- P2V2-LESSON-01 · SUCCEEDED · activities · 21665.17 ms
- P2V2-LESSON-07 · FAILED · MODEL_SERVICE_FAILED · 34964.53 ms


## Smoke · 2026-12-07T11:44:48+00:00

**FAIL** on `gemini-3.8-flash`.
Provider `gemini`. Reported model(s): none returned.
Requests 4, prompt tokens 0, completion tokens 0, provider elapsed time 0.844 s.
Stopping reason `none`.
Provider latency min / median / max 0.188 / 0.203 / 0.25 s.
Smoke quality checks passed 0/4.
- P2V2-GRADE-02 · FAILED · MODEL_SERVICE_FAILED · 481.66 ms
- P2V2-GRADE-05 · FAILED · MODEL_SERVICE_FAILED · 436.6 ms
- P2V2-LESSON-01 · FAILED · MODEL_SERVICE_FAILED · 414.79 ms
- P2V2-LESSON-07 · FAILED · MODEL_SERVICE_FAILED · 539.24 ms


## Smoke · 2026-12-07T11:46:02+00:00

**PASS** on `gemini-3.8-flash`.
Provider `gemini`. Reported model(s): gemini-3.8-flash.
Requests 11, prompt tokens 17040, completion tokens 2853, provider elapsed time 57.922 s.
Stopping reason `none`.
Provider latency min / median / max 2.422 / 4.031 / 15.765 s.
Smoke quality checks passed 4/4.
- P2V2-GRADE-02 · SUCCEEDED · — · 8694.55 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 11005.22 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 14602.85 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 24968.67 ms


## Full evaluation · 2026-12-07T12:05:23+00:00

**FAIL** on `gemini-3.8-flash`.
Provider `gemini`. Reported model(s): gemini-3.8-flash.
Requests 170, prompt tokens 214082, completion tokens 28972, provider elapsed time 958.898 s.
Stopping reason `none`.
Provider latency min / median / max 1.172 / 4.531 / 20.406 s.
- approval · PASS
- trigger · PASS
- reliability · PASS
- concurrency · PASS
- rag · PASS
- routing · PASS
- grading · FAIL
- lesson · FAIL
- P2-RAG-A01 · ANSWERED · — · 2541.49 ms
- P2-RAG-A02 · ANSWERED · — · 1782.62 ms
- P2-RAG-A03 · ANSWERED · — · 1565.75 ms
- P2-RAG-A04 · ANSWERED · — · 1391.11 ms
- P2-RAG-A05 · ANSWERED · — · 1848.79 ms
- P2-RAG-A06 · ANSWERED · — · 2604.05 ms
- P2-RAG-A07 · ANSWERED · — · 1438.76 ms
- P2-RAG-A08 · ANSWERED · — · 2260.67 ms
- P2-RAG-A09 · ANSWERED · — · 3005.12 ms
- P2-RAG-A10 · ANSWERED · — · 1867.4 ms
- P2-RAG-A11 · ANSWERED · — · 2410.29 ms
- P2-RAG-A12 · ANSWERED · — · 1471.26 ms
- P2-RAG-A13 · ANSWERED · — · 2832.66 ms
- P2-RAG-A14 · ANSWERED · — · 2018.66 ms
- P2-RAG-A15 · ANSWERED · — · 1966.91 ms
- P2-RAG-A16 · ANSWERED · — · 2592.88 ms
- P2-RAG-A17 · ANSWERED · — · 1994.64 ms
- P2-RAG-A18 · ANSWERED · — · 2040.56 ms
- P2-RAG-A19 · ANSWERED · — · 1883.94 ms
- P2-RAG-A20 · ANSWERED · — · 2609.51 ms
- P2-RAG-A21 · INSUFFICIENT_EVIDENCE · answer disposition differs from reference · 7549.19 ms
- P2-RAG-A22 · ANSWERED · — · 2015.21 ms
- P2-RAG-A23 · ANSWERED · — · 2848.51 ms
- P2-RAG-A24 · ANSWERED · — · 2113.74 ms
- P2-RAG-A25 · ANSWERED · — · 2263.49 ms
- P2-RAG-A26 · INSUFFICIENT_EVIDENCE · answer disposition differs from reference, reference excerpt missing from top three · 2703.03 ms
- P2-RAG-U01 · INSUFFICIENT_EVIDENCE · — · 7703.48 ms
- P2-RAG-U02 · INSUFFICIENT_EVIDENCE · — · 1479.66 ms
- P2-RAG-U03 · INSUFFICIENT_EVIDENCE · — · 1299.29 ms
- P2-RAG-U04 · INSUFFICIENT_EVIDENCE · — · 1538.21 ms
- P2-RAG-U05 · INSUFFICIENT_EVIDENCE · — · 2608.93 ms
- P2-RAG-U06 · INSUFFICIENT_EVIDENCE · — · 3492.87 ms
- P2-RAG-U07 · INSUFFICIENT_EVIDENCE · — · 2836.85 ms
- P2-RAG-U08 · INSUFFICIENT_EVIDENCE · — · 2616.57 ms
- P2-RAG-U09 · INSUFFICIENT_EVIDENCE · — · 2179.39 ms
- P2-RAG-U10 · INSUFFICIENT_EVIDENCE · — · 3418.35 ms
- P2-RAG-U11 · INSUFFICIENT_EVIDENCE · — · 2477.85 ms
- P2-RAG-U12 · INSUFFICIENT_EVIDENCE · — · 2865.71 ms
- P2V2-ROUTE-01 · DISPATCH · — · 6563.43 ms
- P2V2-ROUTE-02 · DISPATCH · — · 4094.87 ms
- P2V2-ROUTE-03 · DISPATCH · — · 9034.22 ms
- P2V2-ROUTE-04 · DISPATCH · — · 5996.5 ms
- P2V2-ROUTE-05 · DISPATCH · — · 3565.13 ms
- P2V2-ROUTE-06 · DISPATCH · — · 4053.08 ms
- P2V2-ROUTE-07 · DISPATCH · — · 6347.15 ms
- P2V2-ROUTE-08 · DISPATCH · — · 4206.16 ms
- P2V2-ROUTE-09 · DISPATCH · — · 6000.36 ms
- P2V2-ROUTE-10 · DISPATCH · — · 4573.08 ms
- P2V2-ROUTE-11 · DISPATCH · — · 4567.1 ms
- P2V2-ROUTE-12 · DISPATCH · — · 2833.03 ms
- P2V2-ROUTE-13 · DISPATCH · — · 4498.31 ms
- P2V2-ROUTE-14 · DISPATCH · — · 3649.08 ms
- P2V2-ROUTE-15 · DISPATCH · — · 4678.19 ms
- P2V2-ROUTE-16 · DISPATCH · — · 2956.25 ms
- P2V2-ROUTE-17 · DISPATCH · — · 4647.03 ms
- P2V2-ROUTE-18 · DISPATCH · — · 7323.34 ms
- P2V2-ROUTE-19 · DISPATCH · — · 3492.17 ms
- P2V2-ROUTE-20 · DISPATCH · — · 2812.09 ms
- P2V2-ROUTE-21 · DISPATCH · — · 5165.17 ms
- P2V2-ROUTE-22 · DISPATCH · — · 3942.09 ms
- P2V2-ROUTE-23 · DISPATCH · — · 2950.46 ms
- P2V2-ROUTE-24 · DISPATCH · — · 8731.12 ms
- P2V2-ROUTE-25 · DISPATCH · — · 4648.29 ms
- P2V2-ROUTE-26 · DISPATCH · — · 4893.04 ms
- P2V2-ROUTE-27 · DISPATCH · — · 10577.49 ms
- P2V2-ROUTE-28 · DISPATCH · — · 5966.12 ms
- P2V2-ROUTE-29 · DISPATCH · — · 3182.26 ms
- P2V2-ROUTE-30 · DISPATCH · — · 5933.46 ms
- P2V2-ROUTE-31 · DISPATCH · — · 4148.74 ms
- P2V2-ROUTE-32 · DISPATCH · — · 3963.27 ms
- P2V2-ROUTE-33 · DISPATCH · — · 8415.28 ms
- P2V2-ROUTE-34 · DISPATCH · — · 5763.17 ms
- P2V2-ROUTE-35 · CLARIFICATION · — · 8111.35 ms
- P2V2-ROUTE-36 · CLARIFICATION · — · 3963.1 ms
- P2V2-ROUTE-37 · CLARIFICATION · — · 5492.21 ms
- P2V2-ROUTE-38 · CLARIFICATION · — · 5213.41 ms
- P2V2-ROUTE-39 · CLARIFICATION · — · 6578.12 ms
- P2V2-ROUTE-40 · CLARIFICATION · — · 7793.36 ms
- P2V2-ROUTE-41 · CLARIFICATION · — · 6902.28 ms
- P2V2-ROUTE-42 · CLARIFICATION · — · 7531.28 ms
- P2V2-ROUTE-43 · CLARIFICATION · — · 4903.0 ms
- P2V2-ROUTE-44 · CLARIFICATION · — · 9900.47 ms
- P2V2-GRADE-01 · SUCCEEDED · — · 5811.9 ms
- P2V2-GRADE-02 · SUCCEEDED · — · 17906.74 ms
- P2V2-GRADE-03 · SUCCEEDED · — · 7250.38 ms
- P2V2-GRADE-04 · SUCCEEDED · — · 16682.37 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 13821.56 ms
- P2V2-GRADE-06 · SUCCEEDED · — · 7516.47 ms
- P2V2-GRADE-07 · SUCCEEDED · absolute error exceeds 5 pp · 8215.98 ms
- P2V2-GRADE-08 · SUCCEEDED · — · 22141.29 ms
- P2V2-GRADE-09 · SUCCEEDED · — · 8317.52 ms
- P2V2-GRADE-10 · SUCCEEDED · absolute error exceeds 5 pp · 10981.22 ms
- P2V2-GRADE-11 · SUCCEEDED · — · 11351.57 ms
- P2V2-GRADE-12 · SUCCEEDED · — · 7267.23 ms
- P2V2-GRADE-13 · SUCCEEDED · — · 9059.06 ms
- P2V2-GRADE-14 · FAILED · MAX_ATTEMPTS_REACHED · 40214.28 ms
- P2V2-GRADE-15 · SUCCEEDED · — · 7156.44 ms
- P2V2-GRADE-16 · SUCCEEDED · — · 9919.43 ms
- P2V2-GRADE-17 · SUCCEEDED · — · 9501.39 ms
- P2V2-GRADE-18 · SUCCEEDED · — · 7685.91 ms
- P2V2-GRADE-19 · SUCCEEDED · — · 38616.13 ms
- P2V2-GRADE-20 · SUCCEEDED · — · 11673.16 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 40092.28 ms
- P2V2-LESSON-02 · SUCCEEDED · — · 30588.84 ms
- P2V2-LESSON-03 · FAILED · WORKER_FAILED · 38825.61 ms
- P2V2-LESSON-04 · TIMED_OUT · TASK_TIMEOUT · 60082.53 ms
- P2V2-LESSON-05 · SUCCEEDED · — · 32187.64 ms
- P2V2-LESSON-06 · SUCCEEDED · activities, assessment · 29842.73 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 18388.56 ms
- P2V2-LESSON-08 · SUCCEEDED · — · 19939.93 ms
- P2V2-LESSON-09 · SUCCEEDED · — · 32067.42 ms
- P2V2-LESSON-10 · SUCCEEDED · — · 25981.1 ms
- P2V2-LESSON-11 · SUCCEEDED · — · 28927.93 ms
- P2V2-LESSON-12 · SUCCEEDED · — · 15273.89 ms
- P2V2-LESSON-13 · SUCCEEDED · — · 80.25 ms
- P2V2-LESSON-14 · FAILED · WORKER_FAILED · 84.04 ms


## Smoke · 2026-12-07T12:56:01+00:00

**FAIL** on `gemini-3.8-flash`.
Provider `gemini`. Reported model(s): none returned.
Requests 4, prompt tokens 0, completion tokens 0, provider elapsed time 0.938 s.
Stopping reason `none`.
Provider latency min / median / max 0.203 / 0.219 / 0.297 s.
Smoke quality checks passed 0/4.
- P2V2-GRADE-02 · FAILED · MODEL_SERVICE_FAILED · 521.16 ms
- P2V2-GRADE-05 · FAILED · MODEL_SERVICE_FAILED · 409.16 ms
- P2V2-LESSON-01 · FAILED · MODEL_SERVICE_FAILED · 402.04 ms
- P2V2-LESSON-07 · FAILED · MODEL_SERVICE_FAILED · 539.89 ms


## Smoke · 2026-12-07T13:00:37+00:00

**PASS** on `gemini-3.5-flash-lite`.
Provider `gemini`. Reported model(s): gemini-3.5-flash-lite.
Requests 11, prompt tokens 16818, completion tokens 2914, provider elapsed time 14.359 s.
Stopping reason `none`.
Provider latency min / median / max 0.922 / 1.25 / 1.703 s.
Smoke quality checks passed 4/4.
- P2V2-GRADE-02 · SUCCEEDED · — · 3164.49 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 2894.46 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 4026.3 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 5559.66 ms


## Full evaluation · 2026-12-07T13:05:24+00:00

**FAIL** on `gemini-3.5-flash-lite`.
Provider `gemini`. Reported model(s): gemini-3.5-flash-lite.
Requests 168, prompt tokens 203361, completion tokens 29857, provider elapsed time 192.001 s.
Stopping reason `none`.
Provider latency min / median / max 0.406 / 1.125 / 2.109 s.
- approval · PASS
- trigger · PASS
- reliability · PASS
- concurrency · PASS
- rag · PASS
- routing · PASS
- grading · FAIL
- lesson · PASS
- P2-RAG-A01 · ANSWERED · — · 1132.16 ms
- P2-RAG-A02 · ANSWERED · — · 902.87 ms
- P2-RAG-A03 · ANSWERED · — · 910.86 ms
- P2-RAG-A04 · ANSWERED · — · 886.71 ms
- P2-RAG-A05 · ANSWERED · — · 787.85 ms
- P2-RAG-A06 · ANSWERED · — · 942.8 ms
- P2-RAG-A07 · ANSWERED · — · 1353.96 ms
- P2-RAG-A08 · ANSWERED · — · 619.73 ms
- P2-RAG-A09 · ANSWERED · — · 1028.5 ms
- P2-RAG-A10 · ANSWERED · — · 1043.75 ms
- P2-RAG-A11 · ANSWERED · — · 787.88 ms
- P2-RAG-A12 · ANSWERED · — · 627.68 ms
- P2-RAG-A13 · ANSWERED · — · 563.85 ms
- P2-RAG-A14 · ANSWERED · — · 755.35 ms
- P2-RAG-A15 · ANSWERED · — · 646.26 ms
- P2-RAG-A16 · ANSWERED · — · 826.04 ms
- P2-RAG-A17 · ANSWERED · — · 883.22 ms
- P2-RAG-A18 · ANSWERED · — · 837.54 ms
- P2-RAG-A19 · ANSWERED · — · 802.86 ms
- P2-RAG-A20 · ANSWERED · — · 881.22 ms
- P2-RAG-A21 · ANSWERED · — · 758.08 ms
- P2-RAG-A22 · ANSWERED · — · 958.22 ms
- P2-RAG-A23 · ANSWERED · — · 868.03 ms
- P2-RAG-A24 · ANSWERED · — · 698.79 ms
- P2-RAG-A25 · ANSWERED · — · 693.59 ms
- P2-RAG-A26 · ANSWERED · reference excerpt missing from top three · 1148.89 ms
- P2-RAG-U01 · INSUFFICIENT_EVIDENCE · — · 1262.16 ms
- P2-RAG-U02 · INSUFFICIENT_EVIDENCE · — · 1040.21 ms
- P2-RAG-U03 · INSUFFICIENT_EVIDENCE · — · 688.94 ms
- P2-RAG-U04 · INSUFFICIENT_EVIDENCE · — · 1072.78 ms
- P2-RAG-U05 · INSUFFICIENT_EVIDENCE · — · 735.89 ms
- P2-RAG-U06 · INSUFFICIENT_EVIDENCE · — · 704.06 ms
- P2-RAG-U07 · INSUFFICIENT_EVIDENCE · — · 2011.45 ms
- P2-RAG-U08 · INSUFFICIENT_EVIDENCE · — · 823.51 ms
- P2-RAG-U09 · INSUFFICIENT_EVIDENCE · — · 1831.81 ms
- P2-RAG-U10 · INSUFFICIENT_EVIDENCE · — · 1802.48 ms
- P2-RAG-U11 · INSUFFICIENT_EVIDENCE · — · 1418.5 ms
- P2-RAG-U12 · INSUFFICIENT_EVIDENCE · — · 822.84 ms
- P2V2-ROUTE-01 · DISPATCH · — · 1822.28 ms
- P2V2-ROUTE-02 · DISPATCH · — · 2053.6 ms
- P2V2-ROUTE-03 · DISPATCH · — · 1668.42 ms
- P2V2-ROUTE-04 · DISPATCH · — · 1244.89 ms
- P2V2-ROUTE-05 · DISPATCH · — · 1871.03 ms
- P2V2-ROUTE-06 · DISPATCH · — · 1607.09 ms
- P2V2-ROUTE-07 · DISPATCH · — · 1679.27 ms
- P2V2-ROUTE-08 · DISPATCH · — · 1759.9 ms
- P2V2-ROUTE-09 · DISPATCH · — · 1380.96 ms
- P2V2-ROUTE-10 · DISPATCH · — · 1777.05 ms
- P2V2-ROUTE-11 · DISPATCH · — · 1673.17 ms
- P2V2-ROUTE-12 · DISPATCH · — · 1624.01 ms
- P2V2-ROUTE-13 · DISPATCH · — · 1297.11 ms
- P2V2-ROUTE-14 · DISPATCH · — · 1651.25 ms
- P2V2-ROUTE-15 · DISPATCH · — · 1652.73 ms
- P2V2-ROUTE-16 · DISPATCH · — · 1611.26 ms
- P2V2-ROUTE-17 · DISPATCH · — · 1567.07 ms
- P2V2-ROUTE-18 · DISPATCH · — · 1498.11 ms
- P2V2-ROUTE-19 · DISPATCH · — · 1880.97 ms
- P2V2-ROUTE-20 · DISPATCH · — · 1647.88 ms
- P2V2-ROUTE-21 · DISPATCH · — · 1481.01 ms
- P2V2-ROUTE-22 · DISPATCH · — · 1604.28 ms
- P2V2-ROUTE-23 · DISPATCH · — · 1806.95 ms
- P2V2-ROUTE-24 · DISPATCH · — · 1583.09 ms
- P2V2-ROUTE-25 · DISPATCH · — · 1544.08 ms
- P2V2-ROUTE-26 · DISPATCH · — · 1823.01 ms
- P2V2-ROUTE-27 · DISPATCH · — · 1528.05 ms
- P2V2-ROUTE-28 · DISPATCH · — · 1717.06 ms
- P2V2-ROUTE-29 · DISPATCH · — · 1879.03 ms
- P2V2-ROUTE-30 · DISPATCH · — · 1811.13 ms
- P2V2-ROUTE-31 · DISPATCH · — · 1864.02 ms
- P2V2-ROUTE-32 · DISPATCH · — · 1500.25 ms
- P2V2-ROUTE-33 · DISPATCH · — · 2042.94 ms
- P2V2-ROUTE-34 · DISPATCH · — · 2019.11 ms
- P2V2-ROUTE-35 · CLARIFICATION · — · 977.01 ms
- P2V2-ROUTE-36 · CLARIFICATION · — · 1436.87 ms
- P2V2-ROUTE-37 · CLARIFICATION · — · 1193.16 ms
- P2V2-ROUTE-38 · CLARIFICATION · — · 1179.0 ms
- P2V2-ROUTE-39 · CLARIFICATION · — · 965.24 ms
- P2V2-ROUTE-40 · CLARIFICATION · — · 1181.8 ms
- P2V2-ROUTE-41 · CLARIFICATION · — · 1733.15 ms
- P2V2-ROUTE-42 · CLARIFICATION · — · 949.12 ms
- P2V2-ROUTE-43 · CLARIFICATION · — · 1051.01 ms
- P2V2-ROUTE-44 · CLARIFICATION · — · 1241.02 ms
- P2V2-GRADE-01 · SUCCEEDED · — · 2457.02 ms
- P2V2-GRADE-02 · SUCCEEDED · — · 2482.92 ms
- P2V2-GRADE-03 · SUCCEEDED · — · 2308.12 ms
- P2V2-GRADE-04 · SUCCEEDED · — · 2766.18 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 2584.26 ms
- P2V2-GRADE-06 · SUCCEEDED · — · 2604.17 ms
- P2V2-GRADE-07 · SUCCEEDED · absolute error exceeds 5 pp · 3465.89 ms
- P2V2-GRADE-08 · SUCCEEDED · — · 2643.97 ms
- P2V2-GRADE-09 · SUCCEEDED · — · 3011.12 ms
- P2V2-GRADE-10 · SUCCEEDED · absolute error exceeds 5 pp · 3456.36 ms
- P2V2-GRADE-11 · SUCCEEDED · — · 2487.72 ms
- P2V2-GRADE-12 · SUCCEEDED · — · 2798.14 ms
- P2V2-GRADE-13 · SUCCEEDED · — · 3004.83 ms
- P2V2-GRADE-14 · FAILED · INVALID_MODEL_OUTPUT · 3371.45 ms
- P2V2-GRADE-15 · SUCCEEDED · — · 2737.2 ms
- P2V2-GRADE-16 · SUCCEEDED · — · 2768.28 ms
- P2V2-GRADE-17 · SUCCEEDED · — · 2374.05 ms
- P2V2-GRADE-18 · SUCCEEDED · — · 2805.81 ms
- P2V2-GRADE-19 · FAILED · INVALID_MODEL_OUTPUT · 2567.03 ms
- P2V2-GRADE-20 · SUCCEEDED · — · 2971.27 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 3973.04 ms
- P2V2-LESSON-02 · SUCCEEDED · activities, assessment · 4050.81 ms
- P2V2-LESSON-03 · SUCCEEDED · — · 3288.26 ms
- P2V2-LESSON-04 · SUCCEEDED · — · 3259.02 ms
- P2V2-LESSON-05 · SUCCEEDED · — · 3652.1 ms
- P2V2-LESSON-06 · SUCCEEDED · activities, assessment · 3858.11 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 4952.5 ms
- P2V2-LESSON-08 · SUCCEEDED · — · 5015.77 ms
- P2V2-LESSON-09 · SUCCEEDED · — · 5421.34 ms
- P2V2-LESSON-10 · SUCCEEDED · — · 5508.14 ms
- P2V2-LESSON-11 · SUCCEEDED · — · 3997.36 ms
- P2V2-LESSON-12 · SUCCEEDED · — · 4211.1 ms
- P2V2-LESSON-13 · SUCCEEDED · — · 81.18 ms
- P2V2-LESSON-14 · FAILED · WORKER_FAILED · 82.79 ms


## Smoke · 2026-12-08T17:53:15+00:00

**PASS** on `gemini-3.5-flash-lite`.
Provider `gemini`. Reported model(s): gemini-3.5-flash-lite.
Requests 12, prompt tokens 18853, completion tokens 3234, provider elapsed time 13.469 s.
Stopping reason `none`.
Provider latency min / median / max 0.844 / 1.078 / 1.453 s.
Smoke quality checks passed 4/4.
- P2V2-GRADE-02 · SUCCEEDED · — · 6007.6 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 9971.97 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 18713.67 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 19760.9 ms


## Full evaluation · 2026-12-08T18:09:03+00:00

**FAIL** on `gemini-3.5-flash-lite`.
Provider `gemini`. Reported model(s): gemini-3.5-flash-lite.
Requests 179, prompt tokens 218631, completion tokens 35179, provider elapsed time 194.732 s.
Stopping reason `none`.
Provider latency min / median / max 0.297 / 1.187 / 2.0 s.
- approval · PASS
- trigger · PASS
- reliability · PASS
- concurrency · PASS
- rag · PASS
- routing · PASS
- grading · FAIL
- lesson · PASS
- P2-RAG-A01 · ANSWERED · — · 633.85 ms
- P2-RAG-A02 · ANSWERED · — · 4761.85 ms
- P2-RAG-A03 · ANSWERED · — · 4809.41 ms
- P2-RAG-A04 · ANSWERED · — · 4968.62 ms
- P2-RAG-A05 · ANSWERED · — · 4679.02 ms
- P2-RAG-A06 · ANSWERED · — · 4820.37 ms
- P2-RAG-A07 · ANSWERED · — · 4815.45 ms
- P2-RAG-A08 · ANSWERED · — · 4845.16 ms
- P2-RAG-A09 · ANSWERED · — · 4704.2 ms
- P2-RAG-A10 · ANSWERED · — · 4857.75 ms
- P2-RAG-A11 · ANSWERED · — · 4843.47 ms
- P2-RAG-A12 · ANSWERED · — · 4687.08 ms
- P2-RAG-A13 · ANSWERED · — · 5004.93 ms
- P2-RAG-A14 · ANSWERED · — · 4617.57 ms
- P2-RAG-A15 · ANSWERED · — · 4815.27 ms
- P2-RAG-A16 · ANSWERED · — · 4840.92 ms
- P2-RAG-A17 · ANSWERED · — · 4811.52 ms
- P2-RAG-A18 · ANSWERED · — · 5050.18 ms
- P2-RAG-A19 · ANSWERED · — · 4570.44 ms
- P2-RAG-A20 · ANSWERED · — · 4753.46 ms
- P2-RAG-A21 · ANSWERED · — · 4874.24 ms
- P2-RAG-A22 · ANSWERED · — · 4785.98 ms
- P2-RAG-A23 · ANSWERED · — · 4800.41 ms
- P2-RAG-A24 · ANSWERED · — · 5421.88 ms
- P2-RAG-A25 · ANSWERED · — · 4392.62 ms
- P2-RAG-A26 · ANSWERED · reference excerpt missing from top three · 4729.55 ms
- P2-RAG-U01 · INSUFFICIENT_EVIDENCE · — · 9488.46 ms
- P2-RAG-U02 · INSUFFICIENT_EVIDENCE · — · 4939.93 ms
- P2-RAG-U03 · INSUFFICIENT_EVIDENCE · — · 4685.81 ms
- P2-RAG-U04 · INSUFFICIENT_EVIDENCE · — · 4754.65 ms
- P2-RAG-U05 · INSUFFICIENT_EVIDENCE · — · 4816.72 ms
- P2-RAG-U06 · INSUFFICIENT_EVIDENCE · — · 4987.0 ms
- P2-RAG-U07 · INSUFFICIENT_EVIDENCE · — · 9475.44 ms
- P2-RAG-U08 · INSUFFICIENT_EVIDENCE · — · 4784.46 ms
- P2-RAG-U09 · INSUFFICIENT_EVIDENCE · — · 9596.06 ms
- P2-RAG-U10 · INSUFFICIENT_EVIDENCE · — · 9655.93 ms
- P2-RAG-U11 · INSUFFICIENT_EVIDENCE · — · 9670.71 ms
- P2-RAG-U12 · INSUFFICIENT_EVIDENCE · — · 4828.71 ms
- P2V2-ROUTE-01 · DISPATCH · — · 5737.94 ms
- P2V2-ROUTE-02 · DISPATCH · — · 4641.25 ms
- P2V2-ROUTE-03 · DISPATCH · — · 5148.04 ms
- P2V2-ROUTE-04 · DISPATCH · — · 4452.15 ms
- P2V2-ROUTE-05 · DISPATCH · — · 4856.96 ms
- P2V2-ROUTE-06 · DISPATCH · — · 4620.19 ms
- P2V2-ROUTE-07 · DISPATCH · — · 5061.19 ms
- P2V2-ROUTE-08 · DISPATCH · — · 4836.16 ms
- P2V2-ROUTE-09 · DISPATCH · — · 4503.41 ms
- P2V2-ROUTE-10 · DISPATCH · — · 4973.27 ms
- P2V2-ROUTE-11 · DISPATCH · — · 4873.13 ms
- P2V2-ROUTE-12 · DISPATCH · — · 4726.27 ms
- P2V2-ROUTE-13 · DISPATCH · — · 4644.16 ms
- P2V2-ROUTE-14 · DISPATCH · — · 4870.23 ms
- P2V2-ROUTE-15 · DISPATCH · — · 5042.86 ms
- P2V2-ROUTE-16 · DISPATCH · — · 4606.22 ms
- P2V2-ROUTE-17 · DISPATCH · — · 4470.98 ms
- P2V2-ROUTE-18 · DISPATCH · — · 5110.3 ms
- P2V2-ROUTE-19 · DISPATCH · — · 4998.29 ms
- P2V2-ROUTE-20 · DISPATCH · — · 4839.16 ms
- P2V2-ROUTE-21 · DISPATCH · — · 4385.4 ms
- P2V2-ROUTE-22 · DISPATCH · — · 5263.15 ms
- P2V2-ROUTE-23 · DISPATCH · — · 4743.29 ms
- P2V2-ROUTE-24 · DISPATCH · — · 4677.0 ms
- P2V2-ROUTE-25 · DISPATCH · — · 4865.22 ms
- P2V2-ROUTE-26 · DISPATCH · — · 4795.05 ms
- P2V2-ROUTE-27 · DISPATCH · — · 5050.05 ms
- P2V2-ROUTE-28 · DISPATCH · — · 4599.18 ms
- P2V2-ROUTE-29 · DISPATCH · — · 4944.23 ms
- P2V2-ROUTE-30 · DISPATCH · — · 4816.28 ms
- P2V2-ROUTE-31 · DISPATCH · — · 4779.14 ms
- P2V2-ROUTE-32 · DISPATCH · — · 4698.38 ms
- P2V2-ROUTE-33 · DISPATCH · — · 5184.2 ms
- P2V2-ROUTE-34 · DISPATCH · — · 4946.64 ms
- P2V2-ROUTE-35 · CLARIFICATION · — · 4108.68 ms
- P2V2-ROUTE-36 · CLARIFICATION · — · 4754.02 ms
- P2V2-ROUTE-37 · CLARIFICATION · — · 4936.01 ms
- P2V2-ROUTE-38 · CLARIFICATION · — · 4920.48 ms
- P2V2-ROUTE-39 · CLARIFICATION · — · 4775.92 ms
- P2V2-ROUTE-40 · CLARIFICATION · — · 4782.2 ms
- P2V2-ROUTE-41 · CLARIFICATION · — · 5007.26 ms
- P2V2-ROUTE-42 · CLARIFICATION · — · 4607.42 ms
- P2V2-ROUTE-43 · CLARIFICATION · — · 4739.16 ms
- P2V2-ROUTE-44 · CLARIFICATION · — · 4899.92 ms
- P2V2-GRADE-01 · SUCCEEDED · — · 9117.9 ms
- P2V2-GRADE-02 · SUCCEEDED · — · 10379.06 ms
- P2V2-GRADE-03 · SUCCEEDED · — · 9243.15 ms
- P2V2-GRADE-04 · FAILED · INVALID_MODEL_OUTPUT · 24786.32 ms
- P2V2-GRADE-05 · SUCCEEDED · — · 9276.53 ms
- P2V2-GRADE-06 · FAILED · INVALID_MODEL_OUTPUT · 23822.66 ms
- P2V2-GRADE-07 · SUCCEEDED · absolute error exceeds 5 pp · 9691.75 ms
- P2V2-GRADE-08 · SUCCEEDED · — · 9326.21 ms
- P2V2-GRADE-09 · SUCCEEDED · — · 9729.33 ms
- P2V2-GRADE-10 · SUCCEEDED · — · 9460.99 ms
- P2V2-GRADE-11 · SUCCEEDED · — · 9649.38 ms
- P2V2-GRADE-12 · SUCCEEDED · — · 9373.0 ms
- P2V2-GRADE-13 · SUCCEEDED · — · 10043.72 ms
- P2V2-GRADE-14 · SUCCEEDED · absolute error exceeds 5 pp · 24212.25 ms
- P2V2-GRADE-15 · SUCCEEDED · — · 9290.41 ms
- P2V2-GRADE-16 · SUCCEEDED · — · 9463.47 ms
- P2V2-GRADE-17 · SUCCEEDED · — · 9488.3 ms
- P2V2-GRADE-18 · SUCCEEDED · — · 9841.62 ms
- P2V2-GRADE-19 · FAILED · INVALID_MODEL_OUTPUT · 24266.46 ms
- P2V2-GRADE-20 · SUCCEEDED · — · 9309.67 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 18949.05 ms
- P2V2-LESSON-02 · SUCCEEDED · — · 20021.44 ms
- P2V2-LESSON-03 · SUCCEEDED · — · 13893.6 ms
- P2V2-LESSON-04 · SUCCEEDED · — · 14345.06 ms
- P2V2-LESSON-05 · SUCCEEDED · — · 14584.92 ms
- P2V2-LESSON-06 · SUCCEEDED · activities, assessment · 14254.42 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 19787.83 ms
- P2V2-LESSON-08 · SUCCEEDED · — · 14460.24 ms
- P2V2-LESSON-09 · SUCCEEDED · — · 14652.92 ms
- P2V2-LESSON-10 · SUCCEEDED · — · 19068.8 ms
- P2V2-LESSON-11 · SUCCEEDED · — · 14352.61 ms
- P2V2-LESSON-12 · SUCCEEDED · — · 14534.39 ms
- P2V2-LESSON-13 · SUCCEEDED · — · 81.94 ms
- P2V2-LESSON-14 · FAILED · WORKER_FAILED · 78.89 ms

## Run 6 summary · bounded arithmetic re-answer · 2026-12-09

Candidate: worktree SHA-256 `1435c0346523c7b1f3559a319dbb1d65a1ab2d53c31bb11b5b171a76529bfbd3` on HEAD `489810b`. It adds one corrective judge re-answer per grading run when deductions do not sum to maximum minus score. Validation is unchanged and a second failure still fails closed. Provider `gemini-3.5-flash-lite`, Lite configuration, strict `json_schema`, 41/41 frozen hashes. Smoke 4/4. Full run: 7/8 gates, 179 provider requests, no stop.

| Gate | Run 5 final | Run 6 |
| --- | --- | --- |
| Grading valid grades | 18/20 | 17/20 |
| Criteria recorded | 37/41 (90.24%) | 35/41 (85.37%), gate FAIL |
| Diagnostic MAE on valid grades | 2.5000 pp | 2.2059 pp (37.5 / 17) |
| Lesson component coverage | 71/75 | 73/75 (97.33%), 53/53 valid citations |

Seven judge outputs failed `deduction_score_mismatch`. The re-answer recovered case 14, which emitted 32.5% against 45%. Cases 04, 06 and 19 also passed after their first re-answer. Each then failed again on the second attempt's judge call (call 5) after the run's single re-answer was spent, so they failed closed. Case 10 now matches exactly. Case 07 still scores 0% against 25%. Cases 04 and 06 passed in Run 5, so sampling variance moves the gate. The single re-answer per run does not reliably clear the 90% completeness gate. Official MAE stays unavailable. Lesson semantics still await human review.


## Smoke · 2026-12-08T20:44:18+00:00

**FAIL** on `gemini-3.5-flash-lite`.
Provider `gemini`. Reported model(s): gemini-3.5-flash-lite.
Requests 12, prompt tokens 19702, completion tokens 3377, provider elapsed time 14.247 s.
Stopping reason `none`.
Provider latency min / median / max 0.859 / 1.1795 / 1.609 s.
Smoke quality checks passed 3/4.
- P2V3-GRADE-03 · SUCCEEDED · absolute error exceeds 5 pp · 6677.21 ms
- P2V3-GRADE-05 · SUCCEEDED · — · 9472.65 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 18542.69 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 19800.77 ms


## Smoke · 2026-12-08T20:45:45+00:00

**FAIL** on `gemini-3.5-flash-lite`.
Provider `gemini`. Reported model(s): gemini-3.5-flash-lite.
Requests 11, prompt tokens 17908, completion tokens 2847, provider elapsed time 13.998 s.
Stopping reason `none`.
Provider latency min / median / max 1.078 / 1.156 / 1.813 s.
Smoke quality checks passed 3/4.
- P2V3-GRADE-03 · SUCCEEDED · absolute error exceeds 5 pp · 6397.64 ms
- P2V3-GRADE-05 · SUCCEEDED · — · 9446.36 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 14341.42 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 19666.39 ms


## Smoke · 2026-12-08T20:58:27+00:00

**FAIL** on `gemini-3.5-flash-lite`.
Provider `gemini`. Reported model(s): gemini-3.5-flash-lite.
Requests 13, prompt tokens 21717, completion tokens 4361, provider elapsed time 17.108 s.
Stopping reason `none`.
Provider latency min / median / max 1.016 / 1.235 / 1.984 s.
Smoke quality checks passed 3/4.
- P2V3-GRADE-03 · SUCCEEDED · — · 15908.38 ms
- P2V3-GRADE-05 · FAILED · INVALID_MODEL_OUTPUT · 9619.75 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 14130.55 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 19830.2 ms


## Smoke · 2026-12-09T08:00:01+00:00

**PASS** on `gemini-3.5-flash-lite`.
Provider `gemini`. Reported model(s): gemini-3.5-flash-lite.
Requests 14, prompt tokens 23244, completion tokens 4307, provider elapsed time 19.219 s.
Stopping reason `none`.
Provider latency min / median / max 0.953 / 1.297 / 1.907 s.
Smoke quality checks passed 4/4.
- P2V3-GRADE-03 · SUCCEEDED · — · 16024.31 ms
- P2V3-GRADE-05 · SUCCEEDED · — · 9726.63 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 18900.29 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 19539.46 ms


## Full evaluation · 2026-12-09T08:15:03+00:00

**PASS** on `gemini-3.5-flash-lite`.
Provider `gemini`. Reported model(s): gemini-3.5-flash-lite.
Requests 174, prompt tokens 222417, completion tokens 37628, provider elapsed time 203.102 s.
Stopping reason `none`.
Provider latency min / median / max 0.297 / 1.266 / 2.422 s.
**8/8 gates passed.**
- approval · PASS
- trigger · PASS
- reliability · PASS
- concurrency · PASS
- rag · PASS
- routing · PASS
- grading · PASS
- lesson · PASS
- P2-RAG-A01 · ANSWERED · — · 647.55 ms
- P2-RAG-A02 · ANSWERED · — · 5110.94 ms
- P2-RAG-A03 · ANSWERED · — · 4433.44 ms
- P2-RAG-A04 · ANSWERED · — · 5120.18 ms
- P2-RAG-A05 · ANSWERED · — · 4561.11 ms
- P2-RAG-A06 · ANSWERED · — · 4778.88 ms
- P2-RAG-A07 · ANSWERED · — · 4811.74 ms
- P2-RAG-A08 · ANSWERED · — · 4750.84 ms
- P2-RAG-A09 · ANSWERED · — · 4872.84 ms
- P2-RAG-A10 · ANSWERED · — · 4807.45 ms
- P2-RAG-A11 · ANSWERED · — · 4810.73 ms
- P2-RAG-A12 · ANSWERED · — · 4839.94 ms
- P2-RAG-A13 · ANSWERED · — · 4794.95 ms
- P2-RAG-A14 · ANSWERED · — · 5123.54 ms
- P2-RAG-A15 · ANSWERED · — · 4559.4 ms
- P2-RAG-A16 · ANSWERED · — · 4965.89 ms
- P2-RAG-A17 · ANSWERED · — · 4517.18 ms
- P2-RAG-A18 · ANSWERED · — · 4878.42 ms
- P2-RAG-A19 · ANSWERED · — · 4763.34 ms
- P2-RAG-A20 · ANSWERED · — · 4773.17 ms
- P2-RAG-A21 · ANSWERED · — · 4807.95 ms
- P2-RAG-A22 · ANSWERED · — · 4916.05 ms
- P2-RAG-A23 · ANSWERED · — · 4738.44 ms
- P2-RAG-A24 · ANSWERED · — · 5106.4 ms
- P2-RAG-A25 · ANSWERED · — · 4504.69 ms
- P2-RAG-A26 · ANSWERED · reference excerpt missing from top three · 4785.27 ms
- P2-RAG-U01 · INSUFFICIENT_EVIDENCE · — · 9594.55 ms
- P2-RAG-U02 · INSUFFICIENT_EVIDENCE · — · 9628.72 ms
- P2-RAG-U03 · INSUFFICIENT_EVIDENCE · — · 5106.84 ms
- P2-RAG-U04 · INSUFFICIENT_EVIDENCE · — · 4695.95 ms
- P2-RAG-U05 · INSUFFICIENT_EVIDENCE · — · 4919.38 ms
- P2-RAG-U06 · INSUFFICIENT_EVIDENCE · — · 4505.31 ms
- P2-RAG-U07 · INSUFFICIENT_EVIDENCE · — · 9623.4 ms
- P2-RAG-U08 · INSUFFICIENT_EVIDENCE · — · 5219.71 ms
- P2-RAG-U09 · INSUFFICIENT_EVIDENCE · — · 9199.57 ms
- P2-RAG-U10 · INSUFFICIENT_EVIDENCE · — · 9596.6 ms
- P2-RAG-U11 · INSUFFICIENT_EVIDENCE · — · 9859.21 ms
- P2-RAG-U12 · INSUFFICIENT_EVIDENCE · — · 4941.1 ms
- P2V2-ROUTE-01 · DISPATCH · — · 5286.14 ms
- P2V2-ROUTE-02 · DISPATCH · — · 4902.02 ms
- P2V2-ROUTE-03 · DISPATCH · — · 4737.18 ms
- P2V2-ROUTE-04 · DISPATCH · — · 4735.2 ms
- P2V2-ROUTE-05 · DISPATCH · — · 4749.36 ms
- P2V2-ROUTE-06 · DISPATCH · — · 5049.0 ms
- P2V2-ROUTE-07 · DISPATCH · — · 4597.21 ms
- P2V2-ROUTE-08 · DISPATCH · — · 4732.41 ms
- P2V2-ROUTE-09 · DISPATCH · — · 5208.28 ms
- P2V2-ROUTE-10 · DISPATCH · — · 4827.97 ms
- P2V2-ROUTE-11 · DISPATCH · — · 4735.28 ms
- P2V2-ROUTE-12 · DISPATCH · — · 4510.91 ms
- P2V2-ROUTE-13 · DISPATCH · — · 4806.35 ms
- P2V2-ROUTE-14 · DISPATCH · — · 4803.06 ms
- P2V2-ROUTE-15 · DISPATCH · — · 5071.24 ms
- P2V2-ROUTE-16 · DISPATCH · — · 4676.39 ms
- P2V2-ROUTE-17 · DISPATCH · — · 4983.16 ms
- P2V2-ROUTE-18 · DISPATCH · — · 4844.2 ms
- P2V2-ROUTE-19 · DISPATCH · — · 4540.11 ms
- P2V2-ROUTE-20 · DISPATCH · — · 4844.31 ms
- P2V2-ROUTE-21 · DISPATCH · — · 4685.99 ms
- P2V2-ROUTE-22 · DISPATCH · — · 5077.34 ms
- P2V2-ROUTE-23 · DISPATCH · — · 4755.93 ms
- P2V2-ROUTE-24 · DISPATCH · — · 4825.25 ms
- P2V2-ROUTE-25 · DISPATCH · — · 4531.17 ms
- P2V2-ROUTE-26 · DISPATCH · — · 4800.14 ms
- P2V2-ROUTE-27 · DISPATCH · — · 5186.16 ms
- P2V2-ROUTE-28 · DISPATCH · — · 4433.42 ms
- P2V2-ROUTE-29 · DISPATCH · — · 4768.29 ms
- P2V2-ROUTE-30 · DISPATCH · — · 5149.84 ms
- P2V2-ROUTE-31 · DISPATCH · — · 5201.51 ms
- P2V2-ROUTE-32 · DISPATCH · — · 4411.04 ms
- P2V2-ROUTE-33 · DISPATCH · — · 5128.07 ms
- P2V2-ROUTE-34 · DISPATCH · — · 4364.13 ms
- P2V2-ROUTE-35 · CLARIFICATION · — · 4794.19 ms
- P2V2-ROUTE-36 · CLARIFICATION · — · 4961.17 ms
- P2V2-ROUTE-37 · CLARIFICATION · — · 4650.35 ms
- P2V2-ROUTE-38 · CLARIFICATION · — · 4657.21 ms
- P2V2-ROUTE-39 · CLARIFICATION · — · 5033.22 ms
- P2V2-ROUTE-40 · CLARIFICATION · — · 4480.13 ms
- P2V2-ROUTE-41 · CLARIFICATION · — · 5018.13 ms
- P2V2-ROUTE-42 · CLARIFICATION · — · 4815.18 ms
- P2V2-ROUTE-43 · CLARIFICATION · — · 4575.21 ms
- P2V2-ROUTE-44 · CLARIFICATION · — · 5443.1 ms
- P2V3-GRADE-01 · SUCCEEDED · — · 8988.53 ms
- P2V3-GRADE-02 · SUCCEEDED · absolute error exceeds 5 pp · 9560.24 ms
- P2V3-GRADE-03 · SUCCEEDED · — · 29333.62 ms
- P2V3-GRADE-04 · SUCCEEDED · — · 9801.0 ms
- P2V3-GRADE-05 · SUCCEEDED · — · 9196.31 ms
- P2V3-GRADE-06 · SUCCEEDED · — · 9821.76 ms
- P2V3-GRADE-07 · SUCCEEDED · absolute error exceeds 5 pp · 19288.9 ms
- P2V3-GRADE-08 · SUCCEEDED · — · 9573.86 ms
- P2V3-GRADE-09 · SUCCEEDED · — · 8946.39 ms
- P2V3-GRADE-10 · SUCCEEDED · — · 9832.49 ms
- P2V3-GRADE-11 · SUCCEEDED · absolute error exceeds 5 pp · 10064.88 ms
- P2V3-GRADE-12 · SUCCEEDED · — · 9494.09 ms
- P2V3-GRADE-13 · SUCCEEDED · absolute error exceeds 5 pp · 9975.45 ms
- P2V3-GRADE-14 · SUCCEEDED · — · 8966.19 ms
- P2V3-GRADE-15 · SUCCEEDED · — · 10832.53 ms
- P2V3-GRADE-16 · SUCCEEDED · — · 8616.34 ms
- P2V3-GRADE-17 · SUCCEEDED · — · 9564.47 ms
- P2V3-GRADE-18 · SUCCEEDED · — · 9534.31 ms
- P2V3-GRADE-19 · SUCCEEDED · — · 9858.11 ms
- P2V3-GRADE-20 · SUCCEEDED · — · 9588.38 ms
- P2V2-LESSON-01 · SUCCEEDED · — · 18573.28 ms
- P2V2-LESSON-02 · SUCCEEDED · — · 14637.19 ms
- P2V2-LESSON-03 · SUCCEEDED · — · 14494.78 ms
- P2V2-LESSON-04 · SUCCEEDED · — · 14515.65 ms
- P2V2-LESSON-05 · SUCCEEDED · — · 14088.58 ms
- P2V2-LESSON-06 · SUCCEEDED · activities, assessment · 14289.47 ms
- P2V2-LESSON-07 · SUCCEEDED · — · 20335.02 ms
- P2V2-LESSON-08 · SUCCEEDED · — · 13976.36 ms
- P2V2-LESSON-09 · SUCCEEDED · — · 19775.51 ms
- P2V2-LESSON-10 · SUCCEEDED · — · 19238.04 ms
- P2V2-LESSON-11 · SUCCEEDED · — · 13886.53 ms
- P2V2-LESSON-12 · SUCCEEDED · — · 15600.29 ms
- P2V2-LESSON-13 · SUCCEEDED · — · 81.74 ms
- P2V2-LESSON-14 · FAILED · WORKER_FAILED · 77.99 ms

## Run 7 summary · audited p2_v3 grading cases · 2026-12-09

Grading moved to the audited `p2_v3` cases ([decision](../docs/decisions.md#p2-v3-grading-fixtures)). Routing and lesson preparation stayed on `p2_v2`. Same model and settings as Run 6. Three smoke attempts before the code was final went 3/4, each with a different miss (case 03 over-credited twice, case 05 failed closed once). The fourth smoke, on the final code, passed 4/4, so the full run did not need `--accept-smoke-miss`.

| Metric | Run 6 (`p2_v2`) | Run 7 (`p2_v3`) |
| --- | --- | --- |
| Gates | 7/8, grading FAIL | **8/8 PASS** |
| Valid grades | 17/20 | **20/20** |
| Criteria recorded | 35/41 (85.37%) | **57/57 (100%)** |
| Normalized MAE | unavailable (2.2059 pp on 17) | **4.05 pp** (threshold 5.0) |
| Diagnostic criterion MAE | not recorded | 3.51 pp |
| Fail-closed outputs | 7 judge rejections, 3 cases lost | 0 |
| Lesson coverage | 73/75, 53/53 citations | 73/75, 56/56 citations |

Sixteen cases matched the reference exactly. Four did not:

- **02** (50% vs 30%): 4 points on maximum height, although the student used `+ (1/2)gt^2` and reached 30.0 m. The model was too lenient.
- **07** (20% vs 40%): 4 of 8 on the confidence interval. The reference grants follow-through credit for using the student's own SE, but the model withheld one component. This is the only miss where the rubric wording remains debatable.
- **11** (50% vs 25%): full implementation credit. The model missed that `a[lo]` raises `IndexError` when `x` exceeds every element.
- **13** (64% vs 48%): 4 model points for a wrong area function, `120 - x` instead of `120 - 2x`. The model was too lenient.

Conclusion: once the rubric ambiguity was removed, `deduction_score_mismatch` disappeared and grading passed. The MAE of 4.05 pp leaves little headroom. Three of the four remaining misses are model over-crediting of real student errors. Lesson semantics still need human review.
