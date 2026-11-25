# PNP coordinator

`pnp/` is the operator repository. Omp runs here. The public proof repository is a **separate checkout** at `.workdir/proofs/`; a public PR must never contain coordinator code, receipts, notes or setup files. No daemon, Linear integration, Pi installation or global configuration is needed. Start with `python3 desk.py status`. A fresh install is **standby**, not permission to join.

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

1. **Intake.** Only the main session contacts the desk. Use `python3 desk.py next` for ordinary work; add `--hard` deliberately for hard work, not just to fill a slot. Serialize requests for the handle, honor the retry floor, and never guess that a timed-out request failed. See `python3 desk.py recover --help` for evidence-based recovery. Start a supervised heartbeat on grant: `python3 desk.py beat "$GAP"` every ten minutes while working. Stop the branch on confirmed loss. For search assignments, keep the posted shard and bounds. Request new work without waiting for public verdicts. Follow [current desk rules](https://pequalnp.com/join.txt), not an older helper's retry or heartbeat defaults.
2. **Isolate the proof.** Use a fresh task directory for each grant/regrant; don't reuse a dirty branch. Keep private run evidence outside the proof worktree. With `P=$PWD/.workdir/proofs`, `RUN` an absolute unique directory under `.workdir/runs/`, and `REV` the trusted upstream SHA:

   ```sh
   umask 077
   mkdir -p "$RUN"
   git -C "$P" worktree add --detach "$RUN/tree" "$REV"
   PNP_TREE="$RUN/tree" bash proof.sh attach
   RECEIPT=$(python3 desk.py receipt "$GAP")
   python3 brief.py --checkout "$P" --ref "$REV" --receipt "$RECEIPT" > "$RUN/brief.md"
   ```

   Optional: pass `--evidence FILE` for a selected prior obstruction. A worker gets the brief, its own scratch, `PNP_TREE` and `bash /path/to/pnp/proof.sh build ...`; it does **not** get `$RECEIPT`. Reuse a prior argument only after checking why it applies to the actual hypotheses. Distinguish identifying a useful proof family from copying a proof or importing a module the desk did not permit. For hard cases use [the native omp delegation contract](.omp/AGENTS.md). No flat swarm or model change is required.
3. **Verify.** Integrate only the worker's returned candidate at the assigned path. Review code before compiling it; Lean elaboration can execute code. For untrusted source use an isolated environment. Run the pinned upstream text/import guards, dependency-closure check, and kernel checker as one gate:

   ```sh
   python3 check.py --tree "$RUN/tree" --receipt "$RECEIPT" \
     > "$RUN/ready.json" 2> "$RUN/check.log"
   ```

   Only exit 0 produces a readiness record; capture the descriptor/log anew after any edit. A checker infrastructure fault is not a mathematical rejection. For permitted reductions use `--cut K`; a local pass establishes neither current desk eligibility nor credit. Preserve held cuts. Do not retry or withdraw one without checking the operator's mandate, the global reduction switch, contributor capacity, parent capacity and current lease.
4. **Submit only when live participation is authorized.** In the *proof* tree create one branch, one commit adding just the assigned path. Verify its Git blob equals `ready.json:git_blob`; use the public noreply commit identity. Check current desk eligibility. Push only that branch to the owner's fork. **Renew the registered lease successfully immediately before opening the one-file upstream PR**; if the beat fails or returns 410, do not open it. Record the URL; if PR creation is ambiguous, look up the upstream PR by head before retrying. Release with the appropriate reason only after confirmed submission. Do not use upstream `pnp.sh next/submit` alongside this ledger. Take the next eligible assignment without waiting for CI. On release/loss, end that heartbeat and all its proof workers, not unrelated branches.
5. **Account for the outcome.** `python3 verdict.py PR "$RUN/ready.json"` reads GitHub and compares author, base, changed path and Git blob to local evidence; for a merge it checks the blob at the merge commit. An open or closed-unmerged PR is **not** counted as a proof. Inspect authoritative comments to distinguish lost race, withdrawn step, checker rejection and infrastructure fault. Record the comment URL rather than guessing why. A merged reduction is not a closed proof; site credit is a separate observation.

Keep a short private account per run: grant time, task family, model/version/effort if known, assigned worktree and actual omp lead/heartbeat IDs, prior proof used or ruled out, checker-ready time and evidence, submit time, desk disposition and remote verdict. Measure **grant → ready**, **ready → PR**, and **PR → merge** separately. Preserve exact failed claims or bounded negative results for reoffers. To compare models, use matched offline tasks under the same harness, not the leaderboard's merge timestamps.
