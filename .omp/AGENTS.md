# PNP coordinator

This is the private operator repository for `sheganinans` on [open-goat/pequalnp-proofs](https://github.com/open-goat/pequalnp-proofs). It is not the public fork. Start at [the operating contract](../README.md); the assigned proof tree's `CONTRIBUTING.md` and [current desk rules](https://pequalnp.com/join.txt) govern submissions. No Linear team or project is bound. Do not install plugins, create a tracker, start intake, or activate on session startup.

On resume, run `python3 desk.py status`. In standby, use `python3 handoff.py inspect` for the outgoing owner's redacted state. Once active, reconcile each receipt, last renewal, actual heartbeat/worker and any unresolved request or PR against private work records before dispatch. A stale omp job ID is not a running process. Never issue a second request to discover what the first one did.

## Native omp teams

- The main omp session is the only operator. It owns intake, renewal, cancellation, final verification, one-file PRs, releases and verdict tracking. The lease, not a job, branch, git author or model session, establishes eligibility.
- For a routine step, give one worker the generated brief, exact private **scratch path** (not the receipt path), permitted build command and stop condition. For a hard step with independent questions, assign one spawn-capable proof lead; it can split proof construction from a focused attempt to falsify the load-bearing claim, or certificate search from certificate verification. The configured depth of two permits main → lead → specialist. Do not add a layer simply to relay messages. Use distinct questions and directories; one author integrates the candidate.
- Subagents do not inherit this contract. Pass the exact posted statement and mode, trusted commit, relevant assumptions, exemplar paths and bounds. Do not pass the coordinator transcript, GitHub/desk credentials, private UUIDs, Linear history, or other leases. These instructions and Unix permissions in a same-user process are **not** a sandbox. Never give autonomous untrusted workers a credentialed shell. Pi is optional, not a prerequisite.
- Review returned evidence: a witness must meet every condition; exclusion over one shard or a counterexample to the sketch is not a refutation of the theorem. When stuck, save the failed claim, smallest case, bounds, evidence path and one discriminating next experiment. On loss or release cancel the entire affected subtree and heartbeat. Keep unrelated leases moving.
- `.omp/lsp.json` enables Lean navigation in prepared proof trees. Hover or go-to-definition is useful; diagnostics have reported clean files that fail to build. If indexing is cold or a nested-tree path looks wrong, verify the location at the pinned commit. Use `proof.sh build` for real diagnostics and `check.py` for a local submission verdict. Neither LSP nor local acceptance awards credit.

## Storage and cleanup authority

| Location | Owner and retention |
|---|---|
| `<repo>/.workdir/` | Coordinator only, ignored by Git. Contains private `authority.json`, `desk/` ledger/receipts and archived handoff. Preserve while needed for restart, replay detection or audit. No blanket pruning. |
| `.workdir/proofs/` | Independent upstream Git objects, trusted checker and worktree registry. Its `lean/.lake/build` is rebuildable when no verifier, job or LSP uses it. Never drop the only retained cut or public-work evidence. |
| `.workdir/runs/`, `.workdir/verify/`, `.workdir/prepare.*` | Task-owned worktrees, briefs, evidence, checker logs and transient preparation. Remove completed trees with `git worktree remove` only after in-use checks and evidence/ref preservation. Do not discard unresolved negative results, ready bytes, or untracked work. |
| `.workdir/build-queue/`, `.workdir/mathlib-cache/` | Shared by this coordinator's trees. Keep live slots; unused cache/artifacts are rebuildable. Check free space before spawning builds. |
| `.workdir/runtime` and its `.workdir/runtime-install.*/` target | This coordinator's private Elan installation, pinned packages and Nix GC roots. Keep both at their registered paths. A published install is not disposable staging; never prune it like a build cache. |
| Predecessor checkouts and their verified local handoff archive | Source folders belong to the outgoing owner until explicitly retired. The private archive in `.workdir/` is historical evidence, not runnable instructions. Retain it, including old Git refs, unsubmitted cuts and failure evidence, after old folders go away. |
