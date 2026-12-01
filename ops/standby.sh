#!/usr/bin/env bash
# Standby only. Production desk and publication authority must not exist here.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
state=${PNP_STANDBY_STATE:?set the explicit private standby state directory}
runtime=${PNP_STANDBY_RUNTIME:?set the trusted pinned host runtime directory}
export PATH="$runtime/git/bin:/run/current-system/sw/bin"
tmux=$runtime/tmux/bin/tmux
omp=$(realpath -e -- "$runtime/omp/bin/omp")
bwrap=$(realpath -e -- "$runtime/bubblewrap/bin/bwrap")
system=$(realpath -e -- /run/current-system/sw)
session=pnp-main
socket=${2:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/pnp-standby/tmux}

fail() { printf 'pnp standby: %s\n' "$*" >&2; exit 1; }
no_authority() {
    [[ ! -e $root/.workdir && ! -L $root/.workdir ]] ||
        fail 'refusing to start from a checkout with local workflow state'
    [[ $state == /* && -d $state && $(realpath -e -- "$state") == "$state" &&
       $(stat -c '%u:%a' -- "$state") == "$(id -u):700" ]] ||
        fail 'expected a canonical owner-only standby state directory'
    [[ $state != "$root" && $state != "$root/"* && $root != "$state/"* ]] ||
        fail 'standby state and code must be separate'
    [[ -f $state/revision && ! -L $state/revision ]] ||
        fail 'expected the standby revision pin'
    IFS= read -r revision < "$state/revision"
    [[ $revision =~ ^[a-f0-9]{40}$ && $(git -C "$root" rev-parse HEAD) == "$revision" ]] ||
        fail 'standby checkout does not match its exact revision pin'
    [[ -z $(git -C "$root" status --porcelain --untracked-files=all --ignored=matching) ]] ||
        fail 'standby checkout must contain only pinned code'
}

case ${1:-status} in
    start)
        no_authority
        mkdir -p -- "$state/home" "$state/sessions"
        [[ -x $tmux && -x $omp ]] || fail 'missing pinned Omp or tmux'
        printf -v launch 'exec env PNP_STANDBY_STATE=%q PNP_STANDBY_RUNTIME=%q %q %q run' \
            "$state" "$runtime" /run/current-system/sw/bin/bash "$root/ops/standby.sh"
        install -d -m 700 -- "${socket%/*}"
        "$tmux" -f /dev/null -S "$socket" new-session -d -s "$session" -c "$root"
        trap '"$tmux" -S "$socket" kill-server' ERR
        "$tmux" -S "$socket" set-option -w -t "$session":0 remain-on-exit on
        "$tmux" -S "$socket" respawn-pane -k -t "$session":0.0 -c "$root" "$launch"
        "$tmux" -S "$socket" display-message -p -t "$session" '#{pid}' > "${socket%/*}/server.pid"
        ;;
    run)
        no_authority
        cd -- "$root"
        args=(--profile pnp-standby --config /workspace/ops/ec2-isolated.yml
              --config /workspace/ops/ec2-standby.yml
              --no-extensions --no-skills --no-tools --no-lsp --offline
              --model openai-codex/gpt-6.2-sol --service-tier ultrafast --thinking high
              --session-dir /standby/sessions)
        if [[ -f $state/resume-session ]]; then
            IFS= read -r name < "$state/resume-session"
            [[ $name != */* && $name == *.jsonl && -f $state/sessions/$name && ! -L $state/sessions/$name ]] ||
                fail 'saved session is missing or has moved; reconcile before starting a new session'
            args+=(--resume "/standby/sessions/$name")
        else
            shopt -s nullglob
            saved=("$state/sessions/"*.jsonl)
            ((${#saved[@]} == 0)) || fail 'saved history exists; select an exact session with pin-session'
        fi
        [[ $omp == /nix/store/* && $system == /nix/store/* && $bwrap == /nix/store/* ]] ||
            fail 'standby binaries must resolve to pinned Nix paths'
        exec "$bwrap" --unshare-all --unshare-user --disable-userns --die-with-parent --clearenv \
            --ro-bind /nix/store /nix/store --dev /dev --proc /proc --tmpfs /tmp \
            --ro-bind "$root" /workspace --bind "$state" /standby \
            --symlink "$system" /system --symlink /system/bin/bash /bin/sh \
            --symlink /system/bin/env /usr/bin/env --chdir /workspace \
            --setenv PATH /system/bin --setenv HOME /standby/home \
            --setenv XDG_CONFIG_HOME /standby/config --setenv XDG_STATE_HOME /standby/state \
            --setenv XDG_CACHE_HOME /standby/cache --setenv TERM xterm-256color \
            --setenv GIT_CONFIG_GLOBAL /dev/null --setenv GIT_ALLOW_PROTOCOL '' \
            --remount-ro / -- "$omp" "${args[@]}"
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
        printf 'Coordinator: sealed standby (no network, tools, or authority)\nRevision: %s\n' "$revision"
        if ! pane=$("$tmux" -S "$socket" list-panes -t "$session" \
                -F 'Omp terminal: #{session_name} pane_pid=#{pane_pid} pane_dead=#{pane_dead}'); then
            pane='Omp terminal: unavailable'
        fi
        printf '%s\n' "$pane"
        [[ $pane == *'pane_dead=0' ]]
        ;;
    *) fail 'expected start, run, pin-session, stop, or status' ;;
esac
