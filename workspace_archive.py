"""Archive explicit closed-run evidence; evict only independently rebuildable trees."""
import argparse
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
import datetime as dt
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time

import archive_storage
import checker_admission
import checker_unit
import desk
import lifecycle_publish
from prune_runs import RETENTION

STATE = 'workspace-archive'
UPSTREAM = 'refs/remotes/upstream/main'
SCAN_LIMIT = 64
WATCH_INTERVAL = 60
ATTEMPT_LIMIT = 64
FILE_LIMIT = 512 * 1024
BUNDLE_LIMIT = 8 * 1024 * 1024
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}')
ATTEMPT = re.compile(r'attempt\.[a-z0-9_]{1,32}')
REVISION = re.compile(r'[1-9][0-9]{0,8}')
SHA = re.compile(r'[0-9a-f]{40}')
DIGEST = re.compile(r'[0-9a-f]{64}')
VISIBILITY_WORK = Path('/home/ace/src/pnp/.workdir/omp-live-rollback/.workdir')
VISIBILITY_SOCKET = Path('/run/pnp-archive-visibility.sock')
PRIVATE = re.compile(
    rb'(?i)(?:\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|'
    rb'(?<![a-z0-9_-])[a-z0-9_-]{43}(?![a-z0-9_-])|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|'
    rb'-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_|github_pat_)[a-z0-9_]{20,}|'
    rb'\b(?:authorization|aws_secret_access_key|aws_session_token|access_token|lease|receipt)'
    rb'["\']?\s*[:=]\s*(?:["\'][^"\'\n]{12,}|bearer\s+\S+|\{))')


class ArchiveError(RuntimeError):
    """An archive operation failed; its tree must not be evicted."""


class Retain(ArchiveError):
    """The available evidence is not sufficient to archive this scope."""


class VisibilityUnknown(Retain):
    """Read-only evidence is eligible, but process custody does not permit eviction."""


class _IntakePending(Exception):
    """An unassigned take fences the whole scan; this is not an empty page."""


def _require(condition, reason):
    if not condition:
        raise Retain(reason)


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _timestamp(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _utc(value):
    if not isinstance(value, str) or len(value) > 40:
        return False
    try:
        return dt.datetime.fromisoformat(value).utcoffset() == dt.timedelta(0)
    except ValueError:
        return False


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _encode(data):
    return json.dumps(data, allow_nan=False, sort_keys=True, separators=(',', ':')).encode('ascii') + b'\n'


def _object(data):
    def unique(pairs):
        result = dict(pairs)
        _require(len(result) == len(pairs), 'duplicate JSON keys')
        return result

    result = json.loads(data, object_pairs_hook=unique)
    _require(isinstance(result, dict), 'expected JSON object')
    return result


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _owned_dir(path):
    try:
        with archive_storage._directory(path) as fd:
            info = os.fstat(fd)
            _require(info.st_uid == os.getuid() and not info.st_mode & 0o022, 'unsafe directory owner or mode')
            return info
    except (FileNotFoundError, NotADirectoryError):
        raise Retain('scope directory is missing or redirected') from None


def _plain(path, *, optional=False, limit=FILE_LIMIT):
    try:
        with archive_storage._directory(path.parent) as parent:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
            with os.fdopen(fd, 'rb') as file:
                before = os.fstat(file.fileno())
                _require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid()
                         and before.st_nlink == 1 and not before.st_mode & 0o022
                         and before.st_size <= limit, 'unsafe or oversized evidence file')
                data = file.read(limit + 1)
                _require(len(data) == before.st_size and _signature(before) == _signature(os.fstat(file.fileno())),
                         'evidence file changed while reading')
                return data, before.st_mtime
    except FileNotFoundError:
        if optional:
            return None, None
        raise Retain('required evidence file is missing') from None


def _private_state(path):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        with archive_storage._directory(path.parent) as fd:
            os.fsync(fd)
    info = _owned_dir(path)
    _require(not info.st_mode & 0o077, 'archive state must be owner-private')
    return path


def _write_json(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(_encode(data))
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, path)
            with archive_storage._directory(path.parent) as fd:
                os.fsync(fd)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def _journal(work):
    path = work / 'desk/state.sqlite3'
    directory = _owned_dir(path.parent)
    info = path.lstat()
    _require(not directory.st_mode & 0o077 and stat.S_ISREG(info.st_mode)
             and info.st_uid == os.getuid() and info.st_nlink == 1
             and not info.st_mode & 0o022, 'unsafe desk journal')
    # Wait less than the desk and release the snapshot promptly even on a slow query.
    deadline = time.monotonic() + 1
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as db:
            db.row_factory = sqlite3.Row
            db.set_progress_handler(lambda: time.monotonic() >= deadline, 4096)
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            yield db
    except sqlite3.Error as exc:
        code = getattr(exc, 'sqlite_errorcode', 0) & 0xff
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise ArchiveError('desk journal busy; archive read deferred') from exc
        if code == sqlite3.SQLITE_INTERRUPT and time.monotonic() >= deadline:
            raise ArchiveError('desk journal archive read exceeded its time budget') from exc
        if name := getattr(exc, 'sqlite_errorname', None):
            raise ArchiveError(f'desk journal read failed ({name})') from exc
        raise


def _has(db, table):
    return db.execute('SELECT 1 FROM sqlite_schema WHERE type=? AND name=?', ('table', table)).fetchone()


_UNBOUND_TAKE = "SELECT 1 FROM request WHERE outcome IS NULL AND action='next' AND gap IS NULL"


_CLOSE_SQL = '''
    SELECT j.lease,j.run,j.base,j.phase,j.revision,j.reason,j.source_sha,j.ready,j.commit_sha,j.pr,
           l.gap,l.closed,r.id AS ack,r.outcome,r.status,r.received
      FROM {candidate_source}
     WHERE j.phase IN ('release','submitted') AND r.received<=?
       AND NOT EXISTS(SELECT 1 FROM release_queue q WHERE q.lease=l.id)
       AND NOT EXISTS({_unbound_take})
       AND l.id NOT IN (SELECT q.lease FROM request q WHERE q.outcome IS NULL AND q.lease IS NOT NULL)
       AND l.gap NOT IN (SELECT q.gap FROM request q WHERE q.outcome IS NULL AND q.gap IS NOT NULL)
       AND NOT EXISTS(SELECT 1 FROM lease a WHERE a.gap=l.gap AND a.closed IS NULL)
'''


