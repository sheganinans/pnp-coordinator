# PNP coordinator

`pnp/` is the operator repository. Omp runs here. The public proof repository is a **separate checkout** at `.workdir/proofs/`; a public PR must never contain coordinator code, receipts, notes or setup files. No external daemon, Linear integration, Pi installation or global configuration is needed. Start with `python3 desk.py status`. A fresh install is **standby**, not permission to join or start the supervised scheduler.

## Resume after compaction

1. Read `python3 desk.py status` (private ledger, no network) and `proc://` (actual omp jobs and services). Check `intake_armed`, identify the actual scheduler and proof leads, and read the scheduler's recent output. Neither a saved job ID nor the intake flag proves a process is alive; a scheduler starts disarmed.
   On EC2, use `bash ops/ec2-workers.sh status` and the [EC2 recovery procedure](#ec2-worker-recovery). The workers run under user systemd, not Omp. `proc://` still shows native leads; don't mistake exited Omp services for stopped replacements. The private `.workdir/ec2-live-cutover.json` records the handoff, not current liveness.
2. Reconcile scheduler alerts and pending operations before starting or resuming the affected work. Match every held grant, including those in `status`'s `undispatched` list, to its private run record, last confirmed renewal and actual proof lead. Use the gap ID and grant time to distinguish reoffers. A dispatch marker is not proof of liveness, and a missing marker is not permission to start a second lead; legacy registered grants also start out unmarked. Confirm the lease again before restarting proof work if continuity is uncertain. Use `desk.py recover --help` to reconcile recorded desk requests from evidence, and look up an uncertain PR by its upstream head. Do not replay either action blindly or target a guessed gap ID.
3. Resume the [live loop](#one-assignment-end-to-end) only under the current owner's mandate. Adopt the live scheduler or replace it only after confirming the old process is gone and reconciling interrupted requests. Before arming, identify every held lease and actual lead; reconcile unknown ownership, ambiguous launches and expired grants. To prepare or dispatch a known live grant under native Main while pausing intake, set `desk.py drain`, verify and arm under the drain, then confirm its exact receipt before `desk.py undrain`. `disarm` still permits releases and renewals but blocks new automatic preparation and publication. A full owner pause requires stopping the scheduler, lifecycle runner and preparation sweep and reconciling interrupted requests. The ledger saying `authorized` is not new permission to start or arm.
   Adopt the authorized [lead lifecycle runner](#lead-owned-completion) separately from `desk-schedule`. Use `python3 lifecycle_runner.py status` to recover exact-run phases and exceptions. A pending push or PR is a reservation for read-only reconciliation, not permission to replay.
   Adopt `pnp-repair-inbox` under the current mandate. Read `python3 repair_inbox.py pending` even if no alert arrived. Revalidate and route by the [exact-head repair contract](#after-the-upstream-checker-runs), not by PR title or a status label.
   Adopt the [local dispatch sweep](#local-dispatch-sweep) separately. Run `python3 dispatch_sweep.py status` to recover ready runs and held-lease exceptions, and compare against actual omp jobs. In the [native live terminal](#native-live-terminal), the host owns dispatch and no waiter is needed. In a stock Main session, adopt or arm its one `wait-ready` fallback while intake is armed.
4. If the frontier is in use, compare `python3 frontier.py status`, `python3 frontier.py resume`, and `proc://` after proof turnover. Check source freshness, Sol's cursor progress and exact interrupted attempts. Recorded attempts do not prove liveness. Saved guidance is for recovering relevant pushes and matching them to active work, not a queue that must reach zero. Do not request a replacement summary after compaction.
   For an affected proof, reload `frontier.py structure GAP --pin SHA` at the run's indexed pin. Verify the statement digest, source versions and first failed premise from disk rather than reconstructing the argument from chat.

### Operator tools

| Tool | What it owns |
|---|---|
| `python3 desk.py --help` | `status` reports live lease records, undispatched grants, queued releases and pending requests. `dispatched GAP --run RUN` acknowledges a prepared lead confirmed by Main. `receipt` exports a private grant; `recover` reconciles a request. The single `schedule` process owns renewal, queued releases and intake. `queue-release GAP REASON` records an operator decision without contacting the desk. `beat` and `release` are one-shot operations; `next [--hard]` requires the scheduler to be stopped. |
| `bash proof.sh help` | `fetch` refreshes accepted `upstream/main` and prints its SHA without moving the verifier checkout. `verifier SHA` rotates and warms the trusted verifier between checks. `attach` connects the pinned runtime; `PNP_TREE="$RUN/tree" bash proof.sh build MODULE` is a queued diagnostic, not a verdict. |
| `python3 dispatch_sweep.py watch\|status\|wait-ready` | `watch` prepares eligible grants independently; `status` shows local held-lease state; `wait-ready` returns ready bindings without relying on service notifications. None starts or acknowledges a lead, releases a lease, or calls the desk. |
| `python3 prepare_grant.py GAP` | Manual path only while the sweep is stopped. Prepares one live, undispatched lease, including a private exact-run completion binding, or reports an already-settled path. No desk calls, lease actions or worker launch. |
| `python3 brief.py --help` | Turns the private receipt, trusted Git ref, and selected prior evidence into the worker brief. The worker gets the brief, never the receipt. |
| `python3 race.py --help` | Checks the exact assignment or cut path on accepted main. Dispatch can also collect bounded competing PR evidence. Ordinary `--ready` submission checks compatibility without querying competing PRs. Read-only; no desk or PR actions. |
| `python3 check.py --help` | Verifies a candidate on its own trusted pin with a compatible pinned verifier; records both SHAs and the checked blob in `ready.json`. |
| `python3 lifecycle_runner.py --help` | Runs, inspects and reconciles the trusted worker for lead decisions. `status` shows per-revision phase timings; `retry-check` handles local checker faults before publication. The worker uses credential-free Bubblewrap for verification, then can push, perform the final exact beat, open/confirm the PR and queue `submitted`. |
| `python3 throughput.py --hours 6` | Read-only cohort conversion and stage latency from the local desk journal; no desk or GitHub calls. |
| `python3 verdict.py PR "$RUN/ready.json"` | Read-only comparison of the upstream PR with the submitted readiness record. Does not open, retry, or release anything. |
| `python3 frontier.py --help` | Collects public evidence separately from the desk. `resume` recovers compact state and unread pushes; `alert-review` records Main's review. `core`, `notes`, `catalog`, `commits`, and `history` retrieve local evidence. |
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

For a standby code update, choose the full commit SHA on the laptop. On EC2 verify standby authority and a clean code checkout, then fetch `origin` with `$HOME/.local/state/pnp/runtime/git/bin/git fetch --no-tags origin`. Confirm the chosen SHA is on `origin/main` and is a fast-forward from the deployed commit. Stop only the standby terminal, fast-forward to the **chosen SHA** (`git merge --ff-only "$REV"`, not `git pull`), and record the new revision in `~/.local/state/pnp/revision`. Restart the standby terminal and verify the expected revision and a live, reattachable pane. Do not advance an active live checkout by this procedure; code updates and desk authority handoff are separate operations.

Keep the EC2 Omp profiles separate from the laptop's global configuration. Do not install the custom Linear extension or copy any laptop extension or MCP config. Install `ops/ec2-mcp.json` as the active profile's `agent/mcp.json` with mode `0600` for both `pnp-standby` and `pnp-live`. Use `--config ops/ec2-isolated.yml --no-extensions` on both coordinator launches. This blocks ambient extensions and foreign CLI discovery, rejects project MCP config, and denies `lacuna-research` while retaining native tasks and project rules. Verify the running tool and MCP inventories before enabling live work.

Install `ops/ec2-live.yml` as `pnp-live/agent/config.yml`; the repository's `.omp/` holds project guidance, agent roles, and LSP configuration. Sign in to the approved Codex accounts on EC2 in this profile (`OMP_PROFILE=pnp-live omp login openai-codex-device`). Independent logins let both hosts use the same accounts without sharing refresh tokens; desk authority still belongs to just one host. Resume the one chosen Main transcript to preserve its thinking and service-tier overrides, then verify the effective Main and frontier model routes before arming. A fallback model in an unauthenticated rehearsal is not a valid production route.

Install `ops/pnp-standby.service` into `~/.config/systemd/user/`, reload the user manager, then `systemctl --user enable --now pnp-standby.service`. Inspect from SSH without opening a second Omp process:

```sh
cd ~/src/pnp
ops/standby.sh status
systemctl --user status pnp-standby.service
~/.local/state/pnp/runtime/tmux/bin/tmux -S "$XDG_RUNTIME_DIR/pnp-standby/tmux" attach-session -r -t pnp-main
```

Omit `-r` only when taking the keyboard; detach with `Ctrl-b d`. After Omp persists its first session, pin its exact JSONL basename from `~/.local/state/pnp/sessions/` with `ops/standby.sh pin-session FILENAME`. On process restart the service uses `--resume`, not `--restore`. If no session is pinned and history already exists, it refuses to silently start a second session. `ops/standby.sh status` distinguishes a dead pane from a live one and inspects the redacted local desk state. This service refuses to launch with `.workdir/authority.json` present. Before any separate live cutover, stop the standby unit and reconcile the outgoing owner.

### Native live terminal

Prepare the exact Omp 19.1.0 SDK on the standby host with `bash ops/native-main.sh prepare`. This installs a frozen private runtime; it does not start Omp or acquire desk authority. Only after the one-owner handoff, stop the standby, install the chosen Main JSONL directly under `~/.local/state/pnp/sessions-live/`, and run `bash ops/native-main.sh run "$SESSION_FILE"` in the dedicated owner's persistent tmux terminal. Attach to that pane, not a second Omp process. The isolated EC2 live launcher includes both native opportunity lanes. Verify the exact resumed transcript, model/thinking, enabled native tools, and absence of external MCP before arming. Start or adopt the existing services separately after reconciliation; the wrapper does not start services or arm intake. Stop this terminal before switching transcripts.

The native host observes the sweep's local status, mounts the exact completion tool (and optional frontier lookup), and starts one native background task in that Main without a model turn or a second desk caller. `.workdir/native-dispatch-events.jsonl` shows `attached`, `blocked`, faults and exact receipts. `dispatch_sweep.py status` projects `dispatch-reserved` (before invocation), `dispatch-invoking` (may already own an actual child) and `dispatch-stale` (actual receipt could not acknowledge that generation). Compare the exact run and session with native jobs and retained transcripts. A pre-invocation `reserved` claim can resume in the same transcript; an `invoking` claim never automatically retries after a restart. An actual native receipt can be recorded idempotently using `python3 native_dispatch.py record RUN ATTEMPT SESSION JOB AGENT` after Main verifies that child against the exact attempt. Without evidence, preserve the fence and resolve the exact lease through the normal operator path; absence from the job list does not justify replay.

Manual launch and this native host are mutually exclusive. Stop the native terminal and reconcile outstanding claims and leads before starting a stock Main fallback; do not use the manual waiter merely because a native event is delayed. Keep the same one scheduler, one preparation sweep and one lifecycle runner.

On the laptop, first run `bash ops/native-main.sh check-local "$SESSION_FILE"` while stock Main is still open. This read-only check uses Omp's own project session directory mapping and does not open the transcript. Then disarm, drain active leads and uncertain writes, and close stock Main. Open the same file with `bash ops/native-main.sh run-local "$SESSION_FILE"` in the terminal you want to keep. It uses the default profile and does not move auth, history, or desk state. Preserve the supervised scheduler, sweep and lifecycle runner across the switch. Verify the new `attached` event and live services before rearming. If startup fails, leave intake paused until either the native owner or the exclusive stock fallback is restored.

For a planned Main restart with active leads, use `python3 desk.py drain` instead of `disarm`. This durable gate stops only new grants, including manual `next`, while allowing current grants to finish, publish, renew, and release. Wait for no active grants or publication effects; known quarantines remain fenced. Switch the exact transcript, verify its attached event and supervised services, then run `python3 desk.py undrain`. `undrain` never arms a disarmed desk or clears STOP/uncertainty.

`ops/native-proof-policy.json` controls ordering of already-ready proof runs (`ledger` or earliest `expiry` first), how many prior work notes to link (0–5), and method guidance for new leads. The native host reads a bounded version-1 proposal through `native_dispatch.py policy` before each ready batch and records its digest with each transition to `invoking`. Replace the policy atomically to take effect for future launches, or restore the previous reviewed bytes to roll back. An invalid replacement leaves the last good policy active and reports `fault: policy`; an invalid initial policy blocks attachment. The policy cannot change grants, tool scopes, receipt ownership, or closeout. The first installation replaces the native Main once; subsequent policy edits and rollbacks do not restart Main or drain proof workers.

`run-local-explore "$SESSION_FILE"` resumes that same laptop transcript in the isolated native mode for method scouts and helper execution. It keeps the default profile, Omp model route, history and repo guidance, and disables ambient MCP, extensions, skills and context discovery. Verify the effective [scout](.omp/agents/opportunity-explorer.md) and [helper](.omp/agents/opportunity-helper.md) roles on the same pinned SDK, then switch only after a coordinated drain. Do not reopen the live transcript in a parallel process. Plain `run-local` runs neither opportunity lane.

### EC2 worker recovery

The nine `pnp-ec2-*.service` workers use transient user units. Linger keeps the user manager alive after SSH disconnect; it does not restore those units after a reboot. `bash ops/ec2-workers.sh status` shows the expected unit names, process state, PID and restart count, including missing units. `bash ops/ec2-workers.sh plan` prints the deployed commands for review; add a suffix such as `desk` to print only one. Neither command starts, stops, or arms anything. The Omp-service recipes below apply to non-EC2 supervision only.

After an authorized outage, verify the sole owner, parked laptop, exact live transcript, pinned runtime/profile and trusted upstream STOP state. Reattach to the existing Main using `~/.local/state/pnp/runtime/tmux/bin/tmux -S "$XDG_RUNTIME_DIR/pnp-live/tmux" attach-session -t pnp-main`; if it is gone, use the exact saved session and the [native terminal recipe](#native-live-terminal), never a new transcript. Reconcile pending desk writes, remote publication and native attempts before replacing their workers; preserve every quarantine. Adopt any healthy unit. Run only the reviewed command for a missing unit, after confirming no legacy Omp replacement owns it. Check the current PID and startup journal for each unit (`journalctl --user -u pnp-ec2-NAME.service`); then check desk, dispatch, lifecycle and frontier status as in the resume checklist. The lifecycle runner must report two check slots unless a different bound was authorized.

When the scheduler starts on a restored owner, keep intake disarmed or explicitly draining until Main, worker readiness and held jobs are reconciled. `arm` while draining permits known held work to prepare and publish while keeping `next` stopped. Verify actual native receipts before clearing the drain. Do not enable any unit for boot or run the whole plan over an existing cohort.

**Unexpected desk restart:** An active systemd unit can be disarmed after an automatic restart. Renewals and checks can continue while ready proofs cannot publish. In live EC2 Main, adopt or start one read-only Omp bash job (`async: true`, `timeout: 0`) for the desk journal:

```sh
exec journalctl --user --unit=pnp-ec2-desk.service --lines=0 --follow --no-pager --output=cat \
  --grep='^(scheduler ready \(intake disarmed;|invalid private file or state I/O failure;|pnp-ec2-desk\.service: Main process exited,)'
```

Use the same regex for `notify`. Check existing journal and live status first: the follower only reports future lines. A restart alert is not permission to arm. Reconcile the exact held runs and pending writes; if the current owner remains authorized, follow the drain → fresh arm → undrain recovery above. Confirm the first exact publication or intake result and preserve all uncertainty fences.

**Scheduler-only update:** Stage and test changes in a separate code worktree while production runs; do not copy or open the live ledger there. Prepare the rollback revision. At cutover, use `desk.py drain` to gate only new grants. Reconcile the exact in-flight transport and check renewal headroom, promote the verified code into the live checkout in one step, and restart only `pnp-ec2-desk.service`. Keep its working directory and state path unchanged. In the same deployment, verify the new PID, readiness line, authority, STOP and preserved arm state, then immediately `desk.py undrain`. Leave the gate closed if readiness fails; never roll back the live journal. Do not wait for proof leads to finish or stop dispatch, lifecycle or Main. Verify the next exact desk result and, for a grant, its native receipt.

## Proof environment

- `.workdir/proofs` is the trusted upstream snapshot. `bash proof.sh prepare` seeds a missing checkout from public upstream or a specified local source and ref. The one-time migration commands are `python3 runtime.py plan DONOR` and `python3 runtime.py import DONOR`. Once installed, the donor is not consulted. Preserve both `.workdir/runtime` and its `runtime-install.*` target, including the registered Nix GC roots. Re-register Nix roots if restoring to a different path/machine.
- Fetch before dispatch and again before publication with `bash proof.sh fetch`. Branch new work from the returned SHA, not the verifier's `HEAD`. Keep each active worktree on its recorded pin until an explicit recheck. Accepted proof additions improve examples and reveal settled steps without invalidating a check. Changes to the checker, Lean sources outside `Outside`, the build tools or runtime pins require reconciliation; never use a worker-modified checker or change shared Mathlib to fix a candidate.
- `bash proof.sh verifier SHA` rotates a clean trusted checkout to an exact accepted SHA and warms `checklemma` and `PEqualNP.Defs`. Do this between checks and wrapper builds, not for each proof-only commit. On NixOS it patches a private executable copy. If runtime pins differ, rotation stops before moving the checkout; if warming fails after moving it, resolve the fault before accepting another check. Five leases need not mean five Lean builds. Standalone solvers bypass the build queue; bound time and memory explicitly. A killed or timed-out probe gives no exclusion.

### Shared search tools

Proof leads and their specialists are authorized to use the optional local tools from their scratch directories without asking Main. Each new brief includes the absolute `SAT_BIN` path. Setup is Main-owned and never runs during grant preparation, dispatch, or the trusted checker. If missing, continue without it; do not install packages per grant or write into the shared environment.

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

The readiness line ends in `ordinary then hard` for production or `ordinary only` for the fallback. Check it when adopting a process. To switch modes, stop intake and reconcile any in-flight request before replacing the service. A scheduler restart during an explicit drain preserves the arm state so held proofs can still publish; otherwise startup is disarmed. The recorded intake timer and desk-call spacing survive either restart.

Readiness means the process is running, not that a lease has renewed. Inspect the actual service with `proc://desk-schedule`; the desk ledger records confirmed grants and renewals. `renewal at risk GAP` means the beat floor (`turn_at`) reaches or exceeds the recorded expiry; the warning alone does not confirm loss. `lease expired GAP` means the recorded deadline has passed without a confirmed renewal: stop that proof subtree, preserve evidence and reconcile the lease. An expiry notice does not clear the ledger or authorize a new request. If the scheduler exits, follow the [resume checklist](#resume-after-compaction) before replacing it and arming intake.

Successful renewals remain in the service log and ledger; they do not send notifications. If omp disables a notification stream, sweep the ledger and active jobs immediately. Recover ready work from the local dispatch sweep rather than restarting the desk scheduler just to prepare grants.

`desk.py status` reports `not_before`, the intake time floor, and `turn_at`, the time floor for a beat. These are Unix timestamps, not scheduled request times or promises of a grant or renewal. `intake.blocker` explains what prevents intake now (`standby`, `pending_request`, `expired_lease`, `disarmed`, `at_capacity`, `retry_floor`, `release_queued`, `renewal_due`, or `null` if eligible). `intake.gap` identifies the affected gap when known. `intake.reconsider_at` is the next timing check for `retry_floor`, not a promise to send `next`. Status does not attest that the scheduler is live.

`last_intake` is the previous journaled `next` attempt, not the current admission decision. It distinguishes `no_offer`, `checker_pressure` (numeric `retry_after_s: 600`), and `unresolved` from a confirmed `grant`; it includes the original HTTP status, or `null` if no reply was captured. `intake.blocker: at_capacity` describes the local five-slot budget, not a server denial. A grant outcome does not imply a proof lead started: check `undispatched` and the exact run in `dispatch_sweep.py status` for preparation and launch state.

The top-level `undispatched` list contains gap IDs of registered leases without a dispatch marker, including expired-but-registered leases that still need reconciliation. Markers survive restart and apply to a specific lease identity; a regrant with a new UUID is undispatched again.

### Local dispatch sweep

Adopt `pnp-ec2-dispatch.service` on EC2. With Omp supervision elsewhere, run one `pnp-dispatch-sweep`: `exec python3 -u dispatch_sweep.py watch`, readiness `^dispatch sweep ready`, notification `^dispatch (ready |settled |fault |expired-held |stranded-decision |standby)`. Routine queued and in-flight release transitions stay in the log and status. The sweep reads the local ledger once per second and starts eligible preparations independently; it never launches a lead or takes a desk transport turn. A lost notification cannot stop preparation or erase a ready binding.

In the stock Main fallback only, keep **one** asynchronous bash job running `python3 -u dispatch_sweep.py wait-ready` (`async: true`, `timeout: 0`, no `notify`) while intake is armed. It reads the durable ledger immediately and once per second until it finds ready work or intake pauses. Ordinary omp job completion wakes Main without consuming the sweep's notification allowance. The command only reads state and reports the currently ready runs; a lost completion does not consume the ready state.

On completion, recheck the ledger and actual jobs, launch or adopt each eligible lead, and acknowledge the exact dispatch. Rearm the wait **before resuming unrelated work**, not merely before going idle. Do not let reoffer research hold the batch. Do not start a second waiter if one is already running. Reconcile a still-visible ambiguous dispatch before rearming to avoid an immediate wake loop; do not delay unrelated eligible launches for it. On `paused`, wait for authorized resume. After a session exit or crash, reconcile and adopt or restart the wait in the new Main session. It does not keep an exited Main participating.

On a sweep notice, lead completion or resume, compare `python3 dispatch_sweep.py status` and `desk.py status` with actual jobs. In the native terminal inspect exceptions; only in the stock fallback, dispatch each ready run immediately if its exact lease is live and no lead already owns it. A finished job with a still-held lease is an exception: inspect its decision and the exact release queue/request. The scheduler already sends recorded eligible decisions immediately; don't replay an uncertain release or infer a decision from a stopped job. Recover or hand off the exact run if there is no recorded decision. `dispatched` is not proof of liveness.

Core-only grants (`Mathlib`, `PEqualNP.Defs`, and their submodules) get sparse detached worktrees. Their exact pin, core sources, runtime links and writable scratch are unchanged; accepted `Outside` proofs remain available via local Git, not copied per workspace. Other imports get full worktrees so the checked source closure is present. From `tree/`, use `git show "$PIN:$PATH"` or `git grep -n -e 'PATTERN' "$PIN" -- lean/PEqualNP/Outside` for examples. Plain `rg` searches only materialized files. For manual cuts outside the sparse patterns, use `git add --sparse -- "$CUT_PATH"` after normal authorization and checks; ordinary scoped submissions still freeze the candidate from scratch.

`brief.py` reuses exact accepted declarations cached by path and blob, checks local object availability and ranks the entire pinned corpus. The cache contains no grants or proof bodies; it is independent of the frontier index and summarizer. A cold or unavailable cache computes the same brief from local Git.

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

The runner and desk scheduler are separate; checking or pushing does not take the desk transport lock. New automated fork pushes and PR writes require owner authorization and armed intake. Disarming closes this separate write guard but does not stop scheduled releases or renewals. Follow the [full owner pause procedure](#resume-after-compaction) to stop the supervised work and reconcile interrupted operations. Restarting the lifecycle runner does not arm intake.

The runner uses two independent check slots by default and reserves a separate slot for serialized publication and recovery. `run --check-slots 1` is the resource-constrained mode. Each slot checks a different generation; changing the bound requires restarting only the runner after reconciling active checks and pending remote writes.

For ordinary publication the worker runs the pinned upstream format/import and dependency-closure guards, then builds the exact frozen candidate in Bubblewrap. `validation: pinned-build` in readiness certifies this local preflight, not a kernel verdict on the posted statement or its axioms. GitHub runs the authoritative checker after submission. A separate local full `check.py` remains available for diagnostics and the manual cut path; it does not gate ordinary PRs.

Each isolated build preflight has a 15-minute wall-clock budget. When the supervisor enforces that deadline, the runner stops that sandbox and queues `out_of_time` only for the same live frozen revision, retaining the candidate and bounded log. This is not a checker rejection and never reaches fork or PR writes; an ordinary subprocess failure remains `blocked` for Main to diagnose. Main may end an earlier verified stall after an exact release decision if no viable checked path remains. Do not wait just to exhaust the timer.

The preflight requires trusted Bubblewrap with `--tmp-overlay` at `.workdir/lifecycle-bwrap/bin/bwrap` (`PNP_BWRAP` may name another trusted absolute executable), a clean compatible accepted verifier checkout, and the pinned Lean runtime. Root the installed Nix output with `nix-store --add-root "$PWD/.workdir/lifecycle-bwrap" --indirect -r /nix/store/EXACT-BUBBLEWRAP-OUTPUT`. Each sandbox sees read-only source and accepted-only Git objects, the exact frozen bytes, and the minimum posted target; it has no host home, desk ledger, receipt, credentials, or network. A verified preflight reuses the warmed verifier's `PEqualNP.Defs` outputs as a read-only backing layer. Its writes go to a private disposable overlay; neither candidate outputs nor the diagnostic artifact cache are shared. Omp proof agents themselves are same-user collaborators, **not** OS-isolated sandboxes.

In Main's Python eval load `%load lead_tools.py` once. For a `ready` run call `print(mount_lead(RUN))`, mount only that returned name on the corresponding native proof lead, and describe its completion actions:

| Action | Lead input and meaning |
|---|---|
| `status` | No additional arguments. Read only this generation; `stale` means stop and preserve evidence. |
| `finish` | `reason` and short `evidence` (exact obstruction, bounds, and retained replay if any). `queued` means the decision is recorded, `pending` means the request needs reconciliation, and `confirmed` means disposition is known. The lead may end after recording its decision; it does not wait for the desk. |
| `submit` | A plain `.lean` `filename` under its scratch and `sha256` of the exact bytes. The tool freezes the candidate before returning. `repair` means fix the same theorem, hash the changed bytes and submit again. `blocked` means Main must resolve infrastructure/eligibility. `submitted` means the precise PR was confirmed and release was queued, not that the upstream checker accepted it or that it merged. |
| `assist` | In isolated opportunity mode: a short standalone premise in `evidence` for a complete or imminently PR-ready ordinary proof. Queues one advisory helper request for this exact live revision. Do not wait for it to submit or release. |
| `assist_status` | Near PR, read this exact live revision's advisory result or a precomputed helper with matching statement, mode, and imports. Recheck before using. No cross-run lookup, publication, or lease access. |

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

`python3 lifecycle_runner.py status` reports `timings_s` for each run's current revision: `queue` from candidate acceptance or retry to checker claim, `checker` from claim to verdict or local fault, and `pass_to_pr` from readiness to recorded confirmation of the exact PR. An in-progress phase shows elapsed time so far; missing measurements are `null`, including stages not observed before deployment. These are wall-clock stage durations: checker time includes staging and can include downtime if the runner resumes the same revision. PR confirmation is not acceptance or merge.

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

With a free slot, the local intake timer is 15 seconds from receipt of the last `next` response, ordinary or hard. The only exception is a JSON `retry_after_s` equal to the number `600`, which sets 60 seconds from receipt. Ignore `Retry-After`, every other body interval and a string `"600"` when setting this timer. HTTP 429 is logged; the status neither changes this rule nor switches the scheduler to another cadence.

## One assignment, end to end

1. **Intake and renewal.** Only Main and its authorized services operate the desk. When authorized, [reconcile grants, alerts and jobs](#resume-after-compaction), then run the one [supervised scheduler](#launching-the-scheduler). It starts disarmed. `python3 desk.py arm` enables scheduled `next` up to five held leases, including undispatched ones. For desk calls, `disarm` pauses only scheduled `next`; it cannot undo a sent request, and releases and beats still run. At capacity, neither kind of `next` is sent.

   Confirmed grants, including ones recovered from uncertain requests, leave the arm state unchanged, as do known empty, throttled and already-held replies. The local dispatch sweep reads the ledger even when `grant GAP` is missed. Treat notices as wakeups, not a complete queue. Confirm each lease and dispatch its ready lead without disarming for ordinary preparation or waiting for a candidate, PR or public verdict. `renewed GAP until ...` reports a confirmed renewal; on `gone GAP`, confirm the ledger state, record the loss and cancel only the affected proof subtree. Use the exact registered gap ID for desk actions, not a guess.

   The scheduler sends eligible releases first, then due renewals before requesting more work. A live lease's renewal becomes due no later than 30 seconds before expiry to allow for transport. `next` has a 15-second transfer deadline; beats and releases keep their existing 30-second socket timeout. This gives renewals priority over new intake, not a guarantee of renewal.

   Desk calls are serialized, including explicit `beat` and `release`. A beat or intake request must honor the handoff time floor and five seconds of spacing from the most recent desk receipt (or recorded send time if there is no receipt). Intake also observes its own poll timer. None of these timing floors delays a release. `disarm` does not preempt an in-flight request or waive spacing for a beat.

   Inspect every uncertain request and retain its exact incident record. An ordinary `next` whose transport ended without a response (`quarantined_intake`), a release with no response or a captured Worker `1101` (`fenced_releases`), and an exact beat with a captured Worker `1101` (`fenced_beats`) stay unresolved but do not block unrelated intake. The sole scheduler can send a fresh unqualified ordinary `next` with `another=1` at the normal cadence. The desk still enforces its holding limit. The local five-slot cap excludes isolated releases and beats after the last confirmed expiry. No hard or named requests while these incidents are isolated. Unclassified next outcomes, unanswered hard or named requests, and other uncertain beats still require reconciliation before new grants. Unrelated publication, releases and renewals keep moving.

   Never replay or clear an uncertain operation. Use `recover` with correlated evidence. `quarantine-next REQUEST` only marks a known ended ordinary transport with no captured reply; it does not send, arm, or terminate anything. An exact new grant for a release-fenced step replaces the old **local** binding, not its unresolved request or retained proof work. Use the fresh receipt and run, comparing prior `work.md` and scratch against the new brief.

   For a captured HTTP 500 with Cloudflare Worker error `1101` and no remaining local leases or other pending requests, use the read-only [desk board](https://pequalnp.com/desk/board) under the existing sole owner. Save the full HTTPS JSON and no-cache response headers as owner-only files under `.workdir/desk/incident-REQUEST/`, then run `python3 desk.py recover REQUEST --board FILE`. The snapshot must be newer than the failed response, name all holders, reconcile the per-gap and global totals, and show no holding for this handle. Recovery records `empty_holding` and the board hash; it does not claim the failed request never changed state. The armed scheduler resumes without restarting. An incomplete board, a remaining holding, or a transport timeout still requires normal correlated evidence.

   When the only pending records are one quarantined ordinary request and one captured Worker `1101` release for the only recorded holding, wait for that exact holding to expire and capture the board with a fresh query key (e.g. `/desk/board?reconcile=$(date +%s)`). Keep the complete HTTPS body and headers from the same `200 Cache-Control: no-store` response. Run `python3 desk.py recover-empty-board QUARANTINE_REQUEST RELEASE_REQUEST --board FILE --headers FILE` under the sole owner. The response date must be at most 60 seconds old and newer than both the recorded expiry and the last desk call; the complete board must show zero holdings for this handle. This records `empty_holding` on both requests and retires the lease without claiming the release succeeded. A cached, stale, incomplete or nonempty board is not sufficient.

   Do not run parallel pollers. `python3 desk.py next` and `next --hard` are explicit one-shot requests outside the scheduler. Reconcile pending requests and expired leases first. Neither command can run while the scheduler owns the intake lock, even if disarmed. For search assignments preserve the posted shard and bounds; see the [current desk rules](https://pequalnp.com/join.txt) and the [local turnover override](#lease-turnover).

   For a hard/open grant, record the posted level at dispatch and scope a concrete route to a complete proof. Keep renewing while work is live; once the lead records a release decision, use the same [turnover](#lease-turnover) as for any other grant. Being offered after an ordinary request does not make the hard grant a backup: it occupies its own slot and gets its own lead.

2. **Prepare and dispatch each grant independently.** The [local sweep](#local-dispatch-sweep) prepares eligible grants; dispatch each `ready` run on arrival without waiting for other grants. The ready binding identifies the exact gap, run path and accepted SHA. `settled` means the canonical path is already on accepted upstream: reconcile before dispatch. A preparation error affects only that gap. Inspect retained incomplete runs before retrying. While the sweep is stopped, the manual fallback is `python3 prepare_grant.py "$GAP"`; use `--ref` to pass an already fetched accepted SHA.

   An open PR, even with a positive comment, is not cause to auto-release. Search is bounded by title, time and count; absent results do not prove there's no competition. `head-prefix-only` is not a verified full-head verdict. Pass only relevant public diagnostics and their limits to the lead. If GitHub search is unavailable but the accepted pin and lease are confirmed, proceed and record the evidence gap.

   Main hands off a prepared environment, not a proof plan: the brief, exact pin, scratch and `work.md` paths, `PNP_TREE="$RUN/tree"` and `bash /path/to/pnp/proof.sh build ...`, and the exact completion tool. Never pass the receipt. On a reoffer, pass the prior `work.md` and any already-known relevant artifacts immediately. The lead compares statements, mode and assumptions, then chooses where to resume. `--evidence FILE` remains available for manual preparation.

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

Start one `pnp-repair-inbox` service with `exec python3 -u repair_inbox.py watch`, ready on `^repair inbox ready`, notify `^repair pending `. A notice requires the reviewed authoritative workflow to identify our exact submitted head, file blob, statement and checker rejection, plus an open PR and absent accepted path. Generic failed workflows, prefix-only comments and advisory checks are discovery hints at most. Discovery is bounded; `scan --run ID` or `scan --pr PR` can recover an exact known case and `pending` revalidates retained entries. No notice is not proof that upstream checked or accepted anything.

On a failed authoritative attempt, read only the failed `check` job. The reviewed workflow may also list a skipped `read` job from the same attempt; it is not rejection evidence. If upstream changes the workflow, review the accepted blob and replay the exact job and verdict checks before adding it to the observer's allowlist.

Send a verified rejection for the submitted head back to the original proof lead without acquiring another lease. Read the exact run's `work.md` and original job ID; pass the existing PR, full rejected head, canonical file, frozen source/revision reference and authoritative run URL. If the original job is gone, hand the same evidence to a repair lead in a separate scratch directory. Do not mount the old lease completion tool for this work.

After actual delivery to that lead, record it with `python3 repair_inbox.py ack PR --revision N --head SHA --lead-handoff LEAD`. Do not acknowledge an ambiguous handoff; recover the existing job or message from omp first.

The lead returns a repaired one-file candidate and its pinned build result. Main verifies the current PR is still open on the same owner/fork/head, rechecks the exact posted theorem and acceptance state, then updates **that branch only** with a non-force child of the checked head. Confirm the new PR head and file blob. If the head moved, the unit settled, or the push outcome is uncertain, read back and reconcile; never create a duplicate PR or send another lease release. A closed PR, workflow fault, advisory check, or unmatched head is not an automatic repair.

The proof lead is the sole writer of private `$RUN/work.md` after dispatch; preparation creates the initial file. The lead records its actual omp job ID, trusted SHA, assigned tree, current phase and next discriminating check. It links the brief, reused or failed evidence, check/readiness, PR or observed release/loss, and updates the note at material transitions. Call `finish` before nonessential notes or cleanup. Specialists write only their own scratch and report back; they do not edit the run note. Main reads the note for resumption, handles exceptions and public verdicts separately, and only takes over writing if ownership is explicitly transferred. The ledger remains authoritative for renewals, release and PR phase. Never put credentials, binding tokens, or private lease UUIDs in the note.

Measure **lead start → frozen candidate → local preflight pass → confirmed PR → public verdict** separately. Count a built candidate lost to a competing merge separately from a failed build, upstream checker rejection, or a run that produced no candidate. Preserve exact blockers and bounded negative evidence for reoffers. Compare proof approaches on matched assignments, not on leaderboard merge timestamps.

## Replaying a proof family

Use the posted statement, not its title or leaderboard credit, to define the family. Pick an accepted proof by its hypotheses and method; record the exact SHA and path. An open PR can flag a race or an obstruction, not supply trusted source.

- For a finite certificate, regenerate inputs from the exact statement, verify the instance-specific premises and replay the certificate. Do not reuse a certificate merely because another declaration has the same shape.
- For a transfer argument, check the explicit mapping or restriction, every changed hypothesis and any quantitative bound it must preserve. An isomorphism of a residual instance is not evidence for the cost of reaching it.

Reuse the invariant or certificate construction, not an unrelated conclusion. An exactly applicable helper from pinned accepted source can be ported into the assigned file's helper namespace; independent reimplementation is not required. Port only its necessary dependencies, retain applicable notices, identify adaptations and cite the source commit and path in checker-safe comments. Verify the posted statement and dependency list through the pinned checker. Preserve generators, replay commands, per-instance assumptions, bounds and failure evidence outside the PR. Value submissions are a separate upstream mode and not supported by this ordinary-proof loop.

Matching ordinary singleton/pair `FanInTwo` briefs offer `pair_promise.py INPUTS MASK GATE_BOUND` from scratch, with the pinned example [`L_meta_24157.lean`](https://github.com/open-goat/pequalnp-proofs/pull/34154). The brief requires the exact statement shape and unchanged evaluator, gate-count, and example blobs at the grant pin. The tool first offers bounded formula synthesis on care signatures for up to six inputs. If that misses and the route warrants a second check, run the brief's `--shared-dag` command with the shared PySAT Python. It searches circuits that can share gates, capped at 30,000 conflicts. Both commands have wall-clock and memory limits and independently check topology, size and every ordered input before emitting a Lean circuit. Use the usual pinned Lean checker; `no_witness`, `encoding_unsat`, or a timeout is not a circuit lower bound. Record which route found a witness and whether it led to a frozen candidate.

## Frontier knowledge

The frontier is for reusing the community's work, not scoring contributors. Keep three distinct layers: accepted Lean objects at exact pins, best-effort public PR observations, and reviewed notes describing reusable arguments, hypotheses, limits and open cases. Only the first is trusted proof source. Unmerged PRs and the collector's `merged` metadata are advisory; the current collector reports checker attribution as unknown. A failed or bounded PR sample is never evidence that nobody submitted or that a proof is absent.

### Proof structure and upstream publications

`python3 frontier.py structure GAP [--pin SHA]` reads the exact goal file and canonical reduction files in an indexed accepted snapshot, plus reviewed proof cards and their anchor freshness. A reduction file on main shows a checked implication, not that its hypotheses are proved. Use `history GAP`, `history '#PR'`, or `history REDUCTION_PATH` for observed open/merged/closed variants; those are not accepted proof steps.

When a proof or failed transfer yields a reusable lesson, write a short card: exact goal and mode; steps and load-bearing hypotheses; which premise succeeds or fails, and evidence for it; one next check and what it would not settle. Record it only after review:

```sh
python3 frontier.py record TITLE FILE --gap GAP --method METHOD \
  --statement-sha DIGEST --source PIN:LEAN_PATH
```

Use 1–8 exact accepted proof anchors (`--source` repeated). Keep the same method key for related gaps; `notes METHOD` finds their cards. Recording a later card for the same gap and method supersedes the earlier one without removing it. `structure` reports `matched`, `changed`, or `missing` against the selected pin, independently of supersession. Match the posted statement digest before reusing an instance-specific finding. Selected cards attach to a prepared brief only for the same gap and statement, the latest revision of that method, and unchanged accepted source blobs. Cards store reviewed reasoning and its limits, not a checker verdict. Non-Lean or bounded evidence goes in the card as such, with the replay linked; raw PR variants stay in advisory history.

New ordinary check briefs with core imports automatically include up to two of the newest compatible cards within the existing three-note cap. The assembler reads the local reviewed snapshot without waiting on Frontier, matches the exact gap and statement digest, and compares accepted anchor blobs and the non-`Outside` Lean tree at the proof pin. It displays the snapshot and proof pins, or says when local context is unavailable. Explicitly selected notes retain priority. This does not change the dispatch policy or rewrite running briefs; leads can consult the mounted read-only `frontier_lookup` at their exact pin.

The same watcher tracks published top-level `notes/*.md` by Git pin and blob (`frontier.py research [PATH]`) and polls the upstream versioned program map, graveyard and paper list (`frontier.py hub [map|graveyard|papers]`). The hub is best-effort, about every ten minutes: it stores exact exporter refs and bounded typed metadata, not a mirror of all dead-end prose or a source of proof acceptance. An unavailable resource leaves the last observed version intact, and `resume` shows its source freshness separately. No lease calls, new worker, or automatic promotion to a reviewed card.

### Bootstrap and catch-up

1. If the watcher isn't running, run `python3 frontier.py scan`; otherwise wait for its first accepted checkpoint. Run `python3 frontier.py bootstrap`. The first scan records a bounded live baseline; bootstrap indexes the full canonical accepted proof inventory at the chosen immutable pin, not every argument in every file. A file without a recognizable safe declaration still has a path/blob entry. Older accepted objects remain reachable in the watcher-owned bare repository. Historical unmerged revisions not observed by the collector may be unavailable.
2. Use the isolated frontier operator below and load `%load frontier_tools.py` in its Python eval. Run one native bootstrap analyst job with the pin, actual catalog counts and representative reviewed excerpts. The original core was synthesized with `openai-codex/gpt-6-luna`; do not confuse that historical run with the live Sol role. Use bounded catalog/notes pages and optional independent specialists to cover broad work. Distinguish reviewed, sampled and unavailable families. Cite exact pin/path/blob and contributor where corroborated.
3. Review the result against its sources. Save the main map and focused family notes with `python3 frontier.py record TITLE FILE --core --source SHA:PROOF_PATH` (repeat `--source` or `--observation SEQ`, up to eight total). Then `python3 frontier.py bootstrap --caught-up` marks that indexed pin reviewed. Live collection and proof dispatch need not wait, but keep post-pin analysis queued until the baseline synthesis is reviewed. Go through the pending post-pin inbox before declaring the incremental handoff caught up. Record later changes without `--core`: the core stays browsable as a pinned baseline, and accepted inventory snapshots track new main pins without overwriting older ones.

If the accepted collector falls behind, it fetches once per scan and walks forward in first-parent batches (up to 128 commits and 512 changed paths per checkpoint, eight checkpoints per scan). An oversized batch is shortened, not skipped. Each checkpoint retains its net path changes, exact Git identities, and a catalog snapshot. A failed batch leaves the last verified checkpoint intact and reports a reason; it never advances past the failure or resets history.

Read `frontier.py status` or `resume`: `accepted.status` is `catching-up` until the verified `tip` reaches `fetched_tip`; `remaining_first_parent`, `checkpoints`, and `changes` show progress. The watcher pauses five seconds between bounded catch-up scans, then returns to its normal cadence. `catalog.pin` is the last successfully indexed checkpoint, not necessarily the fetched tip. Consider accepted ingest caught up only when accepted is `current` and the current catalog pin matches its `tip`. PR and hub sampling retain their independent cadences.

### Live watch and agent handoff

Only start when authorized. Adopt the actual `proc://pnp-frontier` service when healthy; inspect it before starting because reusing a live name replaces the process. The collector has its own bare Git store, public read-only HTTP, and no desk or model operations. Use the native omp service:

```json
{
  "name": "pnp-frontier",
  "command": "exec python3 -u frontier.py watch",
  "pty": false,
  "ready": {"log": "^frontier ready$", "timeout": 15},
  "notify": "^frontier (wake|budget|accepted) "
}
```

Git main is checked every few minutes. Public advisory sampling is slower and backs off on a rate limit; check source freshness separately with `frontier.py status`. `frontier.py targets GAP ...` optionally prioritizes exact public gaps without reading desk files or deciding whether they're eligible. Relevant transferable results are useful even when no lease matches. At most one coalesced wake per five minutes and 24 per start are attempted. Wakes are hints: disconnected notices are not replayed, a readiness timeout can leave a live service, and after the budget the inbox still fills. On resume, check `proc://pnp-frontier`, `status` and `inbox`; if `more` is true, continue paging via exact acknowledgements, not waiting for another wake. Stop only this watcher via `proc://pnp-frontier/kill`; restarting it does not discard the journal.

Run analyst launches in a separate omp operator so the coordinator's ambient MCP or extension tools are never inherited. This is a process-only overlay, not a change to either user's settings or the normal proof workers. Save `$ATTEMPT` as a distinct private directory below `.workdir/frontier/attempts/` before starting:

```sh
omp --config .omp/frontier-isolated.yml --no-extensions --no-skills \
  --no-rules --no-context-files --tools task,eval,wait --session-dir "$ATTEMPT"
```

When authorized and the core is reviewed, launch `python3 -u frontier_analyze.py watch` as a **second** supervised omp service named `pnp-frontier-summary`, with readiness `^frontier analyst ready$` and notification `^frontier (significant |analyst fault )`. It consumes new observations without requests from Main. The live role is pinned to `openai-codex/gpt-6.2-sol`; Luna wrote the historical bootstrap. Sol starts with reviewed notes, known provenance and lexical inventory, not raw proof code or PR prose. It cannot independently review a proof from a lexical shape.

PR updates have a separate evidence lane. Tool-free GPT-6 Luna sessions group newly observed openings, revisions, merges and closures by canonical lemma target, with PR number, head and state pinned to each observation. Multiple PRs for one target, including subsequent batches, resume the same Luna session under `.workdir/frontier/pr-sessions/`. Value-bound variants share their underlying value target; different cut or lemma paths are not presumed equivalent. Sol receives only validated Luna lifecycle reports for new PR conclusions. A paused PR lane does not stop accepted Git analysis.

Accepted Git has two independent lanes. At cutover the analyst saves the accepted journal high-water mark once, under its lock. The retained `accepted` cursor drains observations through that mark; `accepted-live` starts there and consumes only observations above it. A stalled backfill cannot delay fresh accepted evidence. Neither lane resets on restart, and the ranges do not overlap. The advisory PR lane is independent of both. `frontier.py resume` shows the split, cursors and recorded activity.

Each lane starts its next ready batch immediately, one batch in flight per lane. Only an idle lane checks for new journal work every second. Automatic Sol triage follows the strongest lead with bounded lookups and reports a next check instead of running a proof investigation. The summarizer advances a lane's durable cursor only after its native attempt has settled. This does not acknowledge observations on Main's behalf.

An ambiguous interruption pauses only its lane. For a planned restart send `SIGTERM` to the watcher Python PID only, not the process group or supervisor unit. The watcher stops taking batches, settles active calls, and exits; start its replacement once the old watcher has exited. If the watcher reaped a graceful Omp `SIGHUP`/`SIGTERM` exit with its matching shutdown diagnostic and no saved output, it records cancellation; the replacement can continue from the unchanged cursor. If the watcher died too, verify the exact native Main and children have stopped, then use `python3 frontier_analyze.py retry-shutdown ATTEMPT` with the watcher stopped. This requires the retained Omp shutdown diagnostic and refuses to discard a structured result, saved push, or completion. `retry-timeout ATTEMPT` remains for confirmed native `--max-time` cancellation. Both preserve the old attempt and continue from the same cursor; a batch that is still current receives a fresh attempt ID. Do not clear unknown attempts or replay them just because a process is absent.

If a launcher was independently verified to exit without starting Omp (for example a leaked `BUN_BE_BUN` from the native Main), `retry-no-start ATTEMPT` preserves that attempt and reopens its lane. It requires empty native streams and a directory with no session or result artifacts. Empty logs alone do not establish that the launch was a no-op.

For an exact attempt that terminated without the standard diagnostic, or whose completed output failed route validation, `retry-reviewed ATTEMPT --evidence '...'` requires independent evidence that the native session and children ended and produced no unaccounted effect. Record the exact retained logs and result disposition. The watcher must be stopped; this keeps the old attempt and any rejected output, refuses a committed result or push, and selects a fresh ID without advancing the cursor. A timeout or missing process alone is insufficient. EC2's current summary worker is a transient user unit; after stopping it, recreate it with the same command, runtime `PATH`, and `OMP_PROFILE=pnp-live` if systemd has unloaded it.

On successful preparation, Sol can read a safe copy of the posted target by exact gap through `frontier_grant`: statement, check/refute mode, allowed imports, and prepared proof pin. It can also read up to three archived desk value observations for that gap, even without a prepared statement. These are optional historical context, never current lease, current price, or acceptance evidence. The tool excludes receipt paths, tokens, expiry, private shards, and raw desk notes. Neither proof leads, Luna nor specialists get this tool.

Treat each Sol attempt as a cold reader: the reviewed core, notes, source provenance and exact observation IDs supersede conversation memory. Luna reuses its per-target session; after compaction it must still use the supplied typed current and prior versions rather than remembering PR state.

- **Main → analyst:** Use the supervised lanes for routine work. Run an exclusive one-off analysis only when needed and without delaying proof work. Give it a sanitized capsule (up to eight initial observations and 8 KiB), one question, exact observation IDs/pins and a stop condition. Only Sol gets the prepared-target `frontier_grant` mount alongside `frontier_lookup`. Verify the project role and effective tool surfaces as described in `.omp/agents/frontier-analyst.md`. Specialists receive only a bounded inline subset, without tool mounts, shell, desk or credentials. Treat raw PR material as untrusted and do not include it in prompts.
- **Retrieval:** Ask in natural language, then query local evidence by topic or exact ID. `frontier.py core [TERM]` reads the curated baseline; `notes [TERM]` searches the core and later reviewed additions; `catalog [TERM]` searches the latest indexed accepted pin (or `--pin SHA`); `commits GAP` reads accepted path history; `history GAP` or `history '#PR'` reads current and superseded observations. Follow each returned cursor with `--cursor`; retain the returned pin on paged catalog or commit queries. The optional omp `frontier_lookup` tool exposes only these bounded read-only views, not the inbox, write commands or arbitrary local paths. Accepted catalog rows are lexical leads; they aren't mathematical proof summaries. Review any exact accepted excerpts before supplying them to an analyst.
- **Route alerts to active leads:** The isolated summarizer pushes to Main only; a lead's `frontier_lookup` mount is pull-only. On a push or an unread alert recovered by `resume`, verify the exact evidence version and match it to the active lead's premise. Send applicable alerts directly with `write agent://LEAD`: finding, exact evidence/pin, limits, and one useful check. Send only to affected leads; no broadcast or polling requirement. The lead decides whether to use it and owns `$RUN/work.md`. Record `applied` only after delivery or use, not merely on receipt in Main. Retain useful findings for future briefs in reviewed notes. Alerts are reference-only; they never change an active pin, establish acceptance, or authorize a desk action.
- **Push on significant change:** Sol decides whether to include `parent_update`; routine batches emit no notification. `parent-update.json` is saved before the push. `resume` lists saved guidance without a recorded disposition; it does not measure delivery, analysis progress, or system health. Use it to recover relevant guidance; do not bulk-acknowledge older alerts to reduce a count. Inspect the saved `file` under `.workdir/frontier/` and record `frontier.py alert-review ATTEMPT REVISION retained|applied|irrelevant` when you actually evaluate that revision. An older review cannot hide a changed alert. Sol's cursor and source observations are separate from this review.
  Each automatic push must cite an assigned observation. The sole cross-batch exception is a current accepted observation with the exact same canonical path and blob as a cited assigned PR. File corroboration is not attribution, PR checker approval, or proof applicability.
- **Recovery:** Before a native spawn, record the batch/attempt and bounded intent in a separate completed call in the private frontier work account; record the actual agent ID after. Resume normally rather than auto-restoring ambiguous operations. Use `proc://`, `history://` and `agent://` to adopt a matching active job or retained result; do not replay an ambiguous spawn or message. When the observation is resolved, `frontier.py ack retained|applied|irrelevant SEQ ...` marks those exact current versions. A late answer or acknowledgement cannot clear a newer version.

### Desk opportunities

Main runs `python3 desk_opportunities.py sync` to archive frozen points from retained receipts, and `python3 desk_opportunities.py board FILE` to import an already captured full official `/desk/board` response. These do not poll the desk. Listed board prices and frozen lease points are separate dated observations; a reoffer never overwrites an earlier price. The board shortlist reflects the latest complete archived snapshot, not current availability.

```sh
python3 desk_opportunities.py rank
python3 desk_opportunities.py review "$GAP" --term 'literal method phrase'
python3 desk_opportunities.py nominate "$VERSION" --note "$NOTE_ID" --premise 'First premise to check'
```

After a significant frontier discovery, review high-value matches by mathematical premise, not by shared keywords or points alone. `review` returns exact desk versions, canonical settlement, frontier history, matching notes and named-request decisions. Main can nominate an ordinary exact gap with a concrete first check backed by a reviewed note whose accepted blobs still match. Never put credentials, raw receipt details, or private shards in the premise. A confirmed terminal step or exact canonical proof on accepted main is a stop; a merged PR for a related statement, mode or bound and an open competing PR are not.

The sole scheduler consumes at most one pending nomination on an otherwise eligible ordinary turn. It still prioritizes releases and renewals, honors STOP, capacity, timing, and uncertain-request fences, and rechecks the canonical path on accepted main. A nomination is one-shot and expires after 180 seconds if not sent. It is not permission to probe or retry the desk. A confirmed grant follows ordinary preparation and native dispatch; the lead sees the exact note and first premise only if the note is still valid at the prepared pin. No authorization or decision depends on the opportunity archive being available.

Follow [upstream rules](https://pequalnp.com/join.txt): general method preparation is welcome before a lease, but do not dispatch exact-target proof production for a unit not handed to us. Reuse any previously checked artifact only after comparing the new grant's statement, mode, imports and accepted pin and checking the exact bytes through the normal publication path. This flow neither claims `have=proof` nor submits without a lease.

Run one `pnp-opportunities` service: `exec python3 -u opportunity_watch.py watch --admit --explore`, readiness `^opportunity watcher ready$`. `--admit` enables verified nominations, `--explore` enables durable method questions; neither is needed for observation-only use. The service samples the full public board every five minutes, stores the compressed capture by digest, and rotates through up to 32 high-value ordinary offers in that exact capture. It makes at most three `/desk/row` reads per capture, normally spaced by 30 seconds; a waiting checked route can use the remaining budget when an eligible slot opens. A new frontier checkpoint or proof card revisits recent exact rows locally. Missing or stale data is not a verdict.

The automatic gate is a checked, pinned source for the identical proposition, or a mechanically supported stronger bound on the identical problem and polarity. Similar names, a different problem instance, a weaker bound, an advisory PR, or a high price alone cannot trigger an automatic nomination. The ordinary Sol frontier lanes can still bring less certain methods to Main for review. A route is nominated once, only while the scheduler is armed and unfenced; it does not preempt other work. The named receipt must match the reviewed statement, mode and imports before the note and first premise enter its brief. If the match is lost, the normal authoritative receipt still owns the assignment.

Use `python3 opportunity_watch.py inbox [GAP]` to inspect what was considered, exact prices and statement versions, checked blob, observed pin, outcome and linked nomination. A checked lead is not a checker verdict for the target. Use `once` for an observation-only sample when no live opportunity watcher owns its lock. Native dispatch attaches the actual proof lead to the existing Main chat only after a confirmed eligible grant.

**Independent method work.** An isolated Main runs up to two input scouts and three execution workers, in addition to five ordinary grant leads. Scouts can delegate up to two independent capsule-only checks (depth two). A promising scout settlement durably queues the reusable premise for execution, not the target theorem. Execution workers develop one standalone helper statement and argument, with the smallest replay and explicit limits. Each lane refills on settlement, subject to actual native/model capacity, local ownership and STOP; neither waits for a desk slot or an intake reply. Execution gives an eligible held proof's explicit helper request the next free slot without preempting active jobs. No additional desk caller, checker slot, or publisher.

Use `python3 opportunity_explore.py inbox` to review the exact public proposition, board and row versions, evidence key, native receipts and report. The first scout may start with weak lexical hints. Subsequent passes need new agent-reviewed evidence: compare the frontier finding to the precise target and the previous failed premise, then record a short card with `frontier.py record ... --gap GAP --method METHOD --statement-sha SHA --source PIN:PATH`. An unchanged card, price change, unrelated merge, or new lexical match does not renew an attempt. A real change in the premise or its accepted source can reopen it; the old disposition remains visible. Exact accepted proofs, terminal desk rows and matching local checked candidates are not exploration work. Neither a failed exploration nor a desk failure disposition closes an otherwise open target.

Inspect both stages with `opportunity_explore.py inbox`; `lanes` separates occupancy, and each row includes timestamps to distinguish queue-to-start from execution time. `throughput.py` still measures candidate-to-PR. An ambiguous invocation holds its lane slot until reconciled against actual jobs. Do not replay it on restart.

Scout reports retain the cited assessment separately from the standalone helper text within each existing report field. Only the three validated helper suffixes reach execution; the target, provenance and receipts stay behind. `helper_route` in the scout inbox records a queued execution ID, the existing execution reused by an exact duplicate of the same capsule and posted binding, or why no execution was queued. A changed premise or binding is not a duplicate. Legacy standalone reports remain readable; old scout receipts are not replayed automatically.
Use plain words rather than slash shorthand in standalone helper text: path-like strings are rejected, including slash shorthand that is not an actual path. Keep cited paths in the assessment only.

For a complete or imminently PR-ready held proof, the existing lead may ask for one standalone premise through `assist`. The caller keeps working; the executor receives only that premise, never the proof's completion binding, target receipt, or private files. On settlement the native host checks the exact run, revision and still-running local lead before a best-effort redacted wake; it never revives a lead. `assist_status` can read the result even if the wake is missed. As elsewhere, same-user Omp transcripts are not an access-control boundary; no secrets belong in them. Keep ordinary dispatch independent of the research journal. Recheck exact statement, mode and imports, fold private premises into the assigned file promptly, and use the normal pinned check and PR path. No separate PR for an unleased premise. If no feasible route remains, release with the applicable disposition and actual blocker.

### Upstream policy review

Run one independent service `pnp-upstream-policy`: `exec python3 -u upstream_policy.py watch`, readiness `^upstream policy ready$`, notification `^upstream policy review `. It samples public `join.txt` and the desk frontend plus the collector's trusted accepted Git pin every five minutes; it doesn't touch the desk scheduler or fetch new Git data. Repository coverage is `tools/pnp.sh`, `CONTRIBUTING.md`, `tools/check-lean.mjs`, and supported script/workflow files under `.github/` and `tools/bin`. It retains observed versions, not every intermediate deployment or commit. Website UI changes are advisory and do not generate a policy alert by themselves. A failed fetch marks only that source unavailable, not removed.

Use `python3 upstream_policy.py inbox`, `diff ID`, and `review ID baseline|no-action|adopted|escalated 'reason'`; `inbox --all` includes reviewed versions. Review admissions/leases, proof/checker, and publication/credit changes against the owning source. A baseline, heuristic triage label, alert, or review record never changes code, credentials, or authority. Resolve consequential differences before affected work; do not silently relax the coordinator's policy. If the watcher is stopped, `scan` takes a one-shot sample under the same lock.
