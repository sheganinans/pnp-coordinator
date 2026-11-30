"""Prune rebuildable source copies after confirmed terminal disposition."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

import desk
import prune_backlog
import prune_headroom
import prune_recovery


RETENTION = 3600
INTERVAL = 300
BATCH = 24
PRESSURE = Path('/proc/pressure')
FAULTS = (desk.DeskError, OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, ImportError)


def _git(directory, *args, timeout=40):
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
    return subprocess.run(['git', '-c', 'core.preloadIndex=false', '-C', directory, *args],
                          env=env, capture_output=True, timeout=timeout)


def _terminal_runs(work, now, *, since=0, before=None, after=(0, ''), page=-1):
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
            GROUP BY j.run
            HAVING released<=? AND released>? AND (released,j.run)>(?,?)
            ORDER BY released,j.run LIMIT ?
        ''', (min(now - RETENTION, before) if before is not None else now - RETENTION,
              since, *after, page)).fetchall()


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
    return _leased(work, apply=apply, limit=limit, now=time.time() if now is None else now)


def _leased(work, *, apply, limit, now, since=0):
    if not (work / 'desk/state.sqlite3').is_file():
        return 0
    with desk._desk_lock(work, 'run-prune.lock', 'another run cleanup is active'):
        rows = _terminal_runs(work, now, since=since)
        return _sweep_leased(work, rows, apply=apply, limit=limit)[0]


def _sweep_leased(work, rows, *, apply, limit, historical=False):
    base = work / 'proofs'
    trees = None
    count = 0
    last = None
    for row in rows:
        if historical and trees is not None:
            break
        last = row['released'], row['run']
        run, pin = Path(row['run']), row['base']
        tree = run / 'tree'
        if run.parent != work / 'runs' or run.resolve() != run or tree.resolve() != tree or not tree.is_dir():
            continue
        if trees is None:
            trees = _registered(base)
        if (trees.get(tree) != pin or not (run / 'work.md').is_file() or not (run / 'brief.md').is_file()
                or _git(base, 'merge-base', '--is-ancestor', pin, 'refs/remotes/upstream/main').returncode
                or not _clean(tree) or _in_use(run)):
            continue
        if apply:
            # Do not force removal. Git's final cleanliness check protects new untracked work.
            result = _git(base, 'worktree', 'remove', '--', tree, timeout=None)
            if result.returncode:
                print(f'prune retained {run.name}: Git refused removal', flush=True)
                continue
        count += 1
        print(f'prune {"removed" if apply else "eligible"} {run.name} {pin}', flush=True)
        if count >= limit:
            break
    return count, last


def _recovery(work, *, apply, after, limit, target='', now=None, history=None):
    work = work.resolve(strict=True)
    if not (work / 'proof-recovery/research.sqlite3').is_file():
        return ''
    with desk._desk_lock(work, 'run-prune.lock', 'another run cleanup is active'):
        cutoff = (time.time() if now is None else now) - RETENTION
        return prune_recovery._sweep(work, apply=apply, after=after, target=target,
                                     cutoff=cutoff, limit=limit, in_use=_in_use, history=history)


def _initialize(work, now):
    with desk._desk_lock(work, 'run-prune.lock', 'another run cleanup is active'):
        return prune_backlog._boundary(work, now - RETENTION)


def _routine(work, now, boundary, limit, recovery_only):
    try:
        _recovery(work, apply=True, after='', limit=limit, now=now, history=work / prune_backlog.STATE)
    finally:
        if not recovery_only:
            _leased(work, apply=True, limit=limit, now=now, since=boundary)


def _backlog_chunk(work, now, recovery_only, pressure=PRESSURE):
    if not prune_backlog._pressure_clear(pressure):
        return False
    with (desk._desk_lock(work, 'run-prune.lock', 'another run cleanup is active'),
          closing(prune_backlog._connect(work)) as db, db):
        boundary, recovery_after, lease_after, run_after, retry_at = db.execute(
            'SELECT leased_cutoff,recovery_after,lease_after,run_after,retry_at FROM backlog').fetchone()
        if now < retry_at:
            return False
        if recovery_after is not None:
            next_id = prune_recovery._sweep(work, apply=True, after=recovery_after, target='',
                cutoff=now - RETENTION, limit=1, in_use=_in_use, history=work / prune_backlog.STATE, historical=True)
            db.execute('UPDATE backlog SET recovery_after=?', (next_id or None,))
            return True
        if not recovery_only and (work / 'desk/state.sqlite3').is_file():
            rows = _terminal_runs(work, now, before=boundary, after=(lease_after, run_after),
                                  page=prune_recovery.WINDOW)
            _, last = _sweep_leased(work, rows, apply=True, limit=1, historical=True)
            if last is not None:
                db.execute('UPDATE backlog SET lease_after=?,run_after=?', last)
                return True
        db.execute("UPDATE backlog SET recovery_after='',lease_after=0,run_after='',retry_at=?",
                   (now + prune_backlog.RETRY_SECONDS,))
        return False


def _apply_target(work, attempt, now, pressure=PRESSURE):
    _initialize(work, now)
    with closing(prune_backlog._connect(work)) as db:
        historical = db.execute('SELECT 1 FROM recovery WHERE id=?', (attempt,)).fetchone() is not None
    if historical and not prune_backlog._pressure_clear(pressure):
        print('prune recovery deferred: historical pressure', flush=True)
        return
    _recovery(work, apply=True, after='', target=attempt, limit=1, now=now)


def _watch(work, limit, recovery_only, *, routine_only=False):
    print('prune ready (historical backlog held)' if routine_only else 'prune ready', flush=True)
    while True:
        deadline = time.monotonic() + INTERVAL
        observation = prune_headroom.Observation(work, 'pruner', 'before_routine')
        try:
            now = time.time()
            boundary = _initialize(work, now)
            _routine(work, now, boundary, limit, recovery_only)
            while not routine_only and time.monotonic() < deadline and _backlog_chunk(
                    work, time.time(), recovery_only):
                time.sleep(min(prune_backlog.CHUNK_SECONDS, max(0, deadline - time.monotonic())))
        except FAULTS as exc:
            print(f'prune fault: {type(exc).__name__}', flush=True)
        finally:
            observation.record()
        time.sleep(max(0, deadline - time.monotonic()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', nargs='?', default='plan', choices=('plan', 'apply', 'watch', 'status'))
    parser.add_argument('--limit', type=int, default=BATCH, choices=range(1, 101), metavar='1..100')
    parser.add_argument('--recovery-only', action='store_true', help='skip leased proof worktrees')
    parser.add_argument('--routine-only', action='store_true', help='run watch without draining historical work')
    parser.add_argument('--recovery-after', default='', metavar='ATTEMPT', help='resume a Recovery batch after this ID')
    parser.add_argument('--recovery-attempt', metavar='ATTEMPT', help='plan or apply to only this Recovery attempt')
    args = parser.parse_args()
    if args.routine_only and args.mode != 'watch':
        parser.error('--routine-only is a watch option')
    if args.recovery_after and (not prune_recovery.ID.fullmatch(args.recovery_after) or args.mode != 'plan'):
        parser.error('--recovery-after requires plan and an exact Recovery attempt ID')
    if args.recovery_attempt and (not prune_recovery.ID.fullmatch(args.recovery_attempt)
                                  or args.recovery_after or args.mode not in ('plan', 'apply')):
        parser.error('--recovery-attempt requires one exact ID, plan or apply, and no --recovery-after')
    if args.mode == 'status':
        print(json.dumps(prune_headroom.status(desk.WORK)))
        return
    work = desk.WORK.resolve(strict=True)
    if args.mode == 'watch':
        _watch(work, args.limit, args.recovery_only, routine_only=args.routine_only)
        return
    try:
        now = time.time()
        if args.mode == 'plan':
            after = _recovery(work, apply=False, after=args.recovery_after, limit=args.limit,
                              target=args.recovery_attempt or '', now=now)
            if after and not args.recovery_attempt:
                print(f'prune recovery next_after={after}', flush=True)
            if not args.recovery_only and not args.recovery_attempt:
                sweep(work, limit=args.limit, now=now)
        elif args.recovery_attempt:
            _apply_target(work, args.recovery_attempt, now)
        else:
            boundary = _initialize(work, now)
            _routine(work, now, boundary, args.limit, args.recovery_only)
            _backlog_chunk(work, now, args.recovery_only)
    except FAULTS as exc:
        parser.exit(1, f'prune stopped: {type(exc).__name__}\n')


if __name__ == '__main__':
    main()
