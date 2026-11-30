#!/usr/bin/env bash
# Trusted owner adapter. Input assignment contains posted proof fields only.
set -euo pipefail
[[ $# == 7 ]] || exit 2
mode=$1 tree=$2 pin=$3 gap=$4 candidate=$5 assignment=$6 out=$7
[[ $pin =~ ^[0-9a-f]{40}$ && $gap =~ ^L-[a-z0-9]+(-[a-z0-9]+)+$ ]] || exit 2
file=lean/PEqualNP/Outside/${gap//-/_}.lean
[[ $candidate == "$tree/$file" && -f $candidate && ! -L $candidate ]] || exit 2
[[ $assignment == /* && -f $assignment && ! -L $assignment ]] || exit 2
[[ $(git -C "$tree" rev-parse --verify 'HEAD^{commit}') == "$pin" ]] || exit 2
guard=$tree/.github/scripts/outside-guard.mjs
[[ -f $guard && ! -L $guard ]] || exit 2
[[ $out == /* && -d $out && ! -L $out ]] || exit 2
case $mode in
  gap)     args=(gap "$assignment" "$gap" "$file" "$out" check) ;;
  imports) args=(imports "$candidate" "$out/imports.json" "$file" check) ;;
  closure) args=(closure "$tree" "$out/imports.json" "$file" "$out" check) ;;
  *) exit 2 ;;
esac
verdict=$(node "$guard" "${args[@]}")
[[ ${verdict##*$'\n'} == "GUARD OK: $mode" ]]
