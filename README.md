# PNP coordinator

`pnp/` is the operator repository. Omp runs here. The public proof repository is a **separate checkout** at `.workdir/proofs/`; a public PR must never contain coordinator code, receipts, notes or setup files. No external daemon, Linear integration, Pi installation or global configuration is needed. Start with `python3 desk.py status`. A fresh install is **standby**, not permission to join or start the supervised scheduler.

## Resume after compaction

1. Read `python3 desk.py status` (private ledger, no network) and `proc://` (actual omp jobs and services). Check `intake_armed`, identify the actual scheduler and proof leads, and read the scheduler's recent output. Neither a saved job ID nor the intake flag proves a process is alive; a scheduler starts disarmed.
2. Reconcile scheduler alerts and pending operations before starting or resuming the affected work. Match every held grant, including those in `status`'s `undispatched` list, to its private run record, last confirmed renewal and actual proof lead. Use the gap ID and grant time to distinguish reoffers. A dispatch marker is not proof of liveness, and a missing marker is not permission to start a second lead; legacy registered grants also start out unmarked. Confirm the lease again before restarting proof work if continuity is uncertain. Use `desk.py recover --help` to reconcile recorded desk requests from evidence, and look up an uncertain PR by its upstream head. Do not replay either action blindly or target a guessed gap ID.
3. Resume the [live loop](#one-assignment-end-to-end) only under the current owner's mandate. Keep the one live scheduler if it is still authorized; start a replacement only after confirming that the old process is gone and reconciling interrupted requests. Before arming a new scheduler, resolve unknown grants against actual jobs: adopt matching leads, dispatch leads for live grants with none, and record dispatch as described below. Reconcile expired grants rather than dispatching them. Disarm for an intake-only pause; the scheduler still renews held leases. A pause of all desk activity also means stopping the scheduler and reconciling any interrupted request. Do not start replacements or rearm just because the ledger still says `authorized`.

### Operator tools

| Tool | What it owns |
|---|---|
| `python3 desk.py --help` | `status` reports local state, including `intake_armed` and `undispatched`; `dispatched GAP` records local dispatch for a currently held, unexpired lease; `receipt` writes a private grant export; `recover` reconciles a recorded request locally. `schedule` is the single supervised process for periodic renewals and ordinary intake. `arm`/`disarm` change only local intake permission. `next [--hard]` is one-shot and unavailable while the scheduler owns intake, even if disarmed. `beat` and `release` are one-shot operations on a registered lease. Only the coordinator runs these commands. |
| `bash proof.sh help` | Maintains the trusted checkout/verifier and attaches the pinned runtime to an isolated worktree. `PNP_TREE="$RUN/tree" bash proof.sh build MODULE` is the worker's queued build, not a submission verdict. |
| `python3 brief.py --help` | Turns the private receipt, trusted Git ref, and selected prior evidence into the worker brief. The worker gets the brief, never the receipt. |
| `python3 check.py --help` | Verifies the candidate against the receipt; supplies `ready.json` for the actual checked bytes. |
| `python3 verdict.py PR "$RUN/ready.json"` | Read-only comparison of the upstream PR with the submitted readiness record. Does not open, retry, or release anything. |
| `python3 handoff.py --help`, `python3 runtime.py --help` | Predecessor archive/activation and private Lean runtime migration. Not normal intake or compaction steps. |

## Handoff before live use

Do not operate through both coordinators. The outgoing session owns its work until it parks; this repo does not stop it, renew for it, or discard its reductions. Before anyone removes the old folders, get a written handoff confirming that the outgoing intake, lease renewals, proof leads, grandchildren and PR operations have stopped, outstanding requests and leases are reconciled, and all five checkouts are quiescent. Keep prior source trees intact until their **verified local archive** and this folder's independent Lean runtime are both in place. A plain Git clone does not back up ignored `.workdir/` data.

**Outgoing operator:** reconcile and stop first. Only then set the old `.workdir/coordinator/owner` to `parked`, leave no pending request, registered active lease, `current_leases` or `live_jobs`, and give the successor a private written handoff. Keep all five folders, including ignored files. Check the archive exclusions in `handoff.py`: any unique result kept in a build/cache/toolchain directory must be preserved as evidence outside those exclusions before confirming quiescence.

**Incoming operator:** with the written note in `.workdir/outgoing-handoff.txt`, run:

```sh
python3 handoff.py inspect
python3 handoff.py snapshot --handoff .workdir/outgoing-handoff.txt --confirm-quiescent
python3 handoff.py inspect
```

The second `inspect` must say `archive: verified`. `.workdir/retirement/` contains the checked inventory, frozen queue, dirty and untracked files, Git objects/refs and a bundle of held reductions. Source scripts and Git config are inert evidence. Take a private backup before retiring the only original. If a source is missing or verification fails, stop; do not treat a partial snapshot as a backup. Retirement does not require live participation. Only when separately authorized, `python3 handoff.py activate --confirm-activate` verifies the **local** archive, installs its replay denylist and retry floor, and enables future desk commands. Activation itself does not call the desk or GitHub.

## Proof environment

- `.workdir/proofs` is the trusted upstream snapshot. `bash proof.sh prepare` seeds a missing checkout from public upstream or a specified local source and ref. The one-time migration commands are `python3 runtime.py plan DONOR` and `python3 runtime.py import DONOR`. Once installed, the donor is not consulted. Preserve both `.workdir/runtime` and its `runtime-install.*` target, including the registered Nix GC roots. Re-register Nix roots if restoring to a different path/machine.
- Before live work, fetch `upstream/main` **inside the proof checkout**, pin the commit, and compare the toolchain and manifest. Refresh a clean trusted checkout and its verifier only between checks; if pins or checker interfaces change, reconcile them before using it. Do not use a worker-modified checker or change the shared Mathlib tree to fix a candidate.
- `bash proof.sh verifier` builds the upstream verifier. On NixOS it uses the retained `patchelf` and patches a private copy only. The upstream build queue is shared by this coordinator's worktrees. Configure slot/job limits in `.workdir/build-queue/` according to available memory; five leases need not mean five simultaneous Lean builds.

## Launching the scheduler

For an authorized replacement or new live session, start one named omp `bash` service from the coordinator root. Use these launch fields:

```json
{
  "name": "desk-schedule",
  "command": "exec python3 -u desk.py schedule",
  "ready": {"log": "^scheduler ready", "timeout": 15},
  "notify": "^(grant |gone |renewal_expired |renewal at risk |lease expired |request .*uncertain|rate_limited|intake cadence reverted|standby:|handoff conflicts|invalid private|another intake)"
}
```

Readiness means the process is running, not that a lease has renewed. Inspect the actual service with `proc://desk-schedule`; the desk ledger records confirmed grants and renewals. `renewal at risk GAP` means the shared floor reaches or exceeds the recorded expiry. Check the floor and pending actions; the warning alone does not confirm loss. `lease expired GAP` means the recorded deadline has passed without a confirmed renewal: stop that proof subtree, preserve evidence and reconcile the lease. An expiry notice does not clear the ledger or authorize a new request. If the scheduler exits, follow the [resume checklist](#resume-after-compaction) before replacing it and arming intake.

Successful renewals remain in the service log and ledger; they do not send notifications. If omp reports that it disabled notifications after too many matches, sweep `status` for undispatched grants and unresolved requests, then restore alerts with a supervised restart after disarming and reconciling in-flight requests.

`desk.py status` reports the intake policy's current `intake.blocker` (`standby`, `pending_request`, `expired_lease`, `disarmed`, `at_capacity`, `retry_floor`, `renewal_due`, `renewal_early`, `renewal_reserve`, or `null` when eligible). `intake.gap` names the affected gap when known. `intake.reconsider_at` is a Unix timestamp for a later timed check, or `null` when there is no such check. For `renewal_early`, it is `null` because the scheduler can renew the named gap now to clear the reserve. It is not a promised grant time. `wait_seconds` still describes only the shared desk floor. Status does not attest that the scheduler is live.

The top-level `undispatched` list contains gap IDs of registered leases without a dispatch marker, including expired-but-registered leases that still need reconciliation. Markers survive restart and apply to a specific lease identity; a regrant with a new UUID is undispatched again.

### Intake cadence

Only `python3 desk.py schedule` uses a 15-second shared retry floor instead of 300 seconds, and only for a fresh ordinary `/desk/next` reply with HTTP 200, no assignment, `"retry_after_s": 300` in the JSON body, and no HTTP `Retry-After` header. Each shortened wait logs `empty (15-second retry)`. Manual `next` and `next --hard`, and recovered or interrupted replies, retain their full applicable retry floors.

The first unusual empty reply (including any empty reply with an HTTP `Retry-After` header), HTTP 429, or uncertain scheduler request reverts to full waits for the rest of that process and logs a notice starting with `intake cadence reverted`. An explicit operator restart restores the shorter cadence for qualifying replies, but cannot shorten an existing persisted retry floor. Pending requests still block intake without stopping unrelated renewals.

## One assignment, end to end

1. **Intake and renewal.** Only the main session operates the desk. When authorized, [reconcile existing grants, alerts and jobs](#resume-after-compaction) first, then keep exactly one supervised `python3 desk.py schedule` running for the handle. It prints `scheduler ready`, starts disarmed, and normally renews held, nonexpired leases every ten minutes whether or not intake is armed. `python3 desk.py arm` enables continuous, serialized ordinary intake up to five confirmed active leases, including those still undispatched. `python3 desk.py disarm` prevents new intake but cannot undo a request already sent. At capacity, no `next` is sent, but normal renewals continue; if armed, the scheduler fills a slot when the intake policy next permits it.

   Confirmed grants, including ones recovered from uncertain requests, leave the arm state unchanged, as do known empty, throttled and already-held replies. Treat `grant GAP` as a wakeup, not a complete queue: sweep `status` for all `undispatched` gaps on wakeup and when resuming, since notices can be delayed. Confirm each lease and dispatch its lead without disarming for ordinary preparation or waiting for a candidate, PR or public verdict. `renewed GAP until ...` reports a confirmed renewal; on `gone GAP`, confirm the ledger state, record the loss and cancel only the affected proof subtree. Use the exact registered gap ID for desk actions, not a guess.

   Pending requests and expired leases still in the ledger block intake. Once the shared retry floor clears, due renewals take priority. Before requesting more work, the scheduler reserves time for the full 300-second empty-reply wait, a 30-second request allowance and spacing for active renewals. This budget is unchanged because replies can still impose the full wait or a longer one. If this reserve is the only thing blocking intake (armed, below capacity, with no pending requests or expired leases), the scheduler can renew the lease that sets the earliest limit: the earliest next normal renewal or recorded expiry across active leases. It renews that lease early only if its next normal renewal is strictly before its recorded expiry. If expiry sets the limit, `renewal_reserve` can still block intake.

   The scheduler rechecks intake after an early beat and still honors the shared floor, including longer remote `Retry-After` values. The reserve cannot guarantee preservation of a lease. Explicit `beat` and `release` share the writer lock and retry floor; disarming prioritizes manual work by preventing new intake, not by preempting a request or bypassing the floor.

   Reconcile uncertainty diagnostics against `status` and actual jobs before acting on an affected grant. An ambiguous `next` blocks intake pending recovery, not unrelated renewals. An ambiguous `beat` blocks renewal of that lease and intake, not renewal of other leases. Do not treat a timeout as a refusal or continue proof work on a lease whose renewal is uncertain; use `python3 desk.py recover --help` and verify the outcome before resuming.

   Do not run parallel pollers. `python3 desk.py next` is an explicit one-shot outside the scheduler; `--hard` is a deliberate request for hard work, never a fill strategy. Neither can run while the scheduler owns the intake lock. For search assignments preserve the posted shard and bounds. Follow [current desk rules](https://pequalnp.com/join.txt).
2. **Isolate the proof.** Use a fresh task directory for each grant/regrant; don't reuse a dirty branch. Keep private run evidence outside the proof worktree. With `P=$PWD/.workdir/proofs`, `RUN` an absolute unique directory under `.workdir/runs/`, and `REV` the trusted upstream SHA:

   ```sh
   umask 077
   mkdir -p "$RUN"
   git -C "$P" worktree add --detach "$RUN/tree" "$REV"
   PNP_TREE="$RUN/tree" bash proof.sh attach
   RECEIPT=$(python3 desk.py receipt "$GAP")
   python3 brief.py --checkout "$P" --ref "$REV" --receipt "$RECEIPT" > "$RUN/brief.md"
   ```

   For reoffers, apply the [prior-evidence review](.omp/AGENTS.md#evidence-on-reoffer-and-release) before dispatch; `--evidence FILE` can include a selected obstruction in the brief. A worker gets the brief, its own scratch, `PNP_TREE` and `bash /path/to/pnp/proof.sh build ...`; it does **not** get `$RECEIPT`. Distinguish identifying a useful proof family from copying a proof or importing a module the desk did not permit. For hard cases use the [native omp delegation contract](.omp/AGENTS.md#native-omp-teams).

   Write the private `$RUN/work.md` before dispatch. Once the matching proof lead is confirmed in actual omp jobs and its ID is recorded, run `python3 desk.py dispatched "$GAP"`. This is a local, idempotent acknowledgement for the currently held, unexpired lease; it does not call the desk or start a worker. If recovering after dispatch but before acknowledgement, adopt the matching lead and record dispatch rather than launching it again.
3. **Verify.** Integrate only the worker's returned candidate at the assigned path. Review code before compiling it; Lean elaboration can execute code. For untrusted source use an isolated environment. Run the pinned upstream text/import guards, dependency-closure check, and kernel checker as one gate:

   ```sh
   python3 check.py --tree "$RUN/tree" --receipt "$RECEIPT" \
     > "$RUN/ready.json" 2> "$RUN/check.log"
   ```

   Only exit 0 produces a readiness record; capture the descriptor/log anew after any edit. A checker infrastructure fault is not a mathematical rejection. Prefer a full proof to a new reduction. If the live step is the last open child of a recorded reduction, prioritize closing it. For a permitted cut, check with `--cut K`; a local pass establishes neither eligibility nor credit.

   Preserve the [archived cut inventory](.workdir/retirement/checkouts/pequalnp5/files/.workdir/coordinator/queue.tsv) and referenced commits. If retry is authorized, dispatch **at most one queued cut** before returning to ordinary assignment handling; this does not pause scheduler intake. First verify a current lease for that step, `reductions: true` on its desk row, the open global reduction switch, contributor capacity, and parent eligibility and capacity. A sketch requesting a cut cannot override these conditions. Never withdraw a reduction without explicit owner approval.
4. **Submit only when live participation is authorized.** In the *proof* tree create one branch, one commit adding just the assigned path. Verify its Git blob equals `ready.json:git_blob`; use the public noreply commit identity. Check current desk eligibility. Push only that branch to the owner's fork. **Disarm intake before the final manual beat, PR and release.** Reconcile any in-flight intake or alert affecting the operation. **Renew the exact registered lease successfully immediately before opening the one-file upstream PR** with `python3 desk.py beat "$GAP"`; an automatic renewal is not this submission gate. If the beat fails or returns 410, do not open the PR. Record the URL; if PR creation is ambiguous, look up the upstream PR by head before retrying. Release submitted work only after confirmed submission, with the appropriate reason. Disarm before a standalone release too. Do not use upstream `pnp.sh next/submit` alongside this ledger. On release or confirmed loss, end only the affected proof subtree, not unrelated branches. After reconciling the action, rearm if the operator's mandate allows and sweep for any grants received before disarm took effect.
5. **Account for the outcome.** `python3 verdict.py PR "$RUN/ready.json"` reads GitHub and compares author, base, changed path and Git blob to local evidence; for a merge it checks the blob at the merge commit. An open or closed-unmerged PR is **not** counted as a proof. Inspect authoritative comments to distinguish lost race, withdrawn step, checker rejection and infrastructure fault. Record the comment URL rather than guessing why. A merged reduction is not a closed proof; site credit is a separate observation.

Keep a private `$RUN/work.md` outside the proof worktree. Key it by gap ID and grant time so reoffers can be found without opening receipts. Record the trusted SHA, assigned tree, task family, model/version/effort if known, actual omp proof lead ID, and the current phase and next action. Link the matching brief, prior evidence used or ruled out, checker log/readiness record, and any branch, PR or unresolved operation. Update it at dispatch, candidate handoff, submission, and loss or release; renewals and request IDs remain authoritative in the desk ledger, not in copied notes. Never put private lease UUIDs or credentials in the run note or worker brief.

Record grant, checker-ready, submission and verdict times to measure **grant → ready**, **ready → PR**, and **PR → merge** separately. Preserve exact failed claims or bounded negative results for reoffers. To compare models, use matched offline tasks under the same harness, not the leaderboard's merge timestamps.
