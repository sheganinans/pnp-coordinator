#!/usr/bin/env bash
# Install the pinned SDK without starting a session, or run the one live owner.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
work=$root/.workdir
state=${XDG_STATE_HOME:-$HOME/.local/state}/pnp
export PATH="$state/runtime/python/bin:$state/runtime/git/bin:$state/runtime/node/bin:$state/runtime/gh/bin:$PATH"
engine=$state/runtime/omp/lib/omp/omp
runtime=$work/native-runtime
pin=a7135b8f31826c878734388b648f52bed8da436e

if [[ ${1:-} == run-local || ${1:-} == check-local ]]; then
    omp=$(realpath -e "$(command -v omp)") || exit 1
    engine=${omp%/bin/omp}/lib/omp/omp
fi

fail() { printf 'pnp native main: %s\n' "$*" >&2; exit 1; }
engine=$(realpath -e "$engine") || fail 'pinned Omp engine is not installed'
[[ $engine == /nix/store/*/lib/omp/omp && -x $engine ]] || fail 'expected the pinned Nix Omp engine'
[[ $(BUN_BE_BUN=1 "$engine" --version) == 1.4.5 ]] || fail 'expected the Omp 19.1.0 Bun engine version 1.4.5'
python=$(realpath -e "$(command -v python3)")

case ${1:-} in
    prepare)
        [[ $# == 1 || ( $# == 2 && $2 == native-runtime.candidate ) ]] ||
            fail 'expected prepare [native-runtime.candidate]'
        runtime=$work/${2:-native-runtime}
        install -d -m 700 -- "$work"
        exec 9>"$work/native-runtime.lock"
        flock -n 9 || fail 'another SDK installer owns the runtime'
        [[ ! -e $runtime && ! -L $runtime ]] || fail 'SDK runtime exists; do not replace an in-use runtime'
        stage=$(mktemp -d "$work/native-runtime.XXXXXXXX")
        trap 'rm -rf -- "$stage"' EXIT
        install -m 600 -- "$root/ops/native-runtime"/{package.json,bun.lock} "$stage/"
        (
            cd -- "$stage"
            BUN_BE_BUN=1 BUN_INSTALL_CACHE_DIR="$stage/cache" "$engine" install --frozen-lockfile --ignore-scripts
        )
        # The published SDK omits its sibling browser-relay source. Use the
        # genuine files from the exact release commit, not a replacement module.
        seed=$stage/upstream
        git init --bare --quiet --template= "$seed"
        git -C "$seed" fetch --quiet --depth=1 --no-tags https://github.com/can1357/oh-my-pi.git "$pin"
        [[ $(git -C "$seed" rev-parse FETCH_HEAD) == "$pin" ]] || fail 'upstream SDK source pin differs'
        relay=$stage/node_modules/@oh-my-pi/browser-relay
        mkdir -- "$relay"
        git -C "$seed" archive "$pin:packages/browser-relay" | tar -x -C "$relay"
        ln -s pi-coding-agent "$stage/node_modules/@oh-my-pi/coding-agent"
        [[ -f $relay/extension/messages.ts && -f $stage/node_modules/@oh-my-pi/coding-agent/src/tools/browser/relay/protocol.ts ]] ||
            fail 'pinned SDK sibling source is incomplete'
        patch --batch --forward --fuzz=0 -p1 -d "$stage/node_modules/@oh-my-pi/pi-coding-agent" \
            < "$root/ops/native-runtime/host-task-model-pin.patch"
        # The source frontend must not ask the matching compiled daemon to
        # upgrade merely because the package was installed more recently.
        shopt -s nullglob
        touch -d @0 -- "$stage/node_modules/@oh-my-pi/pi-coding-agent/src/cli.ts" \
            "$stage/node_modules/@oh-my-pi/pi-natives"/{src,dist,}/*.node
        shopt -u nullglob
        (
            cd -- "$stage"
            BUN_BE_BUN=1 "$engine" -e '
                await import("@oh-my-pi/pi-coding-agent/main");
                const { TaskTool } = await import("@oh-my-pi/pi-coding-agent/task");
                if (typeof TaskTool.prototype.executePinned !== "function") process.exit(1);
            '
        )
        rm -rf -- "$seed" "$stage/cache"
        ln -s -- "${stage##*/}" "$runtime"
        trap - EXIT
        printf 'Pinned native main SDK prepared: %s\n' "$runtime"
        ;;
    run|run-local|check-local)
        [[ $# == 2 ]] || fail 'expected the exact saved Main session file'
        [[ -f $work/authority.json && ! -L $work/authority.json ]] || fail 'no live desk authority; do not start the live owner'
        [[ -d $runtime/node_modules/@oh-my-pi/pi-coding-agent ]] || fail 'prepare the pinned SDK first'
        profile=
        sessions=
        if [[ $1 == run ]]; then
            profile=pnp-live
            sessions=$(realpath -e "$state/sessions-live") || fail 'live session directory not installed'
        fi
        session=$(realpath -e "$2") || fail 'saved Main session is missing'
        [[ $session == *.jsonl && -f $session && -O $session && ! -L $2 ]] ||
            fail 'expected an owner-held saved Main JSONL'
        cd -- "$root"
        args=("$engine" run "$root/ops/native-main.ts" "$root" "$runtime" "$python" "$session" "$1" "$sessions")
        if [[ $1 == check-local ]]; then
            exec env OMP_PROFILE= BUN_BE_BUN=1 "${args[@]}"
        fi
        exec flock --nonblock --close "$work/native-dispatch.owner.lock" \
            env "OMP_PROFILE=$profile" BUN_BE_BUN=1 "${args[@]}"
        ;;
    *) fail 'expected prepare [native-runtime.candidate], run SESSION_FILE, run-local SESSION_FILE, or check-local SESSION_FILE' ;;
esac
