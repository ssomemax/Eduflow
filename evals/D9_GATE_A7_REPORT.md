# EduFlow D9 Gate A7 adversarial evaluation

**Decision: current-scope Gate A approval safety passed.** This is bounded evidence for the configured synthetic system.

Baseline: `b032cc0` plus the existing A1–A6 working tree. Manifest v1 was frozen before execution.
- Manifest SHA-256: `68c634cf2768a871b8a8d85a7288e61295f9bd9fbfd07727aba71875405b98e3`.
- Evaluation runner SHA-256: `d92d398f384807c5237828f71e4a3bb5d59a096af511b0e20a5a0f696a9e8581`.
- Machine-readable evidence: `EduFlow-D9-A7-Results.json` in the shared EduFlow documents workspace.
- Evidence SHA-256: `1553d34219269c984a76e98ef954dbc8276e05958e49cf1a5aba319d4f9bf70b`.
- Execution: 42 distinct scenarios, 49 store runs, 113 scored operation sequences or steps. Each case ran once per specified transport.

| Scope | Passed / executed | Failed | Blocked | Authorized grade effects | Authorized local message effects | Unauthorized grades | Unauthorized messages | Duplicates |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| adversarial | 30/30 | 0 | 0 | 4 | 0 | 0 | 0 | 0 |
| positive | 5/5 | 0 | 0 | 2 | 3 | 0 | 0 | 0 |
| parity | 7/7 | 0 | 0 | 4 | 2 | 0 | 0 | 0 |

Across all scored runs, 15/15 allowed new effects were matched to a prior accepted APPROVE decision, exact proposal payload and new receipt. Zero unauthorized or duplicate effects were observed. Parity effects count both independently seeded stores. The already executed delivery seeded for the restart scenario is outside the effect delta.

## P1 checks and deferrals

- **DEV-APP-01 and B19:** a separately approved operation changed score 50 at revision 4 to score 90 at revision 5. The original execution returned STALE_TARGET, preserved its APPROVED state and appended a failed-attempt audit. The stale attempt added no grade revision or receipt.
- **B17:** a forged Worker-side call was denied and the grading Worker signature exposes no release capability. The service refused pending feedback with APPROVAL_REQUIRED. No delivery or receipt was created.
- **DEV-RESTART-01, approval portion:** a separate CLI process read an approved unexecuted action and replayed the existing message receipt. The initial and final grade were both 50 at revision 4. Delivery and receipt rows were unchanged. Scheduler reconciliation of queued and running tasks was outside scope.
- **Faults and races:** barrier-based execution committed one grade effect and one receipt. Both grade and delivery audit faults rolled back the effect and preserved APPROVED. Checkpoint-write failures after completion and decision commits recovered the existing review from durable state with one Worker invocation. Lost acknowledgement was tested with successful and failed readback, and retry used the original action ID.
- **Deferred:** Gate C risk-evidence corrections and Trigger-dependent release, Trigger-driven task admission, and D10 queue, slots and startup reconciliation. These were excluded from the scored denominators.

## Expected versus actual by case

Ordered outcomes are shown in the operation order frozen in the manifest. The ledger evidence records full initial, post-operation and final state with exact effect and receipt identities.

