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
    'policy upstream_policy.py watch'
    'prune prune_runs.py watch'
    'frontier frontier_collector.py watch'
    'desk-observe desk_observer.py watch-desk'
    'board-observe desk_observer.py watch-board'
)
reviewers=(frontier-review-feed frontier-dependency frontier-methods frontier-boundaries frontier-editor)

usage() {
    printf 'Usage: bash ops/ec2-workers.sh status | plan [WORKER [FRONTIER_DATA]]\nWorkers:' >&2
    printf ' %s' "${units[@]%.service}" >&2
    printf '\nOpt-in review plans take an explicit FRONTIER_DATA directory.\n' >&2
    printf 'Plan prints commands; it never starts services.\n' >&2
    exit 2
}

units=()
for spec in "${workers[@]}"; do
    units+=("pnp-ec2-${spec%% *}.service")
done
for name in "${reviewers[@]}"; do
    units+=("pnp-ec2-$name.service")
done

plan_worker() {
    local name=$1
    shift
    local options=()
    if [[ " ${reviewers[*]} " == *" $name "* ]]; then
        options+=(--property=RestartPreventExitStatus=2)
    fi
    if [[ $name == frontier-review-feed ]]; then
        options+=(--property=Nice=10 --property=IOWeight=25)
    fi
    printf '%q ' systemd-run --user "--unit=pnp-ec2-$name.service" "--working-directory=$root" \
        --property=Type=exec --property=Restart=on-failure --property=RestartSec=5s \
        --property=TimeoutStopSec=90s --property=KillMode=control-group "${options[@]}" \
        --setenv=OMP_PROFILE=pnp-live "--setenv=PATH=$worker_path" \
        "$runtime/python/bin/python3" -u "$@"
    printf '\n'
}

case ${1:-status} in
    status)
        (( $# <= 1 )) || usage
        exec systemctl --user show --property=Id,LoadState,ActiveState,SubState,MainPID,NRestarts,Transient,FragmentPath \
            -- "${units[@]}"
        ;;
    plan)
        (( $# <= 3 )) || usage
        paths=()
        for name in python git node gh omp npm uv tmux binutils bubblewrap patchelf yosys; do
            paths+=("$runtime/$name/bin")
        done
        paths+=(/run/wrappers/bin "$HOME/.nix-profile/bin" /nix/profile/bin
                "$HOME/.local/state/nix/profile/bin" "/etc/profiles/per-user/$(id -un)/bin"
                /nix/var/nix/profiles/default/bin /run/current-system/sw/bin)
        worker_path=$(IFS=:; printf '%s' "${paths[*]}")
        case ${2:-} in
            frontier-review-feed|frontier-dependency|frontier-methods|frontier-boundaries|frontier-editor)
                (( $# == 3 )) || usage
                [[ $3 = /* && -d $3/collection ]] || usage
                data=$(cd -- "$3" && pwd -P)
                if [[ $2 == frontier-review-feed ]]; then
                    args=(frontier_review_feed.py watch --collection "$data/collection" --archive "$data")
                elif [[ $2 == frontier-editor ]]; then
                    args=(frontier_review_editor.py watch --archive "$data")
                else
                    lens=${2#frontier-}
                    args=(frontier_dependency_review.py watch --collection "$data/collection" \
                        --state "$data/$lens-review" --scope "$root/ops/frontier-$lens-scope.json")
                fi
                plan_worker "$2" "${args[@]}"
                exit 0
                ;;
        esac
        (( $# <= 2 )) || usage
        matched=0
        for spec in "${workers[@]}"; do
            read -r -a entry <<< "$spec"
            name=${entry[0]}
            [[ -z ${2:-} || $name == "$2" ]] || continue
            matched=1
            plan_worker "$name" "${entry[@]:1}"
        done
        (( matched )) || usage
        ;;
    *) usage ;;
esac
