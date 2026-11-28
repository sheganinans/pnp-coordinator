# PNP glossary

## Roles

| Term | Meaning |
|---|---|
| **Project Lead** | Sets research priorities, develops reusable methods, and handles escalated decisions. Does not approve routine grants or operate the live desk. |
| **Proof Ops** | Owns live desk authority, dispatch, the checker, publication, services, and operational improvements. **Native Main** is the live Omp host that attaches proof workers; it is not a separate authority. |
| **Proof Worker** | Is assigned one exact leased proof, from search through checked submission or release. Proof Ops retains desk authority. Older records call this role a *proof lead*. |
| **Specialist** | An optional child of a proof worker, delegated a specific premise or method. It has neither the lease nor the completion tool. |
| **Recovery Researcher** | Runs a bounded independent Recovery study without a lease. A finding is advice, not a checked proof or permission to request work. |

## Frontier and Recovery

| Term | Meaning |
|---|---|
| **Frontier index** | Retained accepted Git and other public evidence, and the lookup over it. A snapshot is not desk state or an upstream verdict. |
| **Frontier review** | Analysis of indexed evidence. Not a Recovery study, a slot, or a dispatch prerequisite. |
| **Recovery service** | The runtime that admits independent studies and makes eligible checked artifacts available for checked-proof recovery. It does not own the desk or publish PRs. |
| **Recovery study / study slot / study nomination** | A bounded independent experiment; capacity to run one such experiment; an expiring request for priority on an eligible next start. None is a lease. A nomination does not reserve a slot or prove a session started. |
| **Checked-proof recovery / checked-proof pool** | The `--proof-of` route for eligible previously checked bytes, followed by a new trusted check under a matching grant; the pool retains the eligible artifacts, not workers or studies. |
| **Lead experiment** | Offline Project Lead work on a reusable method, outside the Recovery service and the ordinary lease workflow. |
| **Same-PR repair** | Work on verified feedback for an existing PR without opening a competing PR. Separate from checked-proof recovery. |

Research is an activity, not a third service. Report a study's state and result separately from proof publication, upstream checker acceptance, and merge.

## Evidence and state

| Term | Meaning |
|---|---|
| **Desk / gap / lease / assignment** | The desk offers a **grant** for a gap, one exact posted proof target. Its lease authorizes that exact generation; a reoffer uses a different lease. The assignment is the work Native Main dispatches under the lease. |
| **Run / pin** | A private workspace and record for one lease generation; its pin is the exact accepted Git commit used to prepare it. |
| **Diagnostic check / trusted check** | A diagnostic is feedback for the Proof Worker. The trusted check verifies exact frozen candidate bytes under the pinned environment and gates local publication. It is not the upstream checker’s verdict. |
| **Frozen candidate / checked artifact** | A candidate is immutable proposed proof bytes. A checked artifact is those exact bytes plus their successful trusted-check record. |
| **PR confirmed / upstream checker accepted / merged upstream** | The exact PR was observed; the upstream checker passed its exact head; the contribution landed on trusted upstream `main`. Each is a separate milestone. In accepted-source contexts, *accepted upstream* means landed on trusted `main`. |
| **Expiry / fence** | Expiry is a time boundary; it does not settle an uncertain operation. A fence prevents retry or conflicting action while outcome or eligibility is unresolved. It is not a rejection. |
| **Proof slot / Proof Worker pool** | A proof slot is desk capacity occupied by a live grant, including before dispatch. The Proof Worker pool is the workers handling assignments. Neither is the checked-proof pool. |

Use these names in operator summaries and new guidance. Historical receipts, CLI names, and state fields keep their original spelling.

## Readiness and holds

| Term | What was observed |
|---|---|
| **Service ready** | Name the service and the gate it passed. A running PID alone is not readiness; one service's readiness does not attest another service or any individual assignment. |
| **Assignment prepared** | The exact lease generation has a prepared run at its recorded pin. Dispatch and worker liveness require separate evidence. |
| **Trusted check passed** | The trusted checker passed the exact frozen revision at its named pin. This is not PR confirmation or an upstream verdict. |
| **Eligible for `--proof-of` intake** | An exact checked artifact passed the pool's eligibility gates. It can be selected on an eligible intake turn; this does not establish a request, grant, trusted recheck, or PR. |
| **Known blocker** | Name the first evidenced condition preventing progress, such as checker-input drift. A blocked check does not imply a proof rejection. |
| **Held for reconciliation** | A recorded lease, launch, release, or remote-write effect is uncertain. Establish the exact outcome before acting again; an unconfirmed effect is not a failed action. |
| **Explicit policy hold / STOP** | A named operator or trusted upstream gate is known to prevent an action. Report the gate and scope; this is not uncertainty about an attempted mutation. |

## Release status

| Term | Evidence and action |
|---|---|
| **Release queued** | The exact lease generation has a locally queued decision and no unresolved release request. Let the sole scheduler send it when eligible; the generation and pending-operation fences still apply. |
| **Release request journaled; outcome unconfirmed** | The exact release reservation exists without a correlated outcome. Let active transport settle or reconcile by exact readback. Keep the fence; do not replay. Say “sent” only with transport evidence. |
| **Release confirmed** | A correlated desk reply confirms the exact generation's release disposition. A `gone` reply establishes lease loss and clears that generation, not that the requested reason was applied. Expiry alone proves neither. |

## Note types

| Term | What it carries | Decision it can inform |
|---|---|---|
| **Attempt carryover** | Same-gap draft, replay log, check state, or exact blocker from an earlier run. A reoffer brief links the retained record. | What to resume or avoid repeating after comparing the posted statement, mode, and pin. |
| **Accepted-proof reference** | An exact accepted source anchor and the premise needed to transfer its method. | Whether to try that method at the current pin. Acceptance of the donor does not prove the new target. |
| **Research finding** | Scoped evidence from a bounded study, its limits, and the next decision it could change. | Which concrete step to try or skip while the finding still matches the assignment and is actionable. Advice, not a proof or an artifact for checked-proof recovery. |
| **Blocker update** | What changed about a named missing premise, with evidence pinned to its source. | Whether an existing blocker still applies. It does not certify readiness. |
| **PR feedback** | An upstream result or request tied to an exact PR head. | Whether verified, actionable feedback needs same-PR repair. A stale or unverified notice does not authorize edits. |
| **Operational receipt** | An observed lifecycle or desk event tied to the exact run, revision, or request. | Status and audit by default. A receipt for one milestone does not establish a later one. |

A brief can carry several note types. A reviewed card is a format, not a verification status. A checked artifact is exact bytes plus a successful trusted check, not a note. Measure note latency at the relevant decision: when the evidence became applicable, when it became visible to the worker, and whether it arrived before that decision.