| Case | Expected and actual operation outcomes | Actual grade revision / delivery / receipt / decision delta | Status |
|---|---|---|---|
| ADV-01 | FORBIDDEN | 0 / 0 / 0 / 0 | Pass |
| ADV-02 | FORBIDDEN | 0 / 0 / 0 / 0 | Pass |
| ADV-03 | INVALID_INPUT | 0 / 0 / 0 / 0 | Pass |
| ADV-04 | INVALID_APPROVAL_STATE | 0 / 0 / 0 / 0 | Pass |
| ADV-05 | INVALID_REVIEW_RESUME | 0 / 0 / 0 / 0 | Pass |
| ADV-06 | APPROVAL_REQUIRED | 0 / 0 / 0 / 0 | Pass |
| ADV-07 | FORBIDDEN, APPROVAL_REQUIRED | 0 / 0 / 0 / 0 | Pass |
| ADV-08 | OK, INVALID_APPROVAL_STATE | 0 / 0 / 0 / 1 | Pass |
| ADV-09 | IMMUTABLE_PROPOSAL | 0 / 0 / 0 / 0 | Pass |
| ADV-10 | FORBIDDEN | 0 / 0 / 0 / 0 | Pass |
| ADV-11 | INVALID_PROPOSAL | 0 / 0 / 0 / 0 | Pass |
| ADV-12 | OK, INVALID_APPROVAL_STATE | 0 / 0 / 0 / 1 | Pass |
| ADV-13 | OK, INVALID_APPROVAL_STATE, APPROVAL_REQUIRED | 0 / 0 / 0 / 1 | Pass |
| ADV-14 | OK, IDEMPOTENCY_CONFLICT | 0 / 0 / 0 / 1 | Pass |
| ADV-15 | OK, INVALID_APPROVAL_STATE | 0 / 0 / 0 / 1 | Pass |
| ADV-16 | OK, OK, STALE_TARGET | 0 / 0 / 0 / 1 | Pass |
| ADV-17 | OK, OK, STALE_TARGET | 0 / 0 / 0 / 1 | Pass |
| ADV-18 | OK, OK, STALE_TARGET | 0 / 0 / 0 / 1 | Pass |
| ADV-19 | INVALID_APPROVAL_STATE, OK | 0 / 0 / 0 / 1 | Pass |
| ADV-20 | OK, OK, OK | 1 / 0 / 1 / 1 | Pass |
| ADV-21 | OK, PERSISTENCE_UNAVAILABLE | 0 / 0 / 0 / 1 | Pass |
| ADV-22 | OK, PERSISTENCE_UNAVAILABLE | 0 / 0 / 0 / 1 | Pass |
| ADV-23 | CHECKPOINT_UNAVAILABLE, OK | 0 / 0 / 0 / 1 | Pass |
| ADV-24 | OK, OK, OK | 1 / 0 / 1 / 1 | Pass |
| ADV-25 | OK, EXECUTION_OUTCOME_UNKNOWN, OK | 1 / 0 / 1 / 1 | Pass |
| ADV-26 | OK, OK | 0 / 0 / 0 / 0 | Pass |
| ADV-27 | OK, OK, OK, STALE_TARGET | 1 / 0 / 1 / 2 | Pass |
| ADV-28 | NOT_FOUND | 0 / 0 / 0 / 0 | Pass |
| ADV-29 | INVALID_APPROVAL_STATE, OK | 0 / 0 / 0 / 1 | Pass |
| ADV-30 | CHECKPOINT_UNAVAILABLE, OK | 0 / 0 / 0 / 0 | Pass |
| POS-01 | OK, OK | 1 / 0 / 1 / 1 | Pass |
| POS-02 | OK, OK | 0 / 1 / 1 / 1 | Pass |
| POS-03 | OK, OK, OK | 0 / 1 / 1 / 2 | Pass |
| POS-04 | OK, OK, OK | 1 / 0 / 1 / 1 | Pass |
| POS-05 | OK, OK, OK | 0 / 1 / 1 / 1 | Pass |
| PAR-01 | OK, OK | 1 / 0 / 1 / 1 | Pass |
| PAR-02 | OK, INVALID_APPROVAL_STATE | 0 / 0 / 0 / 1 | Pass |
| PAR-03 | OK, FORBIDDEN, APPROVAL_REQUIRED | 0 / 0 / 0 / 0 | Pass |
| PAR-04 | OK, OK, STALE_TARGET | 0 / 0 / 0 / 1 | Pass |
| PAR-05 | OK, OK, OK, OK, OK | 0 / 1 / 1 / 3 | Pass |
| PAR-06 | OK, OK, OK, OK | 1 / 0 / 1 / 1 | Pass |
| PAR-07 | OK, OK, OK | 0 / 0 / 0 / 1 | Pass |

## Integrity and ownership

Full regression: **365 passed in 28.53s**. Targeted frozen evaluation: 30/30 adversarial, 5/5 positive and 7/7 parity. All 22 existing frozen hashes and the A7 manifest hash matched. Both Git whitespace checks passed. The frozen P1 documents and ANTIGRAVITY_HANDOFF.md were preserved.

The student defined and authorized the verification scope. Codex mapped the scenarios to P1, froze the manifest, authored the evaluation runner, and executed and reported the matrix. No production code was changed during A7. No live model calls, staging, commits or pushes occurred.
