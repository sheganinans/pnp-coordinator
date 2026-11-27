#!/usr/bin/env bash
# Operator-only setup; never called by preparation, a proof lead, or the checker.
set -euo pipefail
umask 077
root=$(pwd -P)
[[ -f $root/brief.py && -d $root/.workdir/search-tools/pysat-1.9.dev25-r1 ]] || {
    printf 'Run from the coordinator root after provisioning the pinned SAT environment.\n' >&2
    exit 1
}
cache=$root/.workdir/search-tools/nix-21a67dc47014
nixpkgs=$(nix-instantiate --find-file nixpkgs)
[[ $(<"$nixpkgs/.version-suffix") == .9592.21a67dc47014 ]] || {
    printf 'Select Nixpkgs 21a67dc470149f337cecafbe965d8d252a390518 in NIX_PATH.\n' >&2
    exit 1
}
mkdir -p -- "$cache/roots"
exec 9>"$cache/provision.lock"
flock -n 9
[[ ! -e $cache/bin && ! -L $cache/bin ]] || {
    printf 'Already published: %s/bin; do not replace an environment in use.\n' "$cache" >&2
    exit 1
}

for package in z3 cvc5 nauty bliss drat-trim; do
    nix-build "$nixpkgs" --max-jobs 0 -A "$package" --out-link "$cache/roots/$package" >/dev/null
done
# Reuse the deployed Yosys/ABC output, with a separate GC root for saved replays.
yosys=$(command -v yosys || true)
if [[ -n $yosys ]]; then
    output=$(realpath -e "$yosys")
    if [[ $output == /nix/store/*-yosys-0.62/bin/yosys && -x ${output%/*}/yosys-abc ]]; then
        nix-store --realise --add-root "$cache/roots/yosys" --indirect "${output%/bin/yosys}" >/dev/null
    fi
fi
if [[ ! -L $cache/roots/yosys ]]; then
    nix-build "$nixpkgs" --max-jobs 0 -A yosys --out-link "$cache/roots/yosys" >/dev/null
fi

stage=$(mktemp -d "$cache/.provision.XXXXXXXX")
trap 'rm -r -- "$stage"' EXIT
mkdir -- "$stage/bin"
for item in z3:z3 cvc5:cvc5 nauty:labelg bliss:bliss drat-trim:drat-trim drat-trim:lrat-check yosys:yosys yosys:yosys-abc; do
    tool=${item#*:}
    target="$cache/roots/${item%:*}/bin/$tool"
    [[ -x $target ]]
    ln -s -- "$target" "$stage/bin/$tool"
done

cd -- "$stage"
unset LD_LIBRARY_PATH
bin=$stage/bin
# Exercise the real tools before making them visible in new briefs.
printf '%s\n' '(set-logic QF_BV)' '(declare-const x (_ BitVec 4))' \
    '(assert (= (bvadd x #x1) #x0))' '(check-sat)' '(assert (not (= x #xf)))' \
    '(check-sat)' > probe.smt2
for solver in z3 cvc5; do
    args=()
    [[ $solver != cvc5 ]] || args+=(--incremental)
    [[ $(timeout 10s "$bin/$solver" "${args[@]}" probe.smt2) == $'sat\nunsat' ]]
done
printf 'Bo\nBg\n' | timeout 10s "$bin/labelg" -q > canonical.g6
mapfile -t canonical < canonical.g6
[[ ${#canonical[@]} == 2 && ${canonical[0]} == "${canonical[1]}" ]]
printf 'p edge 3 2\ne 1 2\ne 2 3\n' > graph.dimacs
timeout 10s "$bin/bliss" -can graph.dimacs > bliss.log
grep -q 'Canonical labeling:' bliss.log

printf 'module witness(input a,b,c,d, output y); assign y = (a & b) | (c & d); endmodule\n' > witness.v
timeout 10s "$bin/yosys" -Q -T -p 'read_verilog witness.v; synth -top witness; write_json witness.json' > yosys.log
grep -q 'ABC RESULTS:' yosys.log
[[ -s witness.json ]]

printf 'p cnf 2 4\n1 2 0\n1 -2 0\n-1 2 0\n-1 -2 0\n' > contradiction.cnf
cadical=$root/.workdir/search-tools/pysat-1.9.dev25-r1/bin/cadical
rc=0
timeout 10s "$cadical" --no-binary contradiction.cnf contradiction.drat > sat.log || rc=$?
[[ $rc == 20 && -s contradiction.drat ]]
timeout 10s "$bin/drat-trim" contradiction.cnf contradiction.drat -L contradiction.lrat > drat.log
grep -Eq $'^\r?s VERIFIED$' drat.log
timeout 10s "$bin/lrat-check" contradiction.cnf contradiction.lrat > lrat.log
grep -q '^c VERIFIED' lrat.log

mv -T -- "$bin" "$cache/bin"
printf 'Verified and published %s/bin\n' "$cache"