def _close_query(db, *, page=False):
    if not _has(db, 'lead_job'):
        return None
    ack = '''a.action='release' AND a.gap=l.gap AND a.reason=j.reason AND a.received IS NOT NULL
             AND ((a.outcome='released' AND a.status BETWEEN 200 AND 299 AND l.closed=a.reason)
               OR (a.outcome='gone' AND a.status=410 AND l.closed='gone'))'''
    if page:
        # Rank all matching ACKs, including recent ones, before the age and cursor
        # filters. Drive the scan from request once, not from each lead job.
        prefix = f'''WITH release_candidates AS MATERIALIZED (
            SELECT id,lease,outcome,status,received FROM (
                SELECT a.id,a.lease,a.outcome,a.status,a.received,
                       row_number() OVER (PARTITION BY a.lease ORDER BY a.received DESC,a.id DESC) AS newest
                  FROM request a
                  CROSS JOIN lease l ON l.id=a.lease
                  CROSS JOIN lead_job j ON j.lease=l.id
                 WHERE j.phase IN ('release','submitted') AND {ack}
            ) WHERE newest=1 AND id IS NOT NULL
        )'''
        source = '''release_candidates r
                   CROSS JOIN lead_job j ON j.lease=r.lease
                   CROSS JOIN lease l ON l.id=j.lease'''
    else:
        # The caller selects one run using lead_job's unique run index. Do not
        # rank unrelated releases when revalidating the exact generation.
        prefix = ''
        source = f'''lead_job j JOIN lease l ON l.id=j.lease
                   JOIN request r ON r.id=(SELECT a.id FROM request a WHERE a.lease=l.id AND {ack}
                       ORDER BY a.received DESC,a.id DESC LIMIT 1)'''
    query = prefix + _CLOSE_SQL.format(candidate_source=source, _unbound_take=_UNBOUND_TAKE)
    if _has(db, 'native_dispatch'):
        mismatch = "d.phase NOT IN ('dispatched','stale') OR d.ref!=j.base"
        if page:
            # Probe the indexed lease and compute conflicting run names once:
            # native_dispatch.run is not indexed.
            query += f''' AND NOT EXISTS(SELECT 1 FROM native_dispatch d WHERE d.lease=l.id AND
                                         ({mismatch} OR d.run!=j.run))
                          AND j.run NOT IN (
                              SELECT j.run FROM native_dispatch d
                              CROSS JOIN lead_job j ON j.run=d.run
                              WHERE {mismatch} OR d.lease!=j.lease)'''
        else:
            query += f''' AND NOT EXISTS(SELECT 1 FROM native_dispatch d WHERE (d.lease=l.id OR d.run=j.run) AND
                                         ({mismatch} OR d.lease!=l.id OR d.run!=j.run))'''
    return query


def _rows(work, now, run=None, after=None):
    with _journal(work) as db:
        query = _close_query(db, page=run is None)
        if query is None:
            return []
        # Check in the same snapshot as the page, so a fenced empty result never rewinds the cursor.
        if run is None and db.execute(_UNBOUND_TAKE + ' LIMIT 1').fetchone() is not None:
            raise _IntakePending
        where, args = '', [now - RETENTION]
        if run is not None:
            where, args = ' AND j.run=?', [*args, str(work / 'runs' / run)]
        elif after is not None:
            where, args = ' AND (r.received,j.run)>(?,?)', [*args, *after]
        return db.execute(query + where + ' ORDER BY r.received,j.run LIMIT ?', (*args, SCAN_LIMIT)).fetchall()


@dataclass(frozen=True)
class Scope:
    run: Path
    attempt: Path | None = None

    @property
    def tree(self):
        return (self.attempt or self.run) / 'tree'

    @property
    def revision(self):
        return int(self.attempt.parent.name) if self.attempt is not None else None

    @property
    def index_name(self):
        key = (self.run.name, self.revision, self.attempt.name if self.attempt else None)
        return _sha(_encode(key)) + '.json'


def _frozen(db, lease, revision, current):
    if revision == current:
        return db.execute('SELECT source,source_sha FROM lead_job WHERE lease=?', (lease,)).fetchone()
    _require(0 < revision < current, 'revision is not a frozen ledger generation')
    found = []
    for name in ('lead_superseded_candidate', 'lead_cancelled_check'):
        if _has(db, name):
            source = db.execute(f'SELECT source,source_sha FROM {name} WHERE lease=? AND revision=?',
                                (lease, revision)).fetchone()
            if source is not None:
                found.append(tuple(source))
    _require(found and all(x == found[0] for x in found), 'historical frozen source missing or inconsistent')
    return found[0]


def _ledger(work, scope, now):
    with _journal(work) as db:
        query = _close_query(db)
        row = db.execute(query + ' AND j.run=?', (now - RETENTION, str(scope.run))).fetchone() if query else None
        _require(row is not None, 'exact closed generation or release ACK no longer eligible')
        current = row['revision']
        _require(type(current) is int and current >= 0, 'invalid current revision')
        revision = scope.revision if scope.attempt is not None else current
        source, digest = _frozen(db, row['lease'], revision, current)
        current_source, current_digest = ((source, digest) if revision == current else
                                          _frozen(db, row['lease'], current, current))
        research = bool(_has(db, 'research_intake') and db.execute(
            'SELECT 1 FROM research_intake WHERE lease=?', (row['lease'],)).fetchone())
        timing = {}
        if _has(db, 'lead_timing'):
            for rev in {current, revision}:
                stamps = db.execute('''SELECT check_started_at,check_finished_at,pr_confirmed_at
                    FROM lead_timing WHERE lease=? AND revision=?''', (row['lease'], rev)).fetchone()
                timing[rev] = dict(stamps) if stamps is not None else None
    # No journal is open during hashing, filesystem inspection, or network I/O.
    _require(_matches(lifecycle_publish.GAP, row['gap']) and _matches(SHA, row['base'])
             and _timestamp(row['received']) and row['reason'] in desk.REASONS, 'bad terminal ledger fields')
    for payload, sha in ((source, digest), (current_source, current_digest)):
        if payload is not None or sha is not None:
            _require(isinstance(payload, bytes) and 0 < len(payload) <= FILE_LIMIT and _matches(DIGEST, sha)
                     and _sha(payload) == sha, 'frozen source digest mismatch')
    _require((current == 0) == (current_source is None), 'current generation has inconsistent frozen source')
    _require(scope.attempt is None or source is not None, 'no exact source for lifecycle attempt')
    _require(current_digest == row['source_sha'], 'frozen current source changed')
    for stamps in timing.values():
        _require(stamps is None or all(v is None or _timestamp(v) and v <= row['received']
                                     for v in stamps.values()), 'bad lifecycle timing')
    return row, source, digest, current_source, research, timing.get(revision), timing.get(current)


