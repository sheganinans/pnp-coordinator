"""Plan or import this coordinator's pinned, offline Lean runtime (Linux/NixOS)."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib


WORK = Path(__file__).resolve().parent / '.workdir'
STORE = Path('/nix/store')
GIB = 1024 ** 3
PINS = ('lean-toolchain', 'lake-manifest.json')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(repo, *args):
    # Reading a donor's partial clone must neither lazy-fetch nor refresh its index.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null',
               GIT_ALLOW_PROTOCOL='', GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1')
    return subprocess.check_output(['git', '-c', 'core.fsmonitor=false', '-c',
                                   'core.hooksPath=/dev/null', '-C', repo, *args], env=env)


def direct(path):
    require(path.resolve(strict=True) == path, f'unexpected redirected path: {path}')
    return path


def package_check(packages, specs):
    require({p.name for p in packages.iterdir()} == set(specs), 'package directories differ from the manifest')
    for name, spec in specs.items():
        pkg = direct(packages / name)
        db = direct(pkg / '.git')
        require(db.is_dir(), f'not a standalone Git directory: {db}')
        for path in ('commondir', 'gitdir', 'worktrees', 'modules', 'objects/info/alternates',
                     'objects/info/http-alternates', 'index.lock'):
            require(not os.path.lexists(db / path), f'unsupported external or live Git metadata: {db / path}')
        require(not os.path.lexists(pkg / '.gitmodules'), f'unsupported submodules: {pkg}')
        # These are Lake's ordinary Git clones. In particular reject includes,
        # worktree redirects, external filters, alternates, and local-path remotes.
        keys = git(pkg, 'config', '--local', '--no-includes', '--name-only', '--list').decode().splitlines()
        allowed = {'core.repositoryformatversion', 'core.filemode', 'core.bare', 'core.logallrefupdates',
                   'remote.origin.url', 'remote.origin.fetch', 'remote.origin.promisor',
                   'remote.origin.partialclonefilter'}
        require(set(keys) <= allowed, f'unsupported local Git config at {pkg}: {set(keys) - allowed}')
        require(git(pkg, 'config', '--local', '--get-all', 'remote.origin.url').decode().splitlines() == [spec['url']],
                f'package origin differs from pin: {name}')
        require(git(pkg, 'rev-parse', '--verify', 'HEAD^{commit}').decode().strip() == spec['rev'],
                f'package HEAD differs from pin: {name}')
        require(not git(pkg, 'status', '--porcelain=v1', '--untracked-files=normal'), f'package checkout is dirty: {pkg}')
    require((packages / 'mathlib/.lake/build/lib/lean/Mathlib.olean').is_file(), 'Mathlib build artifacts missing')


def inspect_tree(root, block_size, unchanged_since=None):
    """Metadata-only space bound (within-root hardlinks counted once) and link audit."""
    seen = set()
    pending = [direct(root)]
    total = count = 0
    while pending:
        directory = pending.pop()
        info = directory.stat()
        if unchanged_since is not None and info.st_ctime_ns >= unchanged_since:
            raise ValueError(f'donor directory changed during import: {directory}')
        total += max(info.st_blocks * 512, block_size)
        count += 1
        with os.scandir(directory) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if unchanged_since is not None and info.st_ctime_ns >= unchanged_since:
                    raise ValueError(f'donor entry changed during import: {entry.path}')
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISLNK(info.st_mode):
                    link = Path(entry.path)
                    target = link.readlink()
                    require(not target.is_absolute() and link.resolve(strict=True).is_relative_to(root),
                            f'nonrelocatable symlink: {link} -> {target}')
                    # Reject ../ hops that leave this copied tree and re-enter it
                    # via its old name, even if the final resolved target is inside.
                    cursor = link.parent
                    for part in target.parts:
                        cursor = cursor.parent if part == '..' else cursor / part
                        require(cursor.is_relative_to(root), f'symlink crosses copy boundary: {link}')
                    total += block_size
                    count += 1
                elif stat.S_ISREG(info.st_mode):
                    if info.st_nlink > 1:
                        key = (info.st_dev, info.st_ino)
                        if key in seen:
                            continue
                        seen.add(key)
                    total += ((info.st_size + block_size - 1) // block_size) * block_size
                    count += 1
                else:
                    raise ValueError(f'not a regular file, directory or symlink: {entry.path}')
    return total, count


def store_output(path):
    path = direct(path)
    require(path.parent == STORE and path.is_dir(), f'expected a top-level Nix store output: {path}')
    subprocess.run(['nix-store', '--check-validity', path], check=True)
    return path


def patcher_output(requested):
    if requested is None:
        on_path = shutil.which('patchelf')
        candidates = ([Path(on_path)] if on_path else []) + sorted(STORE.glob('*-patchelf-*/bin/patchelf'))
    else:
        candidates = [requested]
    for candidate in candidates:
        exe = candidate.resolve(strict=True)
        if exe.parts[-2:] == ('bin', 'patchelf') and exe.parent.parent.parent == STORE and os.access(exe, os.X_OK):
            return store_output(exe.parent.parent)
    raise ValueError('no installed Nix patchelf; pass --patchelf /nix/store/.../bin/patchelf')


def check_loaders(elan_bin, tc, packages, loader):
    # Inspect runtime commands, not target sysroot objects (which are inputs to clang).
    bins = [*elan_bin.iterdir(), *(tc / 'bin').iterdir()]
    for directory in packages.glob('*/.lake/build/bin'):
        bins.extend(directory.iterdir())
    seen = set()
    for exe in bins:
        if not exe.is_file() or not os.access(exe, os.X_OK):
            continue
        st = exe.stat()
        key = (st.st_dev, st.st_ino)
        if key in seen:
            continue
        seen.add(key)
        with exe.open('rb') as f:
            if f.read(4) != b'\x7fELF':
                continue
        headers = subprocess.check_output(['readelf', '-lWd', exe], env={**os.environ, 'LC_ALL': 'C'}, text=True)
        interp = re.search(r'Requesting program interpreter: ([^\]]+)', headers)
        if exe == tc / 'bin/lean' or interp:
            require(interp and Path(interp[1]) == loader, f'unrooted program interpreter in {exe}')
        for paths in re.findall(r'\((?:RUNPATH|RPATH)\).*?\[([^\]]*)\]', headers):
            for path in paths.split(':'):
                parts = Path(path).parts
                require(parts and parts[0] == '$ORIGIN' and
                        (exe.parent.joinpath(*parts[1:]).resolve(strict=True)).is_relative_to(tc),
                        f'unsupported runtime library search path in {exe}: {path}')
        for needed in re.findall(r'\(NEEDED\).*?\[([^\]]+)\]', headers):
            require('/' not in needed, f'nonrelocatable library reference in {exe}: {needed}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('plan', 'import'))
    parser.add_argument('source', type=Path, help='donor proof checkout containing .workdir/elan and lean/.lake/packages')
    parser.add_argument('--patchelf', type=Path, help='explicit installed Nix patchelf executable to retain')
    args = parser.parse_args()
    os.umask(0o077)
    direct(WORK)
    final = WORK / 'runtime'
    require(not os.path.lexists(final), f'{final} already exists; refusing to replace it')
    src = args.source.resolve(strict=True)
    require(not src.is_relative_to(WORK) and not WORK.is_relative_to(src), 'source and coordinator must be separate')
    base = direct(WORK / 'proofs')
    revision = git(base, 'rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
    pins = {p: git(base, 'show', f'{revision}:lean/{p}') for p in PINS}
    for p, data in pins.items():
        require(data == direct(src / 'lean' / p).read_bytes() == direct(base / 'lean' / p).read_bytes(),
                f'pin differs from committed proof checkout: {p}')
    version = re.fullmatch(r'leanprover/lean4:(v\d+\.\d+\.\d+)', pins['lean-toolchain'].decode().strip())
    require(version, 'unsupported Lean release pin')
    manifest = json.loads(pins['lake-manifest.json'])
    require(manifest['packagesDir'] == '.lake/packages', 'unexpected package path')
    specs = {}
    for spec in manifest['packages']:
        name = spec['name']
        require(spec['type'] == 'git' and re.fullmatch(r'[\w-]+', name) and name not in specs and
                re.fullmatch(r'[0-9a-f]{40}', spec['rev']) and spec['url'].startswith('https://') and not spec['subDir'],
                f'unsupported package pin: {name}')
        specs[name] = spec

    elan = src / '.workdir/elan'
    tc_name = 'leanprover--lean4---' + version[1]
    packages = src / 'lean/.lake/packages'
    roots = [(elan / 'bin', 'elan/bin'), (elan / 'toolchains' / tc_name, 'elan/toolchains/' + tc_name),
             (packages, 'packages')]
    tc = roots[1][0]
    settings = direct(elan / 'settings.toml').read_bytes()
    conf = tomllib.loads(settings.decode())
    require(set(conf) <= {'version', 'telemetry', 'overrides'} and not conf.get('overrides'), 'unexpected Elan settings')
    for exe in (elan / 'bin/elan', elan / 'bin/lake', elan / 'bin/lean', tc / 'bin/lake', tc / 'bin/lean'):
        require(os.access(exe, os.X_OK) and exe.is_file(), f'missing executable: {exe}')

    glibc = store_output((src / '.workdir/nix-runtime').resolve(strict=True))
    loader = direct(glibc / 'lib/ld-linux-x86-64.so.2')
    stores = {'nix-runtime': glibc, 'patchelf': patcher_output(args.patchelf)}
    fs = os.statvfs(WORK)
    started = time.time_ns()
    sizes = [inspect_tree(source, fs.f_frsize) for source, _ in roots]
    required, files = map(sum, zip(*sizes))
    package_check(packages, specs)
    check_loaders(elan / 'bin', tc, packages, loader)
    free = shutil.disk_usage(WORK).free
    print(f'{revision}: {required/GIB:.2f} GiB + 2 GiB reserve, {files} inodes; {free/GIB:.2f} GiB free', flush=True)
    for name, path in stores.items():
        print(f'{name}: {path}', flush=True)
    require(free >= required + 2 * GIB and (not fs.f_files or fs.f_favail > files + 128), 'insufficient space or inodes')
    if args.action == 'plan':
        return

    # Keep the real install at a stable path: relocating an indirect Nix GC root
    # after registration silently breaks it. The relative public link is the sole
    # commit point. Concurrent installers cannot overwrite a winner or delete it.
    install = Path(tempfile.mkdtemp(prefix='runtime-install.', dir=WORK))
    try:
        for name, path in stores.items():
            root = install / name
            subprocess.run(['nix-store', '--option', 'substitute', 'false', '--realise', path, '--add-root', root], check=True)
            require(root.is_symlink() and root.resolve(strict=True) == path, f'failed GC root: {root}')
        for p, data in pins.items():
            (install / p).write_bytes(data)
        (install / 'elan/toolchains').mkdir(parents=True)
        (install / 'elan/settings.toml').write_bytes(settings)
        for source, rel in roots:
            # GNU cp preserves hardlinks between files within this tree only.
            # --reflink=auto shares blocks if available, never inodes with source.
            subprocess.run(['cp', '-aT', '--reflink=auto', '--', source, install / rel], check=True)
            inspect_tree(source, fs.f_frsize, unchanged_since=started)
            inspect_tree(install / rel, fs.f_frsize)
        new_packages = install / 'packages'
        package_check(new_packages, specs)
        new_tc = install / roots[1][1]
        check_loaders(install / 'elan/bin', new_tc, new_packages, loader)
        # Lake regenerates linker response files for each link command. Do not
        # retain stale absolute paths to the checkout that populated this cache.
        for rsp in new_packages.glob('*/.lake/build/bin/*.rsp'):
            rsp.unlink()
        reported = subprocess.check_output([new_tc / 'bin/lean', '--version'], cwd=install, text=True)
        require(re.search(rf'\bversion {re.escape(version[1][1:])}(?=[, )])', reported), 'installed Lean version differs from pin')
        require(git(base, 'rev-parse', 'HEAD').decode().strip() == revision, 'proof base changed during import')
        final.symlink_to(install.name, target_is_directory=True)
    finally:
        # Only our freshly allocated directory. A kill -9 can leave an unlinked
        # runtime-install.*; never glob away someone else's import or active tree.
        if not (final.is_symlink() and final.readlink() == Path(install.name)):
            shutil.rmtree(install)
    print(f'Installed private runtime: {final} -> {install.name}')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        sys.exit(f'runtime: {exc}')
