#!/usr/bin/env bash
# Run from any directory. The checker, toolchain and packages belong to this coordinator.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "$0")" && pwd -P)
work=$root/.workdir
base=$work/proofs
runtime=$work/runtime
export ELAN_HOME="$runtime/elan" MATHLIB_CACHE_DIR="$work/mathlib-cache" PEQUALNP_HOME="$work/build-queue"
export PEQUALNP_REAL_LAKE="$ELAN_HOME/bin/lake" PATH="$ELAN_HOME/bin:$PATH"
fail() { printf '%s\n' "$*" >&2; exit 1; }
accepted() {
  [[ $1 =~ ^[0-9a-f]{40}$ ]] &&
    git -C "$base" merge-base --is-ancestor "$1" refs/remotes/upstream/main ||
    fail 'expected an exact commit on fetched upstream/main'
}
compatible() {
  local changed
  accepted "$1"; accepted "$2"
  # Compare the verifier, policy scripts, Lean environment and queue it runs
  # through, not unrelated tooling or newly accepted proof exemplars.
  changed=$(git -C "$base" diff --name-only --no-renames "$1" "$2" -- \
    .github/scripts tools/build.sh tools/bin tools/check-lean.mjs \
    lean ':(exclude)lean/PEqualNP/Outside')
  [[ -z $changed ]] || fail "checker/build inputs changed; reconcile and recheck before use: $changed"
}
verifier_lock() {
  exec 9>>"$work/verifier.lock"
  flock "$1" 9 || fail 'verifier is in use; retry between checks'
}
attach() {
  local tree=$1 packages target lake linked_packages
  for f in lean/lean-toolchain lean/lake-manifest.json; do
    cmp -s "$tree/$f" "$runtime/${f#lean/}" || fail "runtime pins differ at $f; do not attach dependencies"
  done
  packages=$(realpath -e "$runtime/packages")
  [[ -x $PEQUALNP_REAL_LAKE && -f $packages/mathlib/.lake/build/lib/lean/Mathlib.olean ]] || fail 'private pinned runtime is not installed'
  target=$tree/lean/.lake/packages
  mkdir -p "$tree/lean/.lake"
  if [[ -e $target || -L $target ]]; then
    [[ -L $target && $(realpath -e "$target") == "$packages" ]] || fail "unexpected packages at $target"
  else
    # ln --relative follows runtime to its physical install, leaving the
    # tree attached to that old install after an approved runtime replacement.
    lake=$(realpath -e "$tree/lean/.lake")
    linked_packages=$(realpath -s --relative-to="$lake" "$(realpath -e "$work")/runtime/packages")
    ln -s -- "$linked_packages" "$target"
  fi
}
case ${1:-help} in
  prepare)
    source=${2:-https://github.com/open-goat/pequalnp-proofs.git}; ref=${3:-refs/heads/main}
    [[ ! -e $base ]] || fail "$base already exists; prepare will not replace it"
    if [[ -d $source ]]; then
      source=$(realpath -e "$source")
      ref=$(git -C "$source" rev-parse --verify --end-of-options "$ref^{commit}")
    fi
    mkdir -p "$work"; tmp=$(mktemp -d "$work/prepare.XXXXXXXX")
    trap 'rm -rf -- "$tmp"' EXIT
    git -C "$tmp" init -q -b main
    git -C "$tmp" fetch -q --no-tags "$source" "$ref"
    git -C "$tmp" checkout -q --detach FETCH_HEAD
    sha=$(git -C "$tmp" rev-parse HEAD)
    git -C "$tmp" remote add upstream https://github.com/open-goat/pequalnp-proofs.git
    git -C "$tmp" remote add origin git@github.com:sheganinans/pequalnp-proofs.git
    git -C "$tmp" config user.email '2146203+sheganinans@users.noreply.github.com'
    if [[ -d $runtime ]]; then attach "$tmp"; fi
    mv -T -- "$tmp" "$base"; trap - EXIT
    printf 'Local proof checkout prepared at %s (%s)\n' "$base" "$sha";;
  fetch)
    [[ $# == 1 ]] || fail 'fetch takes no arguments'
    # Retain the entry receipt's inode, so even an unchanged SHA has a distinct
    # completion and overlapping callers cannot mistake an older fetch for it.
    receipt=$work/upstream-fetch.success
    { exec 7<"$receipt"; } 2>/dev/null || :
    # Preparation and publication share the same accepted ref. Serialize only fetch/ref updates.
    exec 8>>"$work/upstream-fetch.lock"
    flock -x 8
    if [[ $receipt -ef /dev/fd/7 ]]; then
      completed=
    elif ! read -r completed 2>/dev/null <"$receipt"; then
      completed=
    fi
    exec 7<&-
    ref=refs/remotes/upstream/main
    if [[ $completed =~ ^[0-9a-f]{40}$ ]] &&
       current=$(git -C "$base" rev-parse --verify "$ref" 8>&-) &&
       [[ $completed == "$current" ]]; then
      printf '%s\n' "$current"
      exit
    fi
    # Keep the lock in this shell, never in Git helpers that can outlive it.
    git -C "$base" fetch --no-auto-maintenance --no-write-fetch-head --no-tags upstream "refs/heads/main:$ref" 8>&-
    current=$(git -C "$base" rev-parse --verify "$ref" 8>&-)
    [[ $current =~ ^[0-9a-f]{40}$ ]] || fail 'fetch did not return an exact accepted SHA'
    # Only successful fetch/readback can publish; the staging path is private
    # to the lock holder and can be overwritten after an interrupted write.
    printf '%s\n' "$current" >"$receipt.next"
    mv -T -- "$receipt.next" "$receipt"
    printf '%s\n' "$current"
    exec 8>&-;;
  compatible)
    [[ $# == 3 ]] || fail 'compatible needs two exact accepted commits'
    compatible "$2" "$3";;
  verifier)
    [[ $# -le 2 ]] || fail 'verifier takes at most one exact accepted SHA'
    verifier_lock -xn
    [[ -z $(git -C "$base" status --porcelain --untracked-files=all) ]] || fail 'trusted checker checkout is not clean'
    sha=${2:-$(git -C "$base" rev-parse HEAD)}
    accepted "$sha"
    if [[ $sha != "$(git -C "$base" rev-parse HEAD)" ]]; then
      for f in lean/lean-toolchain lean/lake-manifest.json; do
        git -C "$base" show "$sha:$f" | cmp -s - "$runtime/${f#lean/}" ||
          fail "runtime pins differ at $f; do not rotate the verifier"
      done
      git -C "$base" switch --detach "$sha"
    fi
    attach "$base"
    (cd "$base/lean" && LAKE_ARTIFACT_CACHE=false "$base/tools/build.sh" checklemma +PEqualNP.Defs)
    # NixOS: a freshly linked executable can name the FHS stub instead of the
    # pinned glibc. Never patch a shared or cache-linked inode in place.
    exe=$base/lean/.lake/build/bin/checklemma
    if [[ -e $runtime/nix-runtime ]]; then
      interp=$(realpath -e "$runtime/nix-runtime/lib/ld-linux-x86-64.so.2")
      patcher=${PATCHELF:-$runtime/patchelf/bin/patchelf}
      [[ $("$patcher" --print-interpreter "$exe") == "$interp" ]] && exit 0
      tmp=$(mktemp "${exe}.XXXXXXXX"); trap 'rm -f -- "$tmp"' EXIT
      cp -- "$exe" "$tmp"; chmod u+rwx "$tmp"
      "$patcher" --set-interpreter "$interp" "$tmp"; mv -fT "$tmp" "$exe"; trap - EXIT
    fi;;
  attach|build|serve|check)
    action=$1; shift; default_tree=$base
    if [[ $action == serve && -f $PWD/lean/lakefile.toml ]]; then default_tree=$PWD; fi
    tree=$(realpath -e "${PNP_TREE:-$default_tree}"); work=$(realpath -e "$work")
    [[ $tree == "$work/"* && $(git -C "$tree" rev-parse --show-toplevel) == "$tree" ]] || fail 'expected a dedicated Git worktree under .workdir/'
    attach "$tree"
    case $action in
      attach) echo 'Pinned packages attached.';;
      build|serve|check)
        if [[ $action == check && $# != 3 ]]; then
          fail 'check needs proof file, exact statement file, and check|refute|reduce'
        fi
        verifier_lock -s
        case $action in
          build) cd "$tree/lean"; set -- "$base/tools/build.sh" "$@";;
          serve) cd "$tree/lean"; set -- "$PEQUALNP_REAL_LAKE" serve;;
          check)
            export PEQUALNP_REPO_ROOT="$tree"
            set -- node "$base/tools/check-lean.mjs" "$(realpath -e "$1")" "$(realpath -e "$2")" "$3";;
        esac
        # The trusted checker jail already runs inside the capped checker unit.
        # Its read-only root marker is not an environment-variable bypass.
        if [[ -f /run/pnp-trusted-checker && ! -w /run/pnp-trusted-checker ]]; then
          exec "$@"
        fi
        exec python3 -I "$root/proof_diagnostic.py" "$@";;
    esac;;
  help) printf '%s\n' 'bash proof.sh prepare [source [ref]] | fetch | compatible OLD NEW | verifier [SHA]' 'bash proof.sh attach | build MODULE | serve | check FILE STATEMENT MODE' 'PNP_TREE selects a prepared task worktree; the runtime is always local.';;
  *) fail 'unknown command; see bash proof.sh help';;
esac
