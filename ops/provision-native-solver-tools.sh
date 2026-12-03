#!/usr/bin/env bash
# Operator-only setup; never called by preparation, a proof lead, or the checker.
set -euo pipefail
umask 077
export PATH=/run/current-system/sw/bin:/nix/var/nix/profiles/default/bin:/usr/bin:/bin

fail() { printf 'provision-native-solver-tools: %s\n' "$*" >&2; exit 1; }

wrapper=/nix/store/hbsz2ngi9ixbhd9na1xagh2yc8qnmj7y-gcc-wrapper-15.2.0
wrapper_hash=sha256:01v8lyxlni6yxfibp886s8883c30190f16j9xyfqlm3xap7y5gpz
[[ $# == 1 && $1 == "$wrapper" ]] || fail "Pass the pinned store output: $wrapper"
root=$(pwd -P)
source=$root/ops/native-circuit-replay.cpp
[[ -f $root/brief.py && -f $source ]] || fail 'Run from the coordinator root with the replay source.'
search=$root/.workdir/search-tools
base=$search/nix-21a67dc47014
cache=$search/nix-21a67dc47014-native-v1
[[ -d $base/bin && -x $base/bin ]] || fail "Missing published base tools: $base/bin"
mkdir -p -- "$cache/roots"
exec 9>"$cache/provision.lock"
flock -n 9 || fail "Provisioning is already in progress: $cache"
[[ ! -e $cache/bin && ! -L $cache/bin ]] || fail "Already published; do not replace $cache/bin"

nixpkgs=$(nix-instantiate --find-file nixpkgs)
[[ -r $nixpkgs/.version-suffix && $(<"$nixpkgs/.version-suffix") == .9592.21a67dc47014 ]] ||
    fail 'Select Nixpkgs 21a67dc470149f337cecafbe965d8d252a390518 in NIX_PATH.'
[[ $(realpath -e -- "$wrapper") == "$wrapper" && -d $wrapper/nix-support &&
    -x $wrapper/bin/cc && -x $wrapper/bin/c++ ]] || fail "Missing complete GCC wrapper: $wrapper"
[[ $(nix-store --query --hash "$wrapper") == "$wrapper_hash" ]] || fail "GCC wrapper hash does not match: $wrapper"

stage=$(mktemp -d "$cache/.provision.XXXXXXXX")
gcc_root=$cache/roots/gcc-wrapper
new_root=0
cleanup() {
    if [[ $new_root == 1 && ! -e $cache/bin && ! -L $cache/bin ]]; then
        rm -f -- "$gcc_root"
    fi
    rm -rf -- "$stage"
}
trap cleanup EXIT
bin=$stage/bin
mkdir -- "$bin"

for item in z3:z3 cvc5:cvc5 nauty:labelg bliss:bliss drat-trim:drat-trim drat-trim:lrat-check yosys:yosys yosys:yosys-abc; do
    tool=${item#*:}
    old=$base/bin/$tool
    package=$(realpath -e -- "$base/roots/${item%:*}") || fail "Missing base package for $tool"
    target=$package/bin/$tool
    [[ $package =~ ^/nix/store/[a-z0-9]{32}-[^/]+$ && -L $old && -f $old && -x $old &&
        $(realpath -e -- "$old") == "$(realpath -e -- "$target")" ]] || fail "Unqualified base tool: $old"
    ln -s -- "$target" "$bin/$tool"
done
# Keep the old entrypoint as the sole authority, including later install or withdrawal.
ln -s -- ../../nix-21a67dc47014/bin/solver-python "$bin/solver-python"

if [[ -e $gcc_root || -L $gcc_root ]]; then
    [[ -L $gcc_root && $(readlink -- "$gcc_root") == "$wrapper" ]] || fail "Unexpected GCC root: $gcc_root"
else
    new_root=1
fi
# Register at its stable path, not under the directory that will be renamed.
nix-store --realise --add-root "$gcc_root" --indirect --option substitute false --max-jobs 0 "$wrapper" >/dev/null
[[ $(readlink -- "$gcc_root") == "$wrapper" ]] || fail "GCC root not installed: $gcc_root"
ln -s -- "$wrapper/bin/cc" "$bin/cc"
ln -s -- "$wrapper/bin/c++" "$bin/c++"

cd -- "$stage"
qualified() {
    env -i PATH="$bin:/run/current-system/sw/bin:/usr/bin:/bin" LC_ALL=C HOME="$stage" TMPDIR="$stage" \
        timeout 30s "$@"
}
cat > probe.c <<'C'
#include <stdio.h>
int main(void) { puts("c-ok"); return 0; }
C
cat > probe.cpp <<'CPP'
#include <iostream>
#include <vector>
int main() { std::cout << std::vector<int>{2, 3}.at(1) << '\n'; }
CPP
qualified cc -std=c17 probe.c -o probe-c
qualified c++ -std=c++20 probe.cpp -o probe-cxx
result=$(qualified ./probe-c)
[[ $result == c-ok ]] || fail "C link probe returned: $result"
result=$(qualified ./probe-cxx)
[[ $result == 3 ]] || fail "C++ link probe returned: $result"
qualified c++ -std=c++20 -O2 -Wall -Wextra "$source" -o "$bin/circuit-replay"
cat > probe.bench <<'BENCH'
INPUT(a)
INPUT(b)
OUTPUT(y)
y = AND(a,b)
BENCH
result=$(qualified circuit-replay monotone 8 probe.bench)
[[ $result == 'rows=4 gates=1 not=0 truth=8' ]] || fail "Replay probe returned: $result"

mv -T --no-clobber -- "$bin" "$cache/bin"
[[ ! -e $bin ]] || fail "Already published; did not replace $cache/bin"
printf 'Verified and published %s/bin\n' "$cache"
