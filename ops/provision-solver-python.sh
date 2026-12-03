#!/usr/bin/env bash
# Run outside grant preparation and verification. Publish only after the worker smoke passes.
set -euo pipefail
umask 077
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
search=$(realpath -e -- "${1:?pass the existing search-tools directory}")
[[ $# == 1 ]]
base=${XDG_STATE_HOME:-$HOME/.local/state}/pnp/runtime
python=$base/python/bin/python3
uv=$base/uv/bin/uv
patchelf=$base/patchelf/bin/patchelf
lib=$(realpath -e "$base/libstdcxx/lib")
tools=$search/nix-21a67dc47014/bin
entry=$tools/solver-python
[[ -d $tools && -f $lib/libstdc++.so.6 && -f $lib/libgcc_s.so.1 ]]
[[ $($python -I -B -c 'import platform,sys; print(platform.system(),platform.machine(),*sys.version_info[:2])') == 'Linux x86_64 3 12' ]]
# Resolve zlib from the pinned interpreter closure, not the caller's loader environment.
mapfile -t zlibs < <(nix-store -qR "$(realpath -e "$base/python")" | while IFS= read -r closure; do
    [[ ! -f $closure/lib/libz.so.1 ]] || printf '%s\n' "$closure/lib"
done)
[[ ${#zlibs[@]} == 1 ]]
zlib=${zlibs[0]}
command -v "${CC:-cc}" >/dev/null
exec 9>"$search/solver-python.lock"
flock -n 9
[[ ! -e $entry && ! -L $entry ]] || { echo "Already published: $entry" >&2; exit 1; }

stage=$(mktemp -d "$search/solver-python-cp312.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
envdir=$stage/venv
export UV_CACHE_DIR="$stage/.uv-cache" UV_CONCURRENT_DOWNLOADS=2 UV_CONCURRENT_INSTALLS=1
unset PYTHONHOME PYTHONPATH LD_LIBRARY_PATH
"$uv" --no-config venv --no-python-downloads --python "$python" "$envdir"
"$uv" --no-config pip sync --index-url https://pypi.org/simple --python "$envdir/bin/python" \
    --require-hashes --link-mode copy --only-binary :all: --no-binary pycosat \
    --build-constraints "$here/solver-python-build.lock" "$here/solver-python.lock"

# NixOS does not have a global libstdc++/libgcc search path. Preserve wheel-local RPATHs.
while IFS= read -r -d '' extension; do
    needed=$("$patchelf" --print-needed "$extension")
    if grep -xEq 'libstdc\+\+\.so\.6|libgcc_s\.so\.1|libz\.so\.1' <<< "$needed"; then
        old=$("$patchelf" --print-rpath "$extension")
        "$patchelf" --set-rpath "${old:+$old:}$lib:$zlib" "$extension"
    fi
done < <(find "$envdir/lib" -type f \( -name '*.so' -o -name '*.so.*' \) -print0)

install -m 0600 -- "$here/solver-python.lock" "$envdir/requirements.lock"
cat > "$envdir/bin/solver-python" <<'SH'
#!/run/current-system/sw/bin/bash
set -euo pipefail
bin=$(/run/current-system/sw/bin/readlink -f -- "$0")
unset PYTHONHOME PYTHONPATH LD_LIBRARY_PATH
export PYTHONNOUSERSITE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
exec "${bin%/*}/python" -B "$@"
SH
chmod 0700 "$envdir/bin/solver-python"
"$uv" --no-config pip check --python "$envdir/bin/python"
timeout 30s "$envdir/bin/solver-python" "$here/smoke-solver-python.py"
rm -rf -- "$UV_CACHE_DIR"
ln -s -- "$envdir/bin/solver-python" "$entry"
trap - EXIT
printf 'Verified and published %s -> %s\n' "$entry" "$envdir"
