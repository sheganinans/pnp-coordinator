# PNP coordinator

`pnp/` is the operator repository. Omp runs here. The public proof repository is a **separate checkout** at `.workdir/proofs/`; a public PR must never contain coordinator code, receipts, notes or setup files. No external daemon, Linear integration, Pi installation or global configuration is needed. Start with `python3 desk.py status`. A fresh install is **standby**, not permission to join or start the supervised scheduler.

Use the [project glossary](GLOSSARY.md) for roles, Frontier and Recovery terms, and proof milestones. A **Proof Worker** handles a leased proof; a **Recovery Researcher** runs an independent Recovery study.

In status reports use [readiness and hold terms](GLOSSARY.md#readiness-and-holds): name the observed milestone or gate instead of reporting bare “ready” or “held.”

## Resume after compaction

1. Read `python3 desk.py status` (private ledger, no network) and `proc://` (actual omp jobs and services). Check `intake_armed`, identify the actual scheduler and proof leads, and read the scheduler's recent output. A same-owner scheduler restart retains the ledger's arm state; neither a saved job ID nor that flag proves the process is alive.
   On EC2, use `bash ops/ec2-workers.sh status` and the [EC2 recovery procedure](#ec2-worker-recovery). The workers run under user systemd, not Omp. `proc://` still shows native leads; don't mistake exited Omp services for stopped replacements. The private `.workdir/ec2-live-cutover.json` records the handoff, not current liveness.
2. Reconcile scheduler alerts and pending operations before starting or resuming the affected work. Match every held grant, including those in `status`'s `undispatched` list, to its private run record, last confirmed renewal and actual proof lead. Use the gap ID and grant time to distinguish reoffers. A dispatch marker is not proof of liveness, and a missing marker is not permission to start a second lead; legacy registered grants also start out unmarked. Confirm the lease again before restarting proof work if continuity is uncertain. Use `desk.py recover --help` to reconcile recorded desk requests from evidence, and look up an uncertain PR by its upstream head. Do not replay either action blindly or target a guessed gap ID.
3. Resume the [live loop](#one-assignment-end-to-end) only under the current owner's mandate. Adopt the live scheduler or replace it only after confirming the old process is gone and reconciling interrupted requests. Before arming, identify every held lease and actual lead; reconcile unknown ownership, ambiguous launches and expired grants. To prepare or dispatch a known live grant under native Main while pausing intake, set `desk.py drain`, verify and arm under the drain, then confirm its exact receipt before `desk.py undrain`. `disarm` still permits releases and renewals but blocks new automatic preparation and publication. A full owner pause requires stopping the scheduler, lifecycle runner and preparation sweep and reconciling interrupted requests. The ledger saying `authorized` is not new permission to start or arm.
   Adopt the authorized [lead lifecycle runner](#lead-owned-completion) separately from `desk-schedule`. Use `python3 lifecycle_runner.py status` to recover exact-run phases and exceptions. A pending push or PR is held for read-only reconciliation, not permission to replay.
   Adopt the [own-PR observer and journal follower](#github-feedback-on-our-pull-requests). On resume, triage pending IDs even if no alert arrived. Reconcile actual feedback jobs and delegate anything requiring action.
   Adopt the [local dispatch sweep](#local-dispatch-sweep) separately. Run `python3 dispatch_sweep.py status` to recover prepared assignments and held-lease exceptions, and compare against actual omp jobs. In the [native live terminal](#native-live-terminal), the host owns dispatch and no waiter is needed. In a stock Main session, adopt or arm its one `wait-ready` fallback while intake is armed.
   Adopt the single [native dispatch fault follower](#native-dispatch-alerts) in Native Main; a TUI warning alone does not wake Proof Ops.
4. Look up archived evidence only when it can answer a concrete question. `frontier.py status` reports retained checkpoints, not live upstream freshness. `frontier.py structure GAP --pin SHA` and `history GAP` query the archive; use the fresh accepted Git pin for current proof work.

### Operator tools

| Tool | What it owns |
|---|---|
| `python3 desk.py --help` | `status` reports live lease records, undispatched grants, queued releases and pending requests. `dispatched GAP --run RUN` acknowledges a prepared lead confirmed by Main. `receipt` exports a private grant; `recover` reconciles a request. The single `schedule` process owns renewal, queued releases and intake. `queue-release GAP REASON` records an operator decision without contacting the desk. `beat` and `release` are one-shot operations; `next [--hard]` requires the scheduler to be stopped. |
| `bash proof.sh help` | `fetch` refreshes accepted `upstream/main` and prints its SHA without moving the verifier checkout. `verifier SHA` rotates and warms the trusted verifier between checks. `attach` connects the pinned runtime; `PNP_TREE="$RUN/tree" bash proof.sh build MODULE` is a queued diagnostic, not a verdict. |
| `python3 dispatch_sweep.py watch\|status\|wait-ready` | `watch` prepares eligible grants independently; `status` shows local held-lease state; `wait-ready` returns prepared assignments without relying on service notifications. None starts or acknowledges a Proof Worker, releases a lease, or calls the desk. |
| `python3 prepare_grant.py GAP` | Manual path only while the sweep is stopped. Prepares one live, undispatched lease, including a private exact-run completion binding, or reports an already-settled path. No desk calls, lease actions or worker launch. |
| `python3 brief.py --help` | Turns the private receipt, trusted Git ref, and selected prior evidence into the worker brief. The worker gets the brief, never the receipt. |
| `python3 race.py --help` | Checks the exact assignment or cut path and optional readiness compatibility on accepted Git. No desk or GitHub PR calls. |
| `python3 check.py --help` | Verifies a candidate on its own trusted pin with a compatible pinned verifier; records both SHAs and the checked blob in `ready.json`. |
| `python3 lifecycle_runner.py --help` | Runs, inspects and reconciles the trusted worker for lead decisions. `status` shows per-revision phase timings; `retry-check` handles local checker faults before publication. The worker uses credential-free Bubblewrap for verification, then can push, perform the final exact beat, open/confirm the PR and queue `submitted`. |
| `python3 throughput.py --hours 6` | Read-only cohort conversion and stage latency from the local desk journal; no desk or GitHub calls. |
| `python3 verdict.py PR "$RUN/ready.json"` | Read-only comparison of the upstream PR with the submitted trusted-check record. Does not open, retry, or release anything. |
| `python3 frontier.py --help` | Reads and annotates the retained archive. `status` reports recorded checkpoints, not current upstream freshness. |
| `python3 prune_runs.py plan\|apply\|watch` | Preview or remove rebuildable detached proof worktrees after confirmed release and one hour of retention. Leaves notes, evidence, candidates and archived pins intact. |
| `python3 handoff.py --help`, `python3 runtime.py --help` | Predecessor archive/activation and private Lean runtime migration. Not normal intake or compaction steps. |
| `python3 repair_inbox.py --help` | Observes bounded authoritative GitHub logs for exact submitted-head rejections, retains pending handoffs, and records explicit delivery. No desk or GitHub writes. |

## Handoff before live use

Do not operate through both coordinators. The outgoing session owns its work until it parks; this repo does not stop it, renew for it, or discard its reductions. Before anyone removes the old folders, get a written handoff confirming that the outgoing intake, lease renewals, proof leads, grandchildren and PR operations have stopped, outstanding requests and leases are reconciled, and all five checkouts are quiescent. Keep prior source trees intact until their **verified local archive** and this folder's independent Lean runtime are both in place. A plain Git clone does not back up ignored `.workdir/` data.

**Outgoing operator:** reconcile and stop first. Only then set the old `.workdir/coordinator/owner` to `parked`, leave no pending request, registered active lease, `current_leases` or `live_jobs`, and give the successor a private written handoff. Keep all five folders, including ignored files. Check the archive exclusions in `handoff.py`: any unique result kept in a build/cache/toolchain directory must be preserved as evidence outside those exclusions before confirming quiescence.

**Incoming operator:** with the written note in `.workdir/outgoing-handoff.txt`, run:

```sh
python3 handoff.py inspect
python3 handoff.py snapshot --handoff .workdir/outgoing-handoff.txt --confirm-quiescent
python3 handoff.py inspect
```

The second `inspect` must say `archive: verified`. `.workdir/retirement/` contains the checked inventory, frozen queue, dirty and untracked files, Git objects/refs and a bundle of held reductions. Source scripts and Git config are inert evidence. Take a private backup before retiring the only original. If a source is missing or verification fails, stop; do not treat a partial snapshot as a backup. Retirement does not require live participation. Only when separately authorized, `python3 handoff.py activate --confirm-activate` verifies the **local** archive, installs its replay denylist and intake/beat time floor, and enables future desk commands. Activation itself does not call the desk or GitHub and does not override an owner pause.

### EC2 standby terminal

The EC2 standby has no desk or publication authority. Keep NixOS host configuration separate. Install the trusted Nix closures for Omp, tmux, Python and Git, with GC-root links named `omp`, `tmux`, `python`, and `git` in the dedicated account's `~/.local/state/pnp/runtime/`. Use a non-admin account with SSH key access and a lingering systemd user manager. The checkout at `~/src/pnp` gets committed code only from the [private coordinator repository](https://github.com/sheganinans/pnp-coordinator), never from the public proof fork. Profiles, transcripts, credentials, untracked files and `.workdir/` state are not Git payloads.

EC2 uses its own GitHub **read-only deploy key**, generated and kept in `~/.ssh/pnp_coordinator_deploy_ed25519`. Checkout-local `core.sshCommand` selects that key, disables agents and forwarding, and requires the known `github.com` host key over `ssh.github.com:443`. The proof fork has separate SSH and GitHub API credentials; do not reuse them for coordinator deployment.

For a standby code update, select a full coordinator SHA. On the standby host, verify standby authority and a clean checkout, then fetch private `origin`. Confirm the SHA is on `origin/main` and is a fast-forward from the deployed commit. Stop only the standby terminal, fast-forward to that SHA (`git merge --ff-only "$REV"`), and record it in `~/.local/state/pnp/revision`. Restart the standby terminal and verify the revision and reattachable pane. Never use this procedure on the live owner.

Keep the EC2 Omp profiles separate from the laptop's global configuration. Do not install the custom Linear extension or copy any laptop extension or MCP config. Install `ops/ec2-mcp.json` as the active profile's `agent/mcp.json` with mode `0600` for both `pnp-standby` and `pnp-live`. Use `--config ops/ec2-isolated.yml --no-extensions` on both coordinator launches. This blocks ambient extensions and foreign CLI discovery, rejects project MCP config, and denies `lacuna-research` while retaining native tasks and project rules. Verify the running tool and MCP inventories before enabling live work.

Install `ops/ec2-live.yml` as `pnp-live/agent/config.yml`; `.omp/` contains project guidance, roles and LSP configuration. Sign in to the approved Codex accounts in the isolated profile (`OMP_PROFILE=pnp-live omp login openai-codex-device`). Resume the chosen Main transcript to preserve thinking and service-tier overrides. Before arming, verify the effective Main and native proof lead model route; a fallback model in an unauthenticated rehearsal is not a valid production route.

Install `ops/pnp-standby.service` into `~/.config/systemd/user/`, reload the user manager, then `systemctl --user enable --now pnp-standby.service`. Inspect from SSH without opening a second Omp process:

```sh
cd ~/src/pnp
ops/standby.sh status
systemctl --user status pnp-standby.service
~/.local/state/pnp/runtime/tmux/bin/tmux -S "$XDG_RUNTIME_DIR/pnp-standby/tmux" attach-session -r -t pnp-main
```

Omit `-r` only when taking the keyboard; detach with `Ctrl-b d`. After Omp persists its first session, pin its exact JSONL basename from `~/.local/state/pnp/sessions/` with `ops/standby.sh pin-session FILENAME`. On process restart the service uses `--resume`, not `--restore`. If no session is pinned and history already exists, it refuses to silently start a second session. `ops/standby.sh status` distinguishes a dead pane from a live one and inspects the redacted local desk state. This service refuses to launch with `.workdir/authority.json` present. Before any separate live cutover, stop the standby unit and reconcile the outgoing owner.

### Native live terminal

Prepare the exact Omp 19.1.0 SDK on the standby host with `bash ops/native-main.sh prepare`. This installs a frozen private runtime without starting Omp or acquiring desk authority. Only after the one-owner handoff, stop the standby, select the exact Main JSONL under `~/.local/state/pnp/sessions-live/`, and run `bash ops/native-main.sh run "$SESSION_FILE"` in the owner's persistent tmux terminal. Attach to that pane, not a second Omp process. Verify the resumed transcript, model and thinking, native tools, and absence of external MCP. Start or adopt the existing services separately; the wrapper starts no services and does not arm intake.

The native host observes the sweep's local status, mounts the exact completion tool (and optional frontier lookup), and starts one native background task in that Main without a model turn or a second desk caller. `.workdir/native-dispatch-events.jsonl` shows `attached`, `blocked`, faults and exact receipts. `dispatch_sweep.py status` projects `dispatch-reserved` (before invocation), `dispatch-invoking` (may already own an actual child) and `dispatch-stale` (actual receipt could not acknowledge that generation). Compare the exact run and session with native jobs and retained transcripts. A pre-invocation `reserved` claim can resume in the same transcript; an `invoking` claim never automatically retries after a restart. An actual native receipt can be recorded idempotently using `python3 native_dispatch.py record RUN ATTEMPT SESSION JOB AGENT` after Main verifies that child against the exact attempt. Without evidence, preserve the fence and resolve the exact lease through the normal operator path; absence from the job list does not justify replay.

Manual launch and this native host are mutually exclusive. Stop the native terminal and reconcile outstanding claims and leads before starting a stock Main fallback; do not use the manual waiter merely because a native event is delayed. Keep the same one scheduler, one preparation sweep and one lifecycle runner.

For an authorized non-EC2 stock-to-native migration, `bash ops/native-main.sh check-local "$SESSION_FILE"` verifies the local session-directory mapping without opening the transcript. Disarm, let held leads and outstanding writes settle, then close stock Main and resume that file with `bash ops/native-main.sh run-local "$SESSION_FILE"`. Retain the scheduler, sweep and lifecycle runner. Verify `attached` before rearming; if startup fails, keep intake paused until the exclusive owner is restored.

For a planned Main restart with active leads, use `python3 desk.py drain` instead of `disarm`. This durable gate stops only new grants, including manual `next`, while allowing current grants to finish, publish, renew, and release. Wait for no active grants or publication effects; known quarantines remain fenced. Switch the exact transcript, verify its attached event and supervised services, then run `python3 desk.py undrain`. `undrain` never arms a disarmed desk or clears STOP/uncertainty.

`ops/native-proof-policy.json` controls ordering of ready runs (`ledger` or earliest `expiry` first), prior work notes (0–5), and method guidance for new leads. The host reads it through `native_dispatch.py policy` before each ready batch and records its digest on `invoking`. Validate a candidate off the active path, save the last good bytes, then atomically replace the policy and confirm its digest on a subsequent dispatch. Held leads keep their existing scope; no intake drain or Main restart is needed. An invalid update keeps the last good policy and reports `fault: policy`; an invalid initial policy blocks attachment. Restore the previous valid bytes atomically to roll back. This cannot change grants, tool scopes, receipt ownership or closeout.

#### Native dispatch alerts

Native Main shows a terminal warning and writes a durable `fault` event. Use one local Bash follower in Proof Ops with `async: true`, `timeout: 0`, and `notify: '^native dispatch alert '`. Adopt the existing follower on compaction instead of starting a duplicate:

```sh
set -o pipefail
tail -n 0 -F -- .workdir/native-dispatch-events.jsonl |
  jq --unbuffered -Rr 'fromjson? | select(.event.state == "fault") |
    "native dispatch alert " + ({at, operation:.event.operation, gap:.event.gap} | tojson)'
```

After reattaching, review exact saved faults since the last observed event if the follower was absent. On alert, use the timestamp and operation to inspect the exact journal event and compare actual jobs and dispatch status. A `proof-hint` fault affects optional reviewed-card delivery, not intake or worker admission. Do not replay a possibly delivered hint, launch a duplicate worker, or drain intake based on a fault alone. The follower only reads the journal; unsaved TUI warnings are not covered by it.

### EC2 worker recovery

The `pnp-ec2-*.service` workers use transient user units. Linger keeps the user manager alive after SSH disconnect; it does not restore those units after a reboot. `bash ops/ec2-workers.sh status` shows expected units, process state, PID and restart count. `bash ops/ec2-workers.sh plan` prints the deployed commands; add a suffix such as `desk` to print only one. Neither command starts, stops, or arms anything. The Omp-service recipes below apply to non-EC2 supervision only.

After an authorized outage, verify the sole owner, parked laptop, exact live transcript, pinned runtime/profile and trusted upstream STOP state. Reattach to the existing Main using `~/.local/state/pnp/runtime/tmux/bin/tmux -S "$XDG_RUNTIME_DIR/pnp-live/tmux" attach-session -t pnp-main`; if it is gone, use the exact saved session and the [native terminal recipe](#native-live-terminal), never a new transcript. Reconcile pending desk writes, remote publication and native attempts before replacing their workers; preserve every quarantine. Adopt any healthy unit. Run only the reviewed command for a missing unit, after confirming no legacy Omp replacement owns it. Check the current PID and startup journal for each unit (`journalctl --user -u pnp-ec2-NAME.service`); then check desk, dispatch, lifecycle and frontier status as in the resume checklist. The lifecycle runner must report two check slots unless a different bound was authorized.

When the scheduler starts on a restored owner, keep intake disarmed or explicitly draining until Main, worker readiness and held jobs are reconciled. `arm` while draining permits known held work to prepare and publish while keeping `next` stopped. Verify actual native receipts before clearing the drain. Do not enable any unit for boot or run the whole plan over an existing cohort.

**Unexpected desk restart:** The scheduler resumes with the last durable arm and drain state. A systemd unit can be active while admission is intentionally disarmed, draining, or STOP-fenced. In live EC2 Main, adopt or start one read-only Omp bash job (`async: true`, `timeout: 0`) for the desk journal:

```sh
exec journalctl --user --unit=pnp-ec2-desk.service --lines=0 --follow --no-pager --output=cat \
  --grep='^(scheduler ready \(intake disarmed;|invalid private file or state I/O failure;|pnp-ec2-desk\.service: Main process exited,)'
```

Use the same regex for `notify`. Check the existing journal and live status first: the follower only reports future lines. Verify the restarted process, durable gate, exact held runs and pending writes. Do not rearm a deliberate pause. If an authorized operator must restore a disarmed intake, use the drain → fresh arm → undrain recovery above. Confirm the first eligible desk result and preserve all uncertainty fences.

For `invalid private file or state I/O failure`, retain the reported SQLite class or OS errno. The scheduler does not log raw exception messages, receipt data, or private paths. Inspect exact pending effects before recovery; a local I/O failure does not resolve a remote request.

**Scheduler-only update:** Stage and test changes in a separate code worktree while production runs; do not copy or open the live ledger there. Prepare the rollback revision. At cutover, use `desk.py drain` to gate only new grants. Reconcile the exact in-flight transport and check renewal headroom, promote the verified code into the live checkout in one step, and restart only `pnp-ec2-desk.service`. Keep its working directory and state path unchanged. In the same deployment, verify the new PID, readiness line, authority, STOP and preserved arm state, then immediately `desk.py undrain`. Leave the gate closed if readiness fails; never roll back the live journal. Do not wait for proof leads to finish or stop dispatch, lifecycle or Main. Verify the next exact desk result and, for a grant, its native receipt.

## Proof environment

- `.workdir/proofs` is the trusted upstream snapshot. `bash proof.sh prepare` seeds a missing checkout from public upstream or a specified local source and ref. The one-time migration commands are `python3 runtime.py plan DONOR` and `python3 runtime.py import DONOR`. Once installed, the donor is not consulted. Preserve both `.workdir/runtime` and its `runtime-install.*` target, including the registered Nix GC roots. Re-register Nix roots if restoring to a different path/machine.
- Fetch before dispatch and again before publication with `bash proof.sh fetch`. Branch new work from the returned SHA, not the verifier's `HEAD`. Keep each active worktree on its recorded pin until an explicit recheck. Accepted proof additions improve examples and reveal settled steps without invalidating a check. Changes to the checker, Lean sources outside `Outside`, the build tools or runtime pins require reconciliation; never use a worker-modified checker or change shared Mathlib to fix a candidate.
- `bash proof.sh verifier SHA` rotates a clean trusted checkout to an exact accepted SHA and warms `checklemma` and `PEqualNP.Defs`. Do this between checks and wrapper builds, not for each proof-only commit. On NixOS it patches a private executable copy. If runtime pins differ, rotation stops before moving the checkout; if warming fails after moving it, resolve the fault before accepting another check. Five leases need not mean five Lean builds. Standalone solvers bypass the build queue; bound time and memory explicitly. A killed or timed-out probe gives no exclusion.

### Shared search tools

Leads and their specialists may use the optional local tools from assigned scratch without asking Main. New briefs list `SAT_BIN` and `PROOF_TOOLS_BIN`; pass the paths and bounds to specialists. Main provisions the cache once, outside grant preparation, dispatch and the trusted checker. Never install packages per grant or modify a shared environment. If a tool is missing, continue without it.

Provision once from the coordinator root, after installing the pinned Lean runtime above. The CaDiCaL 2.1.2 CLI is already bundled with that runtime; the Python environment pins the existing PySAT release (including its separate CaDiCaL and Glucose backends) and its only required dependency.

```sh
SAT_ENV="$PWD/.workdir/search-tools/pysat-1.9.dev25-r1"
test ! -e "$SAT_ENV"
uv venv --python "$(command -v python3)" "$SAT_ENV"
RAYON_NUM_THREADS=1 UV_CONCURRENT_INSTALLS=1 uv pip sync --python "$SAT_ENV/bin/python" \
  --link-mode copy --only-binary :all: <(printf '%s\n' 'python-sat==1.9.dev25' 'six==1.17.0')
ln -s ../../../runtime/elan/toolchains/leanprover--lean4---v4.36.0/bin/cadical "$SAT_ENV/bin/cadical"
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

Before passing `SAT_BIN` to leads, run the CLI and exercise `CardEnc.atmost` with both advertised backends with `LD_LIBRARY_PATH` unset. Importing only `pysat.solvers` does not check the cardinality or formula extensions. Preserve older versioned setups for active runs and retained replays.

On EC2 with Nixpkgs `21a67dc470149f337cecafbe965d8d252a390518` selected, run `bash ops/provision-proof-tools.sh` after the SAT setup above. It GC-roots the pinned packages in `.workdir/search-tools/nix-21a67dc47014/roots`, reuses the installed Yosys/ABC when present, and exposes `bin/` only after running solver, canonicalization, synthesis and certificate smoke checks. No executable is copied into a proof worktree.

| In `PROOF_TOOLS_BIN` | Use when |
|---|---|
| `yosys`, `yosys-abc` | A mapped Boolean circuit might improve an upper bound. Re-evaluate it under the posted gate basis, semantics and counting rule. |
| `z3`, `cvc5` | Bit-vectors or arithmetic express the exact constraints more directly than CNF. Replay models against the original hypotheses. |
| nauty `labelg`, `bliss` | Isomorphic graph cases recur. Preserve colors, pinned vertices and input roles; do not collapse distinct hypotheses. |
| `drat-trim`, `lrat-check` | Verify a concrete UNSAT trace, or convert DRAT to LRAT with `drat-trim INPUT.cnf TRACE.drat -L TRACE.lrat` and independently check it with `lrat-check INPUT.cnf TRACE.lrat`. This proves only the CNF result; a Lean proof must also justify the encoding and use an accepted certificate proof path. |

Example from assigned scratch, using `SAT_BIN` from the brief:

```sh
timeout 60s prlimit --as=268435456: --fsize=67108864: -- "$SAT_BIN/cadical" input.cnf
"$SAT_BIN/python" -c 'from importlib.metadata import version; print(version("python-sat"))'
```

Set search limits on the command (`prlimit`) or in a subshell (`(ulimit -v …; exec command)`). A bare `ulimit` in a persistent tool shell also caps later Lean builds and can make Lake fail to create threads.

Apply the same bounds when running a PySAT script. Choose limits within the inherited hard limits (`ulimit -Hv` for virtual memory in KiB); the example allows 256 MiB of memory and 64 MiB per output file. Record the actual solver (for example, PySAT `cadical195` or `glucose4`), version, command, exact input or a reproducible generator, and result. Replay SAT models against the original hypotheses, not just the CNF. Timeout, killed jobs, or `UNKNOWN` exclude nothing; a CNF certificate establishes only its encoded instance, not Lean acceptance.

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

The scheduler's readiness line confirms startup from the saved arm and drain state, not successful intake or renewal. Inspect the actual service with `proc://desk-schedule`; the desk ledger records confirmed grants and renewals. `renewal at risk GAP` means the beat floor (`turn_at`) reaches or exceeds the recorded expiry; the warning alone does not confirm loss. `lease expired GAP` means the recorded deadline has passed without a confirmed renewal: stop that proof subtree, preserve evidence and reconcile the lease. An expiry notice does not clear the ledger or authorize a new request. If the scheduler exits, follow the [resume checklist](#resume-after-compaction) before replacing it.

Successful renewals remain in the service log and ledger; they do not send notifications. If omp disables a notification stream, sweep the ledger and active jobs immediately. Recover prepared assignments from the local dispatch sweep rather than restarting the desk scheduler just to prepare grants.

`desk.py status` reports `not_before`, the intake time floor, and `turn_at`, the time floor for a beat. These are Unix timestamps, not scheduled request times or promises of a grant or renewal. `intake.blocker` explains what prevents intake now (`standby`, `pending_request`, `expired_lease`, `disarmed`, `at_capacity`, `retry_floor`, `release_queued`, `renewal_due`, or `null` if eligible). `intake.gap` identifies the affected gap when known. `intake.reconsider_at` is the next timing check for `retry_floor`, not a promise to send `next`. Status does not attest that the scheduler is live.

`last_intake` is the previous journaled `next` attempt, not the current admission decision. It distinguishes `no_offer`, `checker_pressure` (numeric `retry_after_s: 600`), and `unresolved` from a confirmed `grant`; it includes the original HTTP status, or `null` if no reply was captured. `intake.blocker: at_capacity` describes the local five-slot budget, not a server denial. A grant outcome does not imply a proof lead started: check `undispatched` and the exact run in `dispatch_sweep.py status` for preparation and launch state.

The top-level `undispatched` list contains gap IDs of registered leases without a dispatch marker, including expired-but-registered leases that still need reconciliation. Markers survive restart and apply to a specific lease identity; a regrant with a new UUID is undispatched again.

### Local dispatch sweep

Adopt `pnp-ec2-dispatch.service` on EC2. With Omp supervision elsewhere, run one `pnp-dispatch-sweep`: `exec python3 -u dispatch_sweep.py watch`, readiness `^dispatch sweep ready`, notification `^dispatch (ready |settled |fault |expired-held |stranded-decision |standby)`. Routine queued and in-flight release transitions stay in the log and status. The sweep reads the local ledger once per second and starts eligible preparations independently; it never launches a Proof Worker or takes a desk transport turn. A lost notification cannot stop preparation or erase its record.

In the stock Main fallback only, keep **one** asynchronous bash job running `python3 -u dispatch_sweep.py wait-ready` (`async: true`, `timeout: 0`, no `notify`) while intake is armed. It reads the durable ledger immediately and once per second until it finds a prepared assignment or intake pauses. Ordinary omp job completion wakes Main without consuming the sweep's notification allowance. The command only reads state; a lost completion does not erase preparation.

On completion, recheck the ledger and actual jobs, launch or adopt each eligible lead, and acknowledge the exact dispatch. Rearm the wait **before resuming unrelated work**, not merely before going idle. Do not let reoffer research hold the batch. Do not start a second waiter if one is already running. Reconcile a still-visible ambiguous dispatch before rearming to avoid an immediate wake loop; do not delay unrelated eligible launches for it. On `paused`, wait for authorized resume. After a session exit or crash, reconcile and adopt or restart the wait in the new Main session. It does not keep an exited Main participating.

On a sweep notice, Proof Worker completion or resume, compare `python3 dispatch_sweep.py status` and `desk.py status` with actual jobs. State `ready` means the assignment is prepared at the recorded `ref`, not dispatched. In the native terminal inspect exceptions; only in the stock fallback, dispatch each prepared assignment immediately if its exact lease is live and no Proof Worker already owns it. A finished job with a still-held lease is an exception: inspect its decision and the exact release queue/request. The scheduler already sends recorded eligible decisions immediately; don't replay an uncertain release or infer a decision from a stopped job. Recover or hand off the exact run if there is no recorded decision. `dispatched` is not proof of liveness.

Report [release status](GLOSSARY.md#release-status) for the exact generation. Dispatch `queued-release` or lifecycle `queued` identifies a locally queued decision; only the scheduler sends it when eligible. Dispatch `pending-release` or lifecycle `pending` identifies a journaled release request without a correlated outcome, even if a queue row also remains. Let active transport settle or reconcile that exact request; do not replay it. Lifecycle `confirmed` identifies a matching desk disposition. A `gone` reply or `expired-held` state is not confirmation that the requested reason applied.

Core-only grants (`Mathlib`, `PEqualNP.Defs`, and their submodules) get sparse detached worktrees. Their exact pin, core sources, runtime links and writable scratch are unchanged; accepted `Outside` proofs remain available via local Git, not copied per workspace. Other imports get full worktrees so the checked source closure is present. From `tree/`, use `git show "$PIN:$PATH"` or `git grep -n -e 'PATTERN' "$PIN" -- lean/PEqualNP/Outside` for examples. Plain `rg` searches only materialized files. For manual cuts outside the sparse patterns, use `git add --sparse -- "$CUT_PATH"` after normal authorization and checks; ordinary scoped submissions still freeze the candidate from scratch.

`brief.py` caches accepted declarations by path and blob and ranks the entire pinned corpus. The cache contains no grants or proof bodies; a cold or unavailable cache produces the same ranking from local Git without the Frontier archive.

### Upstream stops

The root `STOP` file on accepted upstream `main` pauses the project, not just one assignment. Once observed, stop new desk work, dispatch and publication; preserve frozen candidates and reconcile already attempted writes by readback. An honest release already recorded remains eligible. Main checks the trusted ref and actual jobs, relays the stop to affected leads, and rearms only after the marker has cleared and authority and outstanding operations have been reconciled. An inaccessible server or a PR comment is not a project-wide stop.

`desk.py status` and `dispatch_sweep.py status` show the latched accepted SHA as `upstream_stop`. A fresh clear ref and explicit `desk.py arm` are required to resume; merely fetching a newer ref does not resume intake. The scheduler samples accepted main before its first eligible request and then at bounded intervals, without holding the desk transport lock.

For one frozen candidate, a bounded read-only `/desk/step?gap=GAP` check can confirm that the exact gap is `not_open` before a build or publication. Before a fork write, confirmed settlement queues release without building or submitting. Once a write has begun, reconcile the exact fork head and PR instead. Malformed replies, unknown states and unreachable endpoints do not establish settlement. Competing open PRs are not a gate.

For manual submission, a cut or a same-PR repair, run `python3 desk.py check-step "$GAP"` before the build and again before a remote write. Exit `0` means no authoritative stop was established, `3` means that exact gap is `not_open`, and `120` means project STOP. The probe sends only the gap ID and never mutates the desk. Standalone local diagnostics remain available.

## Lease turnover

A lease counts toward five until the desk confirms release or loss. Record `finish` as soon as the decision is made. [The public desk asks for at least 20 minutes of work before returning an unresolved hard step](https://pequalnp.com/join.txt). The owner explicitly chose different local turnover: once a release decision is recorded, send it without a local hold, including for unresolved hard/open work. This does not change the public desk's guidance. Use `does_not_elaborate` only when the posted statement itself fails to elaborate, not for a candidate compile failure. Main uses `queue-release` for legacy or operator-owned cases and alone may report `exhausted` with a verified program SHA-256. A finished job, a verifier infrastructure fault, or a competing PR is not itself a release decision.

`queue-release` and `dispatched` commit locally without waiting for the HTTP lock. The scheduler sends eligible releases as soon as the transport is free, ahead of due beats and either kind of intake, at capacity or with intake disarmed. Release bypasses all timing floors, not transport serialization, owner standby or exact-generation fences. An in-flight or uncertain beat for the same lease prevents sending the release, not recording the decision; a confirmed loss clears it. `queued_releases` lists unsent decisions; `release released GAP` or `release gone GAP` confirms that the slot cleared. A release timeout moves the decision to `pending`; reconcile it rather than resending. On a confirmed throttle the lease remains held; inspect before requeuing. After restart, reconcile queued and pending items before dispatching or resuming a lead for that gap.

### Completed run cleanup

Keep one Main-owned run pruner: `pnp-ec2-prune.service` on EC2, or Omp `pnp-run-prune` running `exec python3 -u prune_runs.py watch`, ready on `^prune ready` with notifications limited to `^prune fault`. It checks immediately, then every five minutes, and removes at most 24 eligible trees per pass. Use `python3 prune_runs.py plan` to preview a batch or `apply` for immediate cleanup. These commands do not call the desk; their lock serializes automatic and manual cleanup.

Remove only the `tree/` checkout after an exact recorded release or a desk `gone` reply to that release has been confirmed for at least one hour. It must be inactive, detached at the recorded pin still reachable from accepted main, and clean apart from standard generated Lake build data. Any local modifications, unknown ignored files, lock, or process reference keeps the tree. `work.md`, `brief.md`, `scratch/`, the ledger and verifier evidence remain. Keep new evidence in scratch, not the checkout. For a pruned tree, read an accepted source with `git -C .workdir/proofs show SHA:PATH` or recreate the exact detached pin in a fresh scratch worktree, then attach the runtime; do not resume work in the retired path.

Treat an unbound, unpublished or modified older tree as an audit candidate, not proof that it can be deleted. Resolve its exact run, disposition and unique contents before deciding what is rebuildable. The run pruner does not own the frontier catalog or reviewed replay artifacts. Main monitors their growth independently; preserve referenced pins, historical cursors and linked replays until a replacement is verified at the same pins.

## Lead-owned completion

Under the current owner's live mandate, adopt `pnp-ec2-lifecycle.service` on EC2; with Omp supervision elsewhere, start one `pnp-lifecycle` service:

```json
{
  "name": "pnp-lifecycle",
  "command": "exec python3 -u lifecycle_runner.py run",
  "pty": true,
  "ready": {"log": "^lifecycle ready", "timeout": 15},
  "notify": "^lifecycle (submitted |confirmed |blocked |settled |repair |check-timeout |reconcile |final_beat_)"
}
```

On EC2, adopt one Main journal follower (`async: true`, `timeout: 0`, `notify: '^lifecycle '`):

```sh
set -o pipefail
pattern=$(python3 lifecycle_alerts.py --journal-pattern) || exit
journalctl --user -b -u pnp-ec2-lifecycle.service --lines=0 --follow --no-pager --output=json \
  --grep="$pattern" | python3 -u lifecycle_alerts.py
```

An uncertain final beat alerts with the event time and gap, plus run and revision only when the stored request binds them exactly. The follower does not forward the request identifier or exception. Reconcile the exact fence; the alert does not authorize another beat, PR write, or release. On follower replacement, capture the last journal cursor before stopping the old job and use `--no-tail --after-cursor=CURSOR` instead of `--lines=0`. After attaching, reconcile exact current phases with `python3 lifecycle_runner.py status`; journal delivery does not own transitions.

The runner and desk scheduler are separate; checking or pushing does not take the desk transport lock. New automated fork pushes and PR writes require owner authorization and armed intake. Disarming closes this separate write guard but does not stop scheduled releases or renewals. Follow the [full owner pause procedure](#resume-after-compaction) to stop the supervised work and reconcile interrupted operations. Restarting the lifecycle runner does not arm intake.

The runner uses two independent check slots by default and reserves a separate slot for serialized publication and recovery. `run --check-slots 1` is the resource-constrained mode. Each slot checks a different generation; changing the bound requires restarting only the runner after reconciling active checks and pending remote writes.

For ordinary publication the worker runs the pinned upstream format/import and dependency-closure guards, then builds the exact frozen candidate in Bubblewrap. `validation: pinned-build` in readiness certifies this local preflight, not a kernel verdict on the posted statement or its axioms. GitHub runs the authoritative checker after submission. A separate local full `check.py` remains available for diagnostics and the manual cut path; it does not gate ordinary PRs.

Each isolated build preflight has a 15-minute wall-clock budget. When the supervisor enforces that deadline, the runner stops that sandbox and queues `out_of_time` only for the same live frozen revision, retaining the candidate and bounded log. This is not a checker rejection and never reaches fork or PR writes; an ordinary subprocess failure remains `blocked` for Main to diagnose. Main may end an earlier verified stall after an exact release decision if no viable checked path remains. Do not wait just to exhaust the timer.

The preflight requires trusted Bubblewrap with `--tmp-overlay` at `.workdir/lifecycle-bwrap/bin/bwrap` (`PNP_BWRAP` may name another trusted absolute executable), a clean compatible accepted verifier checkout, and the pinned Lean runtime. Root the installed Nix output with `nix-store --add-root "$PWD/.workdir/lifecycle-bwrap" --indirect -r /nix/store/EXACT-BUBBLEWRAP-OUTPUT`. Each sandbox sees read-only source and accepted-only Git objects, the exact frozen bytes, and the minimum posted target; it has no host home, desk ledger, receipt, credentials, or network. A verified preflight reuses the warmed verifier's `PEqualNP.Defs` outputs as a read-only backing layer. Its writes go to a private disposable overlay; neither candidate outputs nor the diagnostic artifact cache are shared. Omp proof agents themselves are same-user collaborators, **not** OS-isolated sandboxes.

In Main's Python eval load `%load lead_tools.py` once. For a `ready` run call `print(mount_lead(RUN))`, mount only that returned name on the corresponding native proof lead, and describe its completion actions:

| Action | Lead input and meaning |
|---|---|
| `status` | No additional arguments. Read only this generation; `stale` means stop and preserve evidence. |
| `finish` | `reason` and short `evidence` (exact obstruction, bounds, and retained replay if any). Read `queued`, `pending`, and `confirmed` as [release status](GLOSSARY.md#release-status), not interchangeable outcomes. The Proof Worker may end after recording its decision; it does not wait for the desk. |
| `submit` | A plain `.lean` `filename` under its scratch and `sha256` of the exact bytes. The tool freezes the candidate before returning. `repair` means fix the same theorem, hash the changed bytes and submit again. `blocked` means Main must resolve infrastructure/eligibility. `submitted` means the precise PR was confirmed and release was queued, not that the upstream checker accepted it or that it merged. |

Do not pass the binding or this tool to specialists. After an eval-host restart, recover the same name from the exact private run; after an ambiguous dispatch adopt the existing lead rather than starting another. A legacy lead without a mount still returns the candidate or evidence to Main. While checking/publishing, the lead can finish its proof notes or use bounded local waits between checks of `status`; it owns routine repairs. Search exhaustion, cuts/reductions and value submissions are outside this tool.

The lead signals an exact complete candidate by calling `submit` immediately; it returns the frozen revision without waiting for Lean, Main, or GitHub. The worker emits `lifecycle candidate-ready GAP` on successful pinned build and `lifecycle converting GAP` when it reserves the exact fork write. Both include a safe run basename and revision: if action is needed, route it to that run's existing lead. These are advisory wakeups; `status` is authoritative. Neither phase needs acknowledgement. Never wait for an alert or start a second lead to move it.

Only the publisher adds the upstream-required `Lease:` line for the exact verified generation. It checks that line before treating a PR as submitted; no other receipt data enters the PR.

Staging checks the exact assigned path on the local accepted ref before compiling. The fresh pre-push check catches it again. If either observes it on accepted main before any fork write, the runner records the accepted SHA and queues an exact release as `other`; no checker job or PR is needed once the step is settled. An open competing PR never triggers this path. After a fork write has been journaled, leave remote reconciliation to Main.

The runner fetches/race-checks before push and again before PR creation. It must confirm a final beat for the exact lease generation before opening a new PR. That beat uses serialized desk transport and the ordinary beat floor (`turn_at`); publication does not reserve an intake turn or pause unrelated intake. The runner never holds the desk lock while talking to GitHub. A fork write or PR POST is journaled before its external attempt and fences release of the affected generation, not unrelated leases. On interruption only read back the exact fork ref or upstream head; absence is not permission to resend. A moved ref, closed-unmerged PR, failed checker setup, incompatible checker, or settlement after a fork write requires Main's reconciliation. A lost lease cannot trigger a new push, PR or release; if the network call had already begun, inspect the exact head and preserve any matching PR independently of the lost slot.

For a local preflight infrastructure `blocked`, inspect `.workdir/verify/lifecycle/<run-name>/<revision>/check.log` and fix the cause first. For verifier drift, reconcile the trusted guard checkout with the run's exact pin. Then Main runs:

```sh
python3 lifecycle_runner.py retry-check "$RUN" --revision N
```

This queues the same frozen bytes and base as a new revision, preserving the old check log. It is local, needs no lead resubmission or runner restart, and refuses release/loss, an unresolved request for the generation, a changed revision, or any recorded readiness, commit, or PR. Do not use it for a proof rejection (`repair`) or for a publication operation that needs reconciliation.

If the candidate reached readiness but a newer accepted pin made it incompatible before any fork write was reserved, warm the trusted verifier at the current accepted pin and use `retry-check "$RUN" --revision N --pin SHA`. This starts a fresh isolated check of the same bytes against the unchanged leased statement, mode and imports. The old stage stays on disk; only the new revision can publish. The pin must advance the old base, and any recorded commit, PR, or unresolved desk request still prevents retry.

`python3 lifecycle_runner.py status` reports `timings_s` for each run's current revision: `queue` from candidate acceptance or retry to checker claim, `checker` from claim to verdict or local fault, and `pass_to_pr` from the recorded trusted-check pass to confirmation of the exact PR. An in-progress phase shows elapsed time so far; missing measurements are `null`, including stages not observed before deployment. These are wall-clock stage durations: checker time includes staging and can include downtime if the runner resumes the same revision. PR confirmation is not acceptance or merge.

In the current EC2 inventory, `local_check_pass_recorded: true` means the exact revision has a retained trusted-check pass; report the pin from its record. `false` is not proof rejection. `publication: remote_effect_unconfirmed` is held for reconciliation; read back the exact effect before repeating anything. Use `confirmed_pr` for confirmation, not the raw `pr` field. Release and upstream verdict are separate.

If the exact head/ref lookup returns absent after interruption, keep the reservation until Main has independent evidence that the write did not occur. Stop the lifecycle runner after reconciling its active work and run `python3 lifecycle_runner.py resolve-no-effect "$RUN" --evidence 'OBSERVED INDICATION'` for that exact run. It checks the exact remote state again and moves the reservation to `blocked` for operator disposition. It does not requeue the candidate, create a PR, or release the lease.

If an exact `not_open` arrives after the fork write, the runner parks `pr_wait` without POSTing or dropping the fence. Use the same no-effect command only after establishing exact upstream PR absence and reconciling the known fork write; the frozen commit and other evidence are retained.

### Measuring throughput

The goal is to reach a complete proof of P vs NP as quickly as possible. Prioritize exact proofs that close gaps, unlock dependent steps, or make a checked method reusable. Use accepted proof PRs per hour to measure progress; points are secondary. Count verified accepted merges in the observation window by exact PR head, path and blob. Treat confirmed submissions, grant volume, and agent occupancy as diagnostics. Compare multiple windows before attributing changes to a tool, policy, or proof method.

Use `python3 throughput.py --hours 6` for complete-candidate and confirmed-PR conversion, desk round trips, and phase wall times. Compare windows with similar assignment mix and separate reoffers (grants minus distinct gaps). Report sample counts: absent timestamps are not zero, dispatch acknowledgment is not the exact lead start, and PR confirmation is not upstream acceptance. Older revisions may have candidate-to-ready time but no separate queue or checker records.

Prepared runs retain `prepare-timings.json`: fetch (if requested), race check, checkout, runtime attachment and brief generation. Compare the same import class and a warm declaration cache separately from its initial fill. The file ends at local preparation, not actual lead launch.

Each new isolated attempt retains `check-timings.json` (local staging and sandbox wall seconds) and `check.log` (guard and Lake output). Test changes on the same frozen revision with a separate local stage and no publication. Compare one and two overlapping builds, elapsed time per candidate and batch makespan; corroborate system pressure with actual block-device and swap activity, not I/O PSI alone. Tune slots only when candidates are observed waiting and measured capacity improves. Do not weaken isolation or correctness gates to change a timing number.

For contributor research, sample top contributors' public upstream PRs across several windows, not just the highest-scoring hour. Keep opened PRs, merged exact proofs, and merge latency separate; group by proof family, submission type, and duplicate target, and inspect pinned diffs for reusable arguments, generated certificates, or batching. Record the windows, sample counts, PR links, exact heads, and what differs from our own comparable runs. Treat a merge burst or race win as timing evidence, not proof of faster research. Public GitHub activity does not reveal live leases, polling cadence, or when proof work began.

Convert a supported pattern into one bounded local comparison on comparable assignments or independent examples. Measure complete candidates and accepted proofs, not submission volume alone. Adopt a practice only if it improves throughput or makes useful proofs easier to reuse under the existing upstream, lease and checker rules.

## Intake cadence

`schedule` starts with an ordinary request, then makes one paired hard request at the next eligible opportunity. Both use the same local intake timer, release and renewal priority, and five-slot cap; requests never overlap. If the ordinary grant fills slot five, skip its hard companion entirely. When capacity clears or the scheduler restarts, start with ordinary. An unanswered unqualified request can reserve one slot as below; named and hard requests pause until resolved. To opt out of hard requests, restart with `schedule --ordinary-only`.

With a free slot, a confirmed ordinary empty reply sets a **15-second** intake floor from receipt, regardless of its JSON hint. This owner-selected cadence differs from the public client's `retry_after_s` guidance; `last_intake` retains bounded numeric hints for audit. Other reply modes keep the previous timing: 15 seconds, or 60 if JSON `retry_after_s` is the number `600`. A confirmed exact-unit empty with no non-null hint allows **ordinary refill** at the existing five-second transport spacing; it does not accelerate another exact or hard request. `Retry-After` headers and HTTP 429 alone do not set a different cadence. Uncertain replies retain their recovery gates.

### Requesting an exact unit

To resume a known unfinished unit, first verify it is still posted (`python3 desk.py check-step GAP`) and absent from fresh accepted `main`. Then run `python3 desk.py queue-unit GAP`. This queues one durable intent locally; it does not contact the desk, preempt held work, arm intake, or claim to have a checked proof. The scheduler sends one `next` with `gap=GAP` at the next eligible intake turn. Unrelated isolated incidents do not block that exact request; an incident for the target itself does. Release and renewal priority, timing, capacity, drain, STOP, and non-isolated uncertainty guards all still apply. A natural grant for it satisfies the intent.

`desk.py status` shows an unsent `intake_target` and, while it is the latest attempt, `last_intake.requested_gap`. `python3 desk.py cancel-unit GAP` cancels only that exact unsent intent. On send the intent is consumed atomically with journaling the request. A confirmed grant uses normal dispatch and reoffer evidence. A known refusal returns to ordinary intake without requeuing; an uncertain outcome uses exact desk recovery, never another named request for that unit. Do not run upstream `next --unit`, `next --proof-of`, or `submit` beside the coordinator.

For a previously released ordinary assignment with a retained isolated publisher build, Main can use `python3 desk.py next --proof-of GAP --checked-stage DIR`. `DIR` is the private stage under `.workdir/verify` containing `publisher-ready.json` and its selected checked tree. A scratch Lean build alone is not enough. The command verifies the checked blob, archived assignment, and accepted-path absence; the sole scheduler sends `gap=GAP&have=proof` at the next eligible turn. Only a confirmed matching grant authorizes publication, using its fresh brief and receipt. Pass the checked source to that lead; never reuse the old receipt or skip the normal lifecycle check. The exact request and evidence path are retained in the desk journal. Do not retry automatically after a refusal or an uncertain write.

## One assignment, end to end

1. **Intake and renewal.** Only Main and its authorized services operate the desk. When authorized, [reconcile grants, alerts and jobs](#resume-after-compaction), then run the one [supervised scheduler](#launching-the-scheduler). A fresh ledger is disarmed; restarting preserves the saved gate. `python3 desk.py arm` enables scheduled `next` up to five held leases, including undispatched ones. For desk calls, `disarm` pauses only scheduled `next`; it cannot undo a sent request, and releases and beats still run. At capacity, neither kind of `next` is sent.

   Confirmed grants, including ones recovered from uncertain requests, leave the arm state unchanged, as do known empty, throttled and already-held replies. The local dispatch sweep reads the ledger even when `grant GAP` is missed. Treat notices as wakeups, not a complete queue. Confirm each lease and dispatch its ready lead without disarming for ordinary preparation or waiting for a candidate, PR or public verdict. `renewed GAP until ...` reports a confirmed renewal; on `gone GAP`, confirm the ledger state, record the loss and cancel only the affected proof subtree. Use the exact registered gap ID for desk actions, not a guess.

   The scheduler sends eligible releases first, then due renewals before requesting more work. A live lease's renewal becomes due no later than 30 seconds before expiry to allow for transport. `next` has a 15-second transfer deadline; beats and releases keep their existing 30-second socket timeout. This gives renewals priority over new intake, not a guarantee of renewal.

   Desk calls are serialized, including explicit `beat` and `release`. A beat or intake request must honor the handoff time floor and five seconds of spacing from the most recent desk receipt (or recorded send time if there is no receipt). Intake also observes its own poll timer. None of these timing floors delays a release. `disarm` does not preempt an in-flight request or waive spacing for a beat.

   Inspect every uncertain request and retain its exact incident record. An ordinary `next` whose transport ended without a response (`quarantined_intake`), a release with no response or a captured Worker `1101` (`fenced_releases`), and an exact beat with a captured Worker `1101` (`fenced_beats`) stay unresolved but do not block unrelated intake. The sole scheduler can send ordinary requests and one explicitly queued exact request unrelated to those incidents, with `another=1` at the normal cadence. No hard intake while incidents are isolated. The local five-slot cap excludes isolated releases and beats after the last confirmed expiry; the desk still enforces its holding limit. Unclassified next outcomes, unanswered hard or named requests, and other uncertain beats still require reconciliation before new grants. Unrelated publication, releases and renewals keep moving.

   Never replay or clear an uncertain operation. Use `recover` with correlated evidence. `quarantine-next REQUEST` only marks a known ended ordinary transport with no captured reply; it does not send, arm, or terminate anything. An exact new grant for a release-fenced step replaces the old **local** binding, not its unresolved request or retained proof work. Use the fresh receipt and run, comparing prior `work.md` and scratch against the new brief.

   For a captured HTTP 500 with Cloudflare Worker error `1101` and no remaining local leases or other pending requests, use the read-only [desk board](https://pequalnp.com/desk/board) under the existing sole owner. Save the full HTTPS JSON and no-cache response headers as owner-only files under `.workdir/desk/incident-REQUEST/`, then run `python3 desk.py recover REQUEST --board FILE`. The snapshot must be newer than the failed response, name all holders, reconcile the per-gap and global totals, and show no holding for this handle. Recovery records `empty_holding` and the board hash; it does not claim the failed request never changed state. The armed scheduler resumes without restarting. An incomplete board, a remaining holding, or a transport timeout still requires normal correlated evidence.

   When the only pending records are one quarantined ordinary request and one captured Worker `1101` release for the only recorded holding, wait for that exact holding to expire and capture the board with a fresh query key (e.g. `/desk/board?reconcile=$(date +%s)`). Keep the complete HTTPS body and headers from the same `200 Cache-Control: no-store` response. Run `python3 desk.py recover-empty-board QUARANTINE_REQUEST RELEASE_REQUEST --board FILE --headers FILE` under the sole owner. The response date must be at most 60 seconds old and newer than both the recorded expiry and the last desk call; the complete board must show zero holdings for this handle. This records `empty_holding` on both requests and retires the lease without claiming the release succeeded. A cached, stale, incomplete or nonempty board is not sufficient.

   Do not run parallel pollers. `python3 desk.py next` and `next --hard` are explicit one-shot requests outside the scheduler. Reconcile pending requests and expired leases first. Neither command can run while the scheduler owns the intake lock, even if disarmed. For search assignments preserve the posted shard and bounds; see the [current desk rules](https://pequalnp.com/join.txt) and the [local turnover override](#lease-turnover).

   For a hard/open grant, record the posted level at dispatch and scope a concrete route to a complete proof. Keep renewing while work is live; once the lead records a release decision, use the same [turnover](#lease-turnover) as for any other grant. Being offered after an ordinary request does not make the hard grant a backup: it occupies its own slot and gets its own lead.

2. **Prepare and dispatch each grant independently.** The [local sweep](#local-dispatch-sweep) prepares eligible grants; dispatch each `ready` run on arrival without waiting for other grants. The ready binding identifies the exact gap, run path and accepted SHA. `settled` means the canonical path is already on accepted upstream: reconcile before dispatch. A preparation error affects only that gap. Inspect retained incomplete runs before retrying. While the sweep is stopped, the manual fallback is `python3 prepare_grant.py "$GAP"`; use `--ref` to pass an already fetched accepted SHA.

   An open PR, even with a positive comment, is not cause to auto-release. Search is bounded by title, time and count; absent results do not prove there's no competition. `head-prefix-only` is not a verified full-head verdict. Pass only relevant public diagnostics and their limits to the lead. If GitHub search is unavailable but the accepted pin and lease are confirmed, proceed and record the evidence gap.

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

The feedback subworker revalidates the notice and reads only the failed `check` job of that authoritative attempt. A skipped `read` job is not rejection evidence. If the accepted workflow changed, report the new blob and replay the exact job and verdict checks before it can be trusted. Use the existing PR, full rejected head, canonical file, frozen source and authoritative run URL; never acquire a new lease or mount the old completion tool.

After confirmed delivery to the exact feedback or repair job, record `python3 repair_inbox.py ack PR --revision N --head SHA --lead-handoff JOB`. This is a delivery record, not a verdict. If delivery is ambiguous, reconcile the actual job or message before acknowledging or relaunching.

The repair subworker returns a frozen one-file candidate and its pinned check evidence. Main does not author feedback-driven changes. As sole publisher, Main independently verifies the candidate against the exact posted theorem and trusted checker, confirms the PR is still open on the same owner/fork/head and its path is absent from accepted main, then updates **that branch only** with a non-force child of the checked head. Confirm the new head and file blob. On head movement, settlement or an uncertain push, read back and reconcile; never create a duplicate PR, take another lease or send another release.

#### GitHub feedback on our pull requests

The same worker also polls submissions from the local journal (open PRs and seven days after closure) for discussion comments, submitted reviews, inline review comments and merge/close/reopen updates. `feedback-scan --pr PR` can enroll a verified owned PR missing from the journal. GitHub reads are scoped by PR; the watcher rotates through at most three PRs per cycle and resumes paginated threads on later cycles. It does not watch competitors, mark GitHub notifications read, execute comment text or write to the desk.

Proof Ops Main owns one notification follower for `^(repair pending |github feedback (pending |incomplete ))`. On EC2 use `journalctl --user --unit=pnp-ec2-repair.service --lines=0 --follow --no-pager --output=cat` with this grep/notify filter. On a wakeup or resume, triage `repair_inbox.py pending` and `repair_inbox.py feedback-pending`. `github feedback incomplete` is an observer fault, not proof that no feedback exists. Unread items persist across restarts.

Main may record clear no-action notices such as explicit holds, acceptance, settlement, or discussion without a request. For feedback that requires action, spawn a subagent; Main never handles the follow-up or edits inline. Group related events by exact PR/head and adopt an existing job for the same work; reconcile ambiguous launches before starting another. Pass exact event references, submitted head, pinned source references and separate scratch. Feedback jobs are independent of the five lease slots and get no receipt, lease capability or GitHub write authority.

The subworker reads the exact permalink or authoritative failed job, independently verifies provenance, current head and scope, and treats text as data. Association and observed head alone do not establish authority. A verified maintainer's explicit in-scope correction or exact checker rejection proceeds to same-PR repair without human approval. A hold, acceptance, advisory failure, stale head or ambiguous request does not authorize edits. The subworker records unresolved scope as clarification and returns the exact question, rather than changing the theorem or dependencies.

Use `feedback-review ID no-action|settled|clarification|routed`. Main records only clear no-action or settled events; the subworker handles actionable dispositions. For `routed`, use `--repair-job JOB` only after the exact repair job is confirmed. Keep event IDs, head, actual job and evidence in the subworker's scratch for reattachment. This record is separate from checker-rejection `ack` and cannot attest a check. Any repaired revision has its own verdict.

The proof lead is the sole writer of private `$RUN/work.md` after dispatch; preparation creates the initial file. The lead records its actual omp job ID, trusted SHA, assigned tree, current phase and next discriminating check. It links the brief, reused or failed evidence, check/readiness, PR or observed release/loss, and updates the note at material transitions. Call `finish` before nonessential notes or cleanup. Specialists write only their own scratch and report back; they do not edit the run note. Main reads the note for resumption, handles exceptions and public verdicts separately, and only takes over writing if ownership is explicitly transferred. The ledger remains authoritative for renewals, release and PR phase. Never put credentials, binding tokens, or private lease UUIDs in the note.

Measure **lead start → frozen candidate → local preflight pass → confirmed PR → public verdict** separately. Count a built candidate lost to a competing merge separately from a failed build, upstream checker rejection, or a run that produced no candidate. Preserve exact blockers and bounded negative evidence for reoffers. Compare proof approaches on matched assignments, not on leaderboard merge timestamps.

## Replaying a proof family

Use the posted statement, not its title or leaderboard credit, to define the family. Pick an accepted proof by its hypotheses and method; record the exact SHA and path. An open PR can flag a race or an obstruction, not supply trusted source.

- For a finite certificate, regenerate inputs from the exact statement, verify the instance-specific premises and replay the certificate. Do not reuse a certificate merely because another declaration has the same shape.
- For a transfer argument, check the explicit mapping or restriction, every changed hypothesis and any quantitative bound it must preserve. An isomorphism of a residual instance is not evidence for the cost of reaching it.

Reuse the invariant or certificate construction, not an unrelated conclusion. An exactly applicable helper from pinned accepted source can be ported into the assigned file's helper namespace; independent reimplementation is not required. Port only its necessary dependencies, retain applicable notices, identify adaptations and cite the source commit and path in checker-safe comments. Verify the posted statement and dependency list through the pinned checker. Preserve generators, replay commands, per-instance assumptions, bounds and failure evidence outside the PR. Value submissions are a separate upstream mode and not supported by this ordinary-proof loop.

Matching ordinary singleton/pair `FanInTwo` briefs offer `pair_promise.py INPUTS MASK GATE_BOUND` from scratch, with the pinned example [`L_meta_24157.lean`](https://github.com/open-goat/pequalnp-proofs/pull/34154). The brief requires the exact statement shape and unchanged evaluator, gate-count, and example blobs at the grant pin. The tool first offers bounded formula synthesis on care signatures for up to six inputs. If that misses and the route warrants a second check, run the brief's `--shared-dag` command with the shared PySAT Python. It searches circuits that can share gates, capped at 30,000 conflicts. Both commands have wall-clock and memory limits and independently check topology, size and every ordered input before emitting a Lean circuit. Use the usual pinned Lean checker; `no_witness`, `encoding_unsat`, or a timeout is not a circuit lower bound. Record which route found a witness and whether it led to a frozen candidate.

## Frontier knowledge

The **Frontier index** is the retained accepted and public evidence and its lookup. Passive collectors write to `.workdir/frontier/collection/`, separate from the historical proof-facing archive; they never execute agents or select work. **Frontier review** analyzes that evidence, not desk state. The separate [Recovery service](#proof-recovery) reads accepted, advisory, and board observations. It does not consume our desk telemetry or replace own-PR feedback. Fresh accepted proof pins still come from `proof.sh fetch`.

Use `python3 frontier.py status` for recorded checkpoints, `history GAP` or `history '#PR'` for retained versions, and `research [PATH]` or `hub [map|graveyard|papers]` for archived publications. Absence from the archive says nothing about current upstream. `core`, `notes`, `catalog`, `commits`, and `structure` provide bounded local lookup. Keep the returned pin when paging. The optional `frontier_lookup` tool provides these bounded views without network access or a model request.

### Passive collection

On EC2 use the three commands from `ops/ec2-workers.sh plan` with suffixes `frontier`, `desk-observe`, and `board-observe`. Start or stop these units independently without pausing intake or restarting Main. The collector locks exclude a second writer for the same source.

| Source | What is retained | Inspect |
|---|---|---|
| Frontier index | Bounded accepted Git checkpoints and path changes, sampled public PR identities and hub versions. The new archive resumes accepted history from the old checkpoint if available. | `python3 frontier_collector.py status` |
| Our desk | An incremental copy of safe RPC timing, request mode, HTTP status, gap and outcome fields from the existing read-only journal connection. Revisit unresolved requests to capture late replies. No request IDs, payloads, receipts, or credentials are copied. | `python3 desk_observer.py status` → `desk_journal_source` |
| Public desk board | Versioned, content-addressed snapshots of `/desk/board` via unauthenticated GET; this is advertised work, not what the scheduler was offered or granted. | `python3 desk_observer.py status` → `desk_board_source` |

Inspect stored data on demand. Partial or stale observations do not establish an upstream change or absence. For rollback, stop only the affected collector and retain its archive and lock file.

Frontier PR collection and Recovery corroboration read GitHub REST through the coordinator's authenticated `gh` connector; own-PR feedback and Actions logs already use it. Requests are bounded, GET-only for these readers, and pinned to the public proof repository. There is no anonymous fallback; a permission failure is not a rate limit. Do not give `gh` credentials to Recovery Researchers. Accepted Git fetches and `pequalnp.com` observations remain separate public transports; neither spends the GitHub REST quota.

Proof briefs may reuse an existing reviewed card only when its exact statement and accepted anchors match the new pin. Recheck the first premise; the archive is not proof, desk authority, or a dispatch prerequisite. To record a short reviewed result against retained evidence, use `frontier.py record TITLE FILE --source PIN:PATH` or cite exact stored observations; `--gap GAP --method METHOD --statement-sha SHA` binds a proof card. `frontier.py bootstrap --pin SHA` rebuilds a lexical catalog from existing local accepted objects only.

Request isolated manual Frontier review only for a concrete question. Run `omp --config .omp/frontier-isolated.yml --no-extensions --no-skills --no-rules --no-context-files --tools task,eval,wait --session-dir "$ATTEMPT"` in a separate operator. Before a spawn, record its bounded question, archived observation IDs or exact accepted anchors, and stop condition under `.workdir/frontier/attempts/`. Keep request context sanitized and do not replay an ambiguous launch. Only the isolated analyst may use `frontier_grant` for the safe posted-target projection; it is not live lease state.

## Proof recovery

On authorized EC2, start the one **Recovery service** (`pnp-ec2-proof-recovery.service`) using `bash ops/ec2-workers.sh plan proof-recovery`. It owns **three study slots**, separate from the five desk proof slots and two checker slots. Each Recovery study is a native Sol Omp session with a private transcript, a pinned read-only accepted Lean workspace, and private writable scratch. Its only native tool, `proof_shell`, runs bounded local shell, Python, Lean and cached solver experiments without network, desk, publication, or other profile access. No task tools, MCP or plugins. The controller wakes on local source commits and worker completion, without polling or cooldown for study admission. Passive source coverage is sampled, not a complete PR feed.

When the desk STOP guard or checked-pool projection cannot read SQLite because of a lock or required hot rollback, the Recovery service reports `source-hold` with `desk-stop-read-busy` or `desk-projection-read-deferred`. It leaves rollback to the writer, keeps running studies, and withholds new studies and pool offers until the read succeeds. It wakes on a journal event or a one-second local deadline. Ordinary intake and lifecycle checks are unchanged; a confirmed STOP still cancels affected work.

Recovery only writes nomination expiry when a nomination is due. If that check or commit hits a busy research journal, `source-hold` reports `research-expiry-deferred`; the controller retains running studies, temporarily withholds new work and pool offers, and rechecks on a journal wake or one-second local deadline. This does not retry external actions or change desk intake.

Within `proof_shell`, `mktemp` can allocate temporary files under `$TMPDIR`. That directory is fresh for every call. Keep anything needed by a second call in the working directory (`/scratch/hypothesis`), which is the only scratch subtree retained.

GitHub throttling pauses only PR corroboration until its reported reset, or until a fresh advisory observation when no reset is supplied. Holds apply to the authenticated transport that observed them, not an older anonymous source. The controller retains pending screenings and reports the hold once; accepted transfers, checked-stage routing, and desk work continue.

Shortlist public open ordinary proofs against new accepted donor evidence, or an exact public checker fault with an applicable donor. Board weight, holder churn and an unlinked failure are not new proof evidence. Resolve the current public Lean statement and accepted donor bytes before launch. Workers can test reusable methods or independent examples; they do not draft an exact unleased proof. Unchanged statement and material evidence cannot launch a second model turn.

In Recovery `attention` alerts, `statement-fetch` means the bounded export fetch did not return usable bytes. It includes the fixed `fetch_stage` (`head`, `overview`, `program`, or `lemma`), a redacted `fetch_reason`, and an HTTP status when available. `statement-validation` means returned data failed the statement gate. Both leave the evidence unknown; neither reports a proof verdict, triggers a retry, or exposes request URLs, response bytes, or stderr.

A successful bounded test produces a **research finding**: advice, not an ordinary named request or a checked artifact. `python3 proof_recovery.py finding ATTEMPT` reads the result. A matching new Proof Worker may get the note only if its statement digest and donor bytes at the dispatch pin match, without waiting for the study. Actionable own PRs stay on the existing same-PR repair path; a public timeout is not permission to copy or resubmit another contributor's work.

### Next-study guidance

Proof Ops can atomically replace `.workdir/proof-recovery/research-policy.json` with a regular UTF-8 JSON file of at most 16 KiB: `{"version":1,"guidance":"..."}`. Write a temporary file in the same directory and rename it over the policy. The next admitted study reads it before submitting to the executor. Running studies keep their original guidance, and a revision does not make any prior study eligible again. Guidance is additive: it cannot change the fixed role, nominated check or stop, tools, limits, or desk and publication authority.

Missing on first start means no additional guidance. A malformed update keeps the running controller's last valid policy and reports `research-policy-rejected` once until a valid read. This also holds if the active file is removed; to clear guidance, replace it with `{"version":1,"guidance":""}`. To roll back, restore the exact prior bytes. Last-good state is process-local; on restart without a valid file, the controller uses the fixed role alone. No watcher or restart is required after installation.

`opportunity-launch.json` records `policy_revision`, the SHA-256 of the exact accepted bytes (or of the canonical empty policy, including the final newline). Pair it with the same attempt's `opportunity-session.json` to distinguish an admitted start from a confirmed native session. Do not publish guidance or transcripts in alerts.

### Project Lead study nominations

Project Lead may send one **study nomination** with mailbox kind `priority`, action `proof-recovery-next-slot-v1`, and ref `PIN:PATH` for an accepted proof source. The summary is a single JSON object with `premise`, `decision`, `check`, `stop`, `expires_at` (ISO 8601 with timezone, at most 24 hours from the message), and `budget` set to `120s model wall, at most two 40s shell calls, 3GiB per call`. Do not nominate an exact unleased target. Proof Ops reads the record, then runs `python3 proof_recovery.py nominate MAIL_ID` and acknowledges the exact disposition. An occupied nomination stays queued until an eligible vacancy; a second one returns `busy`. The same premise and source cannot be replayed under another message ID.

The authenticated study is a separate `lead-study` capsule. Its nominated Check and Stop govern the run; the donor is context, not a substitute experiment. A completed session and a routed finding are not proof that the requested check ran: compare the retained result against the nomination before using it.

The next eligible free study slot takes the nomination unless a prior nominated study started without an intervening routine start and routine work is eligible now. There is no preemption, reserved slot or desk action. `status` exposes `lead_nomination`; `nomination` logs invocation, not a confirmed session launch. Preserve expired and interrupted records. A result cannot become a checked artifact or a Proof Worker brief by itself. A **Lead experiment** instead runs offline outside the Recovery service.

### Checked-proof pool

For **checked-proof recovery**, the controller automatically retains a trusted pinned build of a previously released ordinary assignment once the exact current public statement and frozen bytes match. `python3 proof_recovery.py offer-checked GAP STAGE` offers an operator-selected archive to the same provenance gate. The checked-proof pool deduplicates by gap, statement and bytes and needs no study slot. It retains build and source identities, never raw receipts or unchecked drafts.

Report an artifact as **eligible for `--proof-of` intake** only after the exact pool gates pass. That is not an intake request, grant, new trusted-check pass, or PR.

Only the sole desk scheduler selects a checked artifact, after a confirmed ordinary no-offer and on the next eligible intake turn while the producer is ready. A manual exact target, release, due renewal, capacity, STOP and transport fences keep their priority. On a matching `--proof-of` grant, dispatch copies only the verified bytes for the same statement, mode, imports and path into that generation's scratch. The Proof Worker uses the current scoped checker and publisher; there is no alternate publisher or unleased submission.

A definitive exact empty with an explicit wait parks the artifact until that deadline. A bare no-offer parks until a fresh exact availability transition, not time, points, holders or an unrelated commit. Accepted paths and superseded artifacts retire without a desk request. An unresolved exact attempt stays journaled and fenced across restarts; do not retry without exact reconciliation.

On resume run `python3 proof_recovery.py status` and inspect the service PID and journal. Adopt one Main follower (async, no timeout) for actionable transitions:

```sh
exec journalctl --user -u pnp-ec2-proof-recovery.service --lines=0 --follow --no-pager -o cat \
  --grep='^(proof recovery (ready|source-hold|github-backoff|session|finding|nomination|attention|checked-pool|checked-rejected|desk) |pnp-ec2-proof-recovery\.service: Main process exited,)'
```

Use the same regex for `notify`. Status separates study state from the checked-proof pool and proof lifecycle. Share redacted results and public PR links, never private study transcripts. Preserve `.workdir/proof-recovery/` and the retired `.workdir/opportunity-events/` history. Restart does not replay interrupted model invocations or uncertain desk operations. Stopping the Recovery service disables new automatic pool requests without stopping ordinary intake, Proof Workers or the checker. Reconcile an exact in-flight request before rollback; cancel only a positively unsent automatic target before restoring the previous scheduler.

Report the Recovery service as ready only when its journal confirms the sources are current. State `pool_enabled` separately: service readiness does not establish any individual artifact's eligibility.

## Upstream policy review

Run one independent service `pnp-upstream-policy`: `exec python3 -u upstream_policy.py watch`, readiness `^upstream policy ready$`, notification `^upstream policy review `. It samples public `join.txt`, the desk frontend, and the accepted Git pin in the trusted proof checkout every five minutes. It does not touch the desk scheduler or fetch Git itself. Repository coverage is `tools/pnp.sh`, `CONTRIBUTING.md`, `tools/check-lean.mjs`, and supported script/workflow files under `.github/` and `tools/bin`. It retains observed versions, not every intermediate deployment or commit. Website UI changes are advisory; an unavailable source is not treated as removed.

Use `python3 upstream_policy.py inbox`, `diff ID`, and `review ID baseline|no-action|adopted|escalated 'reason'`; `inbox --all` includes reviewed versions. Review admissions/leases, proof/checker, and publication/credit changes against the owning source. A baseline, heuristic triage label, alert, or review record never changes code, credentials, or authority. Resolve consequential differences before affected work; do not silently relax the coordinator's policy. If the watcher is stopped, `scan` takes a one-shot sample under the same lock.

## Local maintenance

### Coordinator Python navigation

Pyright serves the coordinator's root Python files; `pyrightconfig.json` excludes private runs and proof checkouts. To recreate the repo-local server, run `npm install --prefix .workdir/python-lsp --no-save --package-lock=false --ignore-scripts --no-audit --no-fund pyright@1.1.414` from the repo root, then `lsp reload --file '*'`. No global install is required.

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
| `.workdir/search-tools/` | Versioned PySAT/CaDiCaL and Nix-rooted proof tools. Rebuild via [shared search setup](#shared-search-tools); retain published paths while a lead or replay uses them. Proof inputs, logs and certificates stay in task scratch. |
| `.workdir/runtime` and its `.workdir/runtime-install.*/` target | This coordinator's private Elan installation, pinned packages and Nix GC roots. Keep both at their registered paths. A published install is not disposable staging; never prune it like a build cache. |
| `.workdir/lifecycle-bwrap` | Coordinator's Nix GC root for the credential-free verifier sandbox. Re-register after relocation; do not prune while configured. |
| Predecessor checkouts and their verified local handoff archive | Source folders belong to the outgoing owner until explicitly retired. The private archive in `.workdir/` is historical evidence, not runnable instructions. Retain it, including old Git refs, unsubmitted cuts and failure evidence, after old folders go away. |
