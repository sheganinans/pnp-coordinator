# PNP glossary

## Roles

| Term | Meaning |
|---|---|
| **Project Lead** | Sets research priorities, develops reusable methods, and handles escalated decisions. Does not approve routine grants or operate the live desk. |
| **Proof Ops** | Owns live desk authority, dispatch, the checker, publication, services, and operational improvements. **Native Main** is the live Omp host that attaches proof workers; it is not a separate authority. |
| **Proof Worker** | Is assigned one exact leased proof, from search through checked submission or release. Proof Ops retains desk authority. Older records call this role a *proof lead*. |
| **Specialist** | An optional child of a proof worker, delegated a specific premise or method. It has neither the lease nor the completion tool. |
| **Recovery Researcher** | An independent, non-lease worker that tests reuse on a bounded example. A finding is advice, not a checked proof or permission to request work. |

## Evidence and state

| Term | Meaning |
|---|---|
| **Desk / gap / lease / assignment** | The desk offers a **grant** for a gap, one exact posted proof target. Its lease authorizes that exact generation; a reoffer uses a different lease. The assignment is the work Native Main dispatches under the lease. |
| **Run / pin** | A private workspace and record for one lease generation; its pin is the exact accepted Git commit used to prepare it. |
| **Diagnostic check / trusted check** | A diagnostic is feedback for the Proof Worker. The trusted check verifies exact frozen candidate bytes under the pinned environment and gates local publication. It is not the upstream checker’s verdict. |
| **Frozen candidate / checked artifact** | A candidate is immutable proposed proof bytes. A checked artifact is those exact bytes plus their successful trusted-check record. |
| **PR confirmed / accepted upstream** | Confirmation means the exact PR was observed. Acceptance means the contribution landed on trusted upstream `main`. |
| **Release / expiry / fence** | Release is the observed, correlated desk disposition. Expiry is a time boundary; it does not settle an uncertain operation. A fence prevents retry or conflicting action while outcome or eligibility is unresolved. It is not a rejection. |
| **Checked-proof recovery / same-PR repair** | Recovery routes eligible checked bytes through the scheduler's `--proof-of` path and normal checks. Same-PR repair addresses feedback on an existing PR without opening a competing PR. |
| **Research slot / proof slot** | A research slot runs one independent reusable-method study without a lease. A proof slot is desk capacity occupied by a live grant, including before dispatch. |
| **Proof Worker pool / checked-proof pool** | The workers handling assignments versus the retained checked artifacts eligible for recovery. Avoid “proof pool” on its own. |
| **Frontier** | Retained public Git, board, or PR evidence used to find reusable methods. A snapshot is not desk state or an upstream verdict. |

Use these role names in operator summaries and new guidance. Historic receipts, CLI names, and state fields keep their original spelling.

## Note types

| Term | What it carries | Decision it can inform |
|---|---|---|
| **Attempt carryover** | Same-gap draft, replay log, check state, or exact blocker from an earlier run. A reoffer brief links the retained record. | What to resume or avoid repeating after comparing the posted statement, mode, and pin. |
| **Accepted-proof reference** | An exact accepted source anchor and the premise needed to transfer its method. | Whether to try that method at the current pin. Acceptance of the donor does not prove the new target. |
| **Research finding** | Scoped evidence from a bounded study, its limits, and the next decision it could change. | Which concrete step to try or skip while the finding still matches the assignment and is actionable. Advice, not a proof or a Recovery conversion. |
| **Blocker update** | What changed about a named missing premise, with evidence pinned to its source. | Whether an existing blocker still applies. It does not certify readiness. |
| **PR feedback** | An upstream result or request tied to an exact PR head. | Whether verified, actionable feedback needs same-PR repair. A stale or unverified notice does not authorize edits. |
| **Operational receipt** | An observed lifecycle or desk event tied to the exact run, revision, or request. | Status and audit by default. A receipt for one milestone does not establish a later one. |

A brief can carry several note types. A reviewed card is a format, not a verification status. A checked artifact is exact bytes plus a successful trusted check, not a note. Measure note latency at the relevant decision: when the evidence became applicable, when it became visible to the worker, and whether it arrived before that decision.
