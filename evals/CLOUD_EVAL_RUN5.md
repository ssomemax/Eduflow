# P2 Gemini evaluation · Run 5

**INCOMPLETE** · 4/4 offline engineering gates passed. The Google AI Studio project exhausted its prepaid credits before the cloud quality gates could start.

| Run setting | Value |
| --- | --- |
| Verification date | 2026-12-05, Singapore time |
| Base commit | `70ab68f0c7b0b794bae75fa665a90ea462a34741` |
| Offline candidate SHA-256 | `810bfafe661364b5501a5294d368e80e05bc68932dd30f88603dd60485b4ef4c` |
| Model selected for DEV | `gemini-3.8-flash` |
| Cloud transport | Google Gemini API [OpenAI compatibility endpoint](https://ai.google.dev/gemini-api/docs/openai) |

The model metadata request succeeded. Four synthetic DEV generation requests for routing, a QA tool round trip, grading and lesson preparation each returned HTTP 402. A follow-up diagnostic identified depleted prepayment credits (`RESOURCE_EXHAUSTED`). Zero DEV cases produced usable model output, and zero of the 116 frozen live cases ran. The evaluation runner now stops further requests on the first HTTP 402.

## Acceptance gates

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
