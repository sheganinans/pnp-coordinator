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

Prepare each named official agent (`proof-0001`, `proof-0002`, ...) using the
pinned client: `--agent NAME attach pnp`, then
`--agent NAME agent model MODEL`. Shared account limits still apply.
Read the verified doctrine before authorizing admission. Complete official
checker setup and confirm `og status` allowance before arming.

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
not existing-task servicing. Update `slots` and `checker_slots` by writing a
complete temporary JSON file and atomically replacing `config.json`.
Do not restart the supervisor for these changes.

`watch --after SEQUENCE` exits on a new actionable event. Attach one finite,
background waiter to the operator session; completion forces a turn. Read and
handle its exact event, then rearm from the last consumed sequence. A journal
event or a TUI label alone is not a delivered alert.

Raw command stdout/stderr are retained privately with bounded head/tail previews.
Events are sequence-indexed; metrics distinguish local checking from official
hand-in verdicts. Accepted answers/hour is the primary throughput goal, not
agent count or local pass count. Missing measurements remain unknown.

## Hot reload and rollback

Register a new immutable generation (`init` with the new pinned inputs, or
`register MANIFEST.json`), then activate its ID. New admissions select it;
in-flight admissions and held tasks keep their original generation.
`rollback GENERATION` changes future admissions only. Keep every generation
referenced by a retained admission. Do not replace a running generation's files.
Supervisor engine changes use a separately staged runtime release, not an
in-place source overwrite.

The official client requires the hub's **current** checker image. Existing
checker runs keep their digest, but a later check may refuse `image-stale` after
an upstream update. Keep both images; stage the required setup refresh rather
than bypassing the current-image guard or claiming old-checker compatibility.
An interrupted check whose detached runtime cleanup is unverified retains its
checker-capacity charge until exact cleanup evidence is available.

## Recovery

`resume AGENT --task FULL_HASH`, `release AGENT --task FULL_HASH --reason REASON
--text TEXT`, and `reconcile AGENT --task FULL_HASH` queue a request to the
existing owner. Inspect events for confirmation: queued is never confirmed.
Resume requires exact fresh lease readback and an unambiguous retained session.
Release uses the official reason and preserves evidence. Unknown mutations
remain fenced until exact upstream evidence resolves their outcome.
A blocked slot must be diagnosed promptly without draining unrelated work.

Do not start two owners. On reboot inspect authority, unfinished operations,
live tasks, processes, model broker, checker runtime, disk and delivered alerts
before restoring intake. Stopping this runtime must never stop the operator's
own Omp console. No production service is installed or enabled by this tree.

## Verification

```sh
python3 -m unittest -v test_og_runtime
```

These are isolated fake-client regressions, not live provider, hub, checker or
80-worker qualification. A real sandbox probe and live account/checker readiness
are separate gates; do not describe source inspection as a live pass.

Verified locally: ten isolated regressions; 80 fixture workers through checking,
submission, verdict observation and confirmed closeout across two generations
with hotloaded capacity; and real Bubblewrap isolation plus native Omp model
broker configuration. The fixture timings are not proof-performance benchmarks.
Live provider authentication, account eligibility and the official container
checker remain unqualified; production stays stopped and unarmed.
