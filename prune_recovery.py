"""Reclaim only the accepted/ copy inside a vacated Recovery attempt."""
from contextlib import closing
import fcntl
from hashlib import sha1, sha256
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tarfile


WINDOW = 32
BATCH = 2
ID = re.compile(r'[0-9a-f]{64}')
META_DIRS = {b'.git', b'.git/info', b'.git/logs', b'.git/objects', b'.git/objects/info',
             b'.git/objects/pack', b'.git/refs', b'.git/refs/heads', b'.git/refs/tags'}
CONFIG = re.compile(rb'\[core\]\n\trepositoryformatversion = 0\n\tfilemode = (?:true|false)\n'
                    rb'\tbare = false\n\tlogallrefupdates = true\n\[extensions\]\n\tworktreeConfig = true\n')
SPARSE = b'/*\n!/lean/PEqualNP/Outside/*\n'
OUTSIDE = b'lean/PEqualNP/Outside/'


class Retain(ValueError):
    pass


def _need(condition, reason='unverified or non-generated workspace content'):
    if not condition:
        raise Retain(reason)


def _regular(path, maximum, minimum=1):
    info = path.lstat()
    _need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
          and minimum <= info.st_size <= maximum)
    return info


def _json(path):
    _regular(path, 16384)
    value = json.loads(path.read_bytes())
    _need(isinstance(value, dict))
    return value


def _checkpoint(path, limit):
    info = _regular(path, limit, 10240)
    _need(stat.S_IMODE(info.st_mode) == 0o400, 'checkpoint lacks the sealed scratch mode')
    try:
        with tarfile.open(path, 'r:') as archive:
            seen = set()
            for member in archive:
                name = member.name
                _need(len(seen) < 4096 and name not in seen and (member.isfile() or member.isdir())
                      and name.partition('/')[0] == 'hypothesis' and
                      all(part not in ('', '.', '..') for part in name.split('/')) and
                      member.offset_data + member.size <= info.st_size,
                      'unsupported scratch archive entry')
                if name == 'hypothesis':
                    _need(member.isdir(), 'invalid scratch archive root')
                seen.add(name)
            _need('hypothesis' in seen, 'missing scratch archive root')
    except tarfile.TarError:
        raise Retain('invalid scratch archive') from None


def _retained_links(attempt, tree):
    """Retain ambiguous references rather than removing their possible targets."""
    pending = [attempt]
    entries = 0
    while pending:
        with os.scandir(pending.pop()) as listing:
            for entry in listing:
                entries += 1
                _need(entries <= 4096, 'retained evidence inventory exceeds bound')
                path = entry.path
                if path == tree:
                    continue
                _need(not entry.is_symlink(), 'retained evidence contains a link')
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)


def _recipe(row, attempt, cutoff, scratch_limit):
    finished = attempt / 'opportunity-result.json'
    if _regular(finished, 16384).st_mtime > cutoff:
        raise Retain('still within retention interval')
    record = _json(finished)
    launch = _json(attempt / 'opportunity-launch.json')
    session = _json(attempt / 'opportunity-session.json')
    capsule, result = json.loads(row['capsule']), json.loads(row['result'])
    decision = {'finding': 'route', 'skipped': 'skip'}[row['phase']]
    pin = capsule['accepted_pin']
    _need(launch.get('accepted_pin') == pin and record.get('status') == 'complete'
          and result.get('decision') == record.get('decision') == decision
          and isinstance(session.get('session_id'), str) and session['session_id']
          and session['session_id'] == record.get('session_id')
          and record.get('result_sha256') == sha256(json.dumps(result, sort_keys=True).encode('ascii')).hexdigest())
    transcript = attempt / 'sessions/research.jsonl'
    _need(launch.get('transcript') == 'sessions/research.jsonl' and transcript.resolve(strict=True) == transcript)
    _regular(transcript, 4194304)
    _need(sha256(transcript.read_bytes()).hexdigest() == session.get('transcript_sha256'))
    _checkpoint(attempt / 'proof-workspace/scratch.tar', scratch_limit)
    return pin

def _mount_below(tree):
    # Mountinfo escapes whitespace and backslashes in mount paths.
    root = os.fsencode(tree)
    with open('/proc/self/mountinfo', 'rb') as mounts:
        for line in mounts:
            field = line.split(b' ', 5)[4]
            mount = re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), field)
            if mount == root or mount.startswith(root + b'/'):
                return True
    return False


