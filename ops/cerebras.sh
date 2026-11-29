#!/usr/bin/env bash
# Opt-in only: do not source this into Main or export credentials to its workers.
set +x
set -euo pipefail

if [[ $# != 1 || ( $1 != catalog && $1 != chat ) ]]; then
    printf 'Usage: bash ops/cerebras.sh {catalog|chat}\n' >&2
    exit 2
fi

root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
state=${XDG_STATE_HOME:-$HOME/.local/state}/pnp
omp=$state/runtime/omp/bin/omp
key=$HOME/.pnp-credentials/cerebras.key
[[ -f $key && ! -L $key && -O $key && $(stat -c '%a' -- "$key") == 600 ]] || {
    printf 'Cerebras requires the private, owner-held mode 0600 credential.\n' >&2
    exit 1
}
CEREBRAS_API_KEY=$(< "$key")
[[ -n $CEREBRAS_API_KEY ]] || { printf 'Cerebras credential is empty.\n' >&2; exit 1; }
export CEREBRAS_API_KEY
unset BUN_BE_BUN
args=(--profile pnp-live --config "$root/ops/ec2-isolated.yml" --no-extensions)
case $1 in
    catalog)
        "$omp" "${args[@]}" models cerebras --json |
            jq -e '.models[] | select(.provider == "cerebras" and .id == "gpt-oss-120b")'
        ;;
    chat)
        exec "$omp" "${args[@]}" --model cerebras/gpt-oss-120b --no-session \
            --no-tools --no-skills --no-rules --no-context-files
        ;;
esac