def _git(path, *args, allowed=(0,), timeout=45):
    result = subprocess.run(['git', '--no-optional-locks', '-c', 'core.hooksPath=/dev/null',
                             '-c', 'core.fsmonitor=false', '-c', 'core.untrackedCache=false',
                             '-c', 'core.preloadIndex=false', '-c', 'core.ignoreStat=false',
                             '-c', 'core.trustctime=true', '-c', 'core.checkStat=default',
                             '-c', 'core.excludesFile=/dev/null', '-C', path, *args],
                            env={'PATH': os.environ.get('PATH', os.defpath),
                                 'LC_ALL': 'C', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
                                 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1', 'GIT_ALLOW_PROTOCOL': ''},
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=timeout, check=False)
    _require(result.returncode in allowed, 'local Git rejected exact tree or object check')
    return result.stdout, result.returncode


def _accepted(base, pin):
    _require(_git(base, 'cat-file', '-t', pin)[0] == b'commit\n' and
             _git(base, 'cat-file', '-t', pin + '^{tree}')[0] == b'tree\n', 'accepted commit tree is unavailable')
    _git(base, 'merge-base', '--is-ancestor', pin, UPSTREAM)


def _ready(ready, row, path, source):
    _require(isinstance(ready, dict) and ready.keys() in (
        lifecycle_publish.READY_FIELDS, lifecycle_publish.READY_FIELDS | {'validation'}), 'invalid readiness fields')
    blob = hashlib.sha1(b'blob %d\0' % len(source) + source).hexdigest()
    _require((ready['base'], ready['gap'], ready['path'], ready['git_blob']) ==
             (row['base'], row['gap'], path, blob) and ready['mode'] in ('check', 'refute')
             and ready.get('validation', 'pinned-build') == 'pinned-build' and _utc(ready['ready_at'])
             and _matches(SHA, ready['verifier']) and _matches(DIGEST, ready['statement_sha256']),
             'readiness does not match the exact frozen assignment')
    return blob


def _publication(base, row, source, path, timing):
    if row['phase'] == 'release':
        _require(row['commit_sha'] is None and row['pr'] is None and row['reason'] != 'submitted',
                 'publication outcome not established')
    else:
        _require(row['reason'] == 'submitted' and source is not None and row['ready'] is not None
                 and type(row['pr']) is int and row['pr'] > 0 and _matches(SHA, row['commit_sha'])
                 and timing is not None and _timestamp(timing['pr_confirmed_at']), 'missing exact PR confirmation')
    if row['ready'] is None:
        return None
    _require(source is not None, 'ledger readiness has no frozen source')
    ready = _object(row['ready'])
    blob = _ready(ready, row, path, source)
    _accepted(base, ready['verifier'])
    if row['phase'] == 'submitted':
        commit, pin = row['commit_sha'], row['base']
        _require(_git(base, 'rev-list', '--parents', '-1', commit)[0] == f'{commit} {pin}\n'.encode()
                 and _git(base, 'diff-tree', '-r', '--no-commit-id', '--no-renames', '--name-status',
                          '-z', pin, commit)[0] == b'A\0' + path.encode() + b'\0'
                 and _git(base, 'ls-tree', '-z', commit, '--', path)[0] ==
                 f'100644 blob {blob}\t{path}\0'.encode(), 'confirmed PR commit differs from frozen candidate')
    return ready


def _mount_lines(proc):
    with (proc / 'mountinfo').open('rb') as info:
        for line in info:
            try:
                head, tail = line.rstrip(b'\n').split(b' - ', 1)
                fields, mount = head.split(), tail.split()
                if len(fields) < 6 or len(mount) != 3:
                    raise ValueError
            except ValueError:
                raise Retain('unrecognized mount information') from None
            yield fields, mount


def _unescape(value):
    return re.sub(rb'\\([0-7]{3})', lambda match: bytes([int(match[1], 8)]), value)


def _root_visibility(paths):
    """Ask the host's read-only broker about this exact canonical production scope."""
    if len(paths) != 2:
        return 'unknown'
    run, stage = paths
    if (not _matches(NAME, run.name) or
            paths != (VISIBILITY_WORK / 'runs' / run.name, VISIBILITY_WORK / 'verify/lifecycle' / run.name)):
        return 'unknown'
    try:
        if any(path.resolve(strict=True) != path for path in paths):
            return 'unknown'
        info = VISIBILITY_SOCKET.lstat()
        parent = VISIBILITY_SOCKET.parent.lstat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0 or
                not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o022):
            return 'unknown'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(30)
            peer.connect(str(VISIBILITY_SOCKET))
            pid, uid, _ = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != 0 or pid <= 0:
                return 'unknown'
            peer.sendall(run.name.encode('ascii') + b'\n')
            peer.shutdown(socket.SHUT_WR)
            reply = b''
            while len(reply) <= 32:
                part = peer.recv(33 - len(reply))
                if not part:
                    break
                reply += part
            if reply in (b'clear\n', b'busy\n'):
                return reply[:-1].decode('ascii')
    except (OSError, ValueError):
        pass
    return 'unknown'


