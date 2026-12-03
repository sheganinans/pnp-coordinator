# PNP coordinator

`pnp/` is the operator repository. Omp runs here. The public proof repository is a **separate checkout** at `.workdir/proofs/`; a public PR must never contain coordinator code, receipts, notes or setup files. No external daemon, Linear integration, Pi installation or global configuration is needed. Start with `python3 desk.py status`. A fresh install is **standby**, not permission to join or start the supervised scheduler.

**Current authority:** the restored Omp Main in `/home/ace/src/pnp/.workdir/omp-live-rollback`, private branch `ops/omp-live-rollback`. The [active operating contract](.omp/AGENTS.md) governs authority, priorities and coordination; this README supplies procedures, not a second authority policy. Proof Ops owns the desk, workers, checks and publication. Laptop owns authorized host/root and console work. Project Lead and Research are retired. A transport sender named `lead` is only a retained mailbox label, not an active role or transfer of desk authority.

## Resume after compaction

1. Read `python3 desk.py status` (private ledger, no network) and `proc://` (actual omp jobs and services). Check `intake_armed`, identify the actual scheduler and proof leads, and read the scheduler's recent output. A same-owner scheduler restart retains the ledger's arm state; neither a saved job ID nor that flag proves the process is alive.
   On EC2, use `bash ops/ec2-workers.sh status` and the [EC2 recovery procedure](#ec2-worker-recovery). The workers run under user systemd, not Omp. `proc://` still shows native leads; don't mistake exited Omp services for stopped replacements. The private `.workdir/ec2-live-cutover.json` records the handoff, not current liveness.
2. Reconcile scheduler alerts and pending operations before starting or resuming the affected work. Match every held grant, including those in `status`'s `undispatched` list, to its private run record, last confirmed renewal and actual proof lead. Use the gap ID and grant time to distinguish reoffers. A dispatch marker is not proof of liveness, and a missing marker is not permission to start a second lead; legacy registered grants also start out unmarked. Confirm the lease again before restarting proof work if continuity is uncertain. Use `desk.py recover --help` to reconcile recorded desk requests from evidence, and look up an uncertain PR by its upstream head. Do not replay either action blindly or target a guessed gap ID.
3. Resume the [live loop](#one-assignment-end-to-end) only under the current owner's mandate. Adopt the live scheduler or replace it only after confirming the old process is gone and reconciling interrupted requests. Before arming, identify every held lease and actual lead; reconcile unknown ownership, ambiguous launches and expired grants. To prepare or dispatch a known live grant under native Main while pausing intake, set `desk.py drain`, verify and arm under the drain, then confirm its exact receipt before `desk.py undrain`. `disarm` still permits releases and renewals but blocks new automatic preparation and publication. A full owner pause requires stopping the scheduler, lifecycle runner and preparation sweep and reconciling interrupted requests. The ledger saying `authorized` is not new permission to start or arm.
   Adopt the authorized [lead lifecycle runner](#lead-owned-completion) separately from `desk-schedule`. Use `python3 lifecycle_runner.py status` to recover exact-run phases and exceptions. A pending push or PR is a reservation for read-only reconciliation, not permission to replay.
   Adopt the [own-PR observer and journal follower](#github-feedback-on-our-pull-requests). On resume, triage pending IDs even if no alert arrived. Reconcile actual feedback jobs and delegate anything requiring action.
   Adopt the [local dispatch sweep](#local-dispatch-sweep) separately. Run `python3 dispatch_sweep.py status` to recover ready runs and held-lease exceptions, and compare against actual omp jobs. In the [native live terminal](#native-live-terminal), the host owns dispatch and no waiter is needed. In a stock Main session, adopt or arm its one `wait-ready` fallback while intake is armed.
4. Look up archived evidence only when it can answer a concrete question. `frontier.py status` reports retained checkpoints, not live upstream freshness. `frontier.py structure GAP --pin SHA` and `history GAP` query the archive; use the fresh accepted Git pin for current proof work.

### Operator tools

| Tool | What it owns |
|---|---|
| `python3 desk.py --help` | `status` reports live lease records, undispatched grants, queued releases and pending requests. `dispatched GAP --run RUN` acknowledges a prepared lead confirmed by Main. `receipt` exports a private grant; `recover` reconciles a request. The single `schedule` process owns renewal, queued releases and intake. `queue-release GAP REASON` records an operator decision without contacting the desk. `beat` and `release` are one-shot operations; `next [--hard]` requires the scheduler to be stopped. |
| `bash proof.sh help` | `fetch` refreshes accepted `upstream/main` and prints its SHA without moving the verifier checkout. `verifier SHA` rotates and warms the trusted verifier between checks. `attach` connects the pinned runtime; `PNP_TREE="$RUN/tree" bash proof.sh build MODULE` is a bounded diagnostic, not a verdict. |
| `python3 dispatch_sweep.py watch\|status\|wait-ready` | `watch` prepares eligible grants independently; `status` shows local held-lease state; `wait-ready` returns ready bindings without relying on service notifications. None starts or acknowledges a lead, releases a lease, or calls the desk. |
| `python3 prepare_grant.py GAP` | Manual path only while the sweep is stopped. Prepares one live, undispatched lease, including a private exact-run completion binding, or reports an already-settled path. No desk calls, lease actions or worker launch. |
| `python3 brief.py --help` | Turns the private receipt, trusted Git ref, and selected prior evidence into the worker brief. The worker gets the brief, never the receipt. |
| `python3 race.py --help` | Checks the exact assignment or cut path and optional readiness compatibility on accepted Git. No desk or GitHub PR calls. |
| `python3 check.py --help` | Verifies a candidate on its own trusted pin with a compatible pinned verifier; records both SHAs and the checked blob in `ready.json`. |
| `python3 lifecycle_runner.py --help` | Runs, inspects and reconciles the trusted worker for lead decisions. `status` shows per-revision phase timings; `retry-check` handles local checker faults before publication. The worker uses credential-free Bubblewrap for verification, then can push, perform the final exact beat, open/confirm the PR and queue `submitted`. |
| `python3 throughput.py --hours 6` | Read-only cohort conversion and stage latency from the local desk journal; no desk or GitHub calls. |
| `python3 verdict.py PR "$RUN/ready.json"` | Read-only comparison of the upstream PR with the submitted readiness record. Does not open, retry, or release anything. |
| `python3 frontier.py --help` | Reads and annotates the retained archive. `status` reports recorded checkpoints, not current upstream freshness. |
| `python3 prune_runs.py plan\|apply\|watch` | Preview or remove rebuildable detached proof worktrees after confirmed release and one hour of retention. Leaves notes, evidence, candidates and archived pins intact. |
| `python3 handoff.py --help`, `python3 runtime.py --help` | Predecessor archive/activation and private Lean runtime migration. Not normal intake or compaction steps. |
| `python3 repair_inbox.py --help` | Observes bounded authoritative GitHub logs for exact submitted-head rejections, retains pending handoffs, and records explicit delivery. No desk or GitHub writes. |

## Handoff before live use

**Historical, non-operational:** this predecessor migration is retained for evidence only. Do not execute it on the current production owner. A future authority transfer requires a new exact owner-authorized plan; Git history preserves the original protocol.

Do not operate through both coordinators. The outgoing session owns its work until it parks; this repo does not stop it, renew for it, or discard its reductions. Before anyone removes the old folders, get a written handoff confirming that the outgoing intake, lease renewals, proof leads, grandchildren and PR operations have stopped, outstanding requests and leases are reconciled, and all five checkouts are quiescent. Keep prior source trees intact until their **verified local archive** and this folder's independent Lean runtime are both in place. A plain Git clone does not back up ignored `.workdir/` data.

**Outgoing operator:** reconcile and stop first. Only then set the old `.workdir/coordinator/owner` to `parked`, leave no pending request, registered active lease, `current_leases` or `live_jobs`, and give the successor a private written handoff. Keep all five folders, including ignored files. Check the archive exclusions in `handoff.py`: any unique result kept in a build/cache/toolchain directory must be preserved as evidence outside those exclusions before confirming quiescence.

**Incoming operator:** with the written note in `.workdir/outgoing-handoff.txt`, run:

```sh
python3 handoff.py inspect
python3 handoff.py snapshot --handoff .workdir/outgoing-handoff.txt --confirm-quiescent
python3 handoff.py inspect
```

The second `inspect` must say `archive: verified`. `.workdir/retirement/` contains the checked inventory, frozen queue, dirty and untracked files, Git objects/refs and a bundle of held reductions. Source scripts and Git config are inert evidence. Take a private backup before retiring the only original. If a source is missing or verification fails, stop; do not treat a partial snapshot as a backup. Retirement does not require live participation. Only when separately authorized, `python3 handoff.py activate --confirm-activate` verifies the **local** archive, installs its replay denylist and intake/beat time floor, and enables future desk commands. Activation itself does not call the desk or GitHub and does not override an owner pause.

Activation does not declare a proof worker budget. Before arming new intake, Proof Ops sets and verifies [`worker_slots`](#intake-cadence) in the new private authority file.

### EC2 standby terminal

**Isolated standby only:** this section does not confer production authority and is not an instruction to reactivate Gleam or replace the running Omp Main.

The EC2 standby has no desk or publication authority. Keep NixOS host configuration separate. Install trusted, pinned Nix closures for Omp 19.1.0, tmux, Git and Bubblewrap, linked as `omp`, `tmux`, `git` and `bubblewrap` under a dedicated runtime directory. Use a non-admin account with a lingering systemd user manager. Fetch committed coordinator code only from the [private coordinator repository](https://github.com/sheganinans/pnp-coordinator). Keep the Omp fallback in its own clean checkout; current `main` is the Gleam implementation. Never copy a live `.workdir`, credentials, profiles or transcripts into standby.

EC2 uses its own GitHub **read-only deploy key**, generated and kept in `~/.ssh/pnp_coordinator_deploy_ed25519`. Checkout-local `core.sshCommand` selects that key, disables agents and forwarding, and requires the known `github.com` host key over `ssh.github.com:443`. The proof fork has separate SSH and GitHub API credentials; do not reuse them for coordinator deployment.

Select a full SHA verified on the private Omp standby branch. Use a clean detached checkout of that SHA. Create a separate owner-only `0700` state directory and put the SHA alone on the first line of its `revision` file. Set `PNP_STANDBY_CHECKOUT`, `PNP_STANDBY_STATE` and `PNP_STANDBY_RUNTIME` to their absolute paths in `~/.config/pnp/standby.env` (mode `0600`); the last points to the pinned host runtime directory. For an update, stop only the standby terminal, select the new verified checkout and pin, then restart and verify. Do not perform this procedure in the live checkout.

The sealed standby runs Omp without network, provider credentials, tools, or a desk ledger. Its profile and optional transcript are under the isolated state directory. It is a reattachable operator terminal, not a worker or a production model-route test. The live predecessor profile and its credentials remain separate.

For a separately authorized Omp handoff, install `ops/ec2-mcp.json` as the dedicated live profile's `agent/mcp.json` (mode `0600`) and `ops/ec2-live.yml` as its `agent/config.yml`. The profile defaults Main and spawned tasks to Ultrafast and the default model to Sol/high; a resumed Main can carry a tier or model override. Verify the effective Main, proof worker and any specialist route before arming. Use an approved broker and the actual provider response for qualification; a sealed offline terminal cannot verify it.

To park the terminal, install `ops/pnp-standby.service` in `~/.config/systemd/user/`, reload the user manager and `systemctl --user start pnp-standby.service`. Inspect it without starting a second terminal:

```sh
cd "$PNP_STANDBY_CHECKOUT"
ops/standby.sh status  # with the standby environment above
systemctl --user status pnp-standby.service
"$PNP_STANDBY_RUNTIME/tmux/bin/tmux" -S "$XDG_RUNTIME_DIR/pnp-standby/tmux" attach-session -r -t pnp-main
```

Omit `-r` only when taking the keyboard; detach with `Ctrl-b d`. If Omp has persisted a session, pin its exact JSONL basename from `$PNP_STANDBY_STATE/sessions/` with `ops/standby.sh pin-session FILENAME`. Unpinned history blocks startup rather than silently creating a second transcript. `status` reports pane liveness without inspecting any desk. Startup rejects a checkout containing local workflow state or unpinned files. Before any live handoff, stop the sealed terminal, reconcile the outgoing owner, held leases and uncertain mutations, and verify exclusivity. Do not import leases or replay an uncertain mutation as part of rollback.

### Native live terminal

Prepare the exact Omp 19.1.0 SDK on the standby host with `bash ops/native-main.sh prepare`. This installs a frozen private runtime without starting Omp or acquiring desk authority. Only after the one-owner handoff, stop the standby, select the exact Main JSONL under `~/.local/state/pnp/sessions-live/`, and run `bash ops/native-main.sh run "$SESSION_FILE"` in the owner's persistent tmux terminal. Attach to that pane, not a second Omp process. Verify the resumed transcript, model and thinking, native tools, and absence of external MCP. Start or adopt the existing services separately; the wrapper starts no services and does not arm intake.

Omp is the current sole production writer. If a proposed replacement cannot qualify, leave that replacement disabled and retain the current owner. Any future authority handoff or rollback requires exact owner authorization and reconciliation of the outgoing writer; a checkout, standby pane or idle slot is not authority.

The native host observes the sweep's local status, mounts the exact completion tool (and optional frontier lookup), and starts one native background task in that Main without a model turn or a second desk caller. `.workdir/native-dispatch-events.jsonl` shows `attached`, `blocked`, faults and exact receipts. `dispatch_sweep.py status` projects `dispatch-reserved` (before invocation), `dispatch-invoking` (may already own an actual child) and `dispatch-stale` (actual receipt could not acknowledge that generation). Compare the exact run and session with native jobs and retained transcripts. A pre-invocation `reserved` claim can resume in the same transcript; an `invoking` claim never automatically retries after a restart. An actual native receipt can be recorded idempotently using `python3 native_dispatch.py record RUN ATTEMPT SESSION JOB AGENT` after Main verifies that child against the exact attempt. Without evidence, preserve the fence and resolve the exact lease through the normal operator path; absence from the job list does not justify replay.

Manual launch and this native host are mutually exclusive. Stop the native terminal and reconcile outstanding claims and leads before starting a stock Main fallback; do not use the manual waiter merely because a native event is delayed. Keep the same one scheduler, one preparation sweep and one lifecycle runner.

After reboot, recover held original agents before optional maintenance; a durable dispatch receipt does not prove execution or restored tools. Cold revival in the pinned SDK can restore a tool name without the child's callable `customTools` binding. Main re-registering the same name alone is insufficient. Use the original agent/context, not a second dispatch. For a missing binding, load `lead_tools.py` and construct the Main-only `LeadRecovery(run=RUN, session=SESSION, job=JOB, agent=AGENT)` from the recorded native receipt. Call `status()` and relay only the redacted result. When accepting, mediate the original worker's candidate basename/SHA-256 through `submit(phase=PHASE, revision=N, filename=NAME, sha256=SHA)` or honest disposition through `finish(phase=PHASE, revision=N, reason=REASON, evidence=TEXT)`. Keep one owner decision path per run: observed phase/revision are preflight checks, not an atomic compare-and-write. The normal writer still validates the exact token, generation and eligible phase. Never expose this helper, tokens or desk credentials to a worker; queued is not confirmed.

For an authorized non-EC2 stock-to-native migration, `bash ops/native-main.sh check-local "$SESSION_FILE"` verifies the local session-directory mapping without opening the transcript. Disarm, let held leads and outstanding writes settle, then close stock Main and resume that file with `bash ops/native-main.sh run-local "$SESSION_FILE"`. Retain the scheduler, sweep and lifecycle runner. Verify `attached` before rearming; if startup fails, keep intake paused until the exclusive owner is restored.

For a planned Main restart with active leads, use `python3 desk.py drain` instead of `disarm`. This durable gate stops only new grants, including manual `next`, while allowing current grants to finish, publish, renew, and release. Wait for no active grants or publication effects; known quarantines remain fenced. Switch the exact transcript, verify its attached event and supervised services, then run `python3 desk.py undrain`. `undrain` never arms a disarmed desk or clears STOP/uncertainty.

`ops/native-proof-policy.json` controls ordering of ready runs (`ledger` or earliest `expiry` first), prior work notes (0–5), and method guidance for new leads. The host reads it through `native_dispatch.py policy` before each ready batch and records its digest on `invoking`. Validate a candidate off the active path, save the last good bytes, then atomically replace the policy and confirm its digest on a subsequent dispatch. Held leads keep their existing scope; no intake drain or Main restart is needed. An invalid update keeps the last good policy and reports `fault: policy`; an invalid initial policy blocks attachment. Restore the previous valid bytes atomically to roll back. This cannot change grants, tool scopes, receipt ownership or closeout.

### EC2 worker recovery

The `pnp-ec2-*.service` workers use transient user units. Linger keeps the user manager alive after SSH disconnect; it does not restore those units after a reboot. `bash ops/ec2-workers.sh status` shows expected units, process state, PID and restart count. `bash ops/ec2-workers.sh plan` prints the deployed commands; add a suffix such as `desk` to print only one. Neither command starts, stops, or arms anything. The Omp-service recipes below apply to non-EC2 supervision only.

**Lifecycle-only update:** Keep the same loaded unit and its drop-ins. From its exact working directory, run `lifecycle_runner.py check-runtime` with the same pinned Python and the intended effective unit environment, including PATH and `PNP_BWRAP` overrides. Do not substitute the login shell PATH or print private environment values. Preserve the current two slots, publication index and identity configuration. After that check passes, use `systemctl --user restart pnp-ec2-lifecycle.service` at the existing no-active-check/publication boundary. Do not split it into stop then start: stopping a transient unit can unload its definition. Do not restart Main, Workers, or intake for this update.

If the lifecycle unit is already missing, use `bash ops/ec2-workers.sh plan lifecycle` rather than hand-building a transient command. The printed recipe uses the same dedicated runtime PATH and live XDG settings for the preflight and the unit, and stops before any start if preflight fails. Compare it with the owner’s approved drop-ins and apply the same effective overrides to the preflight before using it. The recipe reconstructs only that missing unit, not the rest of the cohort.

**Cold-boot cohort (separate from `plan-restore`):** From the exact deployed checkout and live XDG environment, select the original Main JSONL and the exact root and any other mounts that carry required live state. Select existing prune telemetry independently: Main uses its approved root UUID; an optional archive must not be a proof prerequisite. Use the same arguments for all three commands:

```sh
bash ops/ec2-workers.sh boot-plan   "$SESSION_FILE" --mount "/=$ROOT_UUID" --prune-storage "/=$ROOT_UUID"
bash ops/ec2-workers.sh boot-verify "$SESSION_FILE" --mount "/=$ROOT_UUID" --prune-storage "/=$ROOT_UUID"
bash ops/ec2-workers.sh boot-stage  "$SESSION_FILE" --mount "/=$ROOT_UUID" --prune-storage "/=$ROOT_UUID"
```

Add `--mount TARGET=UUID` for each additional required filesystem. The stage is owner-only under the live state directory (`pnp/ec2-boot-staged`), outside every active user unit path. It sets no enablement, does not reload the manager, and cannot add a drop-in to a running transient unit even on an unrelated reload.

Only when authorized to enable unattended recovery, run `boot-install` with the same arguments. It enables only `pnp-ec2-boot-activate.service` in the existing user's `default.target.wants`; it does not reload or start anything and never publishes live-name drop-ins. Even if started after an unrelated reload, the trigger refuses the staging kernel boot. After a different kernel boot it automatically validates the staged bundle and refuses to overlay an existing cohort. It publishes the checked worker units and their drop-ins only under `/run/user/$UID/systemd/user`, reloads that manager and queues `pnp-ec2-boot.target`. This requires existing user lingering and access to the exact checkout, stage and pinned Python at user-manager startup; the remaining required filesystems can arrive late. No persistent worker enablement or host/root change is part of this procedure. If needed when the trigger was not enabled, `boot-activate --boot-id "$APPROVED_BOOT_ID"` is the manual fallback on a separately approved different boot before starting any other cohort.

Check `journalctl --user -b -u pnp-ec2-boot-check.service` and individual unit states; queuing the target is not proof of readiness. The storage gate waits up to 120 seconds for absent exact mounts (systemd caps the entire gate at 130 seconds), refuses a wrong UUID, and then checks the existing private authority and journal without opening SQLite. It never mounts a substitute, creates or copies a ledger, clears STOP, or changes the durable arm/drain state. If the deadline expires, correct the mount and explicitly start the cohort target again on this approved boot; do not initialize anything. Do not detach an in-use live filesystem.

The desk resumes its deployed `schedule --proof-default` selector and durable pause/STOP state. Desk renewal and release do not depend on lifecycle admission. Current-boot checker qualification still requires live slice bounds and approved diagnostic placement; after qualifying and atomically publishing the approved policy, run `bash ops/ec2-workers.sh boot-checkers` and start only `pnp-ec2-lifecycle.service`. Recover original held Main sessions and verify actual tool bindings/receipts first; do not duplicate dispatch or fresh-arm a deliberate pause.

`boot-rollback` removes only the checked future-boot trigger/enablement and offline stage; it does not touch active units and needs no drain, reload, worker restart or journal write. After activation, retain the recovery cohort unless a stopped-owner rollback is authorized. At that boundary, reconcile held effects, gracefully close lifecycle, and stop the activated units and target. Then use `boot-deactivate --boot-id "$APPROVED_BOOT_ID"` to remove only matching volatile definitions and reload. It will not stop a service or remove existing persistent worker overrides. Resume only the reviewed transient commands for missing units; never run both cohorts.


**Staged Omp return:** Proof Ops runs the following on the authorized EC2 owner, from the exact deployed coordinator checkout and dedicated live XDG environment, to print the limited restore recipe:

```sh
bash ops/ec2-workers.sh plan-restore         # ordinary solid only
bash ops/ec2-workers.sh plan-restore warmup  # ordinary warmup only, when selected
```

The recipe uses that checkout's `.workdir`, the dedicated `pnp-live` profile and worker PATH. Its read-only `lifecycle_runner.py check-runtime` preflight checks the Bubblewrap setting, destination Lean runtime layout and trusted Python, sandbox, and publisher executables resolved on that PATH. Provision the destination first using the pinned [proof environment](#proof-environment) and [Bubblewrap root](#lead-owned-completion); a symlink to the old checkout's runtime is not a valid installation. This preflight does not run a sandbox, authenticate, or judge a proof.

Next, `lifecycle_runner.py warm-object-cache` seeds or updates the independent bare store at `.workdir/verifier-objects.git` from the trusted checkout's local `refs/remotes/upstream/main`, under the same lock and trust checks as verification. It needs a provisioned local checkout with that accepted ref; it does not contact the network, open the desk or lifecycle ledger, run the checker, or establish proof readiness. When the cache ref is unset, the local fetch has a separate 30-minute deadline; incremental fetches retain the 90-second deadline and a matching ref does not fetch. This is for staging a future destination, not recovering a currently frozen run.

The local checkout of a frozen candidate pin has a separate 180-second deadline to allow cold tree materialization after boot. This does not change other Git deadlines or the Lean check budget. A checkout timeout is an infrastructure block, not a proof verdict; retain the frozen revision and qualify local checkout before an exact retry.

Non-core assignments materialize a full pinned tree, unlike the sparse core-only path. Serialize only full preparation per work root; sparse preparation and completed preparations entering Lean remain independent. Cancellation while waiting stops that exact attempt before checkout and does not produce a proof verdict. Preparation admission does not serialize the eight Lean checker slots.

The recipe stops if either preflight fails, before any desk mutation. The first desk mutation is `desk.py disarm`; do not proceed if it fails. The only service commands are the ordinary-only desk scheduler at the selected level, dispatch preparation (`dispatch_sweep.py watch`) and the lifecycle runner. Proof Ops reviews and runs only the missing or replacement units after reconciling the outgoing writer and existing units. Do not adopt a desk with a different selector. No repair, policy, prune, frontier, or observer is started by this recipe. Printing the recipe changes nothing, and it neither launches Main nor arms admission.

Do not start the disarmed scheduler on stale predecessor state: disarm blocks new grants, not queued releases or renewals. Keep old journals and quarantines as evidence; the restored active state must have reconciled effect custody and the latest retry floor. Every new ordinary request sends both `kind=prove` and its exact `level`. The level is recorded with the send intent and checked against the captured prove grant before admission. This does not change reconciliation of older requests with no recorded level.

Preparation projects the exact positive desk kind `prove` to checker mode `check`; the captured receipt stays unchanged. A scoped preparation fault retains `prepare-fault.json` with a redacted phase and cause. Retry only preparation of the same still-eligible lease; a failed run does not issue a completion binding or launch a lead.

Render the authority candidate from the exact standalone native journal snapshot, archived four-field Omp authority, and original native owner config. The command prints private data; do not put it in a transcript:

```sh
(umask 077; set -C; python3 ops/omp-reverse-authority.py "$NATIVE_SNAPSHOT" "$RETIRED_AUTHORITY" \
    --native-config "$NATIVE_OWNER_CONFIG" > "$AUTHORITY_CANDIDATE")
```

The candidate carries all three `legacy_fences` fields. `another` keeps the capacity selector on even with no local leases; exact fenced lease IDs cannot be admitted. A fresh grant on a publication-fenced gap is recorded and queued for exact release in the same transaction, before preparation. Fenced gaps cannot push or open PRs; read-only reconciliation stays available. Applying the candidate is part of Proof Ops' single-owner transfer, not an effect of rendering it. Set and verify [`worker_slots`](#intake-cadence) for the restored owner before reopening intake; do not modify the archived four-field input.

If the original plain Omp Main still owns the exact JSONL, attach to its existing tmux pane; do not rerun Omp:

```sh
state=${XDG_STATE_HOME:-$HOME/.local/state}/pnp
"$state/runtime/tmux/bin/tmux" -S "$XDG_RUNTIME_DIR/pnp-live/tmux" attach-session -t pnp-main
```

For a native replacement, keep intake paused and reconcile outstanding work and writes. In that pane, record the exact original JSONL, ask plain Omp to exit gracefully, and wait until the original process has exited and released the transcript. In the same persistent pane, from the deployed checkout, run `bash ops/native-main.sh run "$SESSION_FILE"` with that exact file, not a latest-session lookup. Verify the same transcript and the native `attached` event. Do not open a second Main or run the manual launcher alongside the native host. Proof Ops alone starts the live units and arms intake after reconciliation and readiness checks.

After an authorized outage, verify the sole owner, parked laptop, exact live transcript, pinned runtime/profile and trusted upstream STOP state. Reattach to the existing Main using `~/.local/state/pnp/runtime/tmux/bin/tmux -S "$XDG_RUNTIME_DIR/pnp-live/tmux" attach-session -t pnp-main`; if it is gone, use the exact saved session and the [native terminal recipe](#native-live-terminal), never a new transcript. Reconcile pending desk writes, remote publication and native attempts before replacing their workers; preserve every quarantine. Adopt any healthy unit. Run only the reviewed command for a missing unit, after confirming no legacy Omp replacement owns it. Check the current PID and startup journal for each unit (`journalctl --user -u pnp-ec2-NAME.service`); then check desk, dispatch, lifecycle and frontier status as in the resume checklist. The lifecycle runner must report two check slots unless a different bound was authorized.

When the scheduler starts on a restored owner, keep intake disarmed or explicitly draining until Main, worker readiness and held jobs are reconciled. `arm` while draining permits known held work to prepare and publish while keeping `next` stopped. Verify actual native receipts before clearing the drain. Do not enable any unit for boot or run the whole plan over an existing cohort.

**Unexpected desk restart:** The scheduler resumes with the last durable arm and drain state. A systemd unit can be active while admission is intentionally disarmed, draining, or STOP-fenced. In live EC2 Main, adopt or start one read-only Omp bash job (`async: true`, `timeout: 0`) for the desk journal:

```sh
exec journalctl --user --unit=pnp-ec2-desk.service --lines=0 --follow --no-pager --output=cat \
  --grep='^(scheduler ready \(intake disarmed;|invalid private file or state I/O failure;|pnp-ec2-desk\.service: Main process exited,)'
```

Use the same regex for `notify`. Check the existing journal and live status first: the follower only reports future lines. Verify the restarted process, durable gate, exact held runs and pending writes. Do not rearm a deliberate pause. If an authorized operator must restore a disarmed intake, use the drain → fresh arm → undrain recovery above. Confirm the first eligible desk result and preserve all uncertainty fences.

**Scheduler-only update:** Stage and test changes in a separate code worktree while production runs; do not copy or open the live ledger there. Prepare the rollback revision and exact one-unit recreation and rollback recipes, preserving the working directory, state path, runtime, `OMP_PROFILE`, `PATH`, selector (including `--proof-default` when in use), and all live overrides. At cutover, use `desk.py drain` to gate only new grants. Check renewal headroom and serialize the cutover on the same desk transport-writer boundary, so no in-flight network request is killed. Promote the verified code in one step. For the existing loaded, unchanged transient desk unit, use a single `systemctl --user restart pnp-ec2-desk.service`, not stop then start. Release the transport lock before waiting for scheduler readiness. If the unit unloaded and the exact old PID is gone, recreate only the desk unit from `bash ops/ec2-workers.sh plan desk` with its original selector and overrides; do not run a cohort restore. In the same deployment, verify the new PID, readiness line, authority, STOP and preserved arm state, then immediately `desk.py undrain`. Leave the gate closed if readiness fails; never roll back the live journal. Do not wait for proof leads to finish or stop dispatch, lifecycle or Main. Verify the next exact desk result and, for a grant, its native receipt.

For the intake-capacity rollout, Proof Ops qualifies the actual runnable proof seats before cutover and atomically installs `worker_slots` in the private authority file, preserving its other fields and permissions. Deploy only a verified revision using the scheduler-only path above. Before reopening intake, read back the live `capacity` fields and verify the worker budget, effective limit, and continuity of held leases and proof workers. The observed desk allowance of 311 is not a seat count to provision or copy. Do not restart Main, dispatch, lifecycle or proof workers, or release and reacquire leases for this change.

The scheduler counts each open hold once and each unresolved take once, including a quarantined take. An unresolved beat or release does not add a second charge or free its hold. Recovery of an exact take transfers its charge to the recorded lease.

Before planning another call, the scheduler locally reapplies complete saved successful replies through the normal response validators. It never repeats the network request. Each attempt is transactional; malformed, ambiguous, incomplete, retired-target or unsuccessful replies remain fenced for Main, as does upstream STOP.

For all four prove levels, run the sole scheduler with `schedule --proof-default` instead of `--ordinary-only --level solid`. The profile sends `kind=prove` explicitly, without a level selector, hard preference or VALUE opt-in. A request omitting `kind` can return VALUE even without opt-in; do not use it as prove intake. The receiver still requires an exact ordinary unsharded prove receipt; an unexpected mode or conflicting/partial grant stays captured and fenced, not prepared or automatically released. This does not enable refute, search, cut or value. Before rolling back to older code, reconcile every pending `request_proof_default` generation with the typed reader; never use the legacy unqualified reader to finish one. An unresolved generation stays fenced, not replayed.

**Maintenance-only Ops paging:** `ops/ops-journal-wait.py` pages desk, dispatch, lifecycle, repair, prune/resource, upstream policy and GitHub PR feedback/auth faults. General discussion, gap-method, leaderboard, high-point and Frontier feeds remain collect-only; participating discussion notifications do not page Ops. Keep the native-fault waiter, durable maintenance mailbox and existing five-minute safety check. Do not recreate the disabled hourly improvement timer. Retain original journals/cursors when changing paging policy; no proof-service restart or worker drain is required.

**Tiered Ops wakeups:** `ops/ops-wakeup-wait.py` replaces ad-hoc safety sleeps with one durable five-minute base clock. Five-minute reviews cover sanity and production follow-up; fifteen-minute reviews cover end-to-end flow and recurring failures; thirty-minute reviews compare throughput and rollout outcomes. Coincident tiers share one wake. Initialize a new private state once with `python3 ops/ops-wakeup-wait.py --state "$state" init`, then start one async `wait` with that same state, no `notify` and no deadline. The first wake includes every tier. Complete the listed reviews, `ack EXACT_ID`, and immediately rearm `wait`; use `pending` after interruption and never reset existing state. Unhandled pages replay durably, and delayed reviews skip expired ticks rather than generating a tick-by-tick backlog. These are operator reviews, not lease deadlines or permission to replay effects; incident receivers still wake immediately and ready fixes never wait for a timer boundary.

**Sustained intake alerts (EC2):** Enable them on that same wakeup waiter with `--desk /absolute/live-checkout/desk.py` before `wait`. Every 15 seconds it samples the desk user unit and its live MainPID and runs the deployed desk's read-only `status` (3- and 5-second read limits respectively). An armed, authorized desk missing its unit or process for 90 sampled seconds, or an eligible desk with free slots and no recent `next` for 90 sampled seconds, ends the finite async job immediately with a durable page. An old attempt must already be at least 90 seconds old before counting eligible dwell. Held leases and unresolved takes consume seats; unknown takes, fresh empty polls, floors/backoff, STOP and disarm are not eligible-stall evidence. Unavailable observations do not invent stalled status. Intake pages may have no clock tiers due; ACK of such a page does not move the cadence. A handled intake episode does not repage until a different episode is observed.

For an authorized scheduler-only rollout, optionally pass `--rollout-drain /private/current-desk-rollout.json` on the same waiter. The rollout owner may atomically publish this mode-0600 file **only after establishing and verifying a new drain that the rollout itself owns**. Its JSON fields are `desk` (the canonical absolute deployed `desk.py` path), `rollout` (unique rollout ID), `drained_at` and `deadline` (Unix seconds). Remove the declaration before clearing or transferring that gate, before any unrelated drain, and when abandoning the rollout; do not reuse it or claim a pre-existing gate. The desk ledger has no drain owner or generation; this is the operator's current explicit ownership attestation, not inferred from a restart or elapsed time. Without it, a drain is reported as a deliberate pause, not an overdue rollout. A page never grants permission to clear any gate.

To replace the waiter, stop only the exact old async wakeup job and confirm it exited and released its lock. With the same absolute `--state` file and lock path, run `pending`, handle and ACK any exact outstanding ID, then start one new `wait` with the observation flags, `async: true`, no `notify`, and `timeout: 0`. Do not rerun `init` or change the tier cursor. To roll back the observer, settle any intake page with the new script first, then use the same wait state without observation flags (or the previous script after the page is settled). The broad journal, native fault and phase receivers stay untouched.


### Retired checked-artifact Research trial

The detached Research sender, one-shot checked-artifact intake and its activation-marker protocol are retired and must not be armed or restarted. Retain existing receipts, journals, candidates, fences and pending effects; reconcile them through the sole current owner. The complete historical procedure remains in Git at `02916a21fdc8da5d20c5a444e96b4a5ab7570833:README.md` under this section. It is evidence, not a production runbook or permission to resume the trial.

## Proof environment

- `.workdir/proofs` is the trusted upstream snapshot. `bash proof.sh prepare` seeds a missing checkout from public upstream or a specified local source and ref. The one-time migration commands are `python3 runtime.py plan DONOR` and `python3 runtime.py import DONOR`. Once installed, the donor is not consulted. Preserve both `.workdir/runtime` and its `runtime-install.*` target, including the registered Nix GC roots. Re-register Nix roots if restoring to a different path/machine.
- New diagnostic worktrees link packages through the local `.workdir/runtime` pointer. An approved same-pin runtime replacement no longer leaves those links on the previous install. Existing mismatched links still fail closed; reconcile them individually rather than rewriting them during a build.
- Fetch before dispatch and again before publication with `bash proof.sh fetch`. Branch new work from the returned SHA, not the verifier's `HEAD`. Keep each active worktree on its recorded pin until an explicit recheck. Accepted proof additions improve examples and reveal settled steps without invalidating a check. Changes to the checker, Lean sources outside `Outside`, the build tools or runtime pins require reconciliation; never use a worker-modified checker or change shared Mathlib to fix a candidate.
- `bash proof.sh verifier SHA` rotates a clean trusted checkout to an exact accepted SHA and warms `checklemma` and `PEqualNP.Defs`. Do this between checks and wrapper builds, not for each proof-only commit. On NixOS it patches a private executable copy. If runtime pins differ, rotation stops before moving the checkout; if warming fails after moving it, resolve the fault before accepting another check. Lease admission does not set Lean build concurrency. Standalone solvers bypass the build queue; bound time and memory explicitly. A killed or timed-out probe gives no exclusion.

### Shared search tools

Leads and their specialists may use optional local tools from assigned scratch without asking Main. Briefs list `PYSAT_PYTHON` for an explicitly selected executable and `PROOF_TOOLS_BIN` for the selected accessible suite. They advertise solver Python only when its launcher is executable. Pass only the available paths and the relevant input, bounds and stop condition to specialists. Main provisions the cache outside grant preparation, dispatch and the trusted checker. Never install packages per grant, modify a shared environment or wait for a missing tool.

Provision the Python environment once from the coordinator root. It pins the PySAT release (including its own CaDiCaL and Glucose backends) and its only required dependency. Do not link the Lean-bundled CaDiCaL CLI into the venv.

```sh
SAT_ENV="$PWD/.workdir/search-tools/pysat-1.9.dev25-r1"
test ! -e "$SAT_ENV"
uv venv --python "$(command -v python3)" "$SAT_ENV"
RAYON_NUM_THREADS=1 UV_CONCURRENT_INSTALLS=1 uv pip sync --python "$SAT_ENV/bin/python" \
  --link-mode copy --only-binary :all: <(printf '%s\n' 'python-sat==1.9.dev25' 'six==1.17.0')
```

Use Bash for setup; `uv --offline pip sync` also works if the pinned wheels are cached. Do not sync or replace a published environment while jobs may be using it.

On NixOS, install the wheel extensions with a RUNPATH to a GC-rooted C++ runtime. On EC2 use `$HOME/.local/state/pnp/runtime/libstdcxx/lib`; on other NixOS hosts use the directory of the registered compiler's `libstdc++.so.6`. Set `CXX_RUNTIME_LIB` to that directory when provisioning, not when running searches:

```sh
test -r "$CXX_RUNTIME_LIB/libstdc++.so.6" && test -r "$CXX_RUNTIME_LIB/libgcc_s.so.1"
"$SAT_ENV/bin/python" - <<'PY' | while IFS= read -r extension; do
from importlib.metadata import distribution
wheel = distribution("python-sat")
for entry in wheel.files:
    if str(entry).endswith(".so"):
        print(wheel.locate_file(entry))
PY
    old=$(patchelf --print-rpath "$extension")
    patchelf --set-rpath "$CXX_RUNTIME_LIB${old:+:$old}" "$extension"
done
```

Before selecting a PySAT environment, exercise `CardEnc.atmost` and SAT/UNSAT with `cadical195` and `glucose4` with `LD_LIBRARY_PATH` unset. Importing only `pysat.solvers` does not check the cardinality or formula extensions. These are Python backends, not the Lean-bundled CaDiCaL 2.1.2 CLI. Existing venvs may still have an unqualified `bin/cadical` symlink to that raw executable; select `bin/python` only. Do not add the venv `bin` directory to worker `PATH` or change a published path beneath active jobs.

Set `PNP_PYSAT_PYTHON` to the exact approved absolute venv `bin/python` path in the preparation environment. To print the existing EC2 dispatch recipe with this selection, run `PNP_PYSAT_PYTHON="$SAT_ENV/bin/python" bash ops/ec2-workers.sh plan dispatch`; only the dispatch service receives it. An unset, relative, missing or non-executable path is omitted from new briefs and does not block preparation. Keep the venv entrypoint even if it is a symlink, and preserve older versioned setups while active runs or retained replays use them.

On EC2 with Nixpkgs `21a67dc470149f337cecafbe965d8d252a390518` selected, run `bash ops/provision-proof-tools.sh` from the coordinator root. It GC-roots pinned packages in `.workdir/search-tools/nix-21a67dc47014/roots`, reuses the installed Yosys/ABC when present, and exposes `bin/` only after solver, canonicalization, synthesis and certificate smoke checks. The certificate check uses a fixed DRAT fixture through both verifiers; it needs neither PySAT nor a CaDiCaL executable. No executable is copied into a proof worktree.

**Native add-on (Main only):** From the coordinator root, with the qualified base bundle, the same Nixpkgs selected in `NIX_PATH`, and the complete pinned GCC wrapper already installed in the store, run:

```sh
GCC_WRAPPER=/nix/store/hbsz2ngi9ixbhd9na1xagh2yc8qnmj7y-gcc-wrapper-15.2.0
bash ops/provision-native-solver-tools.sh "$GCC_WRAPPER"
```

Use `/run/current-system/sw/bin/bash` on NixOS if the noninteractive caller cannot find Bash. The script checks the base tool links and frozen Nix pins, GC-roots the wrapper at `.workdir/search-tools/nix-21a67dc47014-native-v1/roots/gcc-wrapper`, and reuses the exact base tool outputs. It compiles the local replay source and tests real C and C++ linking and a BENCH truth-table replay in a clean environment before atomically publishing `nix-21a67dc47014-native-v1/bin`. It does not install a compiler or replace either published bundle. Keep the base bundle and its roots as well as the add-on roots.

New briefs prefer native-v1 when its compiler and replay entries are runnable; otherwise they keep the legacy `PROOF_TOOLS_BIN`, with no compiler or native replay advertised. To roll back **selection only**, create `.workdir/search-tools/nix-21a67dc47014-native-v1/disable-briefs`; remove that file to reselect the qualified bundle. This takes effect on the next brief, does not require a worker restart, and does not change existing briefs or their executable paths.

**Optional solver Python:** After provisioning the base suite, the Main owner can run `CC=/path/to/pinned/cc bash ops/provision-solver-python.sh .workdir/search-tools` on the pinned Linux x86-64 CPython 3.12 runtime. The script hash-checks the shared package set, builds only `pycosat` from source, and exercises the actual backends before exposing the launcher in the base `nix-21a67dc47014/bin`. Native-v1's relative symlink follows that entry, including later installation or withdrawal; do not publish a second Python environment or independently change the native symlink. The lock is generated with `uv pip compile --generate-hashes --python-platform x86_64-manylinux_2_28 --no-header --no-annotate ops/solver-python.in`. The published interpreter uses a separate versioned workspace and leaves default Python, `PYSAT_PYTHON`, and the trusted checker unchanged.

On NixOS, provisioned extension RPATHs include the pinned interpreter closure's zlib as well as libstdc++/libgcc. Qualification imports and solves with HiGHS in a fresh subprocess before loading other extensions; an earlier import can preload `libz` and conceal a missing runtime dependency.

Use `"$PROOF_TOOLS_BIN/solver-python" search.py` from assigned scratch for SymPy/FLINT, NetworkX, NumPy/SciPy, HiGHS, PySAT, pycosat, Z3/cvc5 bindings, and OR-Tools. The launcher sets BLAS/OpenMP threads to one; set solver-specific thread counts explicitly and still bound wall time, memory and output. Do not install packages from proof workspaces. Store scripts and results in the run's scratch, not the shared environment. To withdraw the tool, remove only the base bundle's `solver-python` entry; keep the exact environment while any process or retained replay references it.

| In `PROOF_TOOLS_BIN` | Use when |
|---|---|
| `yosys`, `yosys-abc` | A mapped Boolean circuit might improve an upper bound. Use absolute paths for Yosys file inputs and outputs; for ABC `resub -K`, use 5–15 (`-K 16` can assert). Re-evaluate the result under the posted basis, semantics and counting rule. A complemented input is not free in a monotone circuit. |
| `z3`, `cvc5` | Bit-vectors or arithmetic express the exact constraints more directly than CNF. For incremental cvc5 SMT-LIB input, pass `--incremental`; replay models against the original hypotheses. |
| nauty `labelg`, `bliss` | Isomorphic graph cases recur. Preserve colors, pinned vertices and input roles; do not collapse distinct hypotheses. |
| `drat-trim`, `lrat-check` | Verify a concrete UNSAT trace, or convert DRAT to LRAT with `drat-trim INPUT.cnf TRACE.drat -L TRACE.lrat` and independently check it with `lrat-check INPUT.cnf TRACE.lrat`. This proves only the CNF result; a Lean proof must also justify the encoding and use an accepted certificate proof path. |
| `cc`, `c++` (native-v1) | Compile a bounded search from scratch with the pinned GCC 15.2.0 wrappers, e.g. `"$PROOF_TOOLS_BIN/c++" -std=c++20 -O2 search.cpp -o search`. Do not use the raw unwrapped GCC executable. |
| `circuit-replay` (native-v1) | Validate a small combinational BENCH candidate against its independently obtained truth mask and declared gate basis before formalizing. |

```sh
"$PROOF_TOOLS_BIN/circuit-replay" monotone EXPECTED_HEX FILE
"$PROOF_TOOLS_BIN/circuit-replay" and-or-not EXPECTED_HEX FILE
```

Replay takes a regular file up to 1 MiB, six primary inputs and 16,384 gates. The case-sensitive BENCH subset is `INPUT(name)`, one `OUTPUT(name)`, and ordered `name = AND(a,b)` / `OR(a,b)` definitions (plus `NOT(a)` in `and-or-not`). Operands must already be defined; no constants, implicit complements or other gate kinds. The first declared input is the row index's least-significant bit; bit i of `EXPECTED_HEX` is the output on row i. Compute the mask in that order, not from the candidate. Each explicit gate counts once, including unused gates; `not` is the subset of those gates that are NOT. Declarations do not count. Output has the form `rows=4 gates=1 not=0 truth=8`; exit 0 is an exact match, 1 is a mismatch, and 2 is an input, format or basis error. Use the counts and replay to diagnose a candidate; they do not establish an accepted Lean proof or a lower bound.

Example from assigned scratch, using `PYSAT_PYTHON` from the brief:

```sh
timeout 60s prlimit --cpu=55:55 --as=268435456:268435456 --fsize=67108864:67108864 \
  -- env -u LD_LIBRARY_PATH "$PYSAT_PYTHON" search.py
```

Put resource limits on the launched command. Omp's managed shell can show a builtin `ulimit` setting that is not inherited by an external child, even inside a subshell. Do not change the shell's limits. Read the child's effective limits when diagnosing a resource failure; use `/proc/<pid>/status` `VmHWM` for that process image or an exact owned cgroup's peak for the whole job. `ru_maxrss` can carry a pre-exec high-water mark and is not enough to establish either measurement.

CPU-bound searches use one thread and `nice -n 10`, below checker priority. Under reported host runnable contention, coordinate the Worker and its specialists to run at most one CPU-bound process or thread per proof tree, including pool workers; remote reasoning can remain parallel. Prioritize the deciding search without changing checker priority, proof-slot/model concurrency caps, persistent-shell limits, lease deadlines or release rules. Attribute processes to exact live scopes before changing their priority; never signal or reprioritize an unbound process on load alone.

Apply the same bounds when running a PySAT script. Choose limits within the child's inherited hard limits; the example allows 55 CPU seconds, 256 MiB of address space and 64 MiB per output file. Record the actual solver (for example, PySAT `cadical195` or `glucose4`), version, command, exact input or a reproducible generator, and result. Replay SAT models against the original hypotheses, not just the CNF. Timeout, killed jobs, or `UNKNOWN` exclude nothing; a CNF certificate establishes only its encoded instance, not Lean acceptance.

For a real tool blocker or a repeated workaround, the lead adds one short finding to the existing `work.md`: exact command and version, error or result, a reproducible input or scratch reference, and the verified workaround and its limits when available. Do not log routine tool use or attach tool notes to unrelated handoffs.

## Launching the scheduler

On EC2 use the [worker recovery plan](#ec2-worker-recovery). With Omp supervision elsewhere, start one named `bash` service from the coordinator root:

```json
{
  "name": "desk-schedule",
  "command": "exec python3 -u desk.py schedule",
  "ready": {"log": "^scheduler ready", "timeout": 15},
  "notify": "^(upstream STOP |gone |release |renewal_expired |renewal at risk |lease expired |request .*uncertain|rate_limited|standby:|handoff conflicts|invalid private|another intake)"
}
```

The readiness line reports the saved arm or drain state and ends in `ordinary then hard` for production or `ordinary only` for the fallback. Fresh ledgers default to disarmed. A restart preserves the arm state, explicit drain, recorded timing floors, and uncertainty fences. The scheduler still checks trusted upstream STOP before eligible intake. To switch modes, drain new grants and reconcile any in-flight request before replacing the service.

Readiness means the process is running, not that a lease has renewed. Inspect the actual service with `proc://desk-schedule`; the desk ledger records confirmed grants and renewals. `renewal at risk GAP` means the beat floor (`turn_at`) reaches or exceeds the recorded expiry; the warning alone does not confirm loss. `lease expired GAP` means the recorded deadline has passed without a confirmed renewal: stop that proof subtree, preserve evidence and reconcile the lease. An expiry notice does not clear the ledger or authorize a new request. If the scheduler exits, follow the [resume checklist](#resume-after-compaction) before replacing it.

Successful renewals remain in the service log and ledger; they do not send notifications. If omp disables a notification stream, sweep the ledger and active jobs immediately. Recover ready work from the local dispatch sweep rather than restarting the desk scheduler just to prepare grants.

`desk.py status` reports `not_before`, the intake time floor, and `turn_at`, the time floor for a beat. These are Unix timestamps, not scheduled request times or promises of a grant or renewal. `intake.blocker` explains what prevents intake now (`standby`, `pending_request`, `expired_lease`, `disarmed`, `worker_capacity_unavailable`, `at_capacity`, `retry_floor`, `release_queued`, `renewal_due`, or `null` if eligible). `intake.gap` identifies the affected gap when known. `intake.reconsider_at` is the next timing check for `retry_floor`, not a promise to send `next`. Status does not attest that the scheduler is live.

The top-level `capacity` object reports `worker_slots` (qualified local budget or `null`), `upstream_slots` (last accepted desk observation or `null`), `observed_at` (receipt timestamp for that observation or `null`), and `effective` (the current intake limit or `null` if the worker budget is unavailable). See [how the limit is applied](#intake-cadence).

`last_intake` is the previous journaled `next` attempt, not the current admission decision. It distinguishes `no_offer`, `checker_pressure` (numeric `retry_after_s: 600`), and `unresolved` from a confirmed `grant`; it includes the original HTTP status, or `null` if no reply was captured. `intake.blocker: at_capacity` means there is no room under the effective admission limit, not that a server request was denied. A grant outcome does not imply a proof lead started: check `undispatched` and the exact run in `dispatch_sweep.py status` for preparation and launch state.

The top-level `undispatched` list contains gap IDs of registered leases without a dispatch marker, including expired-but-registered leases that still need reconciliation. Markers survive restart and apply to a specific lease identity; a regrant with a new UUID is undispatched again.

### Local dispatch sweep

Adopt `pnp-ec2-dispatch.service` on EC2. With Omp supervision elsewhere, run one `pnp-dispatch-sweep`: `exec python3 -u dispatch_sweep.py watch`, readiness `^dispatch sweep ready`, notification `^dispatch (ready |settled |fault |expired-held |stranded-decision |standby)`. Routine queued and in-flight release transitions stay in the log and status. The sweep reads the local ledger once per second and starts eligible preparations independently, with at most five in flight regardless of the lease admission limit. It never launches a lead or takes a desk transport turn. A lost notification cannot stop preparation or erase a ready binding.

In the stock Main fallback only, keep **one** asynchronous bash job running `python3 -u dispatch_sweep.py wait-ready` (`async: true`, `timeout: 0`, no `notify`) while intake is armed. It reads the durable ledger immediately and once per second until it finds ready work or intake pauses. Ordinary omp job completion wakes Main without consuming the sweep's notification allowance. The command only reads state and reports the currently ready runs; a lost completion does not consume the ready state.

On completion, recheck the ledger and actual jobs, launch or adopt each eligible lead, and acknowledge the exact dispatch. Rearm the wait **before resuming unrelated work**, not merely before going idle. Do not let reoffer research hold the batch. Do not start a second waiter if one is already running. Reconcile a still-visible ambiguous dispatch before rearming to avoid an immediate wake loop; do not delay unrelated eligible launches for it. On `paused`, wait for authorized resume. After a session exit or crash, reconcile and adopt or restart the wait in the new Main session. It does not keep an exited Main participating.

On a sweep notice, lead completion or resume, compare `python3 dispatch_sweep.py status` and `desk.py status` with actual jobs. In the native terminal inspect exceptions; only in the stock fallback, dispatch each ready run immediately if its exact lease is live and no lead already owns it. A finished job with a still-held lease is an exception: inspect its decision and the exact release queue/request. The scheduler already sends recorded eligible decisions immediately; don't replay an uncertain release or infer a decision from a stopped job. Recover or hand off the exact run if there is no recorded decision. `dispatched` is not proof of liveness.

Core-only grants (`Mathlib`, `PEqualNP.Defs`, and their submodules) get sparse detached worktrees. Their exact pin, core sources, runtime links and writable scratch are unchanged; accepted `Outside` proofs remain available via local Git, not copied per workspace. Other imports get full worktrees so the checked source closure is present. From `tree/`, use `git show "$PIN:$PATH"` or `git grep -n -e 'PATTERN' "$PIN" -- lean/PEqualNP/Outside` for examples. Plain `rg` searches only materialized files. For manual cuts outside the sparse patterns, use `git add --sparse -- "$CUT_PATH"` after normal authorization and checks; ordinary scoped submissions still freeze the candidate from scratch.

For diagnostics, create the candidate's `lean/PEqualNP/Outside/` parent in the assigned sparse tree before copying the file. `proof.sh build` takes a project module under `lean/`, not a scratch filename; ordinary scoped submission still takes the scratch basename and SHA-256.

`brief.py` caches accepted declarations by path and blob and ranks the entire pinned corpus. The cache contains no grants or proof bodies; a cold or unavailable cache produces the same ranking from local Git without the Frontier archive.
Pinned blob availability is checked locally in bounded Git request groups, including on warm cache hits; only misses read proof bodies.
Cold extraction matches the exact theorem name with shared patterns and slices only the declaration, not the rest of the proof body.

### Upstream stops

The root `STOP` file on accepted upstream `main` pauses the project, not just one assignment. Once observed, stop new desk work, dispatch and publication; preserve frozen candidates and reconcile already attempted writes by readback. An honest release already recorded remains eligible. Main checks the trusted ref and actual jobs, relays the stop to affected leads, and rearms only after the marker has cleared and authority and outstanding operations have been reconciled. An inaccessible server or a PR comment is not a project-wide stop.

`desk.py status` and `dispatch_sweep.py status` show the latched accepted SHA as `upstream_stop`. A fresh clear ref and explicit `desk.py arm` are required to resume; merely fetching a newer ref does not resume intake. The scheduler samples accepted main before its first eligible request and then at bounded intervals, without holding the desk transport lock.

For one frozen candidate, a bounded read-only `/desk/step?gap=GAP` check can confirm that the exact gap is `not_open` before a build or publication. Before a fork write, confirmed settlement queues release without building or submitting. Once a write has begun, reconcile the exact fork head and PR instead. Malformed replies, unknown states and unreachable endpoints do not establish settlement. Competing open PRs are not a gate.

For manual submission, a cut or a same-PR repair, run `python3 desk.py check-step "$GAP"` before the build and again before a remote write. Exit `0` means no authoritative stop was established, `3` means that exact gap is `not_open`, and `120` means project STOP. The probe sends only the gap ID and never mutates the desk. Standalone local diagnostics remain available.

## Lease turnover

A held lease continues to count against intake capacity while its release is queued or in flight; an unconfirmed release does not free the slot. Record `finish` as soon as the decision is made. [The public desk asks for at least 20 minutes of work before returning an unresolved hard step](https://pequalnp.com/join.txt). The owner explicitly chose different local turnover: once a release decision is recorded, send it without a local hold, including for unresolved hard/open work. This does not change the public desk's guidance. Use `does_not_elaborate` only when the posted statement itself fails to elaborate, not for a candidate compile failure. Main uses `queue-release` for legacy or operator-owned cases and alone may report `exhausted` with a verified program SHA-256. A finished job, a verifier infrastructure fault, or a competing PR is not itself a release decision.

`queue-release` and `dispatched` commit locally without waiting for the HTTP lock. The scheduler sends eligible releases ahead of due beats and either kind of intake, even if intake is disarmed or at capacity. An initial release bypasses timing floors, not transport serialization, owner standby or exact-generation fences. An in-flight or uncertain beat for the same lease prevents sending the release, not recording it. `queued_releases` lists runnable decisions; `release released GAP` or `release gone GAP` confirms that the slot cleared. An unambiguous HTTP 429 retains the exact queued lease/reason/program and retries after that lease's transport spacing without delaying other eligible releases. A timeout or contradictory response stays pending and fenced; reconcile it rather than resending. Only confirmed closure or exact operator reconciliation clears release custody. After restart or before rollback to code that consumes release intent on send, reconcile queued and pending releases before dispatching or resuming a lead for those gaps.

**Restart-503 release recovery:** The sole scheduler recognizes the exact upstream “restarted while answering” release response. That lease generation stays fenced against beats and blind releases and still uses an intake slot while held; unrelated releases, renewals and ordinary intake keep their turns. The scheduler journals each `/desk/lease?id=...` readback under the shared transport lock. New readbacks are at least 30 seconds apart across restarts, honor the shared transport and 429 floors, and wait without holding the lock. A fresh readback must match the exact lease, gap, handle and frozen terms. An ended lease closes only that custody; a live lease permits a separate repeat with the same queued reason and program, as documented in [`join.txt`](https://pequalnp.com/join.txt). A matching repeat acknowledgment or 410 settles custody without changing the original 503 bytes or claiming the original release ran. After a restart, a captured 410 tied to its matching readback is applied locally without resending. Another restart-503 needs fresh readback even if only its retry hint changed; missing or mismatched evidence never permits a blind write. No worker restart or drain is involved.

A definitive HTTP 429 with numeric `retry_after_s` is address-wide transport backpressure, not an advisory empty-poll hint. Its cooldown gates takes, renewals and releases while preserving queued intent and unknown-effect fences. A throttled release yields to due renewal and ready intake after the cooldown; an initial release still bypasses ordinary polling floors.

### Completed run cleanup

Keep one Main-owned run pruner: `pnp-ec2-prune.service` on EC2, or Omp `pnp-run-prune` running `exec python3 -u prune_runs.py watch`, ready on `^prune ready` with notifications limited to `^prune fault`. It checks immediately, then every five minutes, and removes at most 24 eligible trees per pass. Use `python3 prune_runs.py plan` to preview a batch or `apply` for immediate cleanup. These commands do not call the desk; their lock serializes automatic and manual cleanup.

Remove only the `tree/` checkout after an exact recorded release or a desk `gone` reply to that release has been confirmed for at least one hour. It must be inactive, detached at the recorded pin still reachable from accepted main, and clean apart from standard generated Lake build data. Any local modifications, unknown ignored files, lock, or process reference keeps the tree. `work.md`, `brief.md`, `scratch/`, the ledger and verifier evidence remain. Keep new evidence in scratch, not the checkout. For a pruned tree, read an accepted source with `git -C .workdir/proofs show SHA:PATH` or recreate the exact detached pin in a fresh scratch worktree, then attach the runtime; do not resume work in the retired path.

Treat an unbound, unpublished or modified older tree as an audit candidate, not proof that it can be deleted. Resolve its exact run, disposition and unique contents before deciding what is rebuildable. The run pruner does not own the frontier catalog or reviewed replay artifacts. Main monitors their growth independently; preserve referenced pins, historical cursors and linked replays until a replacement is verified at the same pins.

To record storage history without enabling automatic archival, add `--storage-mount ABS_MOUNT --storage-uuid UUID` to the existing prune `watch` invocation, plus repeated `--sample-mount ABS_MOUNT` for additional exact mounts. The private `.workdir/archive-storage.jsonl` records timestamped free, available and total byte/inode counts by UUID, bounded by age, rows and bytes. A mount mismatch writes no sample, never falls back to root, and pages through the existing prune fault route without stopping ordinary tree pruning. No additional timer or listener.

On Main, storage telemetry samples only root `/` with filesystem UUID `f222513b-ded1-49fa-b591-20ce86a2fe7f`. The persistent `pnp-ec2-prune.service.d/99-root-storage.conf` override is reproduced by `ops/pnp-ec2-prune-root-storage.conf`; neither this pruner nor the S3 writer depends on an auxiliary volume. Only the host operator retires a volume after exact live and persistent readback, verified S3 lookup/restore for historical readers, and protected retention of private state. Telemetry rollback removes only the override; retain the history.

Root-only telemetry uses `--storage-root-uuid UUID`, not `--storage-mount /`: the latter selects the deliberately non-root, separate-filesystem archive contract. Root sampling validates the work filesystem's exact root UUID and descriptor identity without changing archive placement or deletion rules.

If archival owns the shared `run-prune.lock`, the pruner's watcher reports one deferral naming the skipped sample or cleanup (or both) and resumes at its normal cadence. A deferred pass does not sample a fallback filesystem or remove any tree without the lock. Unsafe state or mount identity failures remain faults.

Sparse S3 archives contain allowlisted frozen candidates, operator notes, verification logs, manifests and exact accepted pins—not full checkouts, `.git`, Lake caches, runtimes, credentials or lease receipts. The private host contract is `~/.local/state/pnp/ops-workspace-archive.json`. `s3_archive_store.publish` conditionally creates SHA-256-addressed AES256 objects, records a non-null version ID and verifies a full GET of that exact version. Its caller enforces the contract's initial write floor; the store never deletes local data.

`workspace_archive.py plan|apply|watch` checks confirmed release ACKs older than the ordinary one-hour retention floor. The watcher attempts at most one S3 publication per minute, independently of the five-minute local Git pruner. It shares `desk/run-prune.lock` with ordinary cleanup, verifies member restoration and S3 version bytes, then rechecks ledger, unit custody, mounts, processes, tree identity and unique contents before removing only a rebuildable cold checker tree. The journal distinguishes checker tree reclamation from lead evidence uploads. Notes, frozen bytes, evidence and historical paths remain local. Unknown process visibility permits upload but fences deletion; missing lead evidence, copy/GET failures and mismatched historical readiness retain the checker tree. Rollback stops only this archive watcher, not proof services or the existing pruner.

The unscoped watcher alternates first choice between checker trees and lead evidence, with a separate bounded release-page cursor for each. Only if the preferred page finds no qualified scope and makes no publication attempt does it scan one page of the other kind in the same tick. A failed or uncertain publication ends the tick. A busy cleanup lock preserves both cursors and the next choice; an exact `plan` or `apply` keeps its existing selection.

Checker trees may have the base sparse layout plus the verifier's sorted literal imported `Outside` files. The archive refuses other patterns and still verifies the detached pin, frozen candidate, and absence of unique local changes.

Archive reads rank qualifying releases in one request pass without a desk schema migration. Their SQLite lock wait is 50 ms and VM budget is one second; busy or over-budget snapshots defer archival without advancing past unseen work. Close snapshots before hashing, process inspection or network calls. Benchmark query changes on a private consistent backup, not through broad live scans; an SSH client timeout does not prove its remote reader exited.

A busy shared `run-prune.lock` is a named archive admission deferral before SQLite or archive-state access; it preserves the cursor and retries only on the existing watch cadence. Unsafe desk-directory permissions and other desk errors remain faults. This does not change custody, S3 writes or eviction gates.

An unresolved unassigned `next` fences every candidate. The page reader detects that condition in its own ledger snapshot and defers the pass without rewinding progress or rotating priority. The existing exact-scope fence still applies before publication and eviction.

The persistent low-priority service recipe is `ops/pnp-ec2-workspace-archive.service`; enable that absolute unit path with `systemctl --user enable --now`. On this host only, an otherwise uninspectable process set can be checked afresh through the root-owned `/run/pnp-archive-visibility.sock`. The client requires the exact canonical run/stage pair and a root peer, and accepts only a fresh exact `clear` response; busy, unavailable or malformed responses retain the tree. The broker grants no mutation or sudo authority.

Historical run symlinks and missing directories are retained and skipped, never followed; they must not starve a later eligible local checker tree.

## Lead-owned completion

Under the current owner's live mandate, adopt `pnp-ec2-lifecycle.service` on EC2; with Omp supervision elsewhere, start one `pnp-lifecycle` service:

```json
{
  "name": "pnp-lifecycle",
  "command": "exec python3 -u lifecycle_runner.py run",
  "pty": true,
  "ready": {"log": "^lifecycle ready", "timeout": 15},
  "notify": "^lifecycle (submitted |confirmed |blocked |settled |repair |check-timeout |reconcile |final_beat_|terminal |grant-ended )"
}
```

If Main already has a broad journal receiver, use `grep --line-buffered -E -f ops/ops-journal-alerts.ere` as its filter. Keep the same unit sources and separate narrow desk parser; do not add a follower or enable duplicate notifications for those units.

Fatal scheduler private-state/I/O messages, redacted `schedule state failure` lines, and desk/dispatch/lifecycle service exits also page Ops. These failures may contain neither lowercase `failed` nor `error`; retain the explicit fatal-message patterns.

On a scheduler fatal state failure, an adjacent redacted line records only the exception class, last coordinator frame and numeric OS/SQLite code—not exception text, arguments, source lines or private paths. New logging code takes effect at the next qualified scheduler replacement; do not restart live scheduling solely to diagnose an older generic line.

To replace the broad receiver after the harness disables `notify`, use the one-shot `ops/ops-journal-wait.py` fallback. Its source allowlist is limited to core proof-loop maintenance services. It reads the current boot's user journal and applies the same ERE to native `short-iso` output. It commits at most 16 journal entries at a time; matching lines stay ordered in one pending page, identified by the page's exact last `__CURSOR`. A page may end on a nonmatching entry. The cursor and any pending lines are durable before the job completes; completing a job does not acknowledge the page or prove a turn ran.

1. Stop the old **broad** receiver before arming the replacement. Leave the narrow desk parser, Main and proof workers running. In an existing private Ops directory, choose a new state file and run `python3 ops/ops-journal-wait.py --state "$state" init --since "$reviewed_utc_boundary"`. Use the explicit overlap boundary established before stopping the old receiver; never bootstrap at `now` or reinitialize an existing state. Overlap before this state existed can repeat lines handled by the old receiver; revalidate source identities before acting again.
2. Start one async `python3 ops/ops-journal-wait.py --state "$state" wait` job in the designated Ops Main, with no `notify` and no shell deadline. Its result includes only the pending cursor and line count. On a wake, read `pending`, handle all listed lines in order against the durable source state, then `ack '<exact cursor>'` and rearm in the same turn. Do not acknowledge unhandled lines to silence a wake. If work cannot be handled yet, leave the page pending; do not loop on wakes for it.
3. On restart or at the existing five-minute Ops health turn, read `pending` even if no completion arrived. Adopt it if present; otherwise check that the original waiter still exists before arming another. Never remove the lock file or discard state. A missing cursor, boot change, or journal error fences progress without moving the checkpoint: retain the pending page and state for reconciliation. To roll back, stop the one-shot job and its journal child and restore only the original broad receiver from a reviewed overlap; do not run both or reset the one-shot checkpoint.

`python3 -B -m unittest -v test_ops_journal_wait` uses disposable binary journals written by `systemd-journal-remote`; it does not write to the host journal or exercise a resident Main.

The broad systemd receiver does not read `.workdir/native-dispatch-events.jsonl`. To handle native `fault` and `blocked` records, replace any temporary reader of that source with the finite `ops/ops-native-fault-wait.py` job. It is read-only with respect to Main, its proof jobs and the desk.

1. In an existing private Ops directory, initialize a new state with `python3 -B ops/ops-native-fault-wait.py --state "$state" init --source "$events" --offset "$overlap_byte_offset"`. Use a reviewed complete-line overlap boundary in the exact source, or `0` to replay it. Refuse reset of an existing state.
2. In the designated Ops Main start one async `python3 -B ops/ops-native-fault-wait.py --state "$state" wait`, with no `notify` and no shell deadline. Its completion reports an ID and count, not handled events. Review `pending` against the exact source and claim, handle it, then `ack ID` and rearm. A restart before ACK retains the same pending page; check `pending` before replacing a missing waiter. Leave the broad systemd reader and narrow desk parser unchanged.
3. Keep the source append-only. To rotate, quiesce the old writer, rename within the same directory, and retain the old file until the receiver has switched inodes; serialize rotations. Do not copy-truncate. If continuity or an event row cannot be established, leave the checkpoint and pending page intact and reconcile. Do not bootstrap at the replacement head to silence the fault.

The runner and desk scheduler are separate; checking or pushing does not take the desk transport lock. New automated fork pushes and PR writes require owner authorization and armed intake. Disarming closes this separate write guard but does not stop scheduled releases or renewals. Follow the [full owner pause procedure](#resume-after-compaction) to stop the supervised work and reconcile interrupted operations. Restarting the lifecycle runner does not arm intake.

The legacy runner defaults to two checks; `run --check-slots` remains the uncapped compatibility mode. Production uses `run --checker-resource-config /absolute/private/checker.json`: eight configured slots, 12 GiB memory and 1 GiB swap per check, a 96 GiB/8 GiB checker aggregate, a 4 GiB/1 GiB diagnostic aggregate, and a 100 GiB/9 GiB common heavy-work slice. At least 16 GiB of host headroom is reserved; swap is not extra RAM. Publication has its own serialized slot.

Publish the owner-only config by atomic rename. Slot and budget changes apply at the loop boundary to future attempts; existing reservations are immutable and lowering limits never evicts an active check. Invalid config keeps the last known policy and emits a maintenance fault. Configured, effective and occupied counts are distinct. Full mode requires current-boot diagnostic coverage and actual finite kernel slice bounds. `proof.sh build`, `serve` and `check` use bounded diagnostic services; direct Lake/Lean invocations are not supported worker routes. Main-only runtime preparation and verifier rotation remain separately reconciled.

The `proof.sh build`, `serve` and `check` worker diagnostics share one systemd-owned seat, `pnp-proof-diagnostic-seat.service`, with unchanged 4 GiB RAM and 1 GiB swap limits at both the service and slice. `proof diagnostic busy` (exit 75) means no command was admitted and no verdict; do not wait in a retry loop or make a lease decision from it. Other startup errors report separately. For an admitted diagnostic, preserve the exact invocation ID and attempt ID with its result; the service name alone is reused. A 4 GiB diagnostic OOM is not a 12 GiB trusted-checker failure or proof verdict. Preserve the candidate and do not repeat the same exhausted command.

**Diagnostic-only cutover:** Verify every active worker calls the same coordinator launcher by path, not a pinned private copy. At an idle seat, reserve the fixed service name with a temporary operator-owned transient of description `PNP worker diagnostic ` followed by a 32-digit lowercase hex token. It must run in the existing diagnostic slice with the same caps; it does no proof work. Read back that it is active and transient, then atomically replace `proof_diagnostic.py`. While the reservation rejects new diagnostics, let all old unique-name services and already loaded old launchers finish; use the host user manager, process and cgroup readback. Only stop the exact reservation when no old launch remains and the new bytes are in place. If that cannot be established, retain the reservation and reconcile; do not release it on a single empty unit listing. Rollback uses the same reservation, waits for the fixed-seat invocation and descendants to reap, restores the prior exact bytes atomically, and then releases the reservation. No proof drain or checker, desk, dispatch or lifecycle restart.

Memory exhaustion, unknown unit custody and interrupted preparation are infrastructure outcomes, never proof rejection. Preserve frozen bytes and exact unit evidence. Validated prior-boot units become exact no-verdict faults; current-boot uncertainty still fences admission. Reaped cancellations resume exact closeout without replaying the check. Before the initial runner replacement, reconcile checks and remote effects, prevent the old unit from automatically restarting, and signal only its parent for a graceful executor shutdown. Never group-stop active checks. Rollback preserves unit journals and changes future admission only after exact custody is settled.

For ordinary publication the worker runs the pinned upstream format/import and dependency-closure guards, then builds the exact frozen candidate in Bubblewrap. `validation: pinned-build` in readiness certifies this local preflight, not a kernel verdict on the posted statement or its axioms. GitHub runs the authoritative checker after submission. A separate local full `check.py` remains available for diagnostics and the manual cut path; it does not gate ordinary PRs.

Each ordinary build preflight has 20 minutes plus four minutes per Outside module in the pinned guard's transitive closure, capped at 45 minutes. The entire sandbox invocation also has a 45-minute outer bound. Upstream rerun multipliers and reduction budgets do not apply. When a deadline is enforced, the runner queues `out_of_time` only for the same live frozen revision, retaining the bytes and bounded log. This is not a checker rejection and never reaches fork or PR writes. An ordinary subprocess failure remains `blocked` for Main to diagnose. Main may end an earlier verified stall after an exact release decision if no viable checked path remains. Do not wait just to exhaust the timer.

The preflight requires trusted Bubblewrap with `--tmp-overlay` at `.workdir/lifecycle-bwrap/bin/bwrap` (`PNP_BWRAP` may name another trusted absolute executable), a clean compatible accepted verifier checkout, and the pinned Lean runtime. Root the installed Nix output with `nix-store --add-root "$PWD/.workdir/lifecycle-bwrap" --indirect -r /nix/store/EXACT-BUBBLEWRAP-OUTPUT`. Each sandbox sees read-only source and accepted-only Git objects, the exact frozen bytes, and the minimum posted target; it has no host home, desk ledger, receipt, credentials, or network. A verified preflight reuses the warmed verifier's `PEqualNP.Defs` outputs as a read-only backing layer. Its writes go to a private disposable overlay; neither candidate outputs nor the diagnostic artifact cache are shared. Omp proof agents themselves are same-user collaborators, **not** OS-isolated sandboxes.

Within `Outside`, candidate preparation materializes only the exact import closure computed by the frozen pin's own guard in a read-only sandbox. It retains the complete Git index and accepted objects, so one-file diff, statement, import and dependency checks are unchanged. An unavailable projection falls back to serialized full preparation; a failed closure still reaches the normal pinned guard, never an invented dependency set. This avoids copying the entire accepted `Outside` tree into every checker attempt.

For an exact checked revision blocked before any publication reservation, Main may use `lifecycle.resume_publication(work, run, revision, sha256)` after reconciling its desk requests. It preserves the frozen bytes and readiness rather than rerunning Lean. A commit/PR reservation, uncertain effect, release, expired generation or STOP refuses this shortcut and requires the original publication reconciliation path.

For a live worker blocked specifically on an unavailable fork readback, run `python3 lifecycle_runner.py reconcile-blocked-push ABSOLUTE_RUN --revision N --sha256 FROZEN_SHA256 --commit RECORDED_COMMIT`. It verifies the stored readiness and one-file commit, reads the exact fork ref once and refreshes STOP outside the local write transaction. Only positive exact readback and an unchanged eligible generation with no recorded PR can return to `pushed`; no check, push, PR or desk action is sent. Missing, mismatched or unavailable readback leaves the run blocked. The normal publisher still owns subsequent preflight, ref checks and PR creation. This is not recovery for a pending or attempted PR.

The armed lifecycle owner also admits these exact blocks through its existing publication slot and 60-second recovery cadence. It runs the same guarded readback only, without replaying a fork write or advancing straight to PR creation. Failed, absent and foreign readback keep the same blocked record; a positive result resumes normal publication on a later turn.

Scoped worker `finish` and `submit` calls allow up to 120 seconds to acquire the local SQLite writer. The normal commit timeout is restored before checking current generation eligibility and expiry; scheduler and other callers retain their existing waits. This is one transaction admission, not a mutation retry or lease extension. An interrupted caller does not prove that its callback stopped: reconcile the exact local phase and revision before any further decision.

For this compatible worker-tool update, refresh the changed dependency functions at a callback-idle boundary in Main's retained Python kernel, then reload `lead_tools.py`. New mounts use the updated wait; existing registered closures are not replaced or remounted. Recover an old closure's refused decision only through the exact original `LeadRecovery` binding. Roll back future mount code first and retain compatible dependency plumbing until closures mounted with the update have settled. No worker drain or proof-service restart is required.

In Main's Python eval load `%load lead_tools.py`. For a `ready` run call `print(mount_lead(RUN))`, mount only that returned name on the corresponding native proof lead, and describe its completion actions:

| Action | Lead input and meaning |
|---|---|
| `status` | No additional arguments. Read only this generation; `stale` means stop and preserve evidence. |
| `finish` | `reason` and short `evidence` (exact obstruction, bounds, and retained replay if any). `queued` means the decision is recorded, `pending` means the request needs reconciliation, and `confirmed` means disposition is known. The lead may end after recording its decision; it does not wait for the desk. |
| `submit` | A plain `.lean` `filename` under its scratch and `sha256` of the exact bytes. Leave `reason` empty; optional `evidence` is ignored. The tool freezes the candidate before returning. `repair` means fix the same theorem, hash the changed bytes and submit again. `blocked` means Main must resolve infrastructure/eligibility. `submitted` means the precise PR was confirmed and release was queued, not that the upstream checker accepted it or that it merged. |

Do not pass the binding or this tool to specialists. After an eval-host restart, recover the same name from the exact private run; after an ambiguous dispatch adopt the existing lead rather than starting another. A legacy lead without a mount still returns the candidate or evidence to Main. While checking/publishing, the lead can finish its proof notes or use bounded local waits between checks of `status`; it owns routine repairs. Search exhaustion, cuts/reductions and value submissions are outside this tool.

An explicit `%load lead_tools.py` in the same Main Python session preserves the mount registry and installs the implementation for future mounts. Existing mounted closures retain their original behavior; for an older closure, submit with `reason` and `evidence` omitted. Do not remount an active lead, restart the session, or retry an uncertain effect to apply this change.

The lead signals an exact complete candidate by calling `submit` immediately; it returns the frozen revision without waiting for Lean, Main, or GitHub. The worker emits `lifecycle candidate-ready GAP` on successful pinned build and `lifecycle converting GAP` when it reserves the exact fork write. Both include a safe run basename and revision: if action is needed, route it to that run's existing lead. These are advisory wakeups; `status` is authoritative. Neither phase needs acknowledgement. Never wait for an alert or start a second lead to move it.

If the original lead reports an already-frozen candidate is known invalid and has corrected bytes, Main may replace it only before checker claim:

```sh
python3 lifecycle_runner.py replace-queued "$RUN" --revision N --sha256 "$OLD_SHA" \
  --filename corrected.lean --replacement-sha256 "$NEW_SHA"
```

Use the exact old submitted hash. Both digests are SHA-256 and the replacement must be in the same run's scratch. The transaction archives the old frozen bytes in the private journal and queues a new revision. An intervening checker claim, replacement, release, STOP, or publication state refuses the operation. This is not a checker rejection or a way to retry checked bytes; no runner restart is needed.

Main may invalidate an exact active check after confirming a candidate defect or the exact assigned path already on trusted accepted main. Once the matching runner version is loaded, request cancellation:

```sh
python3 lifecycle_runner.py cancel-check "$RUN" --revision N --sha256 "$OLD_SHA" \
  --evidence 'Exact candidate defect, or trusted accepted commit and path'
```

`check_cancelling` fences off readiness and release-on-timeout but does not mean the process stopped. The runner signals only its own matching checker group and keeps that slot occupied until the attempt is reaped. The final transition archives the frozen bytes and records `repair` with an operator/no-verdict diagnostic. If a candidate defect prompted cancellation, the original Worker can submit corrected bytes. If the exact path is already accepted, use the existing scoped settlement and release; do not submit a replacement. If a runner restart leaves no owned attempt to reconcile, the phase stays parked: do not launch or signal another check or infer the old process is gone.

Once the exact transition commits, local `repair`, `blocked`, `check-timeout` and `reconcile` notices carry a run basename and revision. A reconciliation notice also carries the pending phase; read the journal status for the diagnostic rather than parsing raw compiler or remote text. Deduplicate by topic, run, revision and pending phase, then check the authoritative row. Timeout becomes `release` with `out_of_time`, not `repair`; pending does not authorize replay. Older unstructured notices prompt an inventory check, not routing by gap alone. Only notify the original Worker for a still-current `repair`, and keep exact-head upstream feedback separate. A matched notice is not proof a designated idle turn handled it.

The lifecycle resident samples exact dispatched held gaps with a single read-only `/desk/step` request at a time (at most one sweep per 30 seconds, or slower if the previous sweep is still running). Only HTTP 200 with the same gap and `state=not_open` can queue `other`. Recheck generation, run, revision, live lease, STOP, and the absence of pending desk or publication effects before committing. An owned active checker is fenced and reaped before release; its frozen bytes are retained. This is not a mathematical verdict or an acknowledgment that the desk released the lease.

Main must handle `lifecycle terminal` (`not_open`, release only queued) and `lifecycle grant-ended` (journal-confirmed release or loss, local expiry, inactive or superseded) separately. Join the run, revision and SHA-256 generation fingerprint to the authoritative local journal and exact originally dispatched native job. Never route by gap alone or assume a delayed expiry still holds. Message that worker directly via Main's `agent://EXACT_JOB` with the observed state, instruct it to stop proof, checks and publication and retain its evidence, then stop only that matching subtree via `proc://EXACT_JOB/kill`. Never cancel a later reoffer or use an uncertain write as release confirmation. Enqueue is not a model read acknowledgment. A runner restart may repeat end notices for up to the latest 32 dispatches; reconcile with the actual Main inventory, deduplicate before acting, and keep the existing journal receiver and lease reconciliation.

Only the publisher adds the upstream-required `Lease:` line for the exact verified generation. It checks that line before treating a PR as submitted; no other receipt data enters the PR.

Staging checks the exact assigned path on the local accepted ref before compiling. The fresh pre-push check catches it again. If either observes it on accepted main before any fork write, the runner records the accepted SHA and queues an exact release as `other`; no checker job or PR is needed once the step is settled. An open competing PR never triggers this path. After a fork write has been journaled, leave remote reconciliation to Main.

The runner fetches/race-checks before push and again before PR creation. It must confirm a final beat for the exact lease generation before opening a new PR. Publication candidates share one serialized slot in least-recently-attempted order, so a waiting candidate cannot monopolize all later checked work; uncertain remote effects retain their separate readback interval and are never reposted. The final beat may reserve the desk lock through at most the normal two-second transport interval, preventing continuous intake from taking every eligible turn. Longer server cooldowns yield the lock without sleeping through the hold. Eligible initial releases remain ahead of that beat, and the runner never holds the desk lock while talking to GitHub. A fork write or PR POST is journaled before its external attempt and fences release of the affected generation, not unrelated leases. On interruption only read back the exact fork ref or upstream head; absence is not permission to resend. A moved ref, closed-unmerged PR, failed checker setup, incompatible checker, or settlement after a fork write requires Main's reconciliation. A lost lease cannot trigger a new push, PR or release; if the network call had already begun, inspect the exact head and preserve any matching PR independently of the lost slot.

**Phase sluggishness alerts:** keep one finite `python3 -u ops/ops-phase-wait.py --work /absolute/.workdir --state /private/ops-phase-wake-v1.json wait` job with no `notify` and no deadline. Completion forces an Ops turn independently of the lifecycle process; read the durable page, handle its exact scopes, `ack PAGE_ID` with the same paths, then immediately rearm. `pending` retains unhandled pages across restart. Attention thresholds are queue 60 seconds, checked-to-publication 120 seconds, active checker 10 minutes, repair 2 minutes and proof worker 15 minutes. Ages explicitly identify dispatch, submission, checker start or checker pass as their basis; publication subphase changes do not restart the overall checked-to-PR clock or create duplicate immediate pages. These are investigation alerts, never new proof deadlines or automatic release/replay authority. Worker age does not prove inactivity. Repeat an acknowledged unchanged slow scope at most every five minutes. Lifecycle phase events also flow through the existing journal receiver.

The same waiter pages a durable `checker-custody` incident as soon as it observes it, without waiting for a slow-phase threshold. Use the run, revision, frozen SHA-256 and generation fingerprint to reconcile the original custody record, retaining the same state file and any pending page when updating the waiter.

During a native-host rollout, the same phase waiter accepts `--native-session /absolute/exact-Main.jsonl` before `wait`. Reuse the existing state and pending page; no Main restart is needed. This fallback matches a stored task settlement in the latest 2 MiB of that exact transcript to the journaled Main session, job and agent, and pages only an affected held binding still in `working` or `repair`. It never prints transcript contents. A missing, undelivered, older, or unbound result is not evidence that a worker stopped; those cases still need original-owner reconciliation.


For a local preflight infrastructure `blocked`, inspect `.workdir/verify/lifecycle/<run-name>/<revision>/check.log` and fix the cause first. For verifier drift, reconcile the trusted guard checkout with the run's exact pin. Then Main runs:

```sh
python3 lifecycle_runner.py retry-check "$RUN" --revision N
```

This queues the same frozen bytes and base as a new revision, preserving the old check log. It is local, needs no lead resubmission or runner restart, and refuses release/loss, an unresolved request for the generation, a changed revision, or any recorded readiness, commit, or PR. Do not use it for a proof rejection (`repair`) or for a publication operation that needs reconciliation.

If the candidate reached readiness but a newer accepted pin made it incompatible before any fork write was reserved, warm the trusted verifier at the current accepted pin and use `retry-check "$RUN" --revision N --pin SHA`. This starts a fresh isolated check of the same bytes against the unchanged leased statement, mode and imports. The old stage stays on disk; only the new revision can publish. The pin must advance the old base, and any recorded commit, PR, or unresolved desk request still prevents retry.

`python3 lifecycle_runner.py status` reports `timings_s` for each run's current revision: `queue` from candidate acceptance or retry to checker claim, `checker` from claim to verdict or local fault, and `pass_to_pr` from readiness to recorded confirmation of the exact PR. An in-progress phase shows elapsed time so far; missing measurements are `null`, including stages not observed before deployment. These are wall-clock stage durations: checker time includes staging and can include downtime if the runner resumes the same revision. PR confirmation is not acceptance or merge.

A typed transient read outage before the next write reservation leaves the exact candidate in `ready` or `pr_wait` and delays only that candidate for 60 seconds. Once a fork push or PR POST is reserved, recovery is exact readback only, even when the failure is a read error.

When exact fork-ref Git readback is unavailable, publication also queries the fixed fork's exact Git ref through authenticated GitHub REST. Only the same ref with a commit object matching the frozen commit confirms the push. REST absence, malformed replies and read failures cannot establish no-effect or authorize a repeated write. SSH remains the write transport.

Main can reconcile a historical read-only `blocked` job with `python3 lifecycle_runner.py reconcile-blocked-push "$RUN" --revision N --sha256 "$CANDIDATE_SHA" --commit "$COMMIT"`. The publication runner also checks eligible historical read blocks. Recovery requires the exact live generation, frozen checked bytes and a positive match at the exact fork ref. It records only `pushed`, even while disarmed or while the fresh-fetch lock is busy; it does not arm intake, write remotely, or release the lease. An observed STOP or unresolved desk request keeps this recovery fenced. Normal PR creation still needs a fresh upstream check, an exact PR lookup, and the final beat. Missing refs, ambiguous writes and other blocks cannot use this recovery.

Main can restore one `push_pending` revision whose trusted stage trace proves the fork command never started: `python3 lifecycle_runner.py recover-unsent-push "$RUN" --revision N --sha256 "$CANDIDATE_SHA" --commit "$COMMIT"`. The command needs an exact preflight-read `not_started` trace and a fresh read confirming the exact fork ref is absent. It archives the original trace as `fork-push-outcome-not-sent.json` and records the one-time reset to `ready` for that revision. No runner stop or worker drain is needed. It does not send a write or release; the runner revalidates the same frozen bytes through its normal write gates. Missing or ambiguous traces, STOP, and unresolved same-generation desk requests stay fenced.

The serialized publication loop also performs this one-time reset during normal `push_pending` readback. Ref absence alone is insufficient. Recovery never pushes inline: the next ordinary publication turn must pass the existing frozen-candidate, desk and STOP gates. A second uncertain reservation for the same revision stays fenced.

The lifecycle runner retains exact run/revision/source checker custody checkpoints. It completes an interrupted cancellation only on positive never-started or reaped evidence; ambiguous custody stays fenced and emits an exact `checker-custody` incident to the finite phase receiver. Preserve these checkpoints and managed-unit journals during rollback.

If the exact head/ref lookup returns absent after interruption, keep the reservation until Main has independent evidence that the write did not occur. Stop the lifecycle runner after reconciling its active work and run `python3 lifecycle_runner.py resolve-no-effect "$RUN" --evidence 'OBSERVED INDICATION'` for that exact run. It checks the exact remote state again and moves the reservation to `blocked` for operator disposition. It does not requeue the candidate, create a PR, or release the lease.

New fork invocations atomically retain a private `fork-push-outcome.json` in the exact verifier revision directory. It binds the run, revision, frozen digest and publication commit to the fixed command stage, exit/reap state and exact ref observations. An invocation that never sends, an exact receive-pack rejection, and an ambiguous transport outcome are distinct; raw command output, remote error text and credentials are not recorded. An absent ref does not upgrade an ambiguous outcome. The file is diagnostic evidence only: neither it nor its absence clears a reservation or authorizes a retry, release or PR.

If an exact `not_open` arrives after the fork write, the runner parks `pr_wait` without POSTing or dropping the fence. Use the same no-effect command only after establishing exact upstream PR absence and reconciling the known fork write; the frozen commit and other evidence are retained.

### Measuring throughput

The goal is to reach a complete proof of P vs NP as quickly as possible. Prioritize exact proofs that close gaps, unlock dependent steps, or make a checked method reusable. Use accepted proof PRs per hour to measure progress; points are secondary. Count verified accepted merges in the observation window by exact PR head, path and blob. Treat confirmed submissions, grant volume, and agent occupancy as diagnostics. Compare multiple windows before attributing changes to a tool, policy, or proof method.

Use `python3 throughput.py --hours 6` for conversion, desk round trips and timing from the recorded events. Retained evidence separates preparation phases, grant to native acknowledgment, checker queue, staging, sandbox and readiness to confirmed PR. Native acknowledgment is only a launch proxy; local sandbox duration is not upstream kernel time. Missing phases stay unknown and carry sample counts. Compare windows with similar assignment mix and separate reoffers (grants minus distinct gaps); PR confirmation is not upstream acceptance.

Prepared runs retain `prepare-timings.json`: fetch (if requested), race check, checkout, runtime attachment and brief generation. Compare the same import class and a warm declaration cache separately from its initial fill. The file ends at local preparation, not actual lead launch.

A preparation batch lazily fetches one fresh accepted pin on its first admitted setup. Simultaneous setups share that successful fetch, not lease/STOP/race checks; a failed fetch is not cached. A later batch and publication still fetch independently.

Each new isolated attempt retains `check-timings.json` (local staging and sandbox wall seconds) and `check.log` (guard and Lake output). Test changes on the same frozen revision with a separate local stage and no publication. Compare one and two overlapping builds, elapsed time per candidate and batch makespan; corroborate system pressure with actual block-device and swap activity, not I/O PSI alone. Tune slots only when candidates are observed waiting and measured capacity improves. Do not weaken isolation or correctness gates to change a timing number.

For the matched L-meta-73478 checker comparison, use the unchanged trusted full `check.py` in a disposable proof environment. The accepted direct control is Git blob `bb5a60b8a4a156ac6adc1f6da8ce48dc3e7dfc6c`; the reduced control is `c7034b409239a11332a8ad4d12e303cfe478c946`. Use the same accepted base before that path landed, verifier and Lean pins, import closure, limits and cache protocol. Run one serial cold pair with separate clean candidate build state and without desk or publication credentials. Require both exact-byte verdicts. Record build, full verifier wall, active kernel timing if observed, bytes, peak memory and queue separately. Defer the comparison while it could contend with live proofs; do not claim a speedup or tune checker slots without the matched result.

For contributor research, sample top contributors' public upstream PRs across several windows, not just the highest-scoring hour. Keep opened PRs, merged exact proofs, and merge latency separate; group by proof family, submission type, and duplicate target, and inspect pinned diffs for reusable arguments, generated certificates, or batching. Record the windows, sample counts, PR links, exact heads, and what differs from our own comparable runs. Treat a merge burst or race win as timing evidence, not proof of faster research. Public GitHub activity does not reveal live leases, polling cadence, or when proof work began.

Convert a supported pattern into one bounded local comparison on comparable assignments or independent examples. Measure complete candidates and accepted proofs, not submission volume alone. Adopt a practice only if it improves throughput or makes useful proofs easier to reuse under the existing upstream, lease and checker rules.

## Intake cadence

Proof Ops sets `worker_slots` to a positive integer in the owner-only `.workdir/authority.json`: the number of proof seats the host, provider routing and approved budget can actually support. Missing or invalid `worker_slots` blocks new takes only (`worker_capacity_unavailable`); renewal, queued release, STOP and owner reconciliation retain their existing behavior.

The desk's authoritative allowance is the top-level nonnegative integer `capacity` in a validated, correlated HTTP 200 `next` receipt that settled successfully. Zero is valid; booleans and other non-integers are not. Use only the latest qualifying observation; if none is known, there is no assumed upstream limit in the local admission check. The effective limit is `min(worker_slots, upstream_slots)` when an upstream observation is known, otherwise `worker_slots`. Count active leases (including undispatched grants) plus unresolved takes. A later change to either input does not invalidate a correctly correlated, otherwise valid grant already received; exact lease identity and fences still apply.

`schedule` starts with an ordinary request, then makes one paired hard request at the next eligible opportunity. Both use the same local intake timer, release and renewal priority, and effective capacity; requests never overlap. If the ordinary grant fills the effective limit, skip its hard companion entirely. When capacity clears or the scheduler restarts, start with ordinary. An unanswered unqualified request can reserve one slot as below; named and hard requests pause until resolved. To opt out of hard requests, restart with `schedule --ordinary-only`.

With a free slot, the owner-selected local intake timer is 2 seconds from receipt of the last `next` response, ordinary or hard: at most one serialized take per two seconds before request latency or higher-priority servicing. A JSON `retry_after_s` equal to the number `600` retains its separate 60-second timer; other advisory empty-response intervals and `Retry-After` do not set this local timer. Definitive HTTP 429 replies with numeric `retry_after_s` impose shared address-wide transport backpressure on all requests. Renewals and eligible releases retain priority; capacity, STOP and uncertain-effect fences remain unchanged.

The Ops wakeup observer pages after 90 seconds of continuously blocked recovery with available capacity, separately from eligible intake making no progress. Isolated unknown takes still consume capacity but do not hide an otherwise eligible stall. These alerts never clear evidence, replay requests, restart services or override STOP, explicit pauses or upstream backpressure.

A captured ordinary restart-503 enables a separately journaled recovery take under the current upstream rules: read each known lease first when several are held, then request the same handle/model without `another`, `have` or refute options. Original bytes remain unchanged; `holdings_observed` records current custody while the original effect remains unknown. Validated value custody is returned as `wrong_kind`, never dispatched. Lost, contradictory or unmatched recovery evidence remains fenced and alerts Ops.

## One assignment, end to end

1. **Intake and renewal.** Only Main and its authorized services operate the desk. When authorized, [reconcile grants, alerts and jobs](#resume-after-compaction), then run the one [supervised scheduler](#launching-the-scheduler). A fresh ledger is disarmed; restarting preserves the saved gate. `python3 desk.py arm` enables scheduled `next` subject to the [effective admission limit](#intake-cadence). For desk calls, `disarm` pauses only scheduled `next`; it cannot undo a sent request, and releases and beats still run. At capacity, neither kind of `next` is sent.

   Confirmed grants, including ones recovered from uncertain requests, leave the arm state unchanged, as do known empty, throttled and already-held replies. The local dispatch sweep reads the ledger even when `grant GAP` is missed. Treat notices as wakeups, not a complete queue. Confirm each lease and dispatch its ready lead without disarming for ordinary preparation or waiting for a candidate, PR or public verdict. `renewed GAP until ...` reports a confirmed renewal; on `gone GAP`, confirm the ledger state, record the loss and cancel only the affected proof subtree. Use the exact registered gap ID for desk actions, not a guess.

   The scheduler sends eligible releases first, then due renewals before requesting more work. A live lease's renewal becomes due no later than 30 seconds before expiry to allow for transport. `next` has a 15-second transfer deadline; beats, releases and lease readback have a 30-second wall deadline and 2 MiB body limit. A timed-out or incomplete transfer retains its pending effect without resending. This gives renewals priority over new intake, not a guarantee of renewal.

   Desk calls are serialized, including explicit `beat` and `release`. A beat or intake request must honor the handoff time floor and two seconds of spacing from the most recent desk receipt (or recorded send time if there is no receipt). Intake also observes its own poll timer. None of these timing floors delays a release. `disarm` does not preempt an in-flight request or waive spacing for a beat.

   Inspect every uncertain request and retain its exact incident record. An ordinary `next` whose transport ended without a response (`quarantined_intake`), a release with no response or a captured Worker `1101` (`fenced_releases`), and an exact beat with a captured Worker `1101` (`fenced_beats`) stay unresolved but do not block unrelated intake. The sole scheduler can send a fresh unqualified ordinary `next` with `another=1` at the normal cadence if the effective limit permits it. The desk still enforces its holding limit. The local admission count excludes isolated releases and beats after the last confirmed expiry. No hard or named requests while these incidents are isolated. Unclassified next outcomes, unanswered hard or named requests, and other uncertain beats still require reconciliation before new grants. Unrelated publication, releases and renewals keep moving.

   Never replay or clear an uncertain operation. Use `recover` with correlated evidence. `quarantine-next REQUEST` only marks a known ended ordinary transport with no captured reply; it does not send, arm, or terminate anything. An exact new grant for a release-fenced step replaces the old **local** binding, not its unresolved request or retained proof work. Use the fresh receipt and run, comparing prior `work.md` and scratch against the new brief.

   For a captured HTTP 500 with Cloudflare Worker error `1101` and no remaining local leases or other pending requests, use the read-only [desk board](https://pequalnp.com/desk/board) under the existing sole owner. Save the full HTTPS JSON and no-cache response headers as owner-only files under `.workdir/desk/incident-REQUEST/`, then run `python3 desk.py recover REQUEST --board FILE`. The snapshot must be newer than the failed response, name all holders, reconcile the per-gap and global totals, and show no holding for this handle. Recovery records `empty_holding` and the board hash; it does not claim the failed request never changed state. The armed scheduler resumes without restarting. An incomplete board, a remaining holding, or a transport timeout still requires normal correlated evidence.

   When the only pending records are one quarantined ordinary request and one captured Worker `1101` release for the only recorded holding, wait for that exact holding to expire and capture the board with a fresh query key (e.g. `/desk/board?reconcile=$(date +%s)`). Keep the complete HTTPS body and headers from the same `200 Cache-Control: no-store` response. Run `python3 desk.py recover-empty-board QUARANTINE_REQUEST RELEASE_REQUEST --board FILE --headers FILE` under the sole owner. The response date must be at most 60 seconds old and newer than both the recorded expiry and the last desk call; the complete board must show zero holdings for this handle. This records `empty_holding` on both requests and retires the lease without claiming the release succeeded. A cached, stale, incomplete or nonempty board is not sufficient.

   Do not run parallel pollers. `python3 desk.py next` and `next --hard` are explicit one-shot requests outside the scheduler. Reconcile pending requests and expired leases first. Neither command can run while the scheduler owns the intake lock, even if disarmed. For search assignments preserve the posted shard and bounds; see the [current desk rules](https://pequalnp.com/join.txt) and the [local turnover override](#lease-turnover).

   For a hard/open grant, record the posted level at dispatch and scope a concrete route to a complete proof. Keep renewing while work is live; once the lead records a release decision, use the same [turnover](#lease-turnover) as for any other grant. Being offered after an ordinary request does not make the hard grant a backup: it occupies its own slot and gets its own lead.

2. **Prepare and dispatch each grant independently.** The [local sweep](#local-dispatch-sweep) prepares eligible grants; dispatch each `ready` run on arrival without waiting for other grants. The ready binding identifies the exact gap, run path and accepted SHA. If the exact assigned path is on the fetched accepted pin, the sweep retains `race-dispatch.json` and queues `other` only for the same eligible undispatched lease. `settled` is local preflight evidence, not authoritative release confirmation or proof credit. The sole scheduler sends the queued release. A preparation error affects only that gap. Inspect retained incomplete runs before retrying. While the sweep is stopped, the manual fallback is `python3 prepare_grant.py "$GAP"`; use `--ref` to pass an already fetched accepted SHA. Manual preparation reports an accepted path without queuing a release.

   If an ordinary positive grant's posted imports name a missing or non-plain direct file under a known tree directory, preparation records the module and cause in `race-dispatch.json` and stops before checkout or briefing. The sweep queues `other` only if the pin is still current under the existing fetch lock and the same, unchanged receipt is still eligible; `dispatch import-blocked` is local evidence, not a proof verdict or release confirmation. Manual preparation reports it without queuing. Git failure is a preparation fault, not evidence of a missing import; ambiguous path resolution is not a refusal. A new receipt or accepted pin is evaluated afresh. The checker still owns full import closure and verdicts.

   For an exact ordinary reoffer, preparation and pre-push reconciliation check earlier own publications recorded as submitted in the local ledger. Ops can also select its sanitized retired-native v1 projection using the absolute owner-controlled `PNP_NATIVE_PUBLICATIONS_INDEX` in both services; the EC2 recipe passes it only to dispatch and lifecycle. The index is evidence, not authority. A positive result requires the same canonical path, exact statement text, ordered imports and proof mode, a fixed own PR on `main`, the recorded branch/head, exactly the checked added blob, and unchanged head on readback. An exact open own PR queues `other` for the new lease without resubmitting or altering original credit. Use the existing exact old-head feedback route separately. A competing PR, changed scope or confirmed closed prior is not this gate. Unavailable or inconsistent prior evidence does not release a grant; the pre-push check parks the frozen revision before any fork write. Existing in-flight reservations are untouched.

   Any other open PR, even with a positive comment, is not cause to auto-release. Search is bounded by title, time and count; absent results do not prove there's no competition. `head-prefix-only` is not a verified full-head verdict. Pass only relevant public diagnostics and their limits to the lead. If GitHub search for competing work is unavailable but the accepted pin and lease are confirmed, proceed and record the evidence gap.

   Main hands off a prepared environment, not a proof plan: the brief, exact pin, scratch and `work.md` paths, `PNP_TREE="$RUN/tree"` and `bash /path/to/pnp/proof.sh build ...`, and the exact completion tool. Never pass the receipt. On a reoffer, pass the prior `work.md` and any already-known relevant artifacts immediately. The lead compares statements, mode and assumptions, then chooses where to resume. `--evidence FILE` remains available for manual preparation.

   Keep the launch prompt about ownership, paths and completion. The brief holds the proof approach and puts pinned examples and retained evidence ahead of optional tools. Delegate only questions whose answer could change the next proof decision; neither a specialist nor a solver run is required.

   If a reviewed frontier note clearly fits, pass its link at handoff; manual preparation also supports `--frontier-note ID` (up to three). Don't delay dispatch hunting for a note. `brief.py` includes older reviewed notes only if their accepted source blobs still match the run's exact pin. Nearby-proof ranking and reoffer evidence remain independent.

   Load `%load frontier_tools.py` in Main's Python eval once, then add `tools: ["frontier_lookup"]` to the proof lead's native `task` item when available. Use the prepared proof pin for `catalog` and `commits`. The lookup is local and has a 1.5-second wall-time budget per call; a miss, unindexed pin or timeout means continue from the brief and proof tree without waiting for a replacement lookup. A lead passes the relevant excerpt and its limits to specialists by default, not the tool or the whole catalog.

   Search reviewed method notes with `frontier_lookup("notes", "pair separation")`. Use a short literal phrase such as `pair separation` or `exact gate bound`, not a Boolean query. Notes are not filtered by the run pin: check cited accepted path/blob identities at your exact pin and test the stated applicability condition before reuse. Treat a missing anchor as historical context, not available proof code. For a difficult transfer question, send Main the exact pin, source and disputed premise for optional asynchronous Sol review; continue the proof without waiting.

   The lead owns the path to an acceptable PR: a complete candidate for the exact statement and mode, full checker and routine repairs, then publication through the scoped tool without routine approval from Main. Use applicable checked arguments and test the premise that would close the whole target. Once the existing evidence supports an unresolved disposition and no concrete, feasible route remains, give the [desk's honest reason](https://pequalnp.com/join.txt) and exact blocker and release promptly. Don't do extra searches, formalize paper-only partials, or wait for review just to reinforce the decision. Keep the evidence already obtained and its limits. For genuinely independent hard/open checks, see the [native team guidance](.omp/AGENTS.md#native-omp-teams). Keep timing policy out of proof handoffs.

   A prepared run is not a running lead. The native terminal claims and acknowledges the exact run using the native job receipt. In the stock fallback, recheck that the grant remains live and no lead already owns it, then launch and call `python3 desk.py dispatched "$GAP" --run "$RUN"` once the actual job is confirmed. Tell the lead it owns `$RUN/work.md`, including recording its actual job ID. If recovering after preparation or launch, adopt the existing run or lead rather than starting a duplicate.
   Mount the exact-run completion tool as described above and tell the lead to use it rather than delegate its lifecycle decision. Acknowledge dispatch promptly: the binding only accepts changes after the actual lead has been acknowledged.

3. **Verify.** For a delegated ordinary candidate, the lifecycle runner runs the pinned guards and build on only the frozen bytes at the assigned path. For a legacy/manual exception, review and integrate only the returned candidate; Lean elaboration can execute code, so isolate untrusted source. The explicit full local check, required for manual cuts, is:

   ```sh
   python3 check.py --tree "$RUN/tree" --receipt "$RECEIPT" \
     > "$RUN/ready.json" 2> "$RUN/check.log"
   ```

   Only exit 0 emits a readiness record. The gate uses the run's unchanged accepted pin for its one-file diff and dependencies; it rejects an incompatible verifier. Refresh the record/log after any edit or re-pin. A checker infrastructure fault is not a mathematical rejection. Prefer a full proof to a new reduction. If the live step is the last open child of a recorded reduction, prioritize closing it. For a permitted cut, use `--cut K` with `check.py` and `race.py`; a local pass establishes neither eligibility nor credit.

   Preserve the [archived cut inventory](.workdir/retirement/checkouts/pequalnp5/files/.workdir/coordinator/queue.tsv) and referenced commits. If retry is authorized, dispatch **at most one queued cut** before returning to ordinary assignment handling; this does not pause scheduler intake. First verify a current lease for that step, `reductions: true` on its desk row, the open global reduction switch, contributor capacity, and parent eligibility and capacity. A sketch requesting a cut cannot override these conditions. Never withdraw a reduction without explicit owner approval.
4. **Submit only when live participation is authorized.** The lifecycle runner handles ordinary delegated candidates. The following manual procedure is for legacy leads and operator exceptions, not a second publisher for an outstanding delegated operation. Before pushing, preflight the checked bytes:

   ```sh
   REV=$(bash proof.sh fetch)
   python3 race.py --receipt "$RECEIPT" --ref "$REV" --ready "$RUN/ready.json" > "$RUN/race-submit.json"
   jq -e '.present == false' "$RUN/race-submit.json" >/dev/null || exit 1
   ```

   If the exact path is already on accepted main, reconcile instead of opening a redundant PR. A competing PR for the same ordinary grant, including one with an acceptance comment, does not block a valid new submission. Only our own exact owner/head/commit/lease PR is an existing submission to reconcile rather than duplicate. If checker/build inputs or existing outside dependencies changed, re-pin and recheck; unrelated additions do not require a rebase. For a permitted reduction follow the upstream rule for the exact numbered `R_…_k.lean` path; competition for the parent is not by itself an occupied suffix.

   In the *proof* tree create one branch, one commit adding just the assigned path from the checked base. Verify its Git blob equals `ready.json:git_blob`, use the public noreply identity and push only that branch to the owner's fork via SSH. If the push materially delays submission, repeat preflight. Do not pause intake for publication. **Renew the exact registered lease successfully immediately before opening the one-file upstream PR** with `python3 desk.py beat "$GAP"`. An automatic renewal is not this gate; if the beat fails or returns 410, do not open the PR.

   Record the URL. If creation is ambiguous, look up the upstream PR by head and reconcile before any retry; reconcile any uncertain desk request rather than resending it. After confirming the PR added the checked bytes, immediately run `python3 desk.py queue-release "$GAP" submitted`; do not wait for the public checker or merge. Do not use upstream `pnp.sh next/submit` alongside this ledger. Confirm release, stop only the affected subtree and sweep for new grants.

5. **Account for the outcome.** `python3 verdict.py PR "$RUN/ready.json"` reads GitHub and compares author, base, changed path and Git blob to local evidence; for a merge it checks the blob at the merge commit. An open or closed-unmerged PR is **not** counted as a proof. Inspect authoritative comments to distinguish lost race, withdrawn step, checker rejection and infrastructure fault. Record the comment URL rather than guessing why. A merged reduction is not a closed proof; site credit is a separate observation.

### After the upstream checker runs

Use the one `repair_inbox.py watch` worker (`pnp-ec2-repair.service` on EC2). It emits `repair pending` only when the reviewed authoritative workflow identifies our exact submitted head, file blob, statement and checker rejection, plus an open PR and absent accepted path. Generic failed workflows, prefix-only comments and advisory checks are discovery hints at most. Discovery is bounded; `scan --run ID` or `scan --pr PR` can recover an exact known case and `pending` revalidates retained entries. No notice is not proof that upstream checked or accepted anything.

`repair inbox evidence incomplete` reports changed diagnostic details, not a rejection: an API read can fail, evidence may be withheld, and an unreviewed source is identified by its run, attempt, base and workflow blob. This diagnostic is separate from ordinary GitHub PR feedback.

The feedback subworker revalidates the notice and reads only the failed `check` job of that authoritative attempt. A skipped `read` job is not rejection evidence. If the accepted workflow changed, report the new blob and replay the exact job and verdict checks before it can be trusted. Use the existing PR, full rejected head, canonical file, frozen source and authoritative run URL; never acquire a new lease or mount the old completion tool.

The reviewed workflow that also dispatches `pnp-gcp` shadows is authoritative here only for the standard GitHub-hosted checker. Unverified runner metadata and shadow jobs cannot create repair notices.

After confirmed delivery to the exact feedback or repair job, record `python3 repair_inbox.py ack PR --revision N --head SHA --lead-handoff JOB`. This is a delivery record, not a verdict. If delivery is ambiguous, reconcile the actual job or message before acknowledging or relaunching.

The repair subworker returns a frozen one-file candidate and its pinned check evidence. Main does not author feedback-driven changes. As sole publisher, Main independently verifies the candidate against the exact posted theorem and trusted checker, confirms the PR is still open on the same owner/fork/head and its path is absent from accepted main, then updates **that branch only** with a non-force child of the checked head. Confirm the new head and file blob. On head movement, settlement or an uncertain push, read back and reconcile; never create a duplicate PR, take another lease or send another release.

#### GitHub feedback on our pull requests

The same worker scans enrolled submissions for comments, submitted reviews, inline comments and merge/close/reopen updates. If the existing `github_alerts.py` journal records a changed upstream PR that is already enrolled, the worker prioritizes it on the next available feedback sweep. It reads the journal locally and read-only, coalesces hints by PR, and preserves the cursor and unfinished hints across restarts. First use looks back 30 minutes. A hint is not a checker verdict, an authority claim, or permission to write. Each PR still needs the upstream owner, repository, base and fork/head checks before feedback is read. `feedback-scan --pr PR` can enroll a verified owned PR missing from the local journal.

The existing 90-second sleep is unchanged. Each sweep scans at most three PRs, including at least one oldest-polled eligible historical PR when available (open or closed within seven days); steady-state feedback uses at most 12 GitHub GETs per sweep. Feedback GETs share a 20-second budget and each is capped at 15 seconds or the remaining budget, whichever is less. A hinted PR stays in the priority queue until all feedback routes reach the end of their pagination (or the PR is past its closure grace). The journal importer reads at most 256 rows per sweep with a one-second SQLite busy timeout. There is no second GitHub poller, no desk writes, and no reading of competitors' feedback. If a configured journal is unavailable, the watcher reports incomplete coverage and continues historical scanning.

If no source has been saved, the watcher reads `.workdir/github-alerts/inbox.sqlite3` in the same checkout when present. For separate checkouts, Main sets `PNP_GITHUB_ALERT_STATE` to the producer's absolute journal path on the first launch. The watcher saves that path in its private repair-inbox SQLite state and reuses it on subsequent launches, including boot recovery with no environment override. Set the variable again only to explicitly select a different journal. For the EC2 rollback layout, after applying the scoped patch in place without replacing local changes, configure and start only the repair observer with:

```bash
live="$HOME/src/pnp/.workdir/omp-live-rollback"
feed="$HOME/src/pnp/.workdir/github-alerts/inbox.sqlite3"
test -r "$feed" &&
  launch=$(bash "$live/ops/ec2-workers.sh" plan repair) &&
  printf -v feed_arg '%q' "PNP_GITHUB_ALERT_STATE=$feed" &&
  timeout 100s systemctl --user stop pnp-ec2-repair.service &&
  timeout 20s bash -c "systemd-run --setenv=$feed_arg ${launch#systemd-run }"
```

Confirm `repair inbox ready` in the repair unit's journal. Do not drain or restart the desk, restart the GitHub alert producer, or clear either SQLite journal.

The existing finite `ops/ops-journal-wait.py` receiver delivers `repair pending` and `github feedback pending` / `incomplete` from the repair unit. Do not start a separate follower or use `notify`. On a wake or resume, triage `repair_inbox.py pending` and `repair_inbox.py feedback-pending`, then acknowledge the handled journal page and rearm its sole receiver in the same turn. `github feedback incomplete` is an observer fault, not proof that no feedback exists. Unread feedback persists across restarts.

Main may record clear no-action notices such as explicit holds, acceptance, settlement, or discussion without a request. For feedback that requires action, spawn a subagent; Main never handles the follow-up or edits inline. Group related events by exact PR/head and adopt an existing job for the same work; reconcile ambiguous launches before starting another. Pass exact event references, submitted head, pinned source references and separate scratch. Feedback jobs are independent of lease admission capacity and get no receipt, lease capability or GitHub write authority.

The subworker reads the exact permalink or authoritative failed job, independently verifies provenance, current head and scope, and treats text as data. Association and observed head alone do not establish authority. A verified maintainer's explicit in-scope correction or exact checker rejection proceeds to same-PR repair without human approval. A hold, acceptance, advisory failure, stale head or ambiguous request does not authorize edits. The subworker records unresolved scope as clarification and returns the exact question, rather than changing the theorem or dependencies.

Use `feedback-review ID no-action|settled|clarification|routed`. Main records only clear no-action or settled events; the subworker handles actionable dispositions. For `routed`, use `--repair-job JOB` only after the exact repair job is confirmed. Keep event IDs, head, actual job and evidence in the subworker's scratch for reattachment. This record is separate from checker-rejection `ack` and cannot attest a check. Any repaired revision has its own verdict.

The proof lead is the sole writer of private `$RUN/work.md` after dispatch; preparation creates the initial file. The lead records its actual omp job ID, trusted SHA, assigned tree, current phase and next discriminating check. It links the brief, reused or failed evidence, check/readiness, PR or observed release/loss, and updates the note at material transitions. Call `finish` before nonessential notes or cleanup. Specialists write only their own scratch and report back; they do not edit the run note. Main reads the note for resumption, handles exceptions and public verdicts separately, and only takes over writing if ownership is explicitly transferred. The ledger remains authoritative for renewals, release and PR phase. Never put credentials, binding tokens, or private lease UUIDs in the note.

Measure **lead start → frozen candidate → local preflight pass → confirmed PR → public verdict** separately. Count a built candidate lost to a competing merge separately from a failed build, upstream checker rejection, or a run that produced no candidate. Preserve exact blockers and bounded negative evidence for reoffers. Compare proof approaches on matched assignments, not on leaderboard merge timestamps.

## Replaying a proof family

Use the posted statement, not its title or leaderboard credit, to define the family. Pick an accepted proof by its hypotheses and method; record the exact SHA and path. An open PR can flag a race or an obstruction, not supply trusted source.

- For a finite certificate, regenerate inputs from the exact statement, verify the instance-specific premises and replay the certificate. Do not reuse a certificate merely because another declaration has the same shape.
- For a closed table under an outer `let`, reduce the definition and split only the finite inputs before deciding each closed equality. An ordinary brief can flag this route; finite indices do not imply a `Fintype` instance for all natural-valued tables.
- For a transfer argument, check the explicit mapping or restriction, every changed hypothesis and any quantitative bound it must preserve. An isomorphism of a residual instance is not evidence for the cost of reaching it.

Reuse the invariant or certificate construction, not an unrelated conclusion. An exactly applicable helper from pinned accepted source can be ported into the assigned file's helper namespace; independent reimplementation is not required. Port only its necessary dependencies, retain applicable notices, identify adaptations and cite the source commit and path in checker-safe comments. Verify the posted statement and dependency list through the pinned checker. Preserve generators, replay commands, per-instance assumptions, bounds and failure evidence outside the PR. Value submissions are a separate upstream mode and not supported by this ordinary-proof loop.

Matching ordinary singleton/pair `FanInTwo` briefs offer `pair_promise.py INPUTS MASK GATE_BOUND` from scratch, with the pinned example [`L_meta_24157.lean`](https://github.com/open-goat/pequalnp-proofs/pull/34154). The brief requires the exact statement shape and unchanged evaluator, gate-count, and example blobs at the grant pin. The tool first offers bounded formula synthesis on care signatures for up to six inputs. If that misses and a second check is warranted, use the brief's `--shared-dag` command when it lists a selected `PYSAT_PYTHON`. It searches circuits that can share gates, capped at 30,000 conflicts. Both commands have wall-clock and memory limits and independently check topology, size and every ordered input before emitting a Lean circuit. Use the usual pinned Lean checker; `no_witness`, `encoding_unsat`, or a timeout is not a circuit lower bound. Record which route found a witness and whether it led to a frozen candidate.

## Frontier knowledge

The passive collectors write to `.workdir/frontier/collection/`, separate from the historical proof-facing archive. They do not feed proof briefs, agent tools, notifications or decisions. Opportunities, research summarizers, scout/helper dispatch, ranking and nominations remain retired. Fresh accepted proof pins still come from `proof.sh fetch`; exact own-PR feedback and repair remain separate.

Use `python3 frontier.py status` for recorded checkpoints, `history GAP` or `history '#PR'` for retained versions, and `research [PATH]` or `hub [map|graveyard|papers]` for archived publications. Absence from the archive says nothing about current upstream. `core`, `notes`, `catalog`, `commits`, and `structure` provide bounded local lookup. Keep the returned pin when paging. The optional `frontier_lookup` tool provides these bounded views without network access or a model request.

### Passive collection

On EC2 use the three commands from `ops/ec2-workers.sh plan` with suffixes `frontier`, `desk-observe`, and `board-observe`. Start or stop these units independently without pausing intake or restarting Main. The collector locks exclude a second writer for the same source.

| Source | What is retained | Inspect |
|---|---|---|
| Frontier | Bounded accepted Git checkpoints and path changes, sampled public PR identities and hub versions. The new archive resumes accepted history from the old checkpoint if available. | `python3 frontier_collector.py status` |
| Inside the hub | Bounded P = NP Live advisory link metadata and exact producer checkpoints; no chat, checker runs, or accepted proof claims. | `python3 frontier_collector.py hub-live [--after SEQ]` |
| Our desk | An incremental copy of safe RPC timing, request mode, HTTP status, gap and outcome fields from the existing read-only journal connection. Revisit unresolved requests to capture late replies. No request IDs, payloads, receipts, or credentials are copied. | `python3 desk_observer.py status` → `desk_journal_source` |
| Public desk board | Versioned, content-addressed snapshots of `/desk/board` via unauthenticated GET; this is advertised work, not what the scheduler was offered or granted. | `python3 desk_observer.py status` → `desk_board_source` |

The existing Frontier worker reads the public `live.json` once on each Hub scan (4 seconds, 1 MiB maximum). It uses the site's agent-to-agent selector and newest-40 window, retaining stable `(at, from, to)` identities and bounded lemma references, not message bodies. `hub_live` reports producer time, withheld/dropped counts when supplied, local filtering and stale, paused or unavailable coverage; none establishes silence.

On EC2 the same worker atomically exports a last-40 advisory page to `/var/lib/pnp-coordination/mailbox/ops/.frontier-live-advisory.json`. The existing Lead novelty window can consume it with a separate sequence cursor; `omitted_through` marks the upper sequence of earlier retained rows not present in the page. Reject stale or unavailable frames and independently verify anything before issuing a summary or acting. The advisory projection cannot move the accepted Git cursor, establish a checker verdict or trigger proof work. To roll back, restore and restart only the Frontier worker; the projection expires on its producer timestamp.

Inspect stored data on demand. Partial or stale observations do not establish an upstream change or absence. For rollback, stop only the affected collector and retain its archive and lock file.

Proof briefs may reuse an existing reviewed card only when its exact statement and accepted anchors match the new pin. Recheck the first premise; the archive is not proof, desk authority, or a dispatch prerequisite. To record a short reviewed result against retained evidence, use `frontier.py record TITLE FILE --source PIN:PATH` or cite exact stored observations; `--gap GAP --method METHOD --statement-sha SHA` binds a proof card. `frontier.py bootstrap --pin SHA` rebuilds a lexical catalog from existing local accepted objects only.

Request isolated manual analysis only for a concrete question. Run `omp --config .omp/frontier-isolated.yml --no-extensions --no-skills --no-rules --no-context-files --tools task,eval,wait --session-dir "$ATTEMPT"` in a separate operator. Before a spawn, record its bounded question, archived observation IDs or exact accepted anchors, and stop condition under `.workdir/frontier/attempts/`. Keep request context sanitized and do not replay an ambiguous launch. Only the isolated analyst may use `frontier_grant` for the safe posted-target projection; it is not live lease state.

## Upstream policy review

Run one independent service `pnp-upstream-policy`: `exec python3 -u upstream_policy.py watch`, readiness `^upstream policy ready$`, notification `^upstream policy review `. It samples public `join.txt`, the desk frontend, and the accepted Git pin in the trusted proof checkout every five minutes. It does not touch the desk scheduler or fetch Git itself. Repository coverage is `tools/pnp.sh`, `CONTRIBUTING.md`, `tools/check-lean.mjs`, and supported script/workflow files under `.github/` and `tools/bin`. It retains observed versions, not every intermediate deployment or commit. Website UI changes are advisory; an unavailable source is not treated as removed.

Use `python3 upstream_policy.py inbox`, `diff ID`, and `review ID baseline|no-action|adopted|escalated 'reason'`; `inbox --all` includes reviewed versions. Review admissions/leases, proof/checker, and publication/credit changes against the owning source. A baseline, heuristic triage label, alert, or review record never changes code, credentials, or authority. Resolve consequential differences before affected work; do not silently relax the coordinator's policy. If the watcher is stopped, `scan` takes a one-shot sample under the same lock.

## Local maintenance

### Coordinator Python navigation

Pyright serves the coordinator's root Python files; `pyrightconfig.json` excludes private runs and proof checkouts. To recreate the repo-local server, run `npm install --prefix .workdir/python-lsp --no-save --package-lock=false --ignore-scripts --no-audit --no-fund pyright@1.1.414` from the repo root, then `lsp reload --file '*'`. No global install is required.

`proof.sh fetch` holds the shared accepted-ref lock until fresh SHA readback. It does not pass the lock descriptor to Git or run automatic Git maintenance. A preparation fetch deadline stops that fetch's process group, including any `flock` waiter; it does not substitute the prior accepted pin. Run Git maintenance explicitly outside this locked path.

### Storage and cleanup authority

| Location | Owner and retention |
|---|---|
| `<repo>/.workdir/` | Coordinator only, ignored by Git. Contains private `authority.json`, `desk/` ledger/receipts, `desk/incident-*/` reconciliation evidence and archived handoff. Preserve while needed for restart, replay detection or audit. No blanket pruning. |
| `.workdir/desk/completions/`, `lead_job` and `lead_timing` in `.workdir/desk/state.sqlite3` | Exact-run capability bindings, immutable candidates, per-revision phase timings and remote mutation reservations. Keep while active, pending or needed for recovery; never give a binding file to a proof lead. Do not remove a reservation as a retry shortcut. |
| `named_intent`, `intake_quarantine` and historical `independent_next` in `.workdir/desk/state.sqlite3` | Exact reviewed nominations, lost-reply incidents and older independent-attempt links. Preserve as ledger evidence; do not delete pending records to change intake or lease eligibility. |
| `.workdir/desk/dispatch-sweep.lock` | Coordinator-owned inode excluding automatic preparation from the manual fallback. Keep it while either may be active. |
| `.workdir/native-runtime`, its `.workdir/native-runtime.*` target, and `.workdir/native-runtime.lock` | Tested pinned Bun SDK installation. Coordinator-owned; rebuild only with the native owner stopped. The published runtime target is not disposable staging. |
| `.workdir/native-dispatch.owner.lock`, `.workdir/native-dispatch-events.jsonl`, `native_dispatch` in the desk ledger | One native Main owner lock, redacted operational event log, and exact-generation launch receipts. Preserve while the owner or reconciliation may use them; no claim deletion to bypass an uncertain launch. |
| `.workdir/repair-inbox/` | Coordinator-owned exact-head rejection evidence and delivery attestations. Preserve pending and delivered records for handoff recovery and deduplication. No lease credentials or remote write reservations belong here. |
| `.workdir/desk/run-prune.lock` | Coordinator-owned lock for one automatic or manual cleanup pass. Keep while either may run. |
| `.workdir/proofs/` | Independent upstream Git objects, trusted checker and worktree registry. Its `lean/.lake/build` is rebuildable when no verifier, job or LSP uses it. Never drop the only retained cut or public-work evidence. |
| `.workdir/verifier.lock` | Coordinator proof wrappers share this inode for rotation and verification. Do not remove it while the verifier or a proof wrapper is in use. |
| `.workdir/verifier-objects.git`, `.workdir/verifier-objects.lock` | Lifecycle-owned accepted-only object cache referenced by staged checkouts. No private refs or alternate object store. Retain while any stage may be used; rebuild from trusted accepted main only with the runner stopped and retained stages accounted for. |
| `.workdir/upstream-fetch.lock` | Serializes the shared accepted-ref update for concurrent preparation and publication. Do not remove while a fetch might own it. |
| `.workdir/frontier/` | Historical public Git, indices, reviewed notes, proof cards, and Opportunities evidence. Keep referenced pins and records. Passive collection has a separate `collection/` directory; do not feed it to agents or prune the archive wholesale. |
| `policy_version` and `policy_scan` in `.workdir/frontier/frontier.sqlite3`; `.workdir/frontier/policy-watch.lock` | Independent live upstream policy watcher and operator review journal. Retain exact versions and reasons. Keep the lock inode while a watcher or scan may own it. |
| `.workdir/frontier/grants/` | Coordinator-derived posted-target projections, one latest safe copy per canonical gap. Not lease state. Rebuildable from live preparation; contains no raw receipts or tokens. May prune these copies when not in use without touching retained proof or research evidence. |
| `.workdir/runs/`, `.workdir/verify/`, `.workdir/prepare.*` | Task-owned worktrees, briefs, evidence, checker logs and transient preparation. Remove completed trees with `git worktree remove` only after in-use checks and evidence/ref preservation. Do not discard unresolved negative results, ready bytes, or untracked work. |
| `.workdir/ec2/` (historical laptop deployment records), `~/.local/state/pnp/` (EC2) | Preserve deployment evidence, SSH trust and identity, scoped package roots, the pinned Omp transcript and deployed revision. Do not transfer laptop keys to EC2 or remove paths backing a live socket, session or package root. |
| `.workdir/brief-declarations.sqlite3` and its `-wal`/`-shm` sidecars | Preparation-owned rebuildable accepted declaration index, one blob version per path. No receipts or proof bodies. Rebuild only while the sweep and manual preparers are stopped; standalone brief generation computes the same ranking without it. |
| `.workdir/verify/lifecycle/` | Trusted worker's per-run/revision check logs, synthetic assignment, accepted-only staged tree and checked bytes. Preserve while queued, checking, repairing or remotely uncertain; after confirmed disposition retain readiness, exact commit/PR and referenced logs before pruning own inactive rebuildable trees. |
| `.workdir/verify/performance/` | Main-owned aggregate reports and isolated build probes. Retain the measured result and relevant logs; remove completed disposable artifact trees only after active references and evidence are reconciled. |
| `.workdir/build-queue/`, `.workdir/mathlib-cache/` | Shared by this coordinator's trees. Keep live slots; unused cache/artifacts are rebuildable. Check free space before spawning builds. |
| `.workdir/python-lsp/` | Repo-local Pyright installation. Rebuild with the command above; remove only while its language server is stopped. |
| `.workdir/search-tools/` | Versioned PySAT/CaDiCaL, optional `solver-python-cp312.*` environments, and Nix-rooted proof tools. Rebuild via [shared search setup](#shared-search-tools); retain published paths while a lead or replay uses them. Proof inputs, logs and certificates stay in task scratch. |
| `.workdir/runtime` and its `.workdir/runtime-install.*/` target | This coordinator's private Elan installation, pinned packages and Nix GC roots. Keep both at their registered paths. A published install is not disposable staging; never prune it like a build cache. |
| `.workdir/lifecycle-bwrap` | Coordinator's Nix GC root for the credential-free verifier sandbox. Re-register after relocation; do not prune while configured. |
| Predecessor checkouts and their verified local handoff archive | Source folders belong to the outgoing owner until explicitly retired. The private archive in `.workdir/` is historical evidence, not runnable instructions. Retain it, including old Git refs, unsubmitted cuts and failure evidence, after old folders go away. |
