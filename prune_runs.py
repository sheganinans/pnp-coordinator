"""Prune rebuildable source copies after confirmed terminal disposition."""
import argparse
import os
from pathlib import Path
import sqlite3
import subprocess
import time

import desk
import prune_recovery


RETENTION = 3600
INTERVAL = 300
BATCH = 24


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
            WHERE l.closed IS NOT NULL
              AND (
                j.phase IN ('release','submitted')
                OR (
                  j.phase='working' AND j.revision=0
                  AND j.submitted_at IS NULL AND j.source IS NULL AND j.source_sha IS NULL
                  AND j.ready IS NULL AND j.commit_sha IS NULL AND j.pr IS NULL
                  AND r.outcome='released' AND r.gap=l.gap AND r.reason=l.closed
                )
              )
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
    with desk._desk_lock(work, 'run-prune.lock', 'another run cleanup is active'):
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


def _recovery(work, *, apply, after, limit, target='', now=None):
    work = work.resolve(strict=True)
    if not (work / 'proof-recovery/research.sqlite3').is_file():
        return ''
    with desk._desk_lock(work, 'run-prune.lock', 'another run cleanup is active'):
        cutoff = (time.time() if now is None else now) - RETENTION
        return prune_recovery._sweep(work, apply=apply, after=after, target=target,
                                     cutoff=cutoff, limit=limit, in_use=_in_use)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', nargs='?', default='plan', choices=('plan', 'apply', 'watch'))
    parser.add_argument('--limit', type=int, default=BATCH, choices=range(1, 101), metavar='1..100')
    parser.add_argument('--recovery-only', action='store_true', help='skip leased proof worktrees')
    parser.add_argument('--recovery-after', default='', metavar='ATTEMPT', help='resume a Recovery batch after this ID')
    parser.add_argument('--recovery-attempt', metavar='ATTEMPT', help='plan or apply to only this Recovery attempt')
    args = parser.parse_args()
    if args.recovery_after and not prune_recovery.ID.fullmatch(args.recovery_after):
        parser.error('--recovery-after must be an exact Recovery attempt ID')
    if args.recovery_attempt and (not prune_recovery.ID.fullmatch(args.recovery_attempt)
                                  or args.recovery_after or args.mode == 'watch'):
        parser.error('--recovery-attempt requires one exact ID, plan or apply, and no --recovery-after')
    after = args.recovery_after
    if args.mode == 'watch':
        print('prune ready', flush=True)
    while True:
        try:
            after = _recovery(desk.WORK, apply=args.mode != 'plan', after=after, limit=args.limit,
                              target=args.recovery_attempt or '')
            if after and not args.recovery_attempt and args.mode != 'watch':
                print(f'prune recovery next_after={after}', flush=True)
        except (desk.DeskError, OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, ImportError) as exc:
            if args.mode != 'watch':
                parser.exit(1, f'prune stopped: {type(exc).__name__}\n')
            print(f'prune fault: {type(exc).__name__}', flush=True)
        if not args.recovery_only and not args.recovery_attempt:
            try:
                sweep(desk.WORK, apply=args.mode != 'plan', limit=args.limit)
            except (desk.DeskError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
                if args.mode != 'watch':
                    parser.exit(1, f'prune stopped: {type(exc).__name__}\n')
                print(f'prune fault: {type(exc).__name__}', flush=True)
        if args.mode != 'watch':
            return
        time.sleep(INTERVAL)


if __name__ == '__main__':
    main()
