#!/usr/bin/env bash
# Inventory, printed recovery recipes, and explicitly gated cold-boot recovery.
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
    'frontier frontier_collector.py watch --export-live-advisory'
    'desk-observe desk_observer.py watch-desk'
    'board-observe desk_observer.py watch-board'
)

usage() {
    printf 'Usage: bash ops/ec2-workers.sh status | plan [WORKER] | plan-restore [solid|warmup]\n' >&2
    printf '       bash ops/ec2-workers.sh boot-{plan,verify,stage,install} SESSION --mount TARGET=UUID [--mount ...] --prune-storage TARGET=UUID\n' >&2
    printf '       bash ops/ec2-workers.sh boot-{activate,deactivate} --boot-id APPROVED_BOOT_ID\n' >&2
    printf '       bash ops/ec2-workers.sh boot-rollback | boot-checkers\n' >&2
    printf ' %s' "${units[@]%.service}" >&2
    printf '\nUse the worker suffix (e.g. desk) with plan. Both plans only print commands.\n' >&2
    exit 2
}

set_worker_path() {
    local name
    local -a paths=()
    for name in python git node gh omp npm uv tmux binutils bubblewrap patchelf yosys; do
        paths+=("$runtime/$name/bin")
    done
    paths+=(/run/wrappers/bin "$HOME/.nix-profile/bin" /nix/profile/bin
            "$HOME/.local/state/nix/profile/bin" "/etc/profiles/per-user/$(id -un)/bin"
            /nix/var/nix/profiles/default/bin /run/current-system/sw/bin)
    worker_path=$(IFS=:; printf '%s' "${paths[*]}")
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
    boot-plan|boot-verify|boot-stage|boot-install|boot-activate|boot-deactivate|boot-rollback|boot-checkers)
        set_worker_path
        python=$runtime/python/bin/python3
        [[ -x $python ]] || python=python3
        exec env "PNP_BOOT_WORKER_PATH=$worker_path" "$python" -B "$root/ec2_boot.py" "$@"
        ;;
    plan|plan-restore)
        (( $# <= 2 )) || usage
        restore_level=
        if [[ $1 == plan-restore ]]; then
            restore_level=${2-solid}
            case $restore_level in solid|warmup) ;; *) usage ;; esac
        fi
        set_worker_path
        worker_env=(OMP_PROFILE=pnp-live "PATH=$worker_path")
        preflight=0
        if [[ -n $restore_level || ${2:-} == lifecycle ]]; then
            preflight=1
            # The preflight and systemd service must check the same executable,
            # regardless of the shell or user manager that receives the recipe.
            worker_env+=("PNP_BWRAP=${PNP_BWRAP-$root/.workdir/lifecycle-bwrap/bin/bwrap}")
            for name in XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME XDG_RUNTIME_DIR; do
                [[ ! -v $name ]] || worker_env+=("$name=${!name}")
            done
            printf '(\nset -e\n'
            printf 'cd -- %q\n' "$root"
            printf '%q ' env "${worker_env[@]}" "$runtime/python/bin/python3" -u lifecycle_runner.py check-runtime
            printf '\n'
        fi
        if [[ -n $restore_level ]]; then
            printf '%q ' env "${worker_env[@]}" "$runtime/python/bin/python3" -u lifecycle_runner.py warm-object-cache
            printf '\n'
            printf '%q ' env "${worker_env[@]}" "$runtime/python/bin/python3" -u desk.py disarm
            printf '\n'
        fi
        unit_env=()
        for item in "${worker_env[@]}"; do
            unit_env+=("--setenv=$item")
        done
        matched=0
        for spec in "${workers[@]}"; do
            read -r -a entry <<< "$spec"
            name=${entry[0]}
            if [[ -n $restore_level ]]; then
                case $name in
                    desk) entry+=(--ordinary-only --level "$restore_level") ;;
                    dispatch|lifecycle) ;;
                    *) continue ;;
                esac
            else
                [[ -z ${2:-} || $name == "$2" ]] || continue
            fi
            matched=1
            selected_env=()
            if [[ $name == dispatch && -v PNP_PYSAT_PYTHON ]]; then
                selected_env+=("--setenv=PNP_PYSAT_PYTHON=$PNP_PYSAT_PYTHON")
            fi
            if [[ ( $name == dispatch || $name == lifecycle ) && -v PNP_NATIVE_PUBLICATIONS_INDEX ]]; then
                selected_env+=("--setenv=PNP_NATIVE_PUBLICATIONS_INDEX=$PNP_NATIVE_PUBLICATIONS_INDEX")
            fi
            printf '%q ' systemd-run --user "--unit=pnp-ec2-$name.service" "--working-directory=$root" \
                --property=Type=exec --property=Restart=on-failure --property=RestartSec=5s \
                --property=TimeoutStopSec=90s --property=KillMode=control-group \
                "${unit_env[@]}" "${selected_env[@]}" \
                "$runtime/python/bin/python3" -u "${entry[@]:1}"
            printf '\n'
        done
        if (( preflight )); then
            printf ')\n'
        fi
        (( matched )) || usage
        ;;
    *) usage ;;
esac