def _references(paths, *, proc=Path('/proc')):
    prefixes = tuple(os.fsencode(p) for p in paths)
    own_mounts = list(_mount_lines(proc / 'self'))
    proc_mounts = [(fields, mount) for fields, mount in own_mounts if fields[4] == b'/proc']
    visible = (len(proc_mounts) == 1 and proc_mounts[0][0][3] == b'/' and proc_mounts[0][1][0] == b'proc'
               and all(option in (b'hidepid=0', b'hidepid=off') or not option.startswith((b'hidepid=', b'subset='))
                       for option in proc_mounts[0][1][2].split(b',')))
    uncertainty = None if visible else 'host proc visibility is not established'

    def beneath(value):
        return any(value == p or value.startswith(p + b'/') for p in prefixes)

    def mount_ref(fields, mount):
        return (beneath(_unescape(fields[4])) or beneath(_unescape(fields[3]))
                or any(p in _unescape(mount[2]) for p in prefixes))

    _require(not any(mount_ref(fields, mount) for fields, mount in own_mounts), 'nested mount references scope')
    uid = str(os.getuid()).encode()
    try:
        pids = list(proc.iterdir())
    except OSError:
        raise VisibilityUnknown('host proc visibility is not established') from None
    for pid in pids:
        if not pid.name.isdecimal():
            continue
        try:
            status = (pid / 'status').read_bytes().splitlines()
            uids = next(line.split()[1:] for line in status if line.startswith(b'Uid:'))
            state = next(line.split()[1] for line in status if line.startswith(b'State:'))
            if len(uids) != 4:
                uncertainty = uncertainty or 'unrecognized process credentials'
                continue
            if uid not in uids or state in (b'Z', b'X'):
                continue
            with (pid / 'cmdline').open('rb') as command:
                args = command.read(2 * 1024 * 1024 + 1)
            _require(not any(p in args for p in prefixes), 'a process command references scope')
            if len(args) > 2 * 1024 * 1024:
                uncertainty = uncertainty or 'a process command could not be fully inspected'
            for link in ('cwd', 'root', 'exe'):
                target = os.fsencode(os.readlink(pid / link)).removesuffix(b' (deleted)')
                _require(not beneath(target), 'a process path references scope')
            for fd in (pid / 'fd').iterdir():
                try:
                    target = os.fsencode(os.readlink(fd)).removesuffix(b' (deleted)')
                except FileNotFoundError:
                    continue  # A closed descriptor no longer holds a reference.
                _require(not beneath(target), 'an open file references scope')
            with (pid / 'maps').open('rb') as maps:
                _require(not any(any(p in line for p in prefixes) for line in maps), 'a mapped file references scope')
            _require(not any(mount_ref(fields, mount) for fields, mount in _mount_lines(pid)),
                     'another mount namespace references scope')
        except (FileNotFoundError, ProcessLookupError):
            try:
                (pid / 'stat').lstat()
            except (FileNotFoundError, ProcessLookupError):
                continue
            uncertainty = uncertainty or 'a live process could not be inspected'
        except (OSError, StopIteration, IndexError):
            uncertainty = uncertainty or 'a visible process could not be inspected'
    if uncertainty is not None:
        verdict = _root_visibility(paths) if proc == Path('/proc') else 'unknown'
        if verdict == 'clear':
            return
        if verdict == 'busy':
            raise Retain('root process visibility confirms an active scope reference')
        raise VisibilityUnknown(uncertainty)


def _children(path, *, optional=False):
    try:
        with archive_storage._directory(path) as fd, os.scandir(fd) as entries:
            result = []
            for entry in entries:
                _require(len(result) < ATTEMPT_LIMIT, 'scope directory exceeds inspection bound')
                result.append(entry.name)
            return sorted(result)
    except FileNotFoundError:
        if optional:
            return []
        raise


def _attempts(root):
    result = []
    for rev in _children(root, optional=True):
        _require(_matches(REVISION, rev), 'unknown lifecycle revision directory')
        for name in _children(root / rev):
            if not name.startswith('attempt.'):
                continue
            _require(len(result) < ATTEMPT_LIMIT and _matches(ATTEMPT, name), 'unrecognized or excessive attempts')
            attempt = root / rev / name
            info = _owned_dir(attempt)
            _require(not info.st_mode & 0o077, 'attempt directory is not private')
            result.append(attempt)
    return result


def _unit_record(path, digest=None):
    raw, created = _plain(path / 'check-unit.json', limit=8192)
    record = _object(raw)
    _require(checker_admission._valid_custody_record(record, path.name) and record.get('status') == 'reaped'
             and record.get('outcome') == 'exited' and 'fault' in record and record['fault'] is None
             and 'oom_result' not in record and type(record.get('launcher_status')) is int
             and record['launcher_status'] == 0 and _matches(checker_unit.ID, record.get('invocation'))
             and record['invocation'] != '0' * 32 and record['owner_invocation'] != '0' * 32 and
             (digest is None or record['source_sha256'] == digest), 'checker custody is not positively reaped')
    unit = record['unit']
    cgroup = f'/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/pnp.slice/pnp-heavy.slice/{checker_unit.SLICE}/{unit}'
    before = record.get('before_stop')
    _require(record['cgroup'] == cgroup and isinstance(before, dict) and before.keys() == set(checker_unit.UNIT_FIELDS)
             and checker_unit._terminal(before) and before['Id'] == unit and before['LoadState'] == 'loaded'
             and before['InvocationID'] == record['invocation'] and before['ControlGroup'] in ('', cgroup)
             and before['ExecMainCode'] == '1' and (before['Result'], before['ExecMainStatus']) in (
                 ('success', '0'), ('exit-code', '1'), ('exit-code', '124')), 'checker exit does not establish exact custody')
    summary = {key: record[key] for key in ('status', 'outcome', 'fault', 'unit', 'cgroup', 'attempt', 'boot_id',
                                            'source_sha256', 'invocation', 'owner_invocation', 'memory_bytes', 'swap_bytes')}
    return summary | {'exit_status': int(before['ExecMainStatus'])}, created


def _inactive(record):
    manager = checker_unit._Manager()
    state = manager.show(record['unit'], checker_unit.UNIT_FIELDS)
    _require(state is not None and state['Id'] == record['unit'] and state['ActiveState'] == 'inactive'
             and checker_unit._terminal(state) and state['ControlGroup'] == '' and (
                 (state['LoadState'] == 'not-found' and state['InvocationID'] in ('', '0' * 32))
                 or (state['LoadState'] == 'loaded' and state['InvocationID'] == record['invocation'])),
             'matching checker unit is not confirmed inactive')
    cgroup = checker_unit.CGROUP
    _require(stat.S_ISREG((cgroup / 'cgroup.controllers').lstat().st_mode), 'unified cgroup is unavailable')
    try:
        with archive_storage._directory(cgroup / record['cgroup'].lstrip('/')):
            pass
    except FileNotFoundError:
        return
    raise Retain('checker cgroup is not confirmed absent')


