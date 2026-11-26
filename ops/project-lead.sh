#!/usr/bin/env bash
# Runs under the dedicated EC2 pnp-lead account, never the desk owner.
set -euo pipefail
umask 077
[[ $(id -un) == pnp-lead ]]
state=$HOME
bundle=/usr/local/lib/pnp-coordination
socket=/run/pnp-project-lead/tmux
export TERM=xterm-256color
export PI_AUTO_QA=0
export PATH="$bundle/runtime/python/bin:$bundle/runtime/git/bin:$PATH"
tmux=$bundle/runtime/tmux/bin/tmux
omp=$bundle/runtime/omp/bin/omp
cd -- "$state/workspace"
case ${1:-} in
    start)
        "$bundle/runtime/python/bin/python3" - <<'PY'
import json
import os
import time
from urllib.request import Request, urlopen

request = Request('http://127.0.0.1:14626/v1/models', headers={
    'Authorization': 'Bearer ' + os.environ['PNP_LEAD_GATEWAY_TOKEN'],
})
deadline = time.monotonic() + 15
while True:
    try:
        with urlopen(request, timeout=2) as response:
            ids = {model['id'] for model in json.load(response)['data']}
        if any(model.rsplit('/', 1)[-1] == 'gpt-6.2-sol' for model in ids):
            break
    except OSError:
        pass
    if time.monotonic() >= deadline:
        raise SystemExit('Lead model is not available at the scoped local gateway')
    time.sleep(1)
PY
        "$tmux" -f /dev/null -S "$socket" new-session -d -s pnp-project-lead -c "$PWD" \
            "$bundle/project-lead.sh run" \; set-option -w remain-on-exit on
        ;;
    run)
        args=(--profile pnp-project-lead --config "$bundle/ec2-isolated.yml" --config "$bundle/project-lead.yml"
              --no-extensions
              --no-skills --no-rules --no-context-files --append-system-prompt "$bundle/project-lead.md"
              --session-dir "$state/sessions" --model openai-codex/gpt-6.2-sol --thinking high)
        if [[ -f $state/resume-session ]]; then
            IFS= read -r name < "$state/resume-session"
            [[ $name != */* && $name == *.jsonl && -s $state/sessions/$name && ! -L $state/sessions/$name ]]
            args+=(--resume "$state/sessions/$name")
        else
            shopt -s nullglob
            saved=("$state/sessions/"*.jsonl)
            ((${#saved[@]} == 0)) || { echo 'Pin the exact saved Lead session before restarting.' >&2; exit 1; }
        fi
        if [[ -f /var/lib/pnp-coordination/mailbox/lead/lead-handoff-v1.json ]]; then
            args+=('Project Lead process restarted. Reconcile your work.md and actual jobs, review pending Lead mailbox items, and arm exactly one async Lead mailbox wait. Do not replay any action already recorded.')
        else
            args+=('Operator-authorized initial Project Lead handoff. Follow your injected guidance and save the scope in your own work.md. Send lead-handoff-v1 (handoff; ref project-lead.md) confirming you own research priorities, reusable methods and escalations; Proof Ops solely owns live desk, checker, leases and publication. Ask Proof Ops to confirm the split without pausing live work. Arm the async Lead mailbox wait before other work. Do not launch research until the initial role confirmation is reviewed.')
        fi
        exec "$omp" "${args[@]}"
        ;;
    *) exit 2 ;;
esac
