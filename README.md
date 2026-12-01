# Gleam proof runtime

A headless Gleam application for proof work and durable agent messaging. The Codex inference path runs on the BEAM without Pi, Node, or Bun. OAuth credential custody and refresh still live at the separate host broker. The operator supplies a pinned, read-only proof snapshot, matching Lean tools and compiled dependencies, and a trusted checker. Proof tools cannot see the daemon's home or credentials.

Replay and managed proof nodes do not call the desk, push branches, or open PRs. The separate [native desk owner](#native-ordinary-desk-owner) can do so only under its own authority. A local kernel verdict is not upstream acceptance. Never point the runtime at the outgoing coordinator's live state.

## Why this split

The historical sample covered 240 closed Sol leads and 77 descendants: 87% of tool calls were generic shell or file tools; 238 of 240 leads used `git show` or `git grep`. Delegation occurred in 33 of 240 leads, but in 28 of the 60 submitted leads. Keep the pinned Git/Lean/solver workspace and exact checker; make delegation cheap without filling an inference slot for every waiting agent. The Omp transcript, pane, and wakeup scripts are not sources of grant or agent state here.

One dispatcher is the journal writer. It records intent before starting an effect and atomically commits the result, mailbox delivery and next runnable action. Supervised workers perform concrete effects and return observations; the current loop decides what to do with them. SQLite owns identity and recovery. Operator connections are disposable. Erlang and C bridge OTP HTTPS, Unix sockets, and Linux sandboxing.

## Build and start

On Linux install Gleam 1.17+, OTP 28.5+, a C compiler, pkg-config, and Bubblewrap with unprivileged namespaces. Use an OTP build with `crypto`, `inets`, `ssl`, and a trusted CA bundle. A NixOS development shell can be opened with `nix-shell -p gleam erlang rebar3 gcc pkg-config bubblewrap git python3`. The dependency manifest is locked. Set `PNP_BWRAP` to an absolute trusted Bubblewrap executable if it is not in the fixed system search path.

```sh
umask 077
./proof-runtime build
./proof-runtime serve .workdir/run /absolute/path/to/config.json
```

The config file specifies an accepted `pin`, the absolute directory `source`, the actual `lean` executable in its toolchain, `lean_path` (ordered absolute compiled-module roots), `tools` (absolute tool-bin directories), and `checker` (trusted absolute `checklemma` executable built against the accepted inputs). The pin records an operator-verified snapshot, not an automatic Git attestation. The launcher keeps local state at mode `0700`, holds a single-owner lock, and only clears the stale socket after winning the lock. Run unattended under a dedicated user and cgroup with explicit memory/task limits and a scratch filesystem quota; see [sandbox setup](tools/README.md).

For live grants, configure `"scratch_volume":{"root":"/mnt/pnp-data/pnp-gleam-scratch/canary","image":"/mnt/pnp-data/.pnp-gleam-storage/scratch.ext4","max_bytes":4294967296}`. The existing data disk holds a fully allocated, root-owned `0600` ext4 image. Mount it through a whole-file loop device with `rw,nosuid,nodev`, and create an empty, owner-private (`0700`) direct child for each generation. Keep journals, frozen candidates, and proof inputs outside the loop mount; they may be on the same underlying data disk. The kernel caps persistent scratch, including shell writes; all generations on this mount share one capacity limit. Gleam verifies the exact backing image, its allocation and filesystem capacity, and the durable generation binding. A missing or replaced mount is an error; local manual replays may omit this setting on unbound state.

On EC2 the root-owned `mnt-pnp\x2ddata-pnp\x2dgleam\x2dscratch.mount` unit is linked into `multi-user.target` under `/usr/local/lib/systemd/system/` and depends on the existing data mount. Do not truncate, sparsify, resize, copy over, or remount the live image to adjust capacity. The storage owner must qualify a replacement as a fresh generation rather than move an active scratch root.

The startup `pin` is the bootstrap environment for persistent reads, research trees, old replay grants, and replay starts without an explicit pin. The owner may register another verified, immutable snapshot with `register_proof_inputs`; `start` can select it by exact `proof_pin`. A grant or research tree binds its environment at admission for all descendants. The same pin cannot be registered against different paths. An unknown pin refuses the entire admission. Retain the registered source, checker and compiled roots until all referencing work and required evidence are retired; registration is not a Git or toolchain attestation. `status.data.scopes` reports each open workspace's own pin; `status.data.proof_pin` is the bootstrap pin.

For an EC2 rehearsal, run one standalone daemon under systemd with isolated state on EBS. An optional Omp session in tmux is an operator console: run the CLI from it, stage changes in a separate checkout, and load only reviewed artifacts. Neither tmux nor the operator connection owns or wakes proof work.

`tools/aws-rehearsal start RUN DATA_UUID CONFIG SHIPMENT ERL DRIVER FREEZE BWRAP JQ MEMORY_MIB` stages a **manual-only**, network-isolated user unit. Stage the helper, shipment and proof source outside `/home`; configure absolute, verified Lean/checker paths. `RUN` is a new owner-private direct child of the UUID-pinned `/mnt/pnp-data` filesystem. Check readiness with `systemctl --user status pnp-gleam-rehearsal.service` and the runtime `status` command; a successful `systemd-run` alone is not readiness. This unit is not a provider-enabled deployment.

The EC2 rehearsal console uses a dedicated owner-only tmux socket, separate from both legacy consoles. Open it with `tmux -S /mnt/pnp-data/pnp-gleam-v4-stage/console/server.sock attach -t rehearsal` using the host's installed tmux. Verify the operator can reach both intended project workspaces as well as both volumes; visibility of `/` and `/mnt/pnp-data` does not grant access to Project Lead's private workspace. Do not loosen that workspace recursively. An authorized ACL or an owner-reviewed archive/export of project files is separate from proof-worker sandbox access.

Optionally add `provider` with `endpoint` (full HTTPS OpenAI-compatible chat-completions URI), `model`, and `key_file` (absolute path to a bearer-token file). Use a provider-approved endpoint and key for that same service. The adapter requests one structured JSON action per turn, has no fallback, and does not resend an uncertain call. Without a provider this is explicitly operator-driven mode: `act` supplies the next tool request for a runnable agent rather than pretending to be a model. Provider mode rejects manual `act` calls.

Both inference adapters request `service_tier: "priority"` (Fast) by default. Neither retries an uncertain inference or falls back to a different tier, model, or account. A tier request alone does not establish the served tier or billing. Usage and credential refreshes do not make inference requests.

The HTTPS adapter requires OTP `inets` 9.6.2.3 or newer for response limits and no automatic POST retry. It reads the key file on each call. Manual replay does not start HTTP services.

### Use the existing Sol billing route

Use `provider: {"kind":"codex","broker_token_file":"/run/credentials/UNIT/codex-broker","accounts":[42,57]}`. Set the token path to the systemd `LoadCredential` file for the read/refresh broker on `127.0.0.1:14625`. The config contains a path and approved credential IDs, never the token; the first ID is initially selected. The broker remains the only OAuth refresh owner. Do not duplicate its credential store or give credentials to proof tools.

Proof leads and specialists use the generation's Codex `model` and `reasoning` defaults (`gpt-6.2-sol` and `high`). Research overrides neither change the grant model nor choose credentials. The request carries the chosen model and effort without translation; qualify explicit overrides on the same account before using them in a live generation.

Persistent peers and ordinary research trees have no model-turn ceiling. Proof workers, manual grants, and temporary timer or rule peers have a 3,000-turn ceiling. Quota, concurrent slots, scope cancellation, and lease deadlines still apply; the policy does not revive stopped work.

Native ordinary proof leads and their specialists use separate strict v1 Codex response schemas. Each requires a single `{"command":{...}}` with exactly the fields for one action of that role. Gleam checks the whole completed body, the exact fields and the role before the local tool policy applies byte limits, scope and workspace permissions. The model format is not the owner RPC format. A schema error never causes a downgrade to free text, another model, or a second request. `action_schema_unsupported` and `action_schema_rejected` require a recognized provider code; a generic HTTP 400 does not establish either.

Sibling workers and held grants on a prior generation keep their old contract. Qualify the exact two schemas on the approved OAuth route before admitting new production work. Acceptance of a smaller constrained-output probe, or an offline schema inspection, is not live qualification.

To opt a new Sol generation into Ultrafast, set `"service_tier":"ultrafast"`. Verify entitlement on every configured account and qualify an isolated authenticated turn before routing new reservations. `attempt` and scope `trace` record the requested tier and raw terminal readback separately. `default`, `auto`, or an absent readback do not confirm Ultrafast; nor do they establish billing. The transport does not accept an explicit conflicting premium-tier echo. Rollback changes only new reservations; held grants retain their original generation.

`events` and scope `trace` expose `native_provider_diagnostic_v1` only for classified model failures; `attempt` reports the same event as `provider_diagnostic: {"version":1,"code":"..."}`. The diagnostic detail is an allowlisted code, never raw provider or model output. Consumers should use the ordinary event cursor and correlate the exact attempt rather than scanning logs or retrying failed turns.

`native_tool_diagnostic_v1` records `deadline`, `output_limit`, or `runtime_refused` only with the exact committed tool attempt. The first two come from the executor's reason, not the program's exit code. Verify outcomes, cancellation, uncertain attempts, and ordinary command failures do not emit this event. The event contains no command, proof text, or output.

Cheap, read-only, and Lean diagnostic commands have a 300,000 ms sandbox wall cap. Solver and build commands have a 600,000 ms cap. Verify keeps its original 600,000 ms shared build/checker wall and original output bytes and frame. Output, storage, address-space, and lane limits are unchanged. The C driver's existing 1,800,000 ms argument ceiling is not a tool budget; the BEAM Port waits for the configured wall plus 5,000 ms for cleanup and response. The policy event deadline and operator RPC deadlines do not time the asynchronous command.

A sandbox deadline returns measured duration and usable partial output as a tool reply, not an agent failure or lease disposition. An ordinary process exit 124 does not record a deadline. A stopped command may have partial scratch effects; inspect them before the next action in the same still-open scope. There is no automatic retry. A scoped stop, release, or elapsed lease expiry keeps its existing fence: the journal resolves the exact scope before signalling its workers, preventing late completion from recording a result. Those controls do not wait for the command wall cap. A local ordinary expiry halt does not release or rewrite the held lease.

For offline evidence, build the shipment and native driver with `./proof-runtime build`, then run `python3 -B tools/rehearse-tool-deadline.py` as a non-root user in a loopback-only network namespace with loopback up, OTP and OpenSSL on `PATH`, and a trusted absolute non-setuid Bubblewrap (`PNP_BWRAP` or `bwrap` on `PATH`). The shipped ABI16 loop and C driver run real shell commands: the 300-second deadline retains partial output and scratch state, a separate healthy command runs for 125 seconds, and scoped cancellation and elapsed expiry stop workers before they can publish late replies or scratch markers. The sole desk fixture is an HTTPS readback of a synthetic lease for native ordinary adoption; no release, provider, real Lean build, solver, Verify, or live service is exercised. The solver, build, diagnostic, read-only, and Verify wall values are source contracts, not timed cases in this rehearsal.

ABI16 adds indexed output for ordinary lead and specialist tools; Verify still uses the original frame. Up to 50 KiB is rendered inline subject to the per-line bound. Larger output shows bounded 20 KiB head and tail windows with exact omissions. `tool_output` reads retained lines or byte ranges by the opaque result ID, only for the original agent and open scope. The private store stays on the existing bounded generation scratch filesystem but is not mounted into the sandbox. Storage is bounded to 16 MiB per artifact, 128 MiB per scope and 512 MiB per generation. Exhausted storage never kills a command and never invents retained output. Deploy the ABI16 host, loop and native driver together only for future admissions.

`./proof-runtime provider-status STATE` reports the default credential ID, last usage check, per-account eligibility and quota holds, and unexpired banked resets. `./proof-runtime provider-select STATE CREDENTIAL_ID` changes the default **for agents that have not started a Codex turn**. It checks fresh usage for both accounts with no model turns in flight. Each agent's first Codex claim pins its account in the journal. A default change, OAuth refresh, daemon restart, or temporary usage failure does not move that agent. A limited or unavailable account queues its agents without rerouting them; independently eligible agents and non-model lanes can continue. A rate-limit hold lasts at least five minutes or the longer provider delay, and releases only on a fresh eligible report. An unconfirmed send is fenced and never retried.

Banked resets are one-time benefits with account-specific expiry, not a cache refresh or purchase. [OpenAI's reset guidance](https://help.openai.com/en/articles/20001498-how-resets-work-in-codex) documents manual redemption in Usage settings and an opt-in assistant option at 10% or less on a main allowance. The status view reports eligibility separately from the tightest model limit. Redeem the soonest-expiring eligible reset in the supported account UI or Codex `/usage`, then check the new usage report. Gleam never purchases or redeems a reset and never retries an unconfirmed redemption.

The native Codex client uses one authenticated SSE request per turn and a stable opaque prompt-cache key per agent/account. It sends developer instructions and the grant brief first, then admitted inbox excerpts and prior confirmed model actions as separate items. It accepts one finalized assistant item and one explicit completion only after the HTTP body ends cleanly. A second completion or extra data cannot execute an action; neither can deltas, an incomplete body, or a JSON prefix. A turn admits at most 16 unread messages. When prompt history exceeds 32 items, it retains the newest 12 previous items, logs `context_compacted`, and leaves unadmitted original messages pending. Compaction or a prompt edit can invalidate prefix reuse; a stable key does not guarantee a hit.

Changes to startup configuration or code outside the coordinator loop need a new generation for a no-drain rollout. Restarting a generation that still has attempts in flight fences those attempts as uncertain. Account pins, the default account, prompt history, and per-account holds survive a restart on the same native state.

## Operate

```sh
./proof-runtime status .workdir/run
./proof-runtime trace .workdir/run demo-generation 0
./proof-runtime inbox .workdir/run 1
./proof-runtime send .workdir/run 1 'Check the dependency at the pinned source.'
./proof-runtime resolve .workdir/run demo-generation 'Historical replay complete'
```

### Console snapshot, event feed, and drill-down

`status` is the owner-only snapshot: proof pin, boot and active loop BEAM digests, dispatcher startup time, agent tree and unread counts, lanes and active slots, model eligibility and holds, timers, watch check/success times, and the key of any unresolved Discussion mutation. Its `data.cursor` is the event high-water mark captured in the same dispatcher turn. The agent list includes at most 200 current agents; queue counts are not limited by that page.

Resume with `./proof-runtime events STATE AFTER` on the same journal. `data.events` is a bounded page in ascending sequence order; save `data.cursor`, continue immediately while `data.more` is true, and otherwise poll for changes. `rpc` accepts optional `limit` (1–100) and exact `scope`, `agent`, `kind`, and `severity` filters. A filtered page can be empty but still advance the cursor: it marks the last **scanned** row, not the last matching row. An ahead-of-journal cursor requires a new snapshot. The feed omits message bodies and raw provider output. `./proof-runtime attempt STATE ID` gives exact attempt facts and available timings; `./proof-runtime message STATE AGENT_ID MESSAGE_ID` reads a specific inbox row without marking it seen. Use `inbox STATE AGENT_ID [AFTER]` to page through a mailbox.

Every request uses the existing private Unix socket. The JSON envelope is `{"version":1,"command":"...","...":"command fields"}`; `version` defaults to `1`. The host validates the envelope and handles the privileged loader; the loop interprets the other command names and renders views. A reviewed loop can add a view or change event filters without changing the transport. Read-only views do not enqueue work; accepted-for-processing control requests are audited by command name, without raw arguments. No stream, console daemon, or Omp session is required.

### Runtime alerts into Omp

Persistent agents use `report` for a durable operator update. To alert one Omp session, run the following as that session's background Bash job with `notify: "^gleam-report "` and `timeout: 0`, using the already trusted SSH host and authorized runtime account:

```sh
ssh -T -o BatchMode=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=2 \
  HOST '/absolute/checkout/proof-runtime watch-reports /absolute/private-state CURSOR'
```

For new reports only, start at `status.data.cursor`; for reconnect or handoff, resume at the last processed alert's `cursor`. Each compact alert gives `after`, `cursor`, and `count`, not report bodies. Use the `events` RPC with `after` and `kind: "persistent_report"` to find the reporting agent, then inspect its `inbox`. The watcher does not acknowledge a report or own any runtime work. A stopped or disconnected watcher leaves every report in the journal.

The launcher allows only one report watcher on that `STATE`; stop the previous subscription before handing it to another session. Do not unlink its lock. Any authorized session can still use direct `send`, `inbox`, and the other read views. Automatic selection of the session with the last human turn is not wired: that belongs in an Omp-side subscriber using its actual interactive-input hook, not in the runtime or a transcript modification-time heuristic.

### Replace the loop without restarting

Build a trusted revision in a **separate checkout** with `gleam build`. Keep the same dependency lock, OTP version and boot code; change only `src/proof_runtime/loop.gleam`. From the daemon host, install its generated BEAM through the existing owner-only socket:

```sh
./proof-runtime reload .workdir/run '/absolute/staged/build/dev/erlang/proof_runtime/ebin/proof_runtime@loop.beam'
```

The reply includes the installed artifact's SHA-256. The current host loads only `proof_runtime@loop` exporting `step_v15/3`, at an event boundary. The callback receives a turn projection, a typed event, and tagged private policy memory. The host keeps worker references, cancellation, effect permissions, concrete proof bindings, and named wakeups. Policy still decides scheduling, account selection, prompts, console views, watches, and mailbox routing. In-flight workers never hold policy closures.

Each policy event runs in a monitored process. The host owns the SQLite savepoint and commits it before applying worker launches, cancellations, alarm changes, reload requests, or replies. A policy crash or a 1.5-second policy deadline discards the turn, restores the last working replacement or boot image retained in memory, and retries the same event once. Worker PIDs, pinned inputs, and pending external receipts stay with the host. The host settles a Discussion response once; replay sees the same settled observation. The deadline is checked between local journal operations; it cannot interrupt a stalled SQLite or OS call.

Look for `loop_policy_failed` and `loop_rolled_back` in `events`; `loop_loaded` only confirms installation, not that the policy runs. If rollback or the retry fails, the host records `loop_policy_paused`, retains unhandled events in memory, and waits for an operator reload of reviewed code. An uncommitted operator request receives an error instead of entering that backlog. Use `loop_status` through `rpc` to inspect the active digest and pause state without calling policy. This is recovery from a faulty policy, not recovery from host or VM death.

Load only compatible, trusted code. The loader rejects `on_load`, does not forcibly purge old code, and cannot prove compatibility with queued requests, durable timers, or watch cursors. Tag changed private memory and rebuild transient values from durable facts if the tag is unrecognized. A different host ABI needs its own generation, not a loop reload. Keep the known-good shipment; restarting a VM uses its boot image, not the last hot-loaded image. Do not roll back the journal.

Adding a view, changing a route, timer handler, watch rule, or compatible intake logic needs only a loop reload. The next admission uses the replacement policy; already-admitted scopes keep their bindings. New host capabilities, permissions, or fields not exposed by the trusted effect adapter are host changes. The research-tree capability requires a shipment that supports its lifecycle and workspace permissions, not just a new loop BEAM on an older host. The reload boundary is not a plugin sandbox.

To exercise a loop-only change, add a tool and its prompt guidance in `loop.gleam`, then reload while a pinned Lean build is running. Check that the new tool runs, the same build commits once, and the tool still cannot reach files outside the sandbox. Queued tool requests retain their JSON; if a compatible reload routes one to a different lane, it is requeued in that lane before execution.

### Spill new intake into a new version

Use managed generations from the first admission. Each shipment uses its own owner-private `STATE` and process, and both generations point at one owner-private `HANDOFF_ROOT` on the **same machine**. Use a fresh `HANDOFF_ROOT` once for the fleet; don't recreate its registry on error. Native state is not imported from standalone or earlier rehearsal deployments.

```sh
# Initialize once. Run each serve-managed command as a separate service.
./proof-runtime handoff "$HANDOFF_ROOT" init
./proof-runtime serve-managed "$OLD_STATE" old "$HANDOFF_ROOT" "$OLD_CONFIG"
./proof-runtime handoff "$HANDOFF_ROOT" enroll old "$OLD_STATE"
./proof-runtime handoff "$HANDOFF_ROOT" cutover old
./proof-runtime handoff "$HANDOFF_ROOT" admit "$START_JSON"

# From the new shipment; keep the old service up.
./proof-runtime serve-managed "$NEW_STATE" new "$HANDOFF_ROOT" "$NEW_CONFIG"
./proof-runtime handoff "$HANDOFF_ROOT" enroll new "$NEW_STATE"
./proof-runtime handoff "$HANDOFF_ROOT" cutover new
./proof-runtime handoff "$HANDOFF_ROOT" status
./proof-runtime handoff "$HANDOFF_ROOT" route "$EXISTING_GRANT" "$TRACE_OR_RESOLVE_JSON"
```

`admit` accepts the normal `start` JSON. The registry atomically picks the active generation and commits ownership before contacting it. A repeated request must use the same grant ID and exact request bytes. Even after an unanswered request or a cutover, the registry never forwards that ID to another generation. The node commits its admission receipt with the grant and answers a successful retry without rerunning intake policy. Keep the original request until you have its receipt. `route` forwards `trace` and `resolve` only for the named routed grant. Use the node socket for generation-local diagnostics and manual replay actions.

A cutover changes only new reservations. Running attempts, scratch, exact proof pins, and journals stay where they started. Numeric agent and attempt IDs are local to a generation. Retire the old service only when it no longer owns work that must run; retain its evidence, route identity, and successful admission receipts. Back up the routing registry and generation journals as authority, not as disposable caches. Never restore a stale registry independently of its journals: an older backup cannot infer later ownership safely.

This protocol routes local proof admissions and their control requests. It does not connect a live desk, transfer lease renewals, migrate persistent peers/timers between generations, or transfer pending external writes. Managed generations refuse GitHub Discussion configuration rather than creating competing publishers. A node failure still fences interrupted effects instead of moving or retrying them elsewhere.

The local rehearsal used two managed daemons from the same shipment with different proof pins and separate journals. It dropped an actual admission reply, switched intake, received the original receipt on exact retry, refused changed bytes, and admitted fresh work on the new pin. The original verifier finished once in 25.8 s; its grant was resolved through the old route. A missing registry or generation journal failed closed. This does not claim validation across different OTP releases or a live desk handoff.

### Let a persistent supervisor activate a reviewed loop

To allow the maintainer to activate already approved code, set `"reload_supervisor": "maintainer"` in the startup config and create the maintainer as described below. This setting is optional; adding it to a running service requires restarting the host. Neither the name nor the designation gives the agent the owner socket, shell access to the host, or approval authority.

Before asking the supervisor to switch, the operator or trusted release process stages the reviewed `step_v15` replacement under `STATE/approved-loops/<sha256>.beam`. Use the deployed host's actual ABI, not the current source version, when qualifying an older host. Also retain a known-good artifact for manual recovery. Use a real directory owned by the state owner at mode `0700` and owner-only regular files (`0400` recommended); publish each file atomically. Do not mount this directory into any worker sandbox or give an agent write access to it. The lowercase digest names the exact approved file bytes. A file in an agent's scratch space is not approved.

The supervisor's action is `{"action":"reload_loop","arg":"<sha256>"}`. The stable host checks the configured identity, hashes the staged bytes, and invokes the same event-boundary loader used by the owner console. `trace STATE persistent:maintainer` records the request and result; the finished attempt and the agent's inbox carry the loaded digest or refusal. No Omp session is involved. Automatic rollback does not depend on the staged files. Use an owner reload if policy pauses.

Use `./proof-runtime rpc STATE REQUEST.json` for the following owner-only commands; save the object in a private file:

| Command | JSON fields in addition to `command` |
|---|---|
| `start` | `grant` unique generation identifier; `prompt`; `module` fully qualified theorem; `statement` exact Lean term; `file` exact `.lean` basename; optional registered `proof_pin` |
| `resolve_research` | `lead` numeric research lead ID; `reason` for operator cancellation |
| `loop_status` | None; stable host view of the ABI, loop digests, startup time, and pause state |
| `register_proof_inputs` | `pin` full lowercase accepted Git SHA; normalized `source`, `lean`, `lean_path`, `tools`, and `checker` as in startup config |
| `persistent` | `name`; `instructions` required for names other than `maintainer` |
| `peer_profile` | Exact persistent `name`; `profile` with `model` and `reasoning`, or `null` to restore the generation default |
| `peers` | Optional `after` name cursor |
| `send` | `target` agent ID or exact `persistent:NAME`; `text` message |
| `act` | `target` agent ID; `step` action object (manual mode only) |
| `inbox`, `trace` | `target` agent ID or `persistent:NAME` for inbox; `scope` for trace; optional `after` cursor |
| `mail_config` | `step` mailbox action object; see below |
| `discussion_status` | None; lists saved watches and the key of any unresolved mutation |
| `status`, `events` | None for snapshot; `after`, optional `limit`, `scope`, `agent`, `kind`, `severity` for feed |
| `attempt`, `message` | `id` for either; `target` agent ID or `persistent:NAME` for `message` |
| `checked_candidate` | Exact open `scope` and candidate `sha256`; returns the frozen relative path, proof pin and local freeze/verify attempt IDs after rechecking the SHA-256. It is not publication authority. |

Agent actions are `search`, `read`, `write`, `shell`, `lean`, `solve`, `build`, `spawn`, `send`, `await`, `submit`, `finish`, and `report`. Most take a string `arg`; `write` also takes `text`, `send` takes `target` and `text`, `solve` takes `argv`, and `await` takes no parameters. `build` compiles one scratch Lean module against staged dependencies; it is not a full Lake dependency rebuild. Only a proof lead can `submit` or request grant closure through `finish`; an explicit grant resolution fences the entire tree. Model messages, paths and exit statuses do not confer authority. A candidate is frozen before the checker is queued. A specialist's report commits together with its delivery; waiting agents use no inference slots.

The host does not recognize model tool names. It accepts a model request, a bounded command, a freeze request, an internal verify request, or a scoped Discussion operation. Read-only commands see `/proof` and temporary space but no agent scratch. Writable commands use `STATE/scratch/<agent-id>` for an agent in an open grant or research tree, or an active persistent peer. Scratch is created on first use, survives hot reload and restart, and is mounted only for that agent's workspace commands. Provision the existing service-wide scratch filesystem quota; the runtime does not impose separate agent quotas or prune these directories on restart. The verifier cannot be invoked through generic command execution: it reads the queued candidate binding and exact statement from the journal.

Ask an ordinary specialist to research or review a premise using the pinned source, then report to its parent. Use an operator-created persistent inbox for feedback you want to keep outside the grant. Proof and research agents can send within their own scope or to a persistent peer. Persistent peers can send to any active agent in an open grant or research tree by ID. These messages are advisory: they confer no grant or publication authority. Prior mailbox and trace evidence from retired workflows remains readable.

### Initial agents and peer mail

Start one persistent maintainer via the owner console. Each grant creates one lead; specialists are spawned for specific work, not provisioned in advance. Add any other persistent peer by name with its own short instructions:

```sh
./proof-runtime persistent "$STATE" maintainer
./proof-runtime persistent "$STATE" methods 'Compare checked techniques and report applicability limits.'
./proof-runtime peers "$STATE"
./proof-runtime send "$STATE" persistent:methods 'Review the first changed premise for the proposed transfer.'
./proof-runtime inbox "$STATE" persistent:methods
```

The maintainer is the usual Omp contact, not a relay or approval gate. Omp uses the same owner console and can contact any active agent directly by numeric ID, or address a persistent peer by exact name. Every persistent peer can discover peer mailboxes with `peers` (optional `after` name), and active proof agents with `proof_agents` (optional exact `scope` and numeric `after` ID). Follow `cursor` as `after` while `more` is true. Use `send` with an exact `persistent:NAME` or numeric `target`. Peers share the ordinary workspace tools (`write`, `shell`, `lean`, `solve`, `build`). Each can also `spawn` a read-only reviewer that inspects pinned proof source and reports to its parent; a reviewer is not a persistent peer. Idle peers use no model slot.

For an interactive conversation directly with the live maintainer, run `python3 tools/maintainer-chat.py WORKER_STATE` on the owner host. Use the state of the generation that owns `persistent:maintainer`, not the desk state or whichever generation happens to receive new grants. The console sends through the local Gleam socket and shows the maintainer's durable reports; Omp does not relay the conversation. `/read` shows new reports, `/wait` resumes waiting without sending, and `/exit` closes only the console. A lost acknowledgement is not permission to resend.

Every persistent peer can review agent-sent messages without consuming anyone else's inbox. `message_history` takes optional exact `scope` (either endpoint, including closed grants and research trees), literal case-sensitive `query`, and numeric `after` (default `0`). Follow `cursor` while `more` is true even if a page is empty. `read_message` takes a message `id` and optional character `offset`; follow `next` while `more` is true to read the entire body. These tools expose agent-authored inbox rows, not raw provider responses, tool output, or operator messages. History is opt-in, with bounded scans and no second copy of the journal.

The reloadable maintainer charter owns the gap between supported upstream behavior and observed runtime behavior. It calls for bounded delegation, exact evidence, a tested rollout within standing authority, and verification on the first matching natural outcome. The charter is applied to the existing named agent on its next turn after a compatible reload; its mailbox and setup instructions are retained. It does not add engineering patch execution, release approval, live desk access, or publication capabilities.

A local check, confirmed submission, upstream acceptance, and merge are different facts. For a reusable technique, the maintainer records the exact source/check level, intended grant and first changed premise, then can send it to the active lead directly. The lead decides whether to use it and never waits for it to submit. On an inconclusive ordinary closeout, `finish.arg` is one exact desk reason such as `missing_lemma`, with no appended text. Keep available evidence in a separate scratch note or message to a known persistent peer; do not delay handback to collect more. Free-text research or standalone closeout reports keep their separate contract.

### Research trees

A persistent peer starts a tree with `{"action":"start_research","arg":"bounded research question"}`. The start receipt names the unique `research:…` scope and numeric lead ID. The lead and recursive specialists use the same scheduler, pinned toolbox, and private scratch as proof agents. Specialists use `report` to deliver evidence to their parent. Research cannot acquire or resolve a proof grant, submit a candidate, publish upstream, or activate runtime code. For a quick one-level review, peers can still use `spawn`.

With Codex, set a persistent peer's model and thinking with `peer_profile`. It applies to the next model request without changing the mailbox, credential binding, or any in-flight request. Proof agents still use the proof generation default. Research and temporary peers pin their profile at launch: pass `"profile":{"model":"gpt-6.1-sol","reasoning":"medium"}` or inherit the owner's setting. Specialists can override that inherited profile when spawned.

Use `research_runs` to list your open trees, following `cursor` with `after` while `more` is true. The lead uses `finish` with the final report; its owning peer uses `close_research` with `lead` and a reason in `arg`. An operator can cancel via `resolve_research`. The owner receives one durable receipt with `scope`, `lead`, `outcome` (`finished` or `cancelled`), and `report`. The receipt and the scope fence commit together before active workers are signalled. Closing one tree leaves other research and proof scopes running; journals and scratch remain available as evidence.

The local rehearsal exercised recursive descendants, same-pin proof access, Lean diagnostics, scratch through restart, and history of an exact specialist report. A lead finish, peer cancellation, and operator cancellation each stopped real sandbox workers. A queued sibling never ran after its fence; the other research tree and proof grant stayed open.

### Timers and mailbox routing

Persistent agents can use `mail_timer` (`id`, `delay_ms`, `text`, optional `period_ms`, `handler`, `topic`), `mail_cancel` (`id`), `mail_timers`, and `mail_emit` (`topic`, `text`). A timer runs once unless a period is set. Handler `mail` (default) wakes its own mailbox; handler `topic` publishes the text through current routes. Recurring timers coalesce missed intervals rather than sending a burst after downtime. One named timer belongs to one mailbox; replacing the same ID changes its payload or schedule.

Use `handler: "spawn"` for a recurring task that should launch without a model deciding whether to start it:

```json
{"action":"mail_timer","id":"weekly-evidence","delay_ms":0,"period_ms":604800000,"handler":"spawn","tasks":[{"task":"Review accepted proof patterns and send the smallest reusable result."},{"task":"Review blocked publication preflights and identify the first actionable infrastructure issue.","profile":{"model":"gpt-6.1-sol","reasoning":"medium"}}]}
```

Each tick atomically starts one **temporary peer** per task (one to eight tasks). They have independent research scopes and scratch, can delegate specialists, discover other peers with `peers` and `temporary_peers`, and message each other and other active agents by ID. They report to the persistent owner and end their own scope with `finish`; their results remain readable. They do not own persistent schedules or acquire proof grants.

Missed ticks coalesce. If any peer from this timer still has an open scope, skip the tick rather than starting overlapping work. Replacing or cancelling the timer affects future ticks only; use `close_research` or `resolve_research` to end a running peer's scope. Use a mailbox timer instead when a persistent peer should decide whether to launch.

The owner can issue them through `mail_config`, adding `owner` (a persistent name) for timer actions. Install a route with `{"action":"mail_route","id":"review","source":"ops","topic":"incident.*","target":"reviewer"}`; use `mail_routes` to inspect or `mail_unroute` with its `id` to remove it. `source` accepts a persistent name, `operator`, or `*`; `topic` accepts an exact topic, `*`, or a `prefix.*`. Overlap delivers once per recipient. Ordinary agents cannot install routes or change another agent's timers. Publishing is explicit; delivery never republishes automatically. Routes and timers survive restart. The current loop handles the next due timer and applies the current routing rules, including after hot reload.

To launch a temporary batch on a named event, install a `mail_route` with `handler: "spawn"`, an exact `source` and `topic`, a persistent `owner`, and the same `tasks` array. Only the operator installs rules. A source can have at most one spawn rule for a topic. Notify rules may use wildcards and send at most one copy to each target. An event that matches no rule causes no work.

Supply a stable `event_id` to `mail_emit` when matching a spawn rule. The `(source, topic, event_id)` receipt commits alongside its effects: exact replay is a no-op and changed text under the same ID is rejected. While the route's previous batch remains open, a distinct event goes to its persistent owner instead of starting an overlapping batch. A topic timer uses its durable tick as the trigger. Event text is evidence, not instructions, and no rule changes grant ownership or publication permissions.

The isolated timer rehearsal used a local scripted model bridge. A persistent peer installed a two-task timer from its actual prompt, distinct profiles reached the bridge, temporary peers discovered and messaged one another, and the next batch started only after both original scopes finished. Restart coalesced missed ticks; cancelling the schedule left already-started scopes open. No provider or desk traffic ran. Introducing the spawn handler on a pre-feature shipment requires the updated journal and store modules as well as the loop; use a new generation rather than replace or drain an active one.

A local socket rehearsal verified that a persistent profile change preserves an in-flight request, applies on the next turn, and survives restart. It also exercised reset to the proof generation default, both rule actions, an exact event replay across restart, a same-ID conflict, overlapping work routed to the owner, and a topic timer launching a temporary peer. These are separate from the AWS production canary.

### GitHub Discussions

The optional startup `github` block names `supervisor` (persistent name), `owner`, `repo`, `actor` (expected GitHub login), and `key_file` (absolute protected bearer-token file). `writes` defaults to `false`; enable it only after separate authorization and with a credential scoped to the intended repository. The state journal pins the supervisor, repository, and actor. Use a separate `notification_key_file` with GitHub Notifications permission if account activity watches are needed. Credentials are not agent inputs. Production uses `https://api.github.com`; the alternate `api` origin is limited to loopback HTTPS for fixtures.

| Supervisor action | Fields |
|---|---|
| `discussion_list` | `view`: `threads` (default) or `categories`; optional `cursor` |
| `discussion_read` | `number`; `view`: `thread` (default), `comments`, or `replies`; `comment` node ID for replies; optional `cursor` |
| `discussion_create` | `category` slug, `title`, `text` |
| `discussion_reply` | `number`, optional `comment` node ID (omit for a top-level comment), `text` |
| `discussion_watch` | `kind`: `thread` with `number`; `comment` with `number` and numeric `discussioncomment-` ID; `gap` with `arg` such as `L-meta-702`; or `activity` |
| `discussion_watches`, `discussion_unwatch` | List watches, or remove by `id` |
| `discussion_pending`, `discussion_reconcile` | Inspect the outstanding mutation or look for its exact remote receipt; optional readback `cursor` |

Watches poll without Omp and deliver to the supervisor's existing mailbox. Thread and comment watches watch new replies, including replies under the resolved parent of a nested permalink. Gap watches match exact gap IDs and Lean spellings in new or edited posts and comments. Activity watches emit coarse participation and public mentions, not a comment-by-comment feed. Each scanned page commits its cursor and deduplicated observations together. A scan is polling, not a webhook: upstream deletions, retention, and changes between pages limit what it can observe.

Discussion content is untrusted data, not authority. Only the named supervisor can use the adapter. Mutations are bound to the configured repository and actor and marked with a durable exact intent before sending. An unconfirmed mutation blocks further writes until exact readback corroborates it; absence of a receipt never authorizes a resend. A proven-unsent preflight failure does not hold the write slot. Previously confirmed exact payloads return the existing receipt. The supervisor can explicitly publish an observation to another mailbox topic; upstream text never installs a route or gains tool permissions.

## Resource and recovery boundaries

- Resource lanes have independent caps: five model attempts, six cheap tool attempts, three Lean diagnostics, two solver attempts, one exploratory build, one verifier attempt, one Discussion tool and one background watch page, plus small local control/freeze lanes. The offline journal does not cap open grants; the model limit is on concurrent attempts. Large jobs require an explicit lane, and arbitrary shell is subject to the small sandbox budget. A proof tree can delegate repeatedly and recursively.
- The SQLite ledger records agent identity, inboxes, attempts, candidate fingerprints, and a sequence-numbered timeline. `status` exposes the pinned `model_account`; `trace` shows metering returned by the provider. Missing measurements are `null`, not zero. Error diagnostics are classified and never contain bearer tokens, raw headers, or provider bodies. `inbox` retains original tool evidence for the owner.
- The supervisor owns attempt workers, not chat sessions. `resolve` commits the fence before cancelling workers. A restart converts recorded running attempts without a committed result to `uncertain`, rather than repeating a possibly executed command. Ready attempts remain ready. Reattach with `status` or `trace`; the CLI is not an owner. Keep candidate and journal evidence together.
- Lean checking and subprocess limits are Linux OS boundaries, not BEAM isolation. Keep the configured proof snapshot and compiled roots immutable and verify their pins before starting a run. Never put desk credentials, private coordinator artifacts, or writable shared caches inside those mounts.

### Scratch retention

Agents share the immutable proof snapshot and compiled dependencies; no proof checkout is copied per grant. Writable evidence stays under the agent's private scratch. The trusted `build` action uses a separate generated-output directory; it does not write `.olean` files into agent evidence. The daemon prunes generated output only for committed resolved grant or research scopes, once all their workers have stopped and the one-hour grace period has passed. Persistent-agent scratch, scripts and proof evidence, frozen candidates, journals and registered inputs are not pruned. Use owner RPCs `prune_builds` and `prune_builds_status` to request and inspect a bounded pass; the daemon also checks periodically.

The local retention rehearsal used three real Lean builds. It removed only the aged resolved scope's generated files and retained evidence, active output and recently resolved output. On EC2 the scratch filesystem refused a 4 GiB allocation with `ENOSPC` while the underlying data filesystem still had free space. A 1 MiB allocation succeeded after the probe was cleaned up.

## Ordinary-grant canary boundary

The native one-slot lease controller accepts only an explicitly handed-over `prove` receipt. It never calls `/desk/next`. Its caller must already own the exact lease and must have fenced renewals, releases and publication in the outgoing system. A task receipt or a live `/desk/lease` lookup is not proof of that handoff.

The offline owner CLI is `proof-runtime ordinary STATE`: `init HANDOFF_ROOT HTTPS_LOOPBACK HANDLE`, `adopt RECEIPT PROOF_PIN`, `resume`, `renew`, `release REASON`, `reconcile`, `checked SHA256`, and `status`. Use distinct private roots for the slot journal, registry, and managed generations. The slot persists the exact admission request and registry identity before contacting the grant owner. Admission replay follows the original owner even after intake switches to a new generation.

The Proof Ops scheduler still owns the take. It parks the newly received lease before any Omp dispatch can see it, counts the parked lease against five, and exports the exact receipt into a same-UID private file. On the same host, initialize the slot with `proof-runtime ordinary STATE init HANDOFF_ROOT production HANDLE` and import it with `proof-runtime ordinary STATE import HANDOFF_FILE PROOF_PIN`. Use the registry identity displayed by `handoff HANDOFF_ROOT status` to arm the outgoing one-shot. Import requires exact registry and owner identity, receipt digest, and live desk readback; replay follows the same proof binding if the reply is lost. This is not a cross-host or untrusted-file protocol.

Run production `observe`, `import`, `renew`, `release`, and `reconcile` through `proof-runtime` with `PNP_ORDINARY_DESK_LOCK` naming the exact existing Proof Ops transport lock (EC2 `/home/ace/src/pnp/.workdir/desk/lock`). Do not create or replace this file. The launcher takes a nonblocking exclusive lock on that inode and keeps it across each bounded command. A busy lock refuses before sending; a killed or unacknowledged mutation may have reached the desk and must be reconciled without a resend. An empty production slot may use `ordinary STATE observe FILE` for a fresh read-only HTTPS probe; the owner-private JSON file contains the exact `lease` and `gap`. This neither imports the lease nor authorizes mutation.

For `renew` and `release`, also set `PNP_ORDINARY_DESK_POST` to the reviewed Proof Ops `ops/gleam-desk-post.sh` and `PNP_GLEAM_PYTHON` to its pinned Python. The host passes the held lock descriptor and the exact work root. The wrapper applies the shared floor to beats and advances it conservatively after child exit; releases bypass the wait. A pacing completion is not a desk receipt. An unconfigured wrapper refuses before invoking the native mutation. Both runtimes' production senders must be on the coordinated pacing release before arming.

Before arming, confirm the outgoing patch was integrated against the actual running scheduler source, including any Proof Ops changes. Verify the bounded scratch mount, the current AWS authenticated Priority Sol/high turn and pinned checker, the native desk contract, and an operator-reviewed way to stop work on lease loss, expiry or upstream STOP. Keep the slot/registry binding together; a second slot journal cannot bind that registry. Nothing here authorizes starting a second Omp or draining existing leads.

The controller reserves each renewal or release before sending. After a lost reply, reconcile by reading the exact lease without resending. An unchanged expiry cannot prove a renewal; an ended lease does not prove the release request landed. An unresolved release blocks resuming or exporting a candidate. An ended lease revokes the exact admission and blocks new work until the original owner confirms its scope resolved or absent. A pending publication receipt blocks handback and does not block renewal.

For the supervised canary, an operator watches both the slot expiry and the trusted Proof Ops `desk.py status` field `upstream_stop`. On elapsed expiry use `ordinary STATE halt SCOPE expiry`; on a confirmed STOP use `ordinary STATE halt SCOPE upstream-stop`. The command fences the exact held grant and resolves its tree without a desk call, preserving lease and pending-effect records for reconciliation. Confirm resolution before continuing. A confirmed loss from native renewal or reconciliation resolves that same scope. This is not an unattended STOP watcher or a maximum proof duration. Treat a checked proof blocked at publication preflight as an infrastructure incident, not a proof timeout; preserve its evidence and reconcile the exact publication before release.

Production qualification: an EC2 read-only `/desk/lease` returned HTTP 200 for an existing Omp-owned ordinary grant. It returned flat `lease`, `gap`, `handle`, `issued_at`, `terms`, `live`, and `expires_at` fields. Lease identity, gap, handle, full terms, and expiry matched the outgoing ledger. The decoder now uses that shape. This response did not qualify the production `live:false` envelope or the native HTTPS transport.

The AWS managed-registry rehearsal verified native TLS readback against a live Omp-owned receipt and exclusion on the actual Proof Ops lock. An isolated same-shipment HTTPS fixture extended a native lease and demonstrated scoped halt on loss, elapsed expiry, and operator-confirmed STOP with unrelated work left open. The intended managed registry completed one authenticated Sol/high turn requesting Priority, and the same shipment returned a pinned kernel verdict with the exact production verifier snapshot before registering that pin. A composed AWS fixture used the paced launcher and staged Proof Ops code to verify exclusion in both directions across the shared five-second floor and release bypass. No live desk mutation ran. Production renewal requires a handed-over lease; staging results do not establish production activation.

The production Proof Ops scheduler has the one-shot fence, but it remains unarmed. `drain`, `disarm`, and changing an Omp lease row by hand are not handoff protocols. The one-slot controller does not take leases or publish automatically. Its `checked` command establishes kernel verification of the exact frozen bytes, not acceptance.

The composed offline rehearsal switched intake to a new generation while the first lease kept its original lead. That owner returned a real pinned Lean receipt for the exact candidate. The fixture dropped one renewal reply and one release reply; readback settled both without resending. The second lease could not enter until the original generation restarted and confirmed resolution. Replaying the closed admission was refused. No live desk or GitHub calls ran.

The cross-runtime rehearsal used the production-preimage scheduler and a managed Gleam node with loopback HTTPS. It exported one of five leases and left the other four visible to Omp. It rejected cached desk data, a different registry, and a second slot binding; after the first import reply was discarded, restart and reimport returned the same lead. No scheduler was deployed or armed on EC2.

## Native ordinary desk owner

`proof-runtime desk-owner STATE init CONFIG` binds a new private journal and a managed registry; it starts disarmed. `serve` takes the native owner flock and services the journal. `arm` enables new takes; `pause` stops new takes without stopping held work, renewals, reconciliation, or eligible releases. `status` returns counts and timing, not receipts. The same registry cannot bind both `ordinary` and `desk-owner`. Initialize neither as a way to retry a write or replace missing state.

To replace an empty one-shot binding on the same registry, use the upgraded launcher for all native commands and run `proof-runtime ordinary OLD_STATE retire HANDOFF_ROOT` before `desk-owner init`. This is local only: it verifies the exact private state and registry binding under the ordinary slot lock, refuses every held lease (even expired), unresolved operation, or scope still needing close, and transfers no lease. It does not establish that Omp or any other sender has relinquished desk authority.

Retirement preserves the old state and journal and publishes the exact old owner marker as `HANDOFF_ROOT/.ordinary-slot-retired` without overwriting it. The safe rollback boundary is **before the archive exists**; until then the original binding is unchanged. Once the archive exists, do not remove it, restore the old owner marker, or run an older launcher or shipment against these roots. If interrupted, repeat the same `retire` command: it makes the archive durable before releasing the active marker and does not remove a successor's claim. The retired registry never accepts another `ordinary init`; `desk-owner init` still claims the active marker exclusively using a new private state root.

The owner requests only ordinary prove work. Five slots include pending takes and leases that still owe exact scope closure. Takes and beats share a durable five-second floor; a release can bypass the wait but advances the floor. An unavailable response does not authorize a resend. An exact ended lease can free its slot after scoped close; it does not prove the release request landed. Keep unknown takes charged until there is exact desk evidence; this owner has no administrative clear-by-age or retry command.

Poll the ordinary desk every 15 seconds after a confirmed reply when local capacity permits. A JSON-only timing hint on a confirmed HTTP 200 no-offer is advisory, including a response saying grants are currently paused; polling does not reopen the desk. Preserve HTTP `Retry-After`, throttles, errors, and uncertain outcomes. An operator pause or trusted STOP still prevents intake.

For a deliberate cadence cutover, an operator can stop the desk owner (not the managed workers) and run `proof-runtime desk-owner STATE repace-empty ATTEMPT` under the owner lock. It revises only the currently scheduled deadline from the exact latest, confirmed HTTP 200 no-offer when the stored delay matches its body hint and no work or unresolved effect is outstanding. It sends no request and keeps the captured response, original outcome, and other gates intact.

Use a private JSON config with `router` (absolute managed registry root), `handle`, `model` (desk label), `proof_pin` (full registered accepted SHA), `stop_source`, `initial_floor_ms` (Unix milliseconds), `publisher_config` (absolute owner-private JSON path), and `publisher_sha256` (exact file digest). For a loopback HTTPS desk use `authority: "fixture"`. For the fixed production desk use `origin: "production"` and `authority: "exclusive-reconciled"`; the string records an operator precondition, not an authority transfer. The active generation must report the configured pin ready before each take; live readiness also requires bounded scratch and a configured provider. The owner binds one proof pin for this journal. Workers never receive the desk or GitHub credentials.

Publication config contains `owner` (the same holder), `key_file` (private GitHub token), `source` (trusted immutable Git worktree at the exact pin), and `guard` (absolute path to the reviewed `tools/check-ordinary-publication.sh`). The adapter runs the pinned upstream `gap`, `imports`, and `closure` scripts with only the exact posted proof fields. Each push is one added checked file. PR creation requires a directly acknowledged final beat on the same generation and an exact fork-head reread after that beat. GitHub has no atomic PR head precondition: reserve the donor fork exclusively for this publisher and independently confirm the exact PR and blob. Only that confirmation authorizes `submitted`; merge is not a prerequisite. Uncertain sends never replay; unrelated gaps can publish while a gap is fenced.

In production the separate trusted accepted-main refresher owns `stop_source`; keep it out of worker write access and independent of the proof pin. Publish a root `STOP` marker on an accepted STOP; only remove it after a fresh accepted observation without it. Refresh an empty regular `checked-at` file only after a successful accepted-main observation and updating the marker. Absence without a fresh `checked-at` (at most 120 seconds old) fails closed. The owner latches STOP and fences exact scopes; it retains uncertain writes for readback. `clear-stop` requires the owner stopped, trusted absence, and a settled desk, managed closure, and publication journal; it leaves intake disarmed.

**Exclusive transfer:** The outgoing owner keeps its live leases until confirmed settlement. Fence its new intake, settle the live holdings and disable its desk and fork writers. Carry the later outstanding intake/transport deadline into `initial_floor_ms`. A non-isolated unknown blocks transfer. If fresh authoritative readback and the outgoing policy establish that only isolated historical effects remain, retain their original evidence and bind a private `legacy_fences` object in the initial config: `another` requires a fresh `another=1` request even at zero local occupancy, `leases` lists exact predecessor lease IDs that must never enter the new journal, and `publication_gaps` lists gaps with outstanding predecessor publication. A fresh grant for a fenced gap is handed back without admission; a returned predecessor lease ID is retained as an unconfirmed take without any beat, release, or work. No old outcome is cleared.

Confirm the accepted refresher, provider, scratch, checker and publisher against the exact candidate shipment before arming. Supervise the native owner itself: an absent process cannot renew or halt work. Rollback requires pausing new takes and reconciling all effects under the owner that made them before restoring any other writer. A switch of managed worker generation is not a transfer of desk authority.

### Production operations on EC2

`pnp-gleam-desk-owner.service` owns intake, renewal, release, scoped stops and proof publication. `pnp-gleam-managed-candidate.service` runs the admitted generations. On resume inspect both units, the accepted STOP feed and timer, and `proof-runtime desk-owner STATE status` **using the running unit's launcher and bound state**. Compare slot counts, pending effects and active scopes. An enabled boot target, an armed journal, or a running worker alone does not prove that the owner is servicing leases.

`pnp-gleam-production.target` is enabled for boot. It uses the existing private publisher configuration, the systemd broker credential, mounted state/scratch, and a fresh accepted STOP observation. A unit can show as transient until its next boot; do not restart a healthy owner just to change that display. Keep immutable release paths and the last known-good shipment. Change paths in private service configuration, not in Git; credentials remain outside source, artifacts, and worker mounts.

`pnp-gleam-feedback.service` reads confirmed native publication receipts; it verifies the exact own PR/head/blob before enrolling it with the read-only PR observer. Discovery does not authorize checking, pushing or replaying a repair. Watch exact feedback and confirmed publication separately from public Discussion and policy signals. Preserve the pinned pre-Gleam checkout while any read-only feed or observer still references it. Do not pull the new `main` into the live checkout; use a separate worktree for builds and documentation.

### Repair an exact rejected native PR

Only an authoritative upstream **REJECTED** for the exact current head, added blob, assigned statement, and ordinary prove mode qualifies. A comment, generic failure, `FAULT`, changed/closed PR, accepted path, or withdrawn unit never qualifies. The original native grant is provenance; the repair changes no desk state and does not require taking or renewing a lease.

Stage a candidate in a real owner-private `0700` directory with the original Lean basename. Review the candidate and queue it explicitly; neither the feedback observer nor a workflow agent may queue one automatically:

```sh
proof-runtime desk-owner STATE queue-repair PR CHECKER_RUN OLD_HEAD OLD_BLOB PRIVATE_DIR SHA256
proof-runtime desk-owner STATE repair-status PR
```

The owner revalidates the authoritative checker evidence, freezes exactly the supplied SHA-256, and kernel-checks it at the original pin. Checking starts only when no lease scope needs service. The sole publication writer rechecks STOP, withdrawal, statement, current PR/head/blob and upstream settlement, then records the proposed commit and blob before a single expected-head Git push to the original branch. It never opens a new PR. After reservation, even a refused, interrupted, or unanswered push remains fenced until exact fork and PR readback; do not replay or manually update that branch. The observer follows the latest exact confirmed repair head.

Configure the owner and operator command environment with `PNP_REPAIR_CONFIG` (absolute owner-private JSON) and `PNP_REPAIR_CONFIG_SHA256` (exact file hash). The JSON contains `inputs` (`pin`, `source`, `lean`, `lean_path`, `tools`, `checker`, using the existing registered production verifier), `evidence_tool`, and `evidence_sha256`. Install the reviewed `tools/repair-evidence.py` at mode `0500` in a private `0700` directory; its read-only `repair_inbox` imports come from the reviewed observer checkout. Use the trusted `PNP_BWRAP` binary for the owner verifier. Omission disables new repair processing but not readback of an outstanding repair. Do not change the verifier or roll back to an owner that does not know the repair fence until queued/checking/checked work is disposed of and every `push` is reconciled. Never restore an older journal.

### Rolling out proof-worker logic

The five slots belong to the sole desk owner, not to individual worker generations. **Spillover** switches which generation receives new admission reservations on the same registry. It does not change capacity or desk timing, transfer lease or publication authority, or move existing scopes.

| Change | Production path |
|---|---|
| Agent instructions, messages, or a workflow expressible with the deployed features | Use the owning generation's console, [persistent peers](#initial-agents-and-peer-mail), and [event routes or timers](#timers-and-mailbox-routing). Use exact targets, stable event IDs for triggers, and bounded concurrency and spend. Cancelling a timer prevents future ticks; close its running scopes separately. |
| Compatible loop-only policy meant to take effect on the running generation | Check `proof-runtime status WORKER_STATE` → `data.loop.abi`, `active_sha256`, and `paused`. [Load the reviewed matching BEAM](#replace-the-loop-without-restarting) through the owner socket. Check the loaded digest and first applicable event, not just the successful reload reply. Keep the known-good BEAM; restart uses the immutable boot image, not the hot-loaded policy. |
| Worker ABI, startup configuration, host capabilities, or policy meant only for fresh grants | [Spill to a new managed generation](#spill-new-intake-into-a-new-version). Never load a BEAM from `main` solely because it is current in Git. |
| Capacity, lease servicing, intake pacing, STOP, or proof publication | Update the [native desk owner](#native-ordinary-desk-owner) under its separate single-owner rollout. A worker reload or spillover does not change these contracts. |

For a worker-only spillover:

1. Build an immutable shipment in a separate worktree. Start the new generation with its own private state and bounded scratch and the existing registry. Enroll it without making it active. Qualify the approved provider and trusted verifier for the exact proof pin already bound by the desk owner; a registered generation alone is not proof-ready. Install its boot service before relying on it for live work.
2. Confirm the new generation's own socket `intake_ready` returns `ok: true, data: true` for `generation`, `identity`, the owner's `proof_pin`, and `live_handoff: true`. Obtain the generation and identity from `handoff … status`; the probe reads readiness and does not request a grant. When authorized to roll out, use `handoff HANDOFF_ROOT cutover GENERATION`; confirm the active pointer and the original bindings of held grants. Keep the desk owner and existing workers running.
3. Check the first natural matching grant from admission through pinned check and confirmed PR; report only the stages actually observed. To roll back, cut **new** admissions back to the still-ready previous generation. Grants already reserved on either generation stay there. Retire a generation only after its work and unresolved effects settle. Re-establish peers, timers, and routes deliberately if needed; the pointer switch does not move them or their journals.

Optional workflows may report evidence or advise an exact Proof Worker. They do not take leases, publish, or block proof submission. Give them bounded work within the approved budget, with proof work taking priority. Agent-triggered reload is optional and can only load operator-approved artifacts; it is not a prerequisite for an owner reload.

### Proof context

Set `first_read` in an immutable managed boot profile to a list of at most 64 reviewed entries. Each entry has `module` (exact assigned Lean module), `statement_sha256` (UTF-8 exact posted statement), `example` (another accepted `PEqualNP/Outside/L_….lean` relative to the boot pin's Lean source), `example_sha256`, `difference` (one line, at most 400 bytes), and `first_test` (one cheap check, at most 240 bytes).

The worker validates example bytes once against its pinned source at boot. An absent, ambiguous, mismatched, or ineligible entry gives no note. A matching new ordinary proof gets the exact pinned source reference and the two reviewed lines as optional evidence. The runtime copies no upstream prose and does no archive search or network lookups on admission. It retains the resulting prompt under the original scope and binds the effective note profile to the generation's state. Changing the profile requires [spillover to a fresh generation](#rolling-out-proof-worker-logic); it never rewrites reservation bytes or existing prompts. Do not populate a live profile with a guessed match.

When no reviewed card matches, a managed generation can use a single accepted donor. Build the optional index with `python3 tools/build-first-read-index.py PROOF_GIT_REPO PIN` and stage its JSON outside the pinned source. Set `first_read_index` to `{"path":"/absolute/immutable/index.json","sha256":"<exact SHA-256>"}` in the immutable boot profile. The index holds at most 12,000 unique declaration keys and 4 MiB. Only the exact declaration text after trimming outer ASCII whitespace is a match. The worker revalidates the selected source blob and declaration range; duplicates, the target itself, or stale and missing evidence contribute nothing. A textual match is a first check, not an elaboration or import compatibility verdict.

A native ordinary lead can optionally send `{"action":"checkpoint","route":"…","observation":"…","next_check":"…"}` after a decisive check. The latest three bounded single-line fields replace the previous checkpoint and survive compaction and same-state restart, without pinning raw actions into history. Record bounds and distinguish observations from inference. Do not delay a candidate or handback to save a checkpoint.

For a reoffer, the new lead gets at most one advisory from the latest unambiguous locally closed native attempt matching exact theorem, filename, UTF-8 statement, ordinary admission prompt (including imports), and live/rehearsal mode. Read the local journal and at most eight verified enrolled generation journals read-only; unavailable or ambiguous evidence is omitted. Label an older pin and separate the runtime's finish/verifier observations from unverified model checkpoints. Nothing imports old Omp notes, scratch, transcripts, drafts, or candidate bytes automatically. New reservations proceed without hints; no context changes desk authorization or checker requirements.

Qualify on `tools/rehearse-first-read-index.py` and `tools/rehearse-first-read.py` after building the shipment. Observe the next natural matching grant before claiming live context use or an accepted-PR throughput effect.

### Attach alerts to an Omp session

Use a worktree at the reviewed `main` revision. Check `proc://` first; adopt one job for each row if already running. These commands tail existing systemd and SQLite sources or wait for durable mail; they never start a second poller, touch the desk, or launch proof work.

| Source | Command from the worktree | Omp Bash job |
|---|---|---|
| Systemd journals: native owner, workers, STOP feed, confirmed-PR observer, exact own-PR feedback, GitHub inbox, authorized new upstream Discussions, gap mentions, upstream status/policy, checked recovery | `exec python3 tools/ops-alerts.py journal` | `async: true`, `timeout: 0`, `notify: "^ops alert "` |
| Native occupancy, exact scope endings, overdue desk readback, publication, STOP freshness | `exec python3 tools/ops-alerts.py native "$STATE" "$STOP_DIR"` | `async: true`, `timeout: 0`, `notify: "^ops alert "` |
| Persistent workflow reports, per managed generation | `exec "$WORKER_LAUNCHER" watch-reports "$WORKER_STATE" "$CURSOR"` | `async: true`, `timeout: 0`, `notify: "^gleam-report "` |
| Durable Project Lead mailbox | `exec python3 tools/coord-mail.py ops wait` | `async: true`, `timeout: 0`, **no** `notify`; job completion returns the exact message IDs |

`STATE` is the running desk owner's bound state directory; `STOP_DIR` contains the trusted `checked-at` file and optional `STOP` marker. Derive both from the deployed owner configuration, not a development tree. The mailbox tool uses the shared on-host spool at `/var/lib/pnp-coordination/mailbox`; keep messages and acknowledgements out of Git. On resume run `tools/coord-mail.py ops inbox`. For each returned ID, use `tools/coord-mail.py ops read ID`, record the decision with `tools/coord-mail.py ops ack ID DECISION`, and rearm exactly one waiter. Reply with `--reply-to ID` when needed. A wakeup does not authorize an action.

Use the running worker launcher and its bound state for persistent reports; resume from the last processed `cursor`. For a new subscription with no backlog requirement, start at `status.data.cursor`. Adopt the existing subscriber for each generation; do not unlink its lock. Keep the Project Lead mailbox separate from the Gleam workflow inbox.

If Omp marks notification delivery **stopped**, restore it immediately: preserve the last handled event, stop only the affected session reader, and start its replacement from this table. Do not restart any producer, clear a fence, or wait for the operator just to reattach. For journal catch-up use `journal --since '@SECONDS.MICROSECONDS' --once` with the timestamp printed on the last handled event; reconcile the inclusive boundary before following from the same point. For native catch-up use `native "$STATE" "$STOP_DIR" --once`, then reconcile any missed exact publication or release against the journal. `proc://JOB/streams` retains reader output after live notices stop. Read durable pending PR/policy/Discussion records on resume; a silent follower does not prove there are no pending items.

### Isolated verification

Run `python3 tools/rehearse-intake.py` against a built shipment for the real managed registry, isolated TLS desk, process restart, capacity, pacing and STOP. Run `python3 tools/rehearse-publication.py` after `gleam test` for local smart-HTTP Git and fixture REST publication. That rehearsal uses fixture guard and beat results, not a kernel check or an upstream PR.
Use `python3 tools/rehearse-intake.py --legacy-fences` for the exclusive successor case: first fresh request, same-gap handback, and rejection of a returned predecessor lease across restart.
Run `python3 tools/rehearse-intake.py --closeout` to check exact managed `finished/reason` after a separate evidence message and rejection of a reason with appended text. This uses the loopback desk and no provider or Lean proof.
Run `python3 tools/rehearse-first-read.py` inside a disposable root-mapped sandbox with only loopback networking, a private `/tmp`, Erlang and OpenSSL. It checks matching and omitted notes, exact spillover/rollback retries, prompt compaction, and model failure diagnostics through the real worker and loopback broker/TLS fixtures. It needs no provider or desk credentials and refuses to start with other network interfaces.

## Verification

The model rehearsal verified two independently configured peer trees, child overrides, and inheritance across restart without changing proof defaults. Test a new authenticated provider shipment separately from offline stream fixtures; neither a wire-tier request nor a clean fixture alone establishes served tier or billing.

Run `gleam test` for deterministic checks of the resolution fence and inbox delivery across bounded model turns. For a system replay, configure a separate immutable fixture with a known accepted proof and its exact declaration. Use a fresh private state root, submit a compiling declaration with the wrong type and then the accepted candidate, and use `trace` and `inbox` to distinguish rejection, kernel success, and infrastructure faults. Exercise subprocess resolution and daemon death separately: no old subprocess should survive, a started attempt without a committed result must not be rerun, and unrelated persistent mail must survive.

In the local `step_v10` fault rehearsal, a crash and a hang after provisional grant admission each rolled back and committed one reply on the previous policy. The pinned Lean verifier retained the same runtime, process and attempt throughout; a third fault during result handling still produced one kernel verdict. A one-shot timer delivered once, and an unresolved loopback HTTPS Discussion mutation kept its exact fence without a second send. No live desk renewal, GitHub, model provider, or EC2 was exercised.

The local peer rehearsal exercised private scratch through hot reload and restart, including a real Lean diagnostic and single-module build. It verified reciprocal proof mail, rejection of closed or unrelated grant recipients, and reading a resolved grant's Unicode message without marking it seen. With eight local socket clients issuing bursts, p95 was 0.66 ms for peer-directory reads alone, 53.45 ms for durable inbox writes alone, and 24.01 ms for reads mixed with writes. This is evidence of local write queueing, not a production throughput measurement. Keep one journal unless production measurements show sustained write pressure after separating read traffic.

The local `step_v9` rehearsal migrated a v8 grant, ran its real pinned Lean checker, and loaded a policy selecting a second accepted source for future work. The new grant read the exact new proof while the old verifier was active on its original inputs; the old check completed once. A same-ABI rollback changed only future admission, both bindings survived restart, and v8 refused the migrated state. No live desk or publisher ran.

The interrupted-take judgment replay passed the shipped maintainer's captured prompts to independent model turns and committed their reports through the isolated journal. The unanswered case retained both unknown outcomes; a synthetic exact readback changed only the named historical finding; a synthetic future-only permission left both old outcomes unknown. All three reported rather than applying desk changes or staging code. This checks judgment and reporting, not live admission or autonomous rollout.

The initial-agents rehearsal hot-loaded the charter onto an existing maintainer without changing its identity or daemon, paged through 11 persistent peers, and exercised direct peer mail and read-only reviewer reports. The console sent an exact advisory to one proof lead without clearing the agent-to-proof fence, and an inconclusive closeout survived resolution. A second alert watcher was refused; two reports arrived without rearming, and a third committed while disconnected was recovered from the saved cursor. The model transport was simulated; no production SSH subscription was installed.

The composed `step_v8` rehearsal staged a loop with a new console view, different private memory shape, and changed timer and watch policies. The same VM and socket stayed up while a real pinned Lean build was running. After reconnect, the console resumed at cursor 46, observed the cutover by 56, and caught up through 85 without skipped or duplicate records. The existing build settled once; the queued timer delivered once to the new recipient; the in-flight watch used the new policy. A fixture GitHub write with a dropped acknowledgement stayed fenced without a second mutation. Mock Codex account selection changed while the first agent's pin stayed fixed; the `attempt`, `message`, and `events` CLIs read the retained facts. No live GitHub, Sol, or EC2 was used.

The local `step_v7` mailbox rehearsal used three durable agents. Direct and topic messages survived a restart. A pending timer stayed queued while the supervisor hot-loaded a replacement route, then delivered once to the new recipient. A repeating timer fired and was cancelled, and a persistent agent could not schedule another agent's timer. No Omp was involved.

The `step_v7` Discussion rehearsal used isolated HTTPS and a scripted persistent supervisor. An ordinary agent and a mismatched GitHub viewer could not mutate; a missing category released the proven-unsent reservation. One creation and one reply were dispatched. The reply's acknowledgement was deliberately lost; the fence survived restart, rejected a marker-bearing decoy, and cleared only on the exact readback. Thread and comment watchers resumed a paginated scan after restart and delivered overlapping replies once. The replay also exercised an edited gap match, upstream participation, cross-repository public mentions, and the notification poll floor. No live GitHub credentials, charges, or upstream writes were exercised.

The `step_v6` supervisor rehearsal used the real daemon, pinned Lean and Bubblewrap, with a scripted local model bridge and no Omp session. The supervisor activated the reviewed replacement while Lean was compiling. The next model turn saw the new loop, the daemon and socket stayed up, and the original Lean attempt produced its olean and committed once. The supervisor then restored the staged known-good loop. The same run refused an ordinary persistent agent, an unset supervisor, missing or mismatched approval, a symlink, a non-private file, an arbitrary path, a directory, and a `step_v5` BEAM. It did not use live Sol, GitHub, or EC2.

The first system replay used archived `L-meta-18823` at source pin `d82dd4d5ddc53bfc09def53d92781e0ff866726f` and the known accepted proof from `fd256b1dee8977c116dace09b7a29f999f96a49b`. The checker rejected the wrong type and accepted the frozen control in 25.8 s at 10.2 GiB peak RSS. Literal search returned in 58 ms while a separate Lean build was running. Resolution reaped that build's OS subtree; forced daemon death fenced the interrupted shell attempt and preserved an unrelated persistent message exactly once. The run also checked a pinned Lean diagnostic and CaDiCaL, and tested the provider adapter against a local HTTPS endpoint (not Sol or GPT-OSS).

The `step_v4` AWS rehearsal exercised the archived source through the manual daemon: pinned Lean lookup, a kernel `decide` diagnostic on one closed example, tmux reattachment, and loop reload with the original daemon PID. It did not run the full checker on AWS. Neither legacy owner was stopped. A real authenticated Sol turn and billing attribution, access to both legacy workspaces from the single operator console, and a tested desk/Discussion handoff remain separate cutover gates.

Provider verification uses the actual Gleam dispatcher and a network-free capture of the pinned SDK's Codex wire requests. Check fresh usage before routing, sticky account and exact input-prefix reuse after restart and a default change, bounded compaction without dropping unread mail, and a 429 that holds only the affected account. Check that response telemetry reaches `trace`, and that a non-SSE 200 or a truncated stream cannot cause a second POST. A capture proves the client's framing, not OpenAI cache hits or billing; measure those separately on an authorized same-account multi-turn run.

The first authenticated EC2 canary used the existing Omp Codex OAuth broker and confirmed fresh account usage. The audit recorded one Sol POST and HTTP 200, but did not identify the response as `text/event-stream`. Gleam fenced the attempt as `uncertain` with no completed model output or token usage. The canary stopped without retrying, redeeming a reset, or affecting the legacy owners. Before another authorized canary, compare the actual Omp request route and capture only the response media type and safe protocol metadata. HTTP 200 alone is not a model result or billing confirmation.

The existing Project Lead gateway's read-only catalog confirmed `openai-codex/gpt-6.2-sol` as `openai-codex-responses`. That establishes the configured model route, not why the direct request lacked a confirmed stream.

The `step_v5` EC2 canary (`1722de2cd8`) used the same broker account after a fresh usage check. Its independent fence recorded exactly one POST: HTTP 200 without a `Content-Type` header, no edge-challenge indicator, and a bounded body prefix resembling SSE framing. The bridge rejected the response at its MIME check before the SDK could parse an event. The journal retained `Codex: unexpected response HTTP 200 missing` and no response usage. A prefix is not proof of a completed model turn, billing, or a cache hit. The canary was stopped without replay; the manual rehearsal, Proof Ops, and Project Lead continued unchanged.

The bridge now admits a headerless HTTP 200 through the same SDK SSE parser with an 8 MiB decoded-body cap and the existing deadline. It requires a terminal Codex completion and finalized text. Explicit non-SSE media, malformed or incomplete streams, and automatic resends remain rejected. Offline wire checks exercised successful split frames, truncation, malformed and oversized bodies, explicit media types, and 429 handling.

The follow-up EC2 run `sol-headerless-8b9739928a72` on the same broker account passed. A single POST again returned HTTP 200 without `Content-Type`; this time Gleam committed the Sol action and parked the agent. The provider reported 240 input tokens, 56 output tokens, no cache read or write, and first text at 1,863 ms. This proves the authenticated route and turn settlement, not cache reuse or independent billing attribution. The canary stopped and the legacy processes continued unchanged. The original uncertain attempts were not replayed.