BUILT_MODULE = re.compile(r'([^./][^/]*)\.(?:olean(?:\.private|\.server)?|ilean|trace|setup\.json|'
                          r'c(?:\.o(?:\.export)?)?|bc)(?:\.hash|\.trace)?')


def _reraise(exc):
    raise exc


def _generated(lake, work):
    for child in _children(lake, optional=True):
        path = lake / child
        if child == 'packages':
            _require(path.is_symlink() and path.resolve(strict=True).is_dir()
                     and path.resolve(strict=True) == (work / 'runtime/packages').resolve(strict=True),
                     'unexpected Lake packages link')
            continue
        _require(child in ('build', 'config') and stat.S_ISDIR(path.lstat().st_mode), 'unexpected Lake content')
        for directory, dirs, files in os.walk(path, onerror=_reraise):
            root = Path(directory)
            for name in dirs:
                _require(stat.S_ISDIR((root / name).lstat().st_mode), 'unexpected generated directory type')
            for name in files:
                info = (root / name).lstat()
                _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                         and not info.st_mode & 0o022, 'unexpected generated file type or owner')
                rel = (root / name).relative_to(lake)
                if re.fullmatch(r'config/[0-9]+/lakefile\.olean(?:\.trace|\.hash)?', rel.as_posix()) or (
                        re.fullmatch(r'build/bin/checklemma(?:\.hash|\.trace|\.rsp)?', rel.as_posix())):
                    continue
                match = BUILT_MODULE.fullmatch(name)
                if rel.parts[:3] == ('build', 'lib', 'lean'):
                    parents = rel.parts[3:-1]
                elif rel.parts[:2] == ('build', 'ir'):
                    parents = rel.parts[2:-1]
                else:
                    raise Retain('unknown file inside Lake cache')
                _require(match is not None and stat.S_ISREG(
                    (lake.parent.joinpath(*parents, match[1] + '.lean')).lstat().st_mode),
                    'Lake artifact has no exact staged Lean source')


def _git_layout(work, base, tree):
    # The sandbox staging repo must not hide unique objects, refs, or local Git rules.
    dotgit = tree / '.git'
    _owned_dir(dotgit)
    alternates, _ = _plain(dotgit / 'objects/info/alternates', limit=4096)
    cache = work / 'verifier-objects.git'
    for directory in ('objects', 'objects/info', 'objects/pack'):
        _owned_dir(cache / directory)
    _require(alternates == os.fsencode(cache / 'objects') + b'\n' and
             not {'alternates', 'http-alternates'}.intersection(_children(cache / 'objects/info')),
             'unexpected staged Git alternates')
    _require(_children(dotgit / 'objects') == ['info', 'pack'] and
             _children(dotgit / 'objects/info') == ['alternates'] and not _children(dotgit / 'objects/pack'),
             'staged Git repository has local objects')
    allowed = {'HEAD', 'config', 'config.worktree', 'index', 'info/sparse-checkout', 'logs/HEAD',
               'refs/remotes/upstream/main', 'logs/refs/remotes/upstream/main', 'objects/info/alternates'}
    for directory, dirs, files in os.walk(dotgit, onerror=_reraise):
        root = Path(directory)
        for name in dirs:
            _require(stat.S_ISDIR((root / name).lstat().st_mode), 'linked directory in staged Git metadata')
        for name in files:
            file = root / name
            meta = file.lstat()
            _require(str(file.relative_to(dotgit)) in allowed and stat.S_ISREG(meta.st_mode)
                     and meta.st_uid == os.getuid() and meta.st_nlink == 1 and not meta.st_mode & 0o022,
                     'unexpected staged Git metadata')
    config = b'core.repositoryformatversion\n0\0core.filemode\ntrue\0core.bare\nfalse\0core.logallrefupdates\ntrue\0'
    observed = _git(base, 'config', '--file', dotgit / 'config', '--no-includes', '--null', '--list')[0]
    sparse = observed == config + b'extensions.worktreeconfig\ntrue\0'
    _require(observed == config or sparse, 'staged Git configuration is not exact')
    if sparse:
        settings = _git(base, 'config', '--file', dotgit / 'config.worktree', '--no-includes', '--null', '--list')[0]
        prefix = lifecycle_publish.SPARSE_OUTSIDE
        patterns, _ = _plain(dotgit / 'info/sparse-checkout', limit=len(prefix) + 64 * 1024)
        paths = patterns[len(prefix):].split(b'\n')
        _require(settings == b'core.sparsecheckout\ntrue\0core.sparsecheckoutcone\nfalse\0'
                 and patterns.startswith(prefix) and paths.pop() == b''
                 and all(lifecycle_publish.OUTSIDE_PATTERN.fullmatch(path) for path in paths)
                 and paths == sorted(set(paths)), 'staged sparse checkout configuration is not exact')
    else:
        _require(not any((dotgit / name).exists() for name in ('info/sparse-checkout', 'config.worktree')),
                 'unqualified sparse checkout metadata')
    refs = _git(tree, 'for-each-ref', '--format=%(refname)')[0]
    _require(refs == (UPSTREAM + '\n').encode(), 'staged Git repository has unexpected refs')
    return sparse


def _tree(work, base, scope, row, path, source, cutoff):
    if scope.attempt is None:
        return None  # Lead archival is evidence only; legacy prune owns its linked checkout.
    tree, pin = scope.tree, row['base']
    identity = _owned_dir(tree)
    _require(identity.st_mtime <= cutoff, 'attempt tree is younger than retention')
    sparse = _git_layout(work, base, tree)
    _require(_git(tree, 'rev-parse', '--verify', 'HEAD^{commit}')[0] == (pin + '\n').encode()
             and _git(tree, 'symbolic-ref', '-q', 'HEAD', allowed=(0, 1))[1] == 1,
             'tree is not detached at exact accepted pin')
    flags, _ = _git(tree, 'ls-files', '-v', '-z')
    for entry in flags.split(b'\0')[:-1]:
        _require(entry[:2] in (b'H ', b'S '), 'tree has hidden index changes')
        if entry.startswith(b'S '):
            _require(sparse and entry.startswith(b'S lean/PEqualNP/Outside/')
                     and not os.path.lexists(tree / os.fsdecode(entry[2:])), 'unexpected sparse checkout content')
    status = _git(tree, 'status', '--porcelain=v1', '-z', '--ignored=matching', '--untracked-files=all',
                  '--ignore-submodules=none', '--no-renames')[0].split(b'\0')
    candidate = b'?? ' + path.encode()
    actual, _ = _plain(tree / path)
    _require(actual == source and candidate in status, 'tree source differs from frozen ledger bytes')
    _require(set(status) <= {b'', b'!! lean/.lake/', candidate}, 'tree contains unknown changed or untracked content')
    _generated(tree / 'lean/.lake', work)
    _require(_signature(_owned_dir(tree)) == _signature(identity), 'tree changed during inspection')
    return _signature(identity)


