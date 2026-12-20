# PNP — pinned OpenGoat runtime

One Python supervisor around the official `og` client. No legacy desk transport,
GitHub publisher, compatibility adapter, or parallel coordinator.
Historical implementations remain in Git; ignored receipts and private evidence
stay in their original storage, outside this replacement checkout.

## Boundaries

- Official `og` owns rules, account limits, leases, checker receipts and hand-ins.
- One supervisor owns admission and renewal. Workers get only task-scoped IPC.
- Worker count and checker count are separate, hotloaded limits. Existing work
  survives a limit reduction; it blocks only new admissions above that limit.
- Defaults at initialization: 80 worker slots, eight checker slots, **unarmed**.
  These are ceilings, not claims about account eligibility or tested capacity.
  The official checker retains its own memory/CPU limits.
- Preserve the operator's selected model, thinking, service tier and approved
  subscription accounts. Both lead and specialist routes inherit that selection.
  Never silently degrade priority or expand spending authority.
- Native Omp auth broker owns model-account selection and OAuth refresh.
  Never duplicate stale OAuth exports into workers. No og keys enter a worker.
- `og` automatic updates are disabled on every invocation.

## Initial setup

Python 3.11+, pinned Nix executables for Omp, Python and Bubblewrap, and a working
Docker/Podman installation are required. Follow current
[participant rules](https://pequalnp.com/join.txt) for GitHub browser sign-in,
checker setup and verified hub attachment. Never use `next` or bare `wait`
as an inspection command: **both can acquire a task**.

The inspected official release is **2.3.32**, SHA-256
`e90a967603175e4fc7ef56fd4359d52529a342c6403692ecbd793062f8794da7`.
Download and verify a chosen release before registration; this repository never
downloads or upgrades one implicitly.

Use a fresh private state directory, separate from all historical state:

```sh
python3 -m og_runtime --root "$STATE" init \
  --og-zip "$ZIP" --og-sha256 "$SHA256" --og-version "$VERSION" \
  --python "$PINNED_PYTHON" --bwrap "$PINNED_BWRAP" --omp "$PINNED_OMP" \
  --model-profile "$MODEL_PROFILE" \
  --model "$MODEL" --thinking "$THINKING" --service-tier "$SERVICE_TIER" \
  --slots 80 --checker-slots 8
```

All model arguments are explicit: initialize with the previous approved worker
route, not the console's potentially different route. `init` snapshots the
launcher and worker action client, registers the checksum-verified release,
and creates an unarmed config. It does not log in, activate, take or start services.

`MODEL_PROFILE` must be a dedicated 0700 directory containing only a private
`config.yml`, encoded as JSON, with `auth.broker.url` and `auth.broker.token`.
The URL must use explicit host loopback. Use the existing approved subscription
accounts in the native Omp broker; do not migrate credentials or start a new
broker over an existing one without reconciliation. The sandbox normalizes
lead/specialist model and tier settings rather than inheriting ambient plugins.

Prepare each named official agent (`proof-0001`, `proof-0002`, ...) using
`--agent NAME attach pnp --model gpt-6.2-sol`. OpenGoat model labels omit the
provider prefix; Omp's model route remains `openai-codex/gpt-6.2-sol`.
Shared account and named-agent limits still apply. Read the verified doctrine,
complete official checker setup, and confirm `og status` before arming.

## Run and observe

```sh
python3 -m og_runtime --root "$STATE" activate "$GENERATION"
python3 -m og_runtime --root "$STATE" run \
  --og-home "$OG_HOME" --config "$STATE/config.json"
python3 -m og_runtime --root "$STATE" status
python3 -m og_runtime --root "$STATE" metrics
python3 -m og_runtime --root "$STATE" events --after 0 --count 100
```

Set `armed` in the atomic config only when authorized. It gates new admission,
not existing-task servicing. Update `slots`, `checker_slots`, `admission_slots`
and `proof_check_burst` by writing a complete temporary JSON file and atomically
replacing `config.json`. Do not restart the supervisor for these changes.
`admission_slots` defaults to eight (range 1–64); concurrent native waits also
consume the worker-slot limit.
Lowering a limit gates future starts, never cancels an existing wait or lease.
Each wait keeps its own durable intent and uncertainty fence.

`watch --after SEQUENCE` exits on a new actionable event. Attach one finite,
background waiter to the operator session; completion forces a turn. Read and
handle its exact event, then rearm from the last consumed sequence. A journal
event or a TUI label alone is not a delivered alert.
Check completion also wakes the operator when the owning worker has exited,
so a retained pass can be handed in before its lease expires without rechecking.
A split hand-in that finishes after worker exit, or a split failure, also wakes
the operator.

Closed or reused worker slots do not own historical verdict monitoring.
`pnp-v2-feedback.service` follows owner evidence with read-only SQLite and,
only when stale, the recorded client's native `status`. It never takes, renews,
checks, publishes or releases, and never charges a worker slot.
Its cursor, receipt observations and deduplicated alerts live in the independent
`$STATE/feedback.sqlite`; native raw evidence uses the existing private raw store.
Owner events are consumed each second. Fallback reads are grouped by alias,
bounded to four concurrent calls and a 30-second floor per alias.

Enable only the observer after qualification:

```sh
systemctl --user enable --now "$HOME/src/pnp-feedback-follower/ops/pnp-v2-feedback.service"
python3 -m og_runtime --root "$STATE" feedback-events --after 0
python3 -m og_runtime --root "$STATE" feedback-watch --after "$FEEDBACK_SEQUENCE"
```

Attach one finite `feedback-watch` alongside the owner waiter; handle and rearm
both durable cursors immediately. A known alias/task's unregistered native
receipt stays explicitly unlinked, never assigned to an invented admission.
Missing receipts remain pending; accepted splits are not counted as full proofs.
Metrics merge historical verdicts without rebasing their first-observed time.
Rollback stops/disables only `pnp-v2-feedback.service`, retaining its database;
the supervisor, workers and intake are unaffected.

Raw command stdout/stderr are retained privately with bounded head/tail previews.
Events are sequence-indexed; metrics distinguish local checking from official
hand-in verdicts. Accepted answers/hour is the primary throughput goal, not
agent count or local pass count. Missing measurements remain unknown.

For read-only monitoring, the supervisor atomically publishes
`$STATE/supervisor-telemetry.json` (owner-only, version 1) about every five
seconds. `observed_at` is when the owner sampled its runtime state. Use this
sample for admission headroom, reusable identities, the effective admission
gate, queued and running work by lane, and uncertainty and lease deadlines.
Lane ages are in seconds; control orchestration can overlap its sublanes.
Unknown ages are `null`; checker cleanup reservations are not running checks.
Treat an absent sample or one older than 20 seconds as unavailable or stale.
Reading this file does not enqueue work, call the hub, or establish continuous
owner liveness. It contains no task or lease IDs, credentials, or raw payloads.

## Worker flow

New worker generations carry completion-first guidance: early discriminating
checks, useful bounded specialists, exact-match evidence reuse, and prompt
honest closeout. Before choosing a certified split, test the first load-bearing
premise of a plausible full-answer route, or identify why no such route is
available. Use a split only if a full answer is not feasible on this run and
the children are materially easier and advance a credible completion route.
A split is not counted as a completed proof of its parent.
This adds no checker bypass, cut ban, timing hold, tool capability or budget.
Scope screening and current official rules remain authoritative. Activating
this guidance changes new admissions only; held work keeps its frozen generation.

The worker sandbox mounts its private workspace `.tmp` directory at `/tmp`.
Temporary data is file-backed rather than charged to a per-worker tmpfs, and
it survives a resume in the same workspace. Keep free space and inodes on the
workspace filesystem for both active scratch and retained work: scratch can
now consume disk space and compete for disk I/O. Do not clear scratch needed
by live or retained workers. This does not change the official checker image,
resource limits, or native concurrency gates.

`proofctl submit FILE` follows the task's verifier. An ordinary proof requires
a successful check of the exact bytes. A certified split is recognized by
`"og_split": 1` in the frozen JSON, regardless of the source filename. Submit
it directly: the owner passes its unchanged bytes as a `.json` file to native
`og add TASK --split FILE`, which validates, checks and hands it in. `proofctl
check` on a split does not issue a proof receipt. A split receipt certifies a
cut, not a full proof. Adoption tasks still record a native `og say --kind
finding` event; findings are not proof receipts or accepted verdicts. Screening,
adoption and lease release remain upstream decisions; do not resend a pending
finding.

After an acknowledged proof or split hand-in and worker exit, the owner queues one guarded
lease release. Native `og` preserves the queued hand-in and its credit; upstream
judging must not reserve a local proof worker. A confirmed release frees the
worker even if its verdict remains pending. A refused or uncertain release stays
visible for operator reconciliation, without an automatic replay.

Run both `proofctl check FILE` and `proofctl submit FILE` with bash
`async: true, timeout: 0`, and await their results. For an ordinary proof, await
the check before submitting. There is no client deadline after sending either
request. Ordinary proof checks and certified split submissions share the checker
queue and slots. When both types are queued, ordinary checks go first until
`proof_check_burst` consecutive ordinary checks have started; then the oldest
queued split goes next and resets the streak. Each type stays FIFO. The setting
defaults to three and accepts integers from 0 to 64. Set it to `0` to restore
FIFO across both types and clear the streak. Priority applies only to calls
still queued by the supervisor: it cannot preempt native work already started
or bypass `og`'s independent physical checker cap.

The owner bounds native execution, not queue time. A lost reply is not a failed
check or a reason to replay a mutation. Status remains available and reports the
active action and successfully checked proof digest. Duplicate mutations receive
an explicit busy response; they are not executed.

## Hot reload and rollback

Register a new immutable generation (`init` with the new pinned inputs, or
`register MANIFEST.json`). Spill over slots without gating intake or restarting
the owner, broker, workers, or checkers:

```sh
python3 -m og_runtime --root "$STATE" activate "$NEW" --expect-current "$OLD"
# Rollback redirects future admissions only:
python3 -m og_runtime --root "$STATE" rollback "$OLD" --expect-current "$NEW"
```

The expected-current check and selector replacement share the generation writer
lock: a stale rollout fails without replacing a newer selection. New reservations
select the new generation; an already-acquiring reservation, held task, renewal,
check, publication and resumed session keep their original generation. Capacity
and uncertainty remain account-wide under the same sole owner. Old generations
retire from admission routing immediately; retain their files and bindings for
all live or retained work. Never overwrite a running generation's files.

Roll out or roll back worker scratch changes with this same no-drain selector
switch. Only new admissions switch launchers; existing and resumed work keep
their original generation and scratch behavior.

Do not hold intake waiting for a worker-generation rollout. Supervisor engine
changes are a different boundary: stage a separate runtime release, never
overwrite the running owner or claim selector activation replaced its engine.

The current engine's shutdown stops leads and cancels outstanding native work;
recovery also stops surviving leads. Do not restart it underneath active checks.
For an engine cutover, gate only new intake, let productive leads, checks and
mutations finish, and account for retained uncertainty. Then switch only the
supervisor service to the staged checkout and restore the prior arm state.
A worker-generation promotion alone does not install an engine fix.
Installing priority requires this one-time engine cutover. Afterward, tune it
or roll back to FIFO with `proof_check_burst` alone; neither requires a restart.

The 19 Dec 2026 live qualification on og 2.3.32 exposed identical task/expiry
responses to concurrent named-agent waits, followed by missing-lease readbacks.
Admissions are temporarily serialized with `admission_slots=1`; intake remains
armed and worker/checker limits are unchanged. Serial admissions subsequently
showed no repeated lease-loss symptom. Restore parallel acquisition only after
exact concurrent ownership is qualified; local `agent_name` is not authoritative.
See the [upstream report](https://github.com/open-goat/pequalnp-proofs/discussions/105453#discussioncomment-20554625).

The official client requires the hub's **current** checker image. Existing
checker runs keep their digest, but a later check may refuse `image-stale` after
an upstream update. Keep both images; stage the required setup refresh rather
than bypassing the current-image guard or claiming old-checker compatibility.
An interrupted check or split whose detached runtime cleanup is unverified
retains its checker-capacity charge until exact cleanup evidence is available.

## Recovery

`resume AGENT --task FULL_HASH`, `release AGENT --task FULL_HASH --reason REASON
--text TEXT`, and `reconcile AGENT --task FULL_HASH` queue a request to the
existing owner. Inspect events for confirmation: queued is never confirmed.
Resume requires exact fresh lease readback and an unambiguous retained session.
Release uses the official reason and preserves evidence. Unknown mutations
remain fenced until exact upstream evidence resolves their outcome.
For an operator-ended run use the supported `no-time` reason with the factual
closeout context; do not invent reason codes. A schema refusal confirms no
release and permits a corrected request, not a claim of success.

Before choosing resume versus release, inspect the retained worker's latest
explicit closeout intent and the definite action result. A drop rejected as
`action-busy` confirms that no release was attempted; it is not a queued release.
If that worker requested unresolved closeout, honor it through guarded release
after the action drains and fresh lease readback succeeds, rather than blindly
restarting the abandoned route. Do not interrupt a subsequently resumed worker
based on an older intent, replay an uncertain mutation, or treat receipt absence
as proof of failure.

Distinguish the coordinator FIFO, a started native-client call, and actual
checker-container execution. A pending action alone proves none of the latter
two. The owner refuses resume/release controls while action or renewal work is
active; do not occupy a control lane waiting for it, because that suppresses
renewal. Adopt a healthy in-flight check, preserve its result and exact bytes,
then act promptly on its confirmed outcome and the worker's current intent.

A blocked slot must be diagnosed promptly without draining unrelated work.
An exited worker can still have a native check or split submission in flight;
the owner can renew its live lease while that operation runs, not once the
halted worker is idle. Inspect the exact pending operation and checker process
before resuming or releasing. After a completed ordinary check, guarded resume
keeps the retained session; successful exact-byte results survive worker exit
only while the lease remains live and clear. A confirmed split-check refusal
leaves a live worker able to repair its candidate; lease loss halts it. An
uncertain split is never replayed; reconcile against a unique official split
receipt matching the exact task, frozen digest, and intent time.

Do not start two owners. On reboot inspect authority, unfinished operations,
live tasks, processes, model broker, checker runtime, disk and delivered alerts
before restoring intake. Stopping this runtime must never stop the operator's
own Omp console.

## Production services

`ops/pnp-v2-model-broker.service` uses the existing `pnp-live` model accounts.
`ops/pnp-v2-supervisor.service` runs this checkout with private state at
`~/.local/state/pnp/og-v2`, independent of the old console and services.
The broker is wanted, not a hard lifetime dependency: a broker restart must not
stop lease servicing or kill every proof worker.

The host provides Podman 5.8.6 with proper subordinate UID/GID ranges for `ace`.
Use `XDG_CONFIG_HOME=$HOME/.local/state/pnp/podman-xdg` and
`XDG_DATA_HOME=$HOME/.local/state/pnp/podman-data`, with `/run/wrappers/bin` and
`/run/current-system/sw/bin` first on PATH. Do not use unwritable default paths.
The supervisor delegates CPU/memory/PID controllers. Keep intake unarmed until
the unchanged official checker sandbox passes, including UID/GID 65534:65534.

Keep retired boot entrypoints disabled; do not stop `pnp-main-console-only.scope`.
Inspect `systemctl --user status pnp-v2-supervisor pnp-v2-model-broker` and use
the runtime CLI plus its finite alert receiver for operations.

## Verification

```sh
python3 -m unittest -v test_og_runtime test_og_adoption test_og_intake test_og_broker test_og_telemetry test_og_release test_og_alerts test_og_split test_og_check_priority test_og_feedback test_og_feedback_cli
```

These are isolated fake-client regressions, not live provider, hub, checker or
80-worker qualification. A real sandbox probe and live account/checker readiness
are separate gates; do not describe source inspection as a live pass.

Verified isolated coverage includes concurrent intake, real Unix-socket status
during checks, guarded hand-in release and retained receipt metadata; 80 fixture workers through checking,
submission, verdict observation and confirmed closeout across two generations
with hotloaded capacity; and real Bubblewrap isolation plus native Omp model
broker configuration. The fixture timings are not proof-performance benchmarks.
The worker-wait recovery also passed a real 65-second asynchronous tool call
inside the worker sandbox and headless continuation of that same saved session.
This is infrastructure verification, not a task proof or hub verdict.
Live qualification also passed: existing GitHub identity restored, Sol
auto/priority returned READY from the actual worker sandbox, and the official
`og lean` sandbox compiled the independent smoke file using checker digest
`908cb6fbb3e89a62cc0d2ab63f9bc11f2ef7236c7264fa6cd01b753a70e62abb`.
This is a toolchain/sandbox pass, not a task hand-in verdict.
The account permits 300 held tasks but only 64 named identities; the rollout
therefore configures 63 proof slots plus the supervisor identity. Checker
concurrency hotloads separately; the operator has raised it to 20 native calls.
The official 2.3.32 client independently limits local containers to the smaller
of runtime memory divided by 12 GiB and CPUs divided by two: ten on the qualified
123.8 GiB, 32-CPU host. Extra calls wait inside `og`, so coordinator running counts
are not physical execution counts. Audit both queues and completion throughput.
Activation remains the private config's `armed` value.
