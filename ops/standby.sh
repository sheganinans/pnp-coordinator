#!/usr/bin/env bash
# Standby only. Production desk and publication authority must not exist here.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
state=${XDG_STATE_HOME:-$HOME/.local/state}/pnp
export PATH="$state/runtime/python/bin:$state/runtime/git/bin:$PATH"
tmux=$state/runtime/tmux/bin/tmux
omp=$state/runtime/omp/bin/omp
session=pnp-main
socket=${2:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/pnp-standby/tmux}

fail() { printf 'pnp standby: %s\n' "$*" >&2; exit 1; }
no_authority() {
    [[ ! -e $root/.workdir/authority.json && ! -L $root/.workdir/authority.json ]] ||
        fail 'refusing to start: production authority is present'
}

case ${1:-status} in
    start)
        no_authority
        mkdir -p -- "$state/sessions"
        [[ -x $tmux && -x $omp ]] || fail 'missing pinned Omp or tmux'
        printf -v launch 'exec %q %q run' /run/current-system/sw/bin/bash "$root/ops/standby.sh"
        "$tmux" -f /dev/null -S "$socket" new-session -d -s "$session" -c "$root"
        trap '"$tmux" -S "$socket" kill-server' ERR
        "$tmux" -S "$socket" set-option -w -t "$session":0 remain-on-exit on
        "$tmux" -S "$socket" respawn-pane -k -t "$session":0.0 -c "$root" "$launch"
        "$tmux" -S "$socket" display-message -p -t "$session" '#{pid}' > "${socket%/*}/server.pid"
        ;;
    run)
        no_authority
        cd -- "$root"
        args=(--profile pnp-standby --config "$root/ops/ec2-isolated.yml" --no-extensions
              --session-dir "$state/sessions")
        if [[ -f $state/resume-session ]]; then
            IFS= read -r name < "$state/resume-session"
            [[ $name != */* && $name == *.jsonl && -f $state/sessions/$name && ! -L $state/sessions/$name ]] ||
                fail 'saved session is missing or has moved; reconcile before starting a new session'
            args+=(--resume "$state/sessions/$name")
        else
            shopt -s nullglob
            saved=("$state/sessions/"*.jsonl)
            ((${#saved[@]} == 0)) || fail 'saved history exists; select an exact session with pin-session'
        fi
        exec "$omp" "${args[@]}"
        ;;
    pin-session)
        no_authority
        name=${2:-}
        [[ $name != */* && $name == *.jsonl && -s $state/sessions/$name && ! -L $state/sessions/$name ]] ||
            fail 'supply one saved session filename from the standby sessions directory'
        [[ ! -e $state/resume-session ]] || fail 'a session is already pinned; reconcile it before changing the pin'
        (set -o noclobber; printf '%s\n' "$name" > "$state/resume-session")
        ;;
    stop)
        "$tmux" -S "$socket" kill-server
        ;;
    status)
        no_authority
        cd -- "$root"
        printf 'Coordinator: standby\n'
        [[ ! -f $state/revision ]] || { printf 'Revision: '; cat "$state/revision"; }
        if ! pane=$("$tmux" -S "$socket" list-panes -t "$session" \
                -F 'Omp terminal: #{session_name} pane_pid=#{pane_pid} pane_dead=#{pane_dead}'); then
            pane='Omp terminal: unavailable'
        fi
        printf '%s\n' "$pane"
        python3 desk.py status
        [[ $pane == *'pane_dead=0' ]]
        ;;
    *) fail 'expected start, run, pin-session, stop, or status' ;;
esac
