# Linux sandbox setup

From the repository root, build the native Port driver with your system C compiler:

```sh
mkdir -p .workdir/bin
cc -std=c11 -O2 -Wall -Wextra -Werror tools/proof_sandbox_driver.c \
  -o .workdir/bin/proof-sandbox-driver
```

`./proof-runtime` sets the absolute `PNP_SANDBOX_DRIVER` path. Install non-setuid Bubblewrap with
`--disable-userns` support; set `PNP_BWRAP` to its absolute executable if it is
not on the fixed system search path. The kernel needs unprivileged user and
PID namespaces and Linux 5.11 or later. Sandbox startup failures are errors;
there is no unsandboxed fallback.

`proof_runtime/sandbox.run` accepts absolute normalized host paths in its
`Config` and scratch argument. `ReadOnly` needs no scratch: it mounts `/proof`,
the pinned toolchain, and temporary space, but never an agent work directory.

```gleam
sandbox.run(config, "", sandbox.ReadOnly, ["grep", "-rF", "theorem", "/proof"])
sandbox.run(config, scratch, sandbox.Cheap, ["bash", "-c", "pwd; ls /proof"])
sandbox.run(config, frozen_scratch, sandbox.Verify,
  ["Probe.lean", "PEqualNP.Outside.Probe", "True"])
```

The daemon's `build` action owns its generated-output directory. The build reads
the agent's source scratch without writing it, compiles in bounded temporary
space and copies only fixed result files into the isolated output directory.
Do not use it as a persistent artifact store.

The last example assumes the frozen `Probe.lean` proves the theorem named
`PEqualNP.Outside.Probe`. Supply the exact Lean term, not a filename. Never
use an agent-writable work directory as `frozen_scratch`. The only candidate
files visible to `checklemma` are the generated compiled module and its
companion parts at the qualified path. The pinned checker does not see the
agent scratch, proof checkout, Git metadata, provider key, or host home.
Compiler errors, kernel rejections, and infrastructure faults have distinct
Verify statuses (2, 1, and 3 respectively). A build with warnings can succeed;
only a successful kernel verdict is accepted.

The source tree, toolchain, olean roots in Lean search order, checker, and
optional tool directories must be trusted pins and free of credentials or
host sockets. `/proof` and tool mounts are read-only; tool directories appear
at `/tools/0`, `/tools/1`, and so on. A tool's dependencies must be available
under those directories, in system libraries, or in the Nix store on NixOS.
The store is mounted read-only for Nix loaders and dependencies; do not put
secrets in the store. The Verify namespaces do not mount `/proof` or add Git
to `PATH`. Network namespaces block host network access.

Each invocation has a wall deadline, capped combined stdout/stderr, a tmpfs
ceiling, and OS rlimits including address space per process and file size.
`peak_kib` is the largest RSS from Linux child accounting, not an aggregate.
The 2,048-task `RLIMIT_NPROC` ceiling includes other tasks of the same host
UID. Use a dedicated service user for unattended work.
For an aggregate RAM, process, or filesystem quota across invocations, run
under a delegated cgroup/service limit and a dedicated scratch filesystem.
The Port liveness pipe plus the Bubblewrap PID namespace tear down even
processes that detached from the original command's session.

## Advisory side-six witness

On an exact leased positive, side-six `Monotone2`/`ReadsBack 12` statement, save
only the posted Lean term as `statement.lean`. Enable the reviewed helper in a
managed generation only after an accepted example at the bound pin passes the
unchanged trusted checker. Generate an **unchecked** candidate with:

```sh
side-six-witness.py PEqualNP.Outside.L_meta_N statement.lean > side-six-draft.lean
```

Replace `N` with the assigned module number. The helper accepts only the
supported row-major `Nat.testBit` form. It shares OR gates across rows, checks
the posted size cap and replays all 36 points. A refusal is not evidence against
the theorem. Review a successful draft separately before saving it under the
assigned basename and submitting through the normal scoped checker. The helper
cannot request a lease, check, publish, or close work.
