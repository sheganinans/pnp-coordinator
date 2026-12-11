# PNP glossary

## Roles and runtimes

| Term | Meaning |
|---|---|
| **Project Lead** | Sets research priorities, develops reusable methods, and handles escalated decisions. Does not approve routine grants or operate the live desk. |
| **Proof Ops** | Owns live desk operation, worker supervision, checker and publication incidents, and operational improvements. |
| **Gleam coordinator** | The live system: the native desk owner, managed Worker generations, and their routing registry. Not an agent role. |
| **Native desk owner** | The one journaled desk caller and proof-PR publisher. Owns intake, renewal, release, scoped closure, and publication. Worker spillover does not transfer this authority. |
| **Managed Worker generation** | A named runtime with its own state, identity, and worker logic. It may be ready and enrolled without being active for new reservations. It does not own a separate five-slot quota. |
| **Proof Worker** | The agent handling one exact leased assignment, from search through a candidate or terminal result. Older records call this role a *proof lead*. |
| **Specialist** | An optional child of a Proof Worker with one bounded question; it has neither the lease nor authority to finish the assignment or publish. |
| **Recovery Researcher** | Runs a bounded independent Recovery study without a lease. A finding is advice, not a checked proof or permission to request work. |

**Native Main** is the historical live Omp dispatch host. Historical receipts, CLI names, and fields keep their original spelling; they do not establish current Gleam authority.

## Worker readiness and routing

| Term | What was observed |
|---|---|
| **Scratch provisioned** | The exact generation's private child on the approved scratch mount is provisioned. This does not establish a process or readiness. |
| **Generation started** | The exact unit launched. A running PID alone does not prove its socket or prerequisites are ready. |
| **Enrolled** | The registry records the exact generation, state root, and identity. Enrollment alone does not select the generation or prove it can receive live work. |
| **Intake-ready** | The exact generation answers the live readiness probe for its identity and the native desk owner's current proof pin. This is not an actual admission or proof of a model turn. |
| **Boot-enabled** | The unit is installed for its boot target. This is not a verified host reboot. |
| **Active for new reservations** | The registry's future reservation pointer names this generation. [Spillover or rollback](README.md#rolling-out-proof-worker-logic) changes only that pointer; existing bindings, exact request bytes, and desk authority remain unchanged. |
| **Service ready** | Name the service and the observed gate. One service's readiness does not attest any other service or individual assignment. |

## Assignment and publication evidence

| Term | Meaning |
|---|---|
| **Desk / gap / grant / lease / assignment** | The desk offers a grant for an exact posted gap. The lease authorizes that exact grant; a reoffer receives a new lease. The assignment is the work under it. A managed Worker generation names the runtime, not the lease. |
| **Run / pin** | The private workspace and record for one exact lease; its pin is the accepted Git commit used to prepare or verify it. |
| **Assignment prepared** | Historical wording for a prepared workspace at its recorded pin; not liveness or admission. |
| **Reserved** | The registry committed the generation binding and exact admission fingerprint, before socket delivery. A reservation is not an admitted or running agent. |
| **Admitted** | The managing generation committed the exact admission receipt and lead identity. This is not evidence of the first model input. |
| **First task-bearing input** | The assignment reached the actual model input. A rendered brief or an inference start without the assignment is not evidence of delivery. |
| **Candidate frozen** | The exact proposed bytes are immutable and queued for verification. A frozen candidate is not a checked artifact. |
| **Diagnostic check / trusted check / checked artifact** | A diagnostic guides the Worker. A successful trusted check verifies exact frozen bytes at the pinned inputs; those bytes plus the successful record form a checked artifact. It is not the upstream verdict. |
| **Worker finished / desk closeout** | A Worker terminal result is local. Desk closeout is the correlated settlement of the exact lease; it does not follow automatically from local completion. |
| **PR confirmed / upstream checker accepted / merged upstream** | Our exact PR/head was read back; an authoritative verdict accepted that exact head; the exact contribution landed on trusted `main` with evidence tying it to our PR/head/blob. Each is a separate milestone; an accepted same-path proof does not establish our merge. |
| **Shadow check** | A non-counting diagnostic. Even same-head success does not establish authoritative acceptance, repair evidence, or credit. |
| **Expiry / fence** | Expiry is a time boundary, not settlement of an uncertain operation. A fence prevents retry or conflicting action until the exact outcome or eligibility is known; it is not a rejection. |
| **Proof slot / charged slots / Proof Worker pool** | A proof slot is desk capacity. Charged slots count unclosed leases (including closing) plus unresolved takes, not running workers or held leases alone. The Proof Worker pool is the agents handling assignments, not the checked-proof pool. |

