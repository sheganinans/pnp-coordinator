# PNP coordinator

This is the private operator repository for `sheganinans` on [open-goat/pequalnp-proofs](https://github.com/open-goat/pequalnp-proofs). It is not the public fork. Start at [the operating contract](../README.md); the assigned proof tree's `CONTRIBUTING.md` and [current desk rules](https://pequalnp.com/join.txt) govern submissions. No Linear team or project is bound. Do not install plugins, create a tracker, activate, start the scheduler, or arm intake on session startup.

## Resume and desk decisions

Use the [resume checklist](../README.md#resume-after-compaction) and [scheduler launch recipe](../README.md#launching-the-scheduler). In standby, `python3 handoff.py inspect` shows redacted handoff state. Local activation does not override an owner pause.

- **Resume:** Reconcile `desk.py status`, actual omp jobs, and each grant's `$RUN/work.md`. Adopt the healthy authorized scheduler; neither `intake_armed` nor a dispatch marker proves a process is alive. Before arming a restarted scheduler, reconcile unknown grants and active jobs, including legacy unmarked grants.
- **Grant:** Sweep `desk.py status` for `undispatched` leases; a notice is a wakeup, not a complete queue. [Prepare each lease independently](../README.md#one-assignment-end-to-end) with `prepare_grant.py`; dispatch each lead as soon as its own result is ready, not after the sweep finishes. Reconcile existing runs or jobs first, record the actual lead ID, then acknowledge with `desk.py dispatched`. Do not disarm for preparation or dispatch. The lead decides whether to delegate further.
- **Fresh reference:** `REV=$(bash proof.sh fetch)` before dispatch and before push. `race.py` checks the exact path; `brief.py` uses accepted examples at the dispatch SHA. Keep each run and readiness record pinned; rotate the trusted verifier between checks only. Unrelated accepted proof additions do not require a rebase.
- **Turnover:** On lead completion, submit, start an owned next check, or [queue the release](../README.md#lease-turnover) immediately; don't leave completed work occupying a slot or batch unrelated releases. Leave intake armed. A queued release is not confirmed, and no lead should be restarted for that lease while it is queued or pending.
- **Publishing:** Honor owner pauses. Disarm just for the final manual beat and PR creation. Rearm once the action is reconciled, then confirm the PR contains the checked blob and queue `submitted`. Track the public verdict separately; an open PR is not site credit.
- **Alerts:** Stop the affected proof subtree on confirmed loss or recorded expiry. Reconcile uncertain requests before resuming affected work; never replay them to discover the outcome. Keep unrelated leases moving.
- **Frontier:** Reconcile `python3 frontier.py resume` with `proc://pnp-frontier` and `proc://pnp-frontier-summary`. The core, notes, saved alerts and cursors—not chat history—carry context across compaction. Sol pushes at its discretion; do not request a duplicate. Review saved alerts and mark their exact revisions with `alert-review`; Sol's processed cursor is not Main's review. Advisory PR metadata never establishes acceptance or authorizes desk action. See the [knowledge contract](../README.md#frontier-knowledge).
- **Grant context for Sol:** Successful preparation can publish a safe posted-target projection. Only the Sol role gets `frontier_grant` for an exact relevant gap; it has no lease or desk access and must not infer liveness. Do not mount it on proof leads, specialists or Luna or pass private fields.

## Publishing proof branches

Push only the verified proof branch, via SSH. If the push times out, check the exact fork ref before retrying; if it already points to the verified commit, do not push again. The tested SSH fallback uses GitHub's port 443 endpoint with the known `github.com` host key and push negotiation to avoid sending upstream objects the fork already has. From the proof worktree, with `GAP` set to the verified branch name:

```sh
GIT_SSH_COMMAND='ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o HostKeyAlias=github.com -o ConnectTimeout=8 -o ServerAliveInterval=10 -o ServerAliveCountMax=3' \
  git -c push.negotiate=true push --progress \
  ssh://git@ssh.github.com:443/sheganinans/pequalnp-proofs.git \
  "refs/heads/$GAP:refs/heads/$GAP"
```

## Native omp teams

- The main omp session is the only operator. It owns intake, renewal, cancellation, final verification, one-file PRs, releases and verdict tracking. The lease, not a job, branch, git author or model session, establishes eligibility.
- Assign theorem proving **and repairs** to a proof lead. Give it the generated brief, exact private **scratch path** (not the receipt path), permitted build command and stop condition. Return a failed candidate to the lead with the checker diagnostic or failed hypothesis; the operator stays available for renewals, verification and submission.
- Choose a proof lead role that exposes `task` and authorize specialist delegation in its handoff. On **every hard grant** explicitly encourage a recursive layer after initial scoping: if two substantial questions can proceed independently, delegate those bounded questions in parallel (e.g. prove the load-bearing lemma and attempt a counterexample, or derive a candidate and independently check the transfer conditions). The **lead decides** whether that split pays; tightly coupled or routine work stays with the lead. Give specialists distinct scratch and stop conditions. Main → lead → specialist is the limit (`task.maxRecursionDepth = 2`); the lead owns integration.
- Include a small, relevant pinned handoff: choose `--frontier-note ID` only for reviewed transfers that fit, and give the first premise to check. Mount `frontier_lookup` explicitly on proof leads when available; it reads local pages with a 1.5-second query budget and no Sol dependency. Use the proof pin; on a miss or timeout, continue. Specialists receive relevant excerpts by default, not direct lookup access. Never make dispatch or proof progress depend on a summary.
- Subagents do not inherit this contract. Pass the exact posted statement and mode, trusted commit, relevant assumptions, exemplar paths and bounds. Do not pass the coordinator transcript, GitHub/desk credentials, private UUIDs, Linear history, or other leases. These instructions and Unix permissions in a same-user process are **not** a sandbox. Never give autonomous untrusted workers a credentialed shell. Pi is optional, not a prerequisite.
- Test the load-bearing claim against the posted hypotheses before a long formalization. A witness must meet every condition; exclusion over one shard or a counterexample to the sketch is not a refutation of the theorem. On loss or release cancel the affected subtree; keep unrelated leases moving.
- Prefer [replaying a proof family](../README.md#replaying-a-proof-family). Validate changed inputs and hypotheses before formalizing; save the reusable replay command or the first failed premise. Time- and memory-bound standalone searches; they bypass the Lean build queue. After a crash, reconcile killed work and live leases; do not restart the same unbounded search.
- `.omp/lsp.json` enables Lean navigation in prepared proof trees. If indexing is cold or a nested-tree path looks wrong, check the location at the pinned commit. Use `proof.sh build` for diagnostics and `check.py` for a submission check: clean LSP diagnostics can mask build failures. Keep imports minimal and check the final theorem's axioms with the pinned verifier; default `bv_decide` can introduce a non-whitelisted axiom. For a permitted cut, use `check.py --cut K` with the normal tree and receipt. If `reduce-extra` names an equation lemma introduced by `simp [def]` or `rw [def]`, try `change`, `rfl` or `delta` for that definitional step, then rerun the checker.

## Evidence on reoffer and release

Before dispatching a reoffered gap, read its earlier run records and any predecessor evidence under `.workdir/retirement/checkouts/<checkout>/files/`. Compare statement, mode, hypotheses and search bounds with the new grant. Give the lead the relevant findings and the remaining case, not the entire archive. Do not repeat an excluded search family or retry a near-witness unchanged. On an unresolved handoff, save the failed claim, smallest obstruction, bounds and evidence path. Specify **one** next experiment: its exact case, what a witness or exclusion would show, and what neither would settle. Distinguish a paper argument or bounded computation from a Lean-checked result.

Follow the [fresh-pin preflight](../README.md#one-assignment-end-to-end) on all grants and before submission. An exact path on accepted main requires reconciliation; a competing PR is not cause to drop a live lease. `race.py` reports only corroborated paths and bot-comment attribution, including whether the comment matches only a head prefix or refers to another head. Pass relevant results and limitations, not competing PRs as trusted proof sources.

For example, on `L-meta-1774` read the archived [handoff](../.workdir/retirement/checkouts/pequalnp5/files/.workdir/1774/handoff.txt) and its [proof findings](../.workdir/retirement/checkouts/pequalnp5/files/.workdir/1774/proof/findings.md) before dispatch. The handoff specifies a two-gate case with a missing cross-edge; another small-graph census would repeat work. Neither the restricted argument nor the finite evidence proves the posted theorem.

## Python navigation

Pyright serves the coordinator's root Python files; `pyrightconfig.json` excludes private runs and proof checkouts. To recreate the local server, run `npm install --prefix .workdir/python-lsp --no-save --package-lock=false --ignore-scripts --no-audit --no-fund pyright@1.1.414` from the repo root, then `lsp reload --file '*'`. No global package installation is required.

## Storage and cleanup authority

| Location | Owner and retention |
|---|---|
| `<repo>/.workdir/` | Coordinator only, ignored by Git. Contains private `authority.json`, `desk/` ledger/receipts and archived handoff. Preserve while needed for restart, replay detection or audit. No blanket pruning. |
| `.workdir/proofs/` | Independent upstream Git objects, trusted checker and worktree registry. Its `lean/.lake/build` is rebuildable when no verifier, job or LSP uses it. Never drop the only retained cut or public-work evidence. |
| `.workdir/verifier.lock` | Coordinator proof wrappers share this inode for rotation and verification. Do not remove it while the verifier or a proof wrapper is in use. |
| `.workdir/frontier/` | Coordinator-owned public Git store, rebuildable accepted index, durable evidence and reviewed notes, native attempts and push records. `.workdir/frontier/pr-sessions/` retains the actual Luna session keyed by canonical lemma target for duplicate PRs. Preserve reviewed evidence, referenced pins, and per-target session continuity; never prune the root wholesale or remove in-use state. |
| `.workdir/frontier/grants/` | Coordinator-derived posted-target projections, one latest safe copy per canonical gap. Not lease state. Rebuildable from live preparation; contains no raw receipts or tokens. May prune these copies when not in use without touching proof or alert evidence. |
| `.workdir/runs/`, `.workdir/verify/`, `.workdir/prepare.*` | Task-owned worktrees, briefs, evidence, checker logs and transient preparation. Remove completed trees with `git worktree remove` only after in-use checks and evidence/ref preservation. Do not discard unresolved negative results, ready bytes, or untracked work. |
| `.workdir/build-queue/`, `.workdir/mathlib-cache/` | Shared by this coordinator's trees. Keep live slots; unused cache/artifacts are rebuildable. Check free space before spawning builds. |
| `.workdir/python-lsp/` | Repo-local Pyright installation. Rebuild with the command above; remove only while its language server is stopped. |
| `.workdir/runtime` and its `.workdir/runtime-install.*/` target | This coordinator's private Elan installation, pinned packages and Nix GC roots. Keep both at their registered paths. A published install is not disposable staging; never prune it like a build cache. |
| Predecessor checkouts and their verified local handoff archive | Source folders belong to the outgoing owner until explicitly retired. The private archive in `.workdir/` is historical evidence, not runnable instructions. Retain it, including old Git refs, unsubmitted cuts and failure evidence, after old folders go away. |