@dataclass
class Snapshot:
    identity: dict
    files: dict
    tree: tuple | None
    roots: tuple
    visibility_error: str | None = None


def _diagnostics(base, scope, row, path, source, ledger_ready, research, attempts, evidence, attempt_source, cutoff):
    files = {}
    for name in ('work.md', 'brief.md'):
        data, _ = _plain(scope.run / name, optional=research)
        if data is not None:
            files[f'run/{name}'] = data
    data, _ = _plain(scope.run / 'check.log', optional=True)
    if data is not None:
        files['run/check.log'] = data
    data, _ = _plain(scope.run / 'ready.json', optional=True, limit=8192)
    if data is not None:
        _require(source is not None, 'run readiness cannot be bound to frozen source')
        ready = _object(data)
        _ready(ready, row, path, source)
        if ledger_ready is not None:
            _require(ready == ledger_ready, 'run readiness disagrees with the ledger')
        files['run/ready.json'] = _encode(ready)
    if scope.attempt is None:
        return files

    attempt = scope.attempt
    _require(attempt in attempts and evidence is not None, 'exact lifecycle attempt is missing')
    custody, observed = evidence
    _require(observed <= cutoff and _owned_dir(attempt).st_mtime <= cutoff, 'checker attempt is younger than retention')
    files['attempt/check-unit.json'] = _encode(custody)
    log, stamp = _plain(attempt / 'check.log')
    _require(stamp <= cutoff, 'check log is younger than retention')
    files['attempt/check.log'] = log
    raw, stamp = _plain(attempt / 'check-timings.json', limit=8192)
    timing = _object(raw)
    _require(stamp <= cutoff and timing.keys() == {'staging_s', 'sandbox_s'}
             and all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in timing.values()),
             'invalid or recent checker timing')
    files['attempt/check-timings.json'] = _encode(timing)
    raw, stamp = _plain(attempt.parent / 'publisher-ready.json', optional=True, limit=8192)
    if raw is not None:
        record = _object(raw)
        _require(record.keys() == {'attempt', 'ready'} and _matches(ATTEMPT, record['attempt'])
                 and attempt.parent / record['attempt'] in attempts, 'unbound checker readiness')
        if record['attempt'] == attempt.name:
            _require(attempt_source is not None, 'checker readiness has no scoped frozen source')
            _ready(record['ready'], row, path, attempt_source)
            if scope.revision != row['revision']:
                _accepted(base, record['ready']['verifier'])
            _require(stamp <= cutoff and custody['exit_status'] == 0 and
                     (scope.revision != row['revision'] or ledger_ready is None or ledger_ready == record['ready']),
                     'checker readiness differs from ledger')
            files['attempt/publisher-ready.json'] = _encode(record)
    if custody['exit_status'] == 0:
        _require('attempt/publisher-ready.json' in files, 'successful checker has no exact readiness selection')
    return files


def _inspect(work, scope, now):
    if not os.path.lexists(scope.run):
        raise Retain('lead run missing; retain scope pending custody reconciliation')
    _owned_dir(scope.run)
    row, source, digest, latest, research, timing, current_timing = _ledger(work, scope, now)
    base = work / 'proofs'
    _owned_dir(base / '.git')
    _accepted(base, row['base'])
    path = 'lean/PEqualNP/Outside/' + row['gap'].replace('-', '_') + '.lean'
    ready = _publication(base, row, latest, path, current_timing)
    stage = work / 'verify/lifecycle' / scope.run.name
    roots = (scope.run, stage)
    # Reject current or cross-namespace mounts before walking any tree or attempt.
    visibility_error = None
    try:
        _references(roots)
    except VisibilityUnknown as exc:
        visibility_error = str(exc)
    attempts = _attempts(stage)
    evidence = None
    for attempt in attempts:
        record = _unit_record(attempt, digest if attempt == scope.attempt else None)
        _inactive(record[0])
        if attempt == scope.attempt:
            evidence = record
    files = _diagnostics(base, scope, row, path, latest, ready, research, attempts, evidence, source, now - RETENTION)
    if source is not None:
        files['frozen/candidate.lean'] = source
    if timing is not None:
        files['ledger/timing.json'] = _encode(timing)
    if ready is not None and (scope.attempt is None or scope.revision == row['revision']):
        files['ledger/readiness.json'] = _encode(ready)
    for name, content in files.items():
        if name != 'attempt/check-unit.json':
            _require(not PRIVATE.search(content) and os.fsencode(row['lease']) not in content,
                     'allowlisted evidence may contain a private identifier or credential')
    tree = _tree(work, base, scope, row, path, source, now - RETENTION)
    identity = {
        'kind': 'lead' if scope.attempt is None else 'attempt',
        'run': scope.run.name, 'revision': row['revision'] if scope.attempt is None else scope.revision,
        'attempt': scope.attempt.name if scope.attempt is not None else None,
        'gap': row['gap'], 'path': path, 'pin': row['base'], 'source_sha256': digest,
        'release_ack': {'request_id_sha256': _sha(os.fsencode(row['ack'])), 'received': row['received'],
                        'outcome': row['outcome'], 'status': row['status'], 'reason': row['reason']},
        'publication': {'revision': row['revision'], 'source_sha256': row['source_sha'],
                        'commit': row['commit_sha'], 'pr': row['pr'],
                        'confirmed_at': current_timing['pr_confirmed_at'] if current_timing else None},
    }
    return Snapshot(identity, files, tree, roots, visibility_error)


MEMBERS = {
    'run/work.md', 'run/brief.md', 'run/check.log', 'run/ready.json', 'frozen/candidate.lean',
    'attempt/check-unit.json', 'attempt/check.log', 'attempt/check-timings.json', 'attempt/publisher-ready.json',
    'ledger/readiness.json', 'ledger/timing.json',
}