## Holds and release status

| Term | Evidence and action |
|---|---|
| **Known blocker** | The first evidenced condition preventing progress, such as checker-input drift. A blocked check does not imply rejection. |
| **Held for reconciliation** | An exact lease, launch, release, or remote write is uncertain. Establish the outcome before acting again; unconfirmed is not failed. |
| **Explicit policy hold / STOP** | A named operator or trusted upstream gate prevents an action. Report the gate and scope separately from uncertain mutations. |
| **Release queued** | A local decision exists and no unresolved release request is recorded. The native desk owner sends it when eligible. |
| **Release request journaled; outcome unconfirmed** | The exact reservation exists without a correlated outcome. Keep the fence. Say *sent* only when transport evidence establishes it. |
| **Release confirmed** | A correlated reply confirms the exact release disposition. A `gone` reply establishes loss and clears that lease, not that the requested reason was applied. Expiry alone is neither. |

## Frontier and Recovery

| Term | Meaning |
|---|---|
| **Frontier index / Frontier review** | Retained accepted Git and public evidence and the lookup over it; analysis of that evidence. Neither proves desk state or an upstream verdict, claims a slot, or gates admission. |
| **Recovery service** | The separate research runtime for bounded studies and eligible checked artifacts. It does not own the desk or publish PRs. |
| **Recovery study / study slot / study nomination** | A bounded experiment; capacity for one experiment; an expiring priority request for an eligible next start. None is a lease. |
| **Checked-proof recovery / checked-proof pool** | The `--proof-of` route, where supported, and a fresh trusted check under a matching grant; the retained pool holds eligible checked artifacts, not workers or studies. Eligibility does not establish a request, grant, new check, or PR. |
| **Lead experiment** | Project Lead's offline work on a reusable method, outside Recovery and ordinary lease work. |
| **Same-PR repair** | Verified feedback on an existing exact PR head, with repair through that PR rather than a competing PR. Separate from checked-proof recovery. |

## Note types

| Term | What it carries | Decision it can inform |
|---|---|---|
| **Attempt carryover** | A prior draft, log, observed check state, or exact blocker. A Gleam exact-reoffer advisory is bounded and does not import the draft, raw log, or an old Omp transcript. | What to resume or avoid repeating after matching the exact statement, mode, imports, and relevant pin. |
| **Accepted-proof reference** | An exact accepted source anchor and the premise needed to transfer its method. An optional **first-read note** can deliver it; profile installed, note seen in input, and decision changed are separate observations. | Whether to try that method at the current pin. The donor's acceptance does not prove the new target. |
| **Research finding** | Evidence from a bounded study, its limits, and the next decision it could change. | Which concrete step to try or skip while relevant. Not a proof or an artifact for checked-proof recovery. |
| **Blocker update** | What changed about a named missing premise, pinned to its evidence. | Whether the blocker still applies; not readiness. |
| **PR feedback** | An upstream result or request tied to a PR head. | Whether verified actionable feedback needs same-PR repair. Stale or unverified notices confer no authority. |
| **Operational receipt** | An observed event tied to the exact run, revision, or request. | Status and audit. Evidence of one milestone does not establish a later one. |

A reviewed card is a format, not a verification status. Measure when an applicable note actually reached the Worker and whether it arrived before the decision it could change.