def _inventory(tree, pin, workspace, objects):
    """Exact generated metadata plus materialized blobs; reject unknown bytes."""
    _need(not _mount_below(tree))
    head = pin.encode('ascii')
    expected_meta = {
        b'.git/HEAD': (1024, lambda raw: raw == head + b'\n'),
        b'.git/config': (1024, lambda raw: CONFIG.fullmatch(raw)),
        b'.git/config.worktree': (1024, lambda raw: raw == b'[core]\n\tsparseCheckout = true\n\tsparseCheckoutCone = false\n'),
        b'.git/info/sparse-checkout': (1024, lambda raw: raw == SPARSE),
        b'.git/index': (16 << 20, None),
        b'.git/logs/HEAD': (4096, lambda raw: re.fullmatch(
            rb'0{40} ' + head + rb' [^\n\t]+\tcheckout: moving from [^\n\t]+ to ' + head + rb'\n', raw)),
    }
    for name, (maximum, check) in expected_meta.items():
        path = tree / os.fsdecode(name)
        _need(path.resolve(strict=True) == path)
        _regular(path, maximum)
        if check is not None:
            _need(check(path.read_bytes()))
    env = {'GIT_ALTERNATE_OBJECT_DIRECTORIES': str(objects)}
    _need(workspace._git(tree, 'diff-index', '--cached', '--quiet', pin, '--', check=False,
                         extra_env=env).returncode == 0)
    files = {}
    dirs = set(META_DIRS)
    index = workspace._git(tree, 'ls-files', '--stage', '-v', '-z', extra_env=env).stdout
    for entry in index.rstrip(b'\0').split(b'\0'):
        header, name = entry.split(b'\t', 1)
        flag, mode, oid, stage = header.split(b' ')
        _need(stage == b'0' and flag == (b'S' if name.startswith(OUTSIDE) else b'H'))
        if flag == b'H':
            _need(mode in (b'100644', b'100755') and name not in files and not name.startswith(b'.git/'))
            files[name] = mode, oid
            parent = name.rpartition(b'/')[0]
            while parent and parent not in dirs:
                dirs.add(parent)
                parent = parent.rpartition(b'/')[0]

    materialized = {oid for _, oid in files.values()}
    object_types = workspace._git(objects.parent, 'cat-file', '--batch-check=%(objectname) %(objecttype)',
                                  data=b'\n'.join(materialized) + b'\n').stdout.splitlines()
    _need(set(object_types) == {oid + b' blob' for oid in materialized})

    def fail(exc):
        raise exc

    total = tree.lstat().st_blocks * 512
    for directory, children, names in os.walk(os.fsencode(tree), onerror=fail):
        prefix = os.path.relpath(directory, os.fsencode(tree))
        for name in children + names:
            relative = name if prefix == b'.' else prefix + b'/' + name
            path = os.path.join(directory, name)
            info = os.lstat(path)
            _need(info.st_uid == os.geteuid())
            if stat.S_ISDIR(info.st_mode):
                _need(relative in dirs)
            else:
                _need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                if relative not in expected_meta:
                    _need(relative in files)
                    mode, oid = files.pop(relative)
                    _need(bool(info.st_mode & stat.S_IXUSR) == (mode == b'100755'))
                    digest = sha1(b'blob ' + str(info.st_size).encode() + b'\0')
                    with open(path, 'rb') as stream:
                        while chunk := stream.read(65536):
                            digest.update(chunk)
                    _need(digest.hexdigest().encode() == oid)
            total += info.st_blocks * 512
    _need(not files)
    return total


def _rows(db_path, after, target, history, historical):
    if db_path.resolve(strict=True) != db_path:
        return []
    _regular(db_path, 1 << 40)
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as db:
        db.row_factory = sqlite3.Row
        if history is not None:
            db.execute('ATTACH DATABASE ? AS prune_history', (history.as_uri() + '?mode=ro',))
            if historical:
                return db.execute('''SELECT h.id, r.phase, r.capsule, r.result
                    FROM (SELECT id FROM prune_history.recovery WHERE id>? ORDER BY id LIMIT ?) h
                    LEFT JOIN research r ON r.id=h.id AND r.phase IN ('finding','skipped')
                    AND r.result IS NOT NULL ORDER BY h.id''', (after, WINDOW)).fetchall()
            return db.execute('''SELECT r.id, r.phase, r.capsule, r.result FROM research r
                WHERE r.phase IN ('finding','skipped') AND r.result IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM prune_history.recovery h WHERE h.id=r.id)''').fetchall()
        scope, key = ('id=?', target) if target else ('id>?', after)
        return db.execute(f'''SELECT id, phase, capsule, result FROM research
            WHERE {scope} AND phase IN ('finding','skipped') AND result IS NOT NULL
            ORDER BY id LIMIT ?''', (key, WINDOW)).fetchall()


def _sweep(work, *, apply, after, target, cutoff, limit, in_use, history=None, historical=False):
    database = work / 'proof-recovery/research.sqlite3'
    if not database.exists():
        return ''
    # The Recovery-owned helper is present on deployments with this journal.
    import opportunity_workspace as workspace

    rows = _rows(database, after, target, history, historical)
    if not rows:
        return ''
    objects = workspace._objects(work)
    processed = 0
    for row in rows:
        key = row['id']
        after = key
        if row['phase'] is None or not ID.fullmatch(key):
            continue
        attempt = work / 'proof-recovery/attempts' / key
        root = attempt / 'proof-workspace'
        tree = root / 'accepted'
        if not tree.is_dir():
            continue
        try:
            workspace._attempt(work, attempt)
            _need(workspace._owned_dir(root) and tree.resolve(strict=True) == tree
                  and tree.stat().st_uid == os.geteuid())
            _need(set(child.name for child in root.iterdir()) == {'accepted', 'scratch.tar', 'shell.lock'})
            lock = root / 'shell.lock'
            _regular(lock, 0, 0)
            _need(not in_use(attempt), 'attempt is in use')
            with os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), 'rb') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                processed += 1
                pin = _recipe(row, attempt, cutoff, workspace.SCRATCH_LIMIT)
                _retained_links(attempt, os.fspath(tree))
                workspace._pin(objects.parent, pin)
                size = _inventory(tree, pin, workspace, objects)
                workspace._runtime(work, tree)
                if apply:
                    _need(not _mount_below(tree), 'attempt became mounted')
                    shutil.rmtree(tree)
                metric = 'removed_allocated_bytes' if apply else 'eligible_allocated_bytes'
                print(f'prune recovery {"removed" if apply else "eligible"} {key} {pin} {metric}={size}', flush=True)
        except Retain as exc:
            print(f'prune recovery retained {key}: {exc}', flush=True)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            print(f'prune recovery retained {key}: {type(exc).__name__}', flush=True)
        if (history is None or historical) and processed >= min(BATCH, limit):
            break
    return after
