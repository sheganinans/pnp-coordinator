"""Remove only rebuildable proof worktrees after confirmed terminal lease disposition."""
import argparse
import os
from pathlib import Path
import sqlite3
import subprocess
import time

import archive_storage
import desk


RETENTION = 3600
INTERVAL = 300
BATCH = 24
_CLEANUP_BUSY = 'another run cleanup is active'


def _git(directory, *args):
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
    return subprocess.run(['git', '-c', 'core.preloadIndex=false', '-C', directory, *args],
                          env=env, capture_output=True, timeout=40)


def _terminal_runs(work, now):
    with desk._journal(desk._desk_directory(work)) as db:
        if not desk._has_lead_jobs(db):
            return []
        return db.execute('''
            SELECT j.run,j.base,max(r.received) AS released
            FROM lead_job j JOIN lease l ON l.id=j.lease
            JOIN request r ON r.lease=l.id AND r.action='release' AND r.outcome IN ('released','gone')
            WHERE j.phase IN ('release','submitted') AND l.closed IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM request q WHERE q.lease=l.id AND q.outcome IS NULL)
            GROUP BY j.run HAVING released<=? ORDER BY released,j.run
        ''', (now - RETENTION,)).fetchall()


def _in_use(run):
    """Any same-user process referencing the retired run is enough to skip it."""
    prefix = os.fsencode(run)
    for proc in Path('/proc').iterdir():
        try:
            if not proc.name.isdecimal() or proc.stat().st_uid != os.getuid():
                continue
            if prefix in (proc / 'cmdline').read_bytes():
                return True
            for path in (proc / 'cwd', *(proc / 'fd').iterdir()):
                try:
                    target = os.fsencode(os.readlink(path))
                except (FileNotFoundError, PermissionError):
                    continue
                if target == prefix or target.startswith(prefix + b'/'):
                    return True
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return False


def _registered(base):
    listing = _git(base, 'worktree', 'list', '--porcelain', '-z')
    listing.check_returncode()
    trees = {}
    for entry in listing.stdout.split(b'\0\0'):
        fields = entry.split(b'\0')
        if fields[0].startswith(b'worktree ') and b'detached' in fields and not any(
                field.startswith((b'locked', b'prunable')) for field in fields):
            head = next((field[5:] for field in fields if field.startswith(b'HEAD ')), b'')
            trees[Path(os.fsdecode(fields[0][9:]))] = head.decode('ascii')
    return trees


def _clean(tree):
    status = _git(tree, 'status', '--porcelain=v1', '-z', '--ignored=matching', '--untracked-files=normal')
    if status.returncode or status.stdout not in (b'', b'!! lean/.lake/\0'):
        return False
    lake = tree / 'lean/.lake'
    return not lake.is_symlink() and (not lake.exists() or lake.is_dir() and all(
        item.name in ('build', 'config') and item.is_dir() and not item.is_symlink()
        or item.name == 'packages' and item.is_symlink() for item in lake.iterdir()))


def sweep(work, *, apply=False, limit=BATCH, now=None):
    work = work.resolve(strict=True)
    if not (work / 'desk/state.sqlite3').is_file():
        return 0
    base = work / 'proofs'
    with desk._desk_lock(work, 'run-prune.lock', _CLEANUP_BUSY):
        trees = _registered(base)
        count = 0
        for row in _terminal_runs(work, time.time() if now is None else now):
            run, pin = Path(row['run']), row['base']
            tree = run / 'tree'
            if (run.parent != work / 'runs' or run.resolve() != run or tree.resolve() != tree
                    or trees.get(tree) != pin or not tree.is_dir()
                    or not (run / 'work.md').is_file() or not (run / 'brief.md').is_file()
                    or _git(base, 'merge-base', '--is-ancestor', pin, 'refs/remotes/upstream/main').returncode
                    or not _clean(tree) or _in_use(run)):
                continue
            if apply:
                # Do not force removal. Git's final cleanliness check protects new untracked work.
                result = _git(base, 'worktree', 'remove', '--', tree)
                if result.returncode:
                    print(f'prune retained {run.name}: Git refused removal', flush=True)
                    continue
            count += 1
            print(f'prune {"removed" if apply else "eligible"} {run.name} {pin}', flush=True)
            if count >= limit:
                break
        return count


def _sample_storage(work, path, uuid, extra, *, root_uuid=None):
    work = work.resolve(strict=True)
    with desk._desk_lock(work, 'run-prune.lock', _CLEANUP_BUSY):
        if root_uuid is not None:
            archive_storage.record_storage(work, None, now=time.time(), root_uuid=root_uuid)
        else:
            mount = archive_storage.archive_mount(path, uuid)
            archive_storage.record_storage(work, mount, now=time.time(), extra_mounts=extra)


def _cleanup_busy(exc):
    return isinstance(exc, desk.DeskError) and exc.args == (_CLEANUP_BUSY,)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('plan', 'apply', 'watch'))
    parser.add_argument('--limit', type=int, default=BATCH, choices=range(1, 101), metavar='1..100')
    parser.add_argument('--storage-mount', type=Path, help='additional monitored filesystem mountpoint')
    parser.add_argument('--storage-uuid', help='exact expected UUID for --storage-mount')
    parser.add_argument('--storage-root-uuid', help='sample only the work filesystem on this exact root UUID')
    parser.add_argument('--sample-mount', type=Path, action='append', default=[])
    args = parser.parse_args()
    if (args.storage_mount is None) != (args.storage_uuid is None) or args.sample_mount and args.storage_mount is None:
        parser.error('storage history requires both --storage-mount and --storage-uuid')
    if args.storage_root_uuid is not None and args.storage_mount is not None:
        parser.error('root-only storage history cannot also select an archive mount')
    if args.mode == 'watch':
        print('prune ready', flush=True)
    last_storage_fault = None
    while True:
        deferred = []
        if (args.storage_mount is not None or args.storage_root_uuid is not None) and args.mode != 'plan':
            try:
                _sample_storage(desk.WORK, args.storage_mount, args.storage_uuid, args.sample_mount,
                                root_uuid=args.storage_root_uuid)
                last_storage_fault = None
            except (desk.DeskError, OSError, ValueError, subprocess.SubprocessError) as exc:
                if args.mode == 'watch' and _cleanup_busy(exc):
                    deferred.append('storage sample')
                else:
                    fault = f'prune fault: storage sample unavailable ({type(exc).__name__})'
                    if last_storage_fault != fault:
                        print(fault, flush=True)
                    last_storage_fault = fault
        try:
            sweep(desk.WORK, apply=args.mode != 'plan', limit=args.limit)
        except (desk.DeskError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            if args.mode != 'watch':
                parser.exit(1, f'prune stopped: {type(exc).__name__}\n')
            if _cleanup_busy(exc):
                deferred.append('tree cleanup')
            else:
                print(f'prune fault: {type(exc).__name__}', flush=True)
        if args.mode != 'watch':
            if last_storage_fault is not None:
                parser.exit(1, 'storage history was not recorded; ordinary prune pass completed\n')
            return
        if deferred:
            print(f"prune deferred: shared run-prune.lock busy ({', '.join(deferred)})", flush=True)
        time.sleep(INTERVAL)



if __name__ == '__main__':
    main()
