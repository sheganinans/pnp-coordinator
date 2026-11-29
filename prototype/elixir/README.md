# Offline Elixir proof replay

One daemon, one lead, one specialist, two execution slots. No Omp, Pi, desk authority, lease state or GitHub credentials. Model calls go to Groq; agent shell and Lean commands run without network in a Bubblewrap PID namespace. The pinned proof source and compile inputs are read-only. Each agent can write only its own scratch and disposable sandbox files. The operator is trusted and must keep the state directory private.

## Run

On Linux, use Elixir 1.18+, OTP's `escript`, SQLite CLI, Bubblewrap with unprivileged user namespaces, Python 3, Git and standard shell utilities. On the coordinator's NixOS installation, use `nix-shell -p elixir erlang_27 sqlite bubblewrap python3 cacert util-linux`. Set `SSL_CERT_FILE` to a CA bundle if OTP cannot find trusted roots.

The fixture replays `L-meta-18823` from the exact parent of its accepted addition. It stages only the pinned definitions and build inputs, not the accepted proof. The operator fixes one closed-case probe; the specialist runs it and reports what it established before the lead tackles the universal theorem.

From this directory, with `COORD` pointing to the coordinator checkout that holds the pinned runtime and `KEY` pointing to a private Groq key file:

```sh
umask 077
D="$COORD/.workdir/elixir-prototype-data"
mkdir -p "$D"
./stage-replay.sh "$COORD/.workdir/proofs" "$COORD/.workdir/runtime" "$D/fixture"
mix escript.build
./pnp-replay serve "$D/run" "$D/fixture/replay.json" "$KEY" openai/gpt-oss-20b
```

In another terminal:

```sh
./pnp-replay start "$D/run"
./pnp-replay status "$D/run"
./pnp-replay tail "$D/run" 0
./pnp-replay send "$D/run" 1 'Report the specialist premise and its limits.'
./pnp-replay cancel "$D/run" 1
```

`tail` returns at most 50 events after the supplied sequence; pass the last sequence to continue. The CLI reconnects on each command and does not own the work. The specialist (ID 2) reports into the lead's (ID 1) inbox. `await` parks the lead without model calls. `cancel 1` cancels the whole tree; `active: 0` confirms its execution tasks are no longer running. Provider requests already accepted by Groq cannot be recalled.

Each agent has a 24-turn ceiling. The journal retains tool results; provider context uses the fixed task and recent complete exchanges, with long output shortened. A rejected tool call can get a bounded corrective turn without executing the rejected call. A rate-limited request is retried at most once, only after a bounded explicit `Retry-After`.

## Live handler updates

```sh
mkdir -p "$D/beam"
elixirc -o "$D/beam" handlers/json_diagnostics.ex
./pnp-replay handler "$D/run" "$D/beam/Elixir.PnpReplay.BuildVersion.JsonDiagnostics.beam"
./pnp-replay handler "$D/run" default
```

The example adds real Lean JSON diagnostics. Use a fresh module name under `PnpReplay.BuildVersion` for each different implementation; it must export `command/1`. Loading a handler is trusted operator code execution, not an agent tool. Once activated, its exact bytes and hash are retained. In-flight builds keep the module they selected; new builds use the active version. `tool_start` records that version. `default` rolls back to the built-in handler; reactivating an earlier BEAM selects that exact version.

## Recovery and evidence

Restart `serve` with the same arguments and directory. The lifetime lock rejects a second daemon and permits stale socket cleanup only after the old owner exits. SQLite replays committed transitions before selecting new work. A specialist result and the lead's wakeup are one event. An interrupted model call or shell attempt with no result is surfaced as `uncertain`, not retried. There is no automatic resolution of uncertain operations.

For a controlled recovery drill, `hold "$D/run" 1` holds the next lead turn in the running daemon, without blocking the specialist. Wait for the specialist's durable `terminal` event and a pending lead message. Kill the daemon and restart on the same directory: the non-durable hold clears, the lead consumes the inbox, and the specialist does not rerun. `unhold` clears a hold without restarting.

A finished lead leaves its candidate under `run/agent-1/`. A `done` state certifies a successful pinned **diagnostic Lean build** only. It is not a kernel-checker verdict, upstream acceptance or a publication. Keep the fixture, journal and candidate while using them as replay evidence; stop the daemon before removing its state. To run a different replay, make a new state directory.
