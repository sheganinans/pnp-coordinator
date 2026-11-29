#!/usr/bin/env bash
# Read-only inventory and recovery recipe for the isolated EC2 worker cohort.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
state=${XDG_STATE_HOME:-$HOME/.local/state}/pnp
runtime=$state/runtime

workers=(
    'desk desk.py schedule'
    'dispatch dispatch_sweep.py watch'
    'lifecycle lifecycle_runner.py run'
    'repair repair_inbox.py watch'
    'github-alerts github_alerts.py watch'
    'github-discussions github_discussion_alerts.py watch'
    'github-gap-alerts github_gap_alerts.py'
    'policy upstream_policy.py watch'
    'prune prune_runs.py watch'
    'frontier frontier_collector.py watch'
    'desk-observe desk_observer.py watch-desk'
    'board-observe desk_observer.py watch-board'
)

usage() {
    printf 'Usage: bash ops/ec2-workers.sh status | plan [WORKER]\nWorkers:' >&2
    printf ' %s' "${units[@]%.service}" >&2
    printf '\nUse the worker suffix (e.g. desk) with plan. Plan prints commands; it never starts services.\n' >&2
    exit 2
}

units=()
for spec in "${workers[@]}"; do
    units+=("pnp-ec2-${spec%% *}.service")
done
case ${1:-status} in
    status)
        (( $# <= 1 )) || usage
        exec systemctl --user show --property=Id,LoadState,ActiveState,SubState,MainPID,NRestarts,Transient,FragmentPath \
            -- "${units[@]}"
        ;;
    plan)
        (( $# <= 2 )) || usage
        paths=()
        for name in python git node gh omp npm uv tmux binutils bubblewrap patchelf yosys; do
            paths+=("$runtime/$name/bin")
        done
        paths+=(/run/wrappers/bin "$HOME/.nix-profile/bin" /nix/profile/bin
                "$HOME/.local/state/nix/profile/bin" "/etc/profiles/per-user/$(id -un)/bin"
                /nix/var/nix/profiles/default/bin /run/current-system/sw/bin)
        worker_path=$(IFS=:; printf '%s' "${paths[*]}")
        matched=0
        for spec in "${workers[@]}"; do
            read -r -a entry <<< "$spec"
            name=${entry[0]}
            [[ -z ${2:-} || $name == "$2" ]] || continue
            matched=1
            printf '%q ' systemd-run --user "--unit=pnp-ec2-$name.service" "--working-directory=$root" \
                --property=Type=exec --property=Restart=on-failure --property=RestartSec=5s \
                --property=TimeoutStopSec=90s --property=KillMode=control-group \
                --setenv=OMP_PROFILE=pnp-live "--setenv=PATH=$worker_path" \
                "$runtime/python/bin/python3" -u "${entry[@]:1}"
            printf '\n'
        done
        (( matched )) || usage
        ;;
    *) usage ;;
esac
