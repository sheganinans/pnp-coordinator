#!/bin/sh
# The isolated Worker has no Git checkout. Use the sealed prelude and pinned Lean.
set -eu
[ "$#" -eq 2 ] && [ "$1" = build ] || { echo 'usage: proof.sh build MODULE' >&2; exit 2; }
case ${PNP_TREE:-} in
    /run/.workdir/runs/L-calibration-*/tree) ;;
    *) echo 'expected exact offline proof tree' >&2; exit 2 ;;
esac
case $2 in
    PEqualNP.Outside.L_calibration_*) ;;
    *) echo 'expected the module named in the offline brief' >&2; exit 2 ;;
esac
name=${2##*.}
case $name in *[!a-zA-Z0-9_]*) exit 2;; esac
scratch=${PNP_TREE%/tree}/scratch
exec lean "$scratch/$name.lean"