def _manifest(snapshot):
    return {'version': 1, 'identity': snapshot.identity,
            'members': {name: {'sha256': _sha(data), 'size': len(data)} for name, data in snapshot.files.items()}}


def _bundle(archive, snapshot):
    entries = snapshot.files | {'manifest.json': _encode(_manifest(snapshot))}
    _require(snapshot.files.keys() <= MEMBERS and 0 < sum(map(len, entries.values())) <= BUNDLE_LIMIT,
             'archive members exceed evidence allowlist or bounds')
    with tarfile.open(archive, 'x', format=tarfile.USTAR_FORMAT) as bundle:
        for name, data in sorted(entries.items()):
            item = tarfile.TarInfo(name)
            item.mode, item.size = 0o600, len(data)
            bundle.addfile(item, io.BytesIO(data))


def _restore(archive, directory, snapshot):
    """Prove exact restore by allowlisting every name and reading back every restored member."""
    expected = _manifest(snapshot)
    allowed = expected['members'].keys() | {'manifest.json'}
    seen = set()
    directory.mkdir(mode=0o700)
    with tarfile.open(archive, 'r:') as bundle:
        for member in bundle:
            _require(member.name in allowed - seen and member.type == tarfile.REGTYPE and
                     not member.pax_headers and member.size <= FILE_LIMIT, 'unsafe restore member')
            source = bundle.extractfile(member)
            _require(source is not None, 'cannot read restore member')
            with source:
                data = source.read()
            target = directory / member.name
            target.parent.mkdir(mode=0o700, exist_ok=True)
            with target.open('xb') as restored:
                restored.write(data)
            data = _plain(target)[0]
            if member.name == 'manifest.json':
                _require(_object(data) == expected, 'restored manifest does not match closed scope')
            else:
                entry = expected['members'][member.name]
                _require({'sha256': _sha(data), 'size': len(data)} == entry,
                         'restored member hash or size differs')
            seen.add(member.name)
    _require(seen == allowed, 'restore is missing exact archive members')


@dataclass(frozen=True)
class Destination:
    bucket: str
    prefix: str
    expected_bucket_owner: str
    aws: Path
    write_floor: float


def _verified(result, proof, *, destination, sha, size):
    data = _object(_plain(proof, limit=8192)[0])
    expected = {'bucket': destination.bucket, 'key': f'{destination.prefix}/sha256/{sha}',
                'sha256': sha, 'size': size, 'evidence': str(proof),
                'expected_bucket_owner': destination.expected_bucket_owner}
    _require(isinstance(result, dict) and all(result.get(k) == v for k, v in expected.items())
             and type(result['size']) is int and isinstance(result.get('version_id'), str)
             and 0 < len(result['version_id']) <= 1024 and result['version_id'] != 'null'
             and _utc(result.get('verified_at')) and data['state'] == 'verified'
             and data['server_side_encryption'] == 'AES256'
             and all(data.get(k) == v for k, v in result.items()), 'S3 exact version restore proof is not verified')
    return expected | {'version_id': result['version_id'], 'verified_at': result['verified_at'],
                       'server_side_encryption': 'AES256'}


def _delete(scope, snapshot):
    if snapshot.tree is None:
        return
    _references(snapshot.roots)
    parent = scope.tree.parent
    with archive_storage._directory(parent) as fd:
        info = os.stat('tree', dir_fd=fd, follow_symlinks=False)
        _require(stat.S_ISDIR(info.st_mode) and _signature(info) == snapshot.tree,
                 'tree identity changed after S3 verification')
        _require(scope.attempt is not None and shutil.rmtree.avoids_symlink_attacks,
                 'secure attempt tree removal unavailable')
        shutil.rmtree('tree', dir_fd=fd)
        os.fsync(fd)


def _publish(work, state, scope, snapshot, destination, clock):
    from s3_archive_store import ArchiveStoreError, publish

    _require(clock() >= destination.write_floor, 'S3 first-write floor has not elapsed')
    with tempfile.TemporaryDirectory(prefix='.bundle.', dir=state) as tmp:
        directory = Path(tmp)
        archive = directory / 'evidence.tar'
        _bundle(archive, snapshot)
        _restore(archive, directory / 'restore', snapshot)
        with archive.open('rb') as file:
            sha = hashlib.file_digest(file, 'sha256').hexdigest()
            size = os.fstat(file.fileno()).st_size
        # Keep the S3 proof and published index outside the removable scope.
        proof = state / f's3-{sha}.json'
        try:
            receipt = publish(archive, bucket=destination.bucket, prefix=destination.prefix,
                              expected_bucket_owner=destination.expected_bucket_owner, aws=destination.aws,
                              evidence=proof)
        except ArchiveStoreError:
            raise ArchiveError('S3 publication or exact-version GET failed') from None
        verified = _verified(receipt, proof, destination=destination, sha=sha, size=size)
        # The shared store checks SHA-256 of the complete downloaded version. The
        # bytes checked above by local member restore are therefore those same bytes.
        evidence = {'version': 1, 'identity': snapshot.identity, 's3': verified}
        _write_json(state / f'receipt-{sha}.json', evidence)
        _write_json(state / scope.index_name, evidence)
        fresh = _inspect(work, scope, clock())
        _require((fresh.identity, fresh.files, fresh.tree) == (snapshot.identity, snapshot.files, snapshot.tree),
                 'scope changed after exact-version S3 verification')
        if scope.attempt is not None and (snapshot.visibility_error or fresh.visibility_error):
            raise ArchiveError('S3 exact version verified; tree retained: inspect host proc visibility and retry')
        _delete(scope, fresh)


def _fault(state, exc, scope=None):
    reason = (str(exc) if type(exc) in (Retain, ArchiveError, VisibilityUnknown) else type(exc).__name__)
    event = {'at': time.time(), 'fault': reason}
    if scope is not None:
        event['scope'] = scope.index_name
    try:
        if state is not None:
            path = state / 'faults.json'
            data = _plain(path, optional=True, limit=128 * 1024)[0]
            prior = _object(data).get('events', []) if data is not None else []
            _write_json(path, {'events': [*prior[-127:], event]})
    finally:
        print(f'prune fault: workspace archive: {reason}', flush=True)


