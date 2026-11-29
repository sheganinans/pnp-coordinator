# Source in Proof Ops Main's Omp bash tool; proc:// is resolved by that shell.
desk_alert_emit() {
    local job=$1 message=$2 status
    if [[ $job != - ]]; then
        status=$(cat "proc://$job" 2>/dev/null | head -n 1) || return 0
        [[ $status == "$job [task] — running"* ]] || return 0
    fi
    printf 'desk alert %s\n' "$message"
}

desk_alert_follow() {
    local cursor=$1 pattern job message
    pattern=$(python3 -B ops_alerts.py journal-pattern) || return
    journalctl --user -b --unit=pnp-ec2-desk.service --no-tail --after-cursor="$cursor" \
        --follow --no-pager --output=json --grep="$pattern" |
        python3 -B -u ops_alerts.py desk-stream |
        while IFS=$'\t' read -r job message; do
            desk_alert_emit "$job" "$message"
        done
}
