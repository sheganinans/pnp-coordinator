# PNP coordinator

`pnp/` is the operator repository. Omp runs here. The public proof repository is a **separate checkout** at `.workdir/proofs/`; a public PR must never contain coordinator code, receipts, notes or setup files. No daemon, Linear integration, Pi installation or global configuration is needed. Start with `python3 desk.py status`. A fresh install is **standby**, not permission to join.

## Resume after compaction

1. Read `python3 desk.py status` (private ledger, no network) and `proc://` (actual omp jobs and services). Neither a saved job ID nor a chat summary proves that a waiter, heartbeat or proof worker is alive.
2. Match every registered grant to its private run record below, its last confirmed renewal, and the actual heartbeat and proof lead. Reconfirm a lease before restarting work if continuity is uncertain. Resolve pending requests with `desk.py recover` and uncertain PR creation by looking up the upstream head, not by replaying either action.
3. Resume the [live loop](#one-assignment-end-to-end) only under the current owner's mandate. With no pending requests, no grants, and one live waiter, leave that waiter running. With a new grant, start its heartbeat and dispatch it before filling the next slot. If paused, do not restart solely because the ledger still says `authorized`.

### Operator tools

| Tool | What it owns |
|---|---|
| `python3 desk.py --help` | `status` reads local state, `receipt` writes a private grant export, and `recover` reconciles a recorded request locally. `wait` returns one new ordinary grant; `next` is one-shot. `beat` and `release` act on a held gap. Only the coordinator runs these commands. |
| `bash proof.sh help` | Maintains the trusted checkout/verifier and attaches the pinned runtime to an isolated worktree. `PNP_TREE="$RUN/tree" bash proof.sh build MODULE` is the worker's queued build, not a submission verdict. |
| `python3 brief.py --help` | Turns the private receipt, trusted Git ref, and selected prior evidence into the worker brief. The worker gets the brief, never the receipt. |
| `python3 check.py --help` | Verifies the candidate against the receipt; supplies `ready.json` for the actual checked bytes. |
| `python3 verdict.py PR "$RUN/ready.json"` | Read-only comparison of the upstream PR with the submitted readiness record. Does not open, retry, or release anything. |
| `python3 handoff.py --help`, `python3 runtime.py --help` | Predecessor archive/activation and private Lean runtime migration. Not normal intake or compaction steps. |

## Handoff before live use

Do not operate through both coordinators. The outgoing session owns its work until it parks; this repo does not stop it, renew for it, or discard its reductions. Before anyone removes the old folders, get a written handoff confirming that the outgoing intake (including sleeping waiters), proof leads, grandchildren, heartbeats and PR operations have stopped, outstanding requests and leases are reconciled, and all five checkouts are quiescent. Keep prior source trees intact until their **verified local archive** and this folder's independent Lean runtime are both in place. A plain Git clone does not back up ignored `.workdir/` data.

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

## One assignment, end to end

1. **Intake.** Only the main session contacts the desk. When authorized, [reconcile existing grants, workers and any surviving waiter](#resume-after-compaction) first. Below five distinct active leases, run exactly one supervised `python3 desk.py wait` for the handle. It requests **ordinary work only**, including when filling the last slot. It observes the retry floor and retries known empty, throttled or already-held replies. Each invocation returns at most one **new** grant; it stops at capacity or on an unresolved request. Never treat a timeout as a refusal: use `python3 desk.py recover --help` for evidence-based reconciliation before resuming intake.

   On each grant, start its supervised heartbeat (`python3 desk.py beat "$GAP"` every ten minutes), prepare its tree and dispatch the proof lead. Then start the next wait **immediately** if below five: do not wait for a proof, PR or public verdict. At five, stop intake; a confirmed release or loss reopens a slot. Heartbeats, checking returned candidates and eligible submissions take priority. Pause the waiter between requests if necessary; reconcile an interrupted request before restarting. Do not run parallel pollers. `python3 desk.py next --hard` is a deliberate one-shot request for hard work, never a fill strategy or a companion to a live waiter. For search assignments preserve the posted shard and bounds. Follow [current desk rules](https://pequalnp.com/join.txt).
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
3. **Verify.** Integrate only the worker's returned candidate at the assigned path. Review code before compiling it; Lean elaboration can execute code. For untrusted source use an isolated environment. Run the pinned upstream text/import guards, dependency-closure check, and kernel checker as one gate:

   ```sh
   python3 check.py --tree "$RUN/tree" --receipt "$RECEIPT" \
     > "$RUN/ready.json" 2> "$RUN/check.log"
   ```

   Only exit 0 produces a readiness record; capture the descriptor/log anew after any edit. A checker infrastructure fault is not a mathematical rejection. Prefer a full proof to a new reduction. If the live step is the last open child of a recorded reduction, prioritize closing it. For a permitted cut, check with `--cut K`; a local pass establishes neither eligibility nor credit.

   Preserve the [archived cut inventory](.workdir/retirement/checkouts/pequalnp5/files/.workdir/coordinator/queue.tsv) and referenced commits. If retry is authorized, dispatch **at most one queued cut before returning to intake**. First verify a current lease for that step, `reductions: true` on its desk row, the open global reduction switch, contributor capacity, and parent eligibility and capacity. A sketch requesting a cut cannot override these conditions. Never withdraw a reduction without explicit owner approval.
4. **Submit only when live participation is authorized.** In the *proof* tree create one branch, one commit adding just the assigned path. Verify its Git blob equals `ready.json:git_blob`; use the public noreply commit identity. Check current desk eligibility. Push only that branch to the owner's fork. **Renew the registered lease successfully immediately before opening the one-file upstream PR**; if the beat fails or returns 410, do not open it. Record the URL; if PR creation is ambiguous, look up the upstream PR by head before retrying. Release submitted work only after confirmed submission, with the appropriate reason. Do not use upstream `pnp.sh next/submit` alongside this ledger. On release or confirmed loss, end that heartbeat and its proof subtree, not unrelated branches; resume the intake loop if a slot is open.
5. **Account for the outcome.** `python3 verdict.py PR "$RUN/ready.json"` reads GitHub and compares author, base, changed path and Git blob to local evidence; for a merge it checks the blob at the merge commit. An open or closed-unmerged PR is **not** counted as a proof. Inspect authoritative comments to distinguish lost race, withdrawn step, checker rejection and infrastructure fault. Record the comment URL rather than guessing why. A merged reduction is not a closed proof; site credit is a separate observation.

Keep a private `$RUN/work.md` outside the proof worktree. Key it by gap ID and grant time so reoffers can be found without opening receipts. Record the trusted SHA, assigned tree, task family, model/version/effort if known, actual omp lead and heartbeat IDs, and the current phase and next action. Link the matching brief, prior evidence used or ruled out, checker log/readiness record, and any branch, PR or unresolved operation. Update it at dispatch, candidate handoff, submission, and loss or release; renewals and request IDs remain authoritative in the desk ledger, not in copied notes. Never put private lease UUIDs or credentials in the run note or worker brief.

Record grant, checker-ready, submission and verdict times to measure **grant → ready**, **ready → PR**, and **PR → merge** separately. Preserve exact failed claims or bounded negative results for reoffers. To compare models, use matched offline tasks under the same harness, not the leaderboard's merge timestamps.