def _scopes(work, row, exact_attempt, kind):
    run = Path(row['run'])
    _require(run.parent == work / 'runs' and _matches(NAME, run.name), 'invalid ledger run path')
    if exact_attempt is not None:
        _require(re.fullmatch(r'[1-9][0-9]{0,8}/attempt\.[a-z0-9_]{1,32}', exact_attempt),
                 'invalid exact attempt path')
        yield Scope(run, work / 'verify/lifecycle' / run.name / exact_attempt)
        return
    if kind != 'lead':
        for attempt in _attempts(work / 'verify/lifecycle' / run.name):
            if os.path.lexists(attempt / 'tree'):
                yield Scope(run, attempt)
    if kind != 'attempt':
        yield Scope(run)


_FAULTS = (ArchiveError, OSError, ValueError, KeyError, TypeError, RecursionError, sqlite3.Error,
           subprocess.SubprocessError, tarfile.TarError, desk.DeskError, checker_unit.UnitFault, ImportError)


def _scan_page(work, state, destination, run, exact_attempt, kind, cursor, clock):
    # None means this page made no publish attempt; only then may the other lane run.
    try:
        rows = _rows(work, clock(), run, cursor)
        retained = None
        for row in rows:
            before_row = cursor
            cursor = row['received'], row['run']
            try:
                if run is None:
                    lead = Path(row['run'])
                    if lead.is_symlink() or not os.path.lexists(lead):
                        retained = retained or (Scope(lead), Retain(
                            'lead run missing or redirected; retained pending custody reconciliation'))
                        continue
                for scope in _scopes(work, row, exact_attempt, kind):
                    if scope.attempt is None and os.path.lexists(work / STATE / scope.index_name):
                        continue
                    try:
                        snapshot = _inspect(work, scope, clock())
                    except Retain as exc:
                        if run is not None or scope.attempt is not None:
                            retained = retained or (scope, exc)
                        continue
                    if destination is None:
                        plan = snapshot.identity | {'eviction': (
                            'not-applicable' if scope.attempt is None else
                            'blocked: ' + snapshot.visibility_error if snapshot.visibility_error else 'eligible')}
                        print(_encode(plan).decode().rstrip(), flush=True)
                    else:
                        try:
                            _publish(work, state, scope, snapshot, destination, clock)
                        except _FAULTS as exc:
                            _fault(state, exc, scope)
                            return cursor, False
                        label = 'checker attempt; tree reclaimed' if scope.attempt is not None else 'lead evidence only'
                        print(f'workspace archive verified {scope.index_name} ({label})', flush=True)
                    # Revisit this row: it may have another checker attempt.
                    return before_row, True
            except Retain as exc:
                if run is not None:
                    _fault(state, exc)
        if retained is not None:
            retained_scope, exc = retained
            _fault(state, exc, retained_scope)
    except _FAULTS as exc:
        _fault(state, exc)
        return cursor, False
    return cursor if len(rows) == SCAN_LIMIT else None, None


def _pass(work, destination, run, exact_attempt, cursors, order, clock):
    work = Path(work)
    _owned_dir(work)
    with ExitStack() as held:
        busy = 'another run cleanup is active'
        if destination is not None:
            try:
                held.enter_context(desk._desk_lock(work, 'run-prune.lock', busy))
            except desk.DeskError as exc:
                if exc.args != (busy,):
                    raise
                print('workspace archive deferred: shared run-prune.lock busy', flush=True)
                return None
        state = None if destination is None else _private_state(work / STATE)
        for kind in order:
            try:
                cursors[kind], done = _scan_page(work, state, destination, run, exact_attempt, kind, cursors[kind], clock)
            except _IntakePending:
                print('workspace archive deferred: unassigned intake unresolved', flush=True)
                return None
            if done is not None:
                return done
    return False


def sweep(work, *, destination=None, run=None, exact_attempt=None, after=None, clock=time.time):
    """Inspect a bounded ledger page; publish at most one qualified scope."""
    cursors = {None: after}
    done = _pass(work, destination, run, exact_attempt, cursors, (None,), clock)
    return cursors[None], bool(done)


def _watch(work, destination, run, exact_attempt, *, clock=time.time, sleep=time.sleep):
    order = ('attempt', 'lead') if run is None else (None,)
    cursors = dict.fromkeys(order)
    while True:
        try:
            if _pass(work, destination, run, exact_attempt, cursors, order, clock) is not None:
                order = order[::-1]
        except _FAULTS as exc:
            _fault(None, exc)
        sleep(WATCH_INTERVAL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('plan', 'apply', 'watch'))
    parser.add_argument('--work', type=Path, default=desk.WORK)
    parser.add_argument('--run', help='exact run basename')
    parser.add_argument('--attempt', help='exact REVISION/attempt.ID under --run')
    parser.add_argument('--bucket')
    parser.add_argument('--prefix')
    parser.add_argument('--expected-bucket-owner')
    parser.add_argument('--aws', type=Path)
    parser.add_argument('--first-write-not-before-utc')
    args = parser.parse_args()
    if args.run and not _matches(NAME, args.run):
        parser.error('expected an exact run basename')
    if args.attempt and (not args.run or not re.fullmatch(r'[1-9][0-9]{0,8}/attempt\.[a-z0-9_]{1,32}', args.attempt)):
        parser.error('expected --run and exact REVISION/attempt.ID')
    config = (args.bucket, args.prefix, args.expected_bucket_owner, args.aws, args.first_write_not_before_utc)
    destination = None
    if args.mode == 'plan':
        if any(value is not None for value in config):
            parser.error('plan is local and takes no S3 configuration')
    else:
        if not all(config) or not re.fullmatch(r'[0-9]{12}', args.expected_bucket_owner) or not (
                args.aws.is_absolute() and _utc(args.first_write_not_before_utc)):
            parser.error('apply/watch require bucket, prefix, 12-digit owner, absolute AWS CLI and UTC write floor')
        floor = dt.datetime.fromisoformat(args.first_write_not_before_utc).timestamp()
        destination = Destination(args.bucket, args.prefix, args.expected_bucket_owner, args.aws, floor)
        os.nice(10)
    os.umask(0o077)
    work = args.work.absolute()
    if args.mode == 'watch':
        _watch(work, destination, args.run, args.attempt)
        return
    try:
        _, done = sweep(work, destination=destination, run=args.run, exact_attempt=args.attempt)
    except _FAULTS as exc:
        _fault(None, exc)
        done = False
    if not done:
        parser.exit(1, 'no workspace scope completed\n')


if __name__ == '__main__':
    main()
