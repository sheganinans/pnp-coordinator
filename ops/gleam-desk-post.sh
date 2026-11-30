#!/usr/bin/env bash
# The trusted host launcher owns the ordinary slot and common desk flock.
set -euo pipefail
if [[ $# -lt 5 || $4 != -- || ( $3 != beat && $3 != release ) ]]; then
  printf '%s\n' 'usage: gleam-desk-post.sh WORK LOCK_FD beat|release -- NATIVE_COMMAND [ARGS...]' >&2
  exit 2
fi
root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
work=$1 lock_fd=$2 action=$3
shift 4
adapter=("${PNP_GLEAM_PYTHON:-python3}" -B "$root/gleam_desk_turn.py" --work "$work" --lock-fd "$lock_fd")
if ! serial=$("${adapter[@]}" reserve "$action"); then
  printf '%s\n' 'Gleam pacing refused before native command; nothing sent.' >&2
  exit 2
fi
if timeout -k 1s -- 10s "$@"; then
  result=0
else
  result=$?
fi
# `complete` is a conservative clock observation, even on error or timeout.
# It is not a receipt and cannot settle or replay a native request.
if ! "${adapter[@]}" complete "$serial"; then
  printf '%s\n' 'Gleam pacing write after child exit failed; inspect native state, do not retry the POST.' >&2
  exit 125
fi
exit "$result"
