"""Archive our desk journal and the public board as separate passive data sources."""
import argparse
from contextlib import closing
from datetime import datetime
import fcntl
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from selectors import DefaultSelector, EVENT_READ
import sqlite3
import subprocess
from tempfile import NamedTemporaryFile
import time

from frontier import COLLECTION, WORK, encode, get, journal, put
from frontier_grants import valid_gap

BOARD_TIME, BOARD_BYTES = 40, 4 * 1024 * 1024
ROW_TIME, ROW_BYTES = 12, 1024 * 1024
_STATUS = b'\n200'
BOARD_POLL, DESK_POLL = 300, 15
DESK_BATCH, PENDING_BATCH = 1024, 64
JOURNAL_DDL = """
CREATE TABLE IF NOT EXISTS desk_request_observation (
    source_row INTEGER PRIMARY KEY, action TEXT NOT NULL, mode TEXT, gap TEXT,
    sent REAL NOT NULL, received REAL, http_status INTEGER, outcome TEXT,
    sampled INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS desk_request_pending ON desk_request_observation(sampled,source_row)
    WHERE outcome IS NULL;
"""
BOARD_DDL = """CREATE TABLE IF NOT EXISTS desk_board_capture (
    board_sha256 TEXT PRIMARY KEY, observed_at TEXT NOT NULL, open_gaps INTEGER NOT NULL
) WITHOUT ROWID"""
OUTCOMES = frozenset(('rate_limited', 'gone', 'empty', 'already_held', 'released', 'renewal_expired',
                      'superseded_renewal', 'empty_holding', 'not_applied', 'inactive'))


def _read_public(path: str, timeout: int, cap: int) -> bytes:
    # Accept identity only: do not let an HTTP content encoding expand the bounded body.
    # Enforce the cap at the pipe too, independently of the curl version and Content-Length.
    deadline = time.monotonic() + timeout
    args = ['curl', '-q', '--proto', '=https', '--noproxy', '*', '--silent', '--fail',
            '--globoff', '--max-redirs', '0', '--retry', '0', '--max-time', str(timeout),
            '--max-filesize', str(cap), '--header', 'Accept: application/json',
            '--header', 'Accept-Encoding: identity', '--header', 'Cache-Control: no-cache',
            '--write-out', '\n%{response_code}', 'https://pequalnp.com' + path]
    try:
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,
                              env={'PATH': os.environ.get('PATH', os.defpath), 'LC_ALL': 'C'}) as child:
            try:
                with DefaultSelector() as selector:
                    assert child.stdout is not None
                    fd = child.stdout.fileno()
                    selector.register(fd, EVENT_READ)
                    payload = bytearray()
                    limit = cap + len(_STATUS)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise ValueError('public desk request timed out')
                        chunk = os.read(fd, min(65536, limit + 1 - len(payload)))
                        if not chunk:
                            break
                        payload.extend(chunk)
                        if len(payload) > limit:
                            raise ValueError('public desk response exceeded byte limit')
                exit_code = child.wait(timeout=max(0, deadline - time.monotonic()))
                if time.monotonic() > deadline:
                    raise ValueError('public desk request timed out')
                if exit_code or not payload.endswith(_STATUS):
                    raise ValueError('public desk request did not return HTTP 200')
            finally:
                if child.poll() is None:
                    child.kill()
    except (OSError, subprocess.SubprocessError):
        raise ValueError('public desk request unavailable') from None
    return bytes(memoryview(payload)[:-len(_STATUS)])


def read_board() -> bytes:
    return _read_public('/desk/board', BOARD_TIME, BOARD_BYTES)


def read_row(gap: str) -> bytes:
    if not valid_gap(gap):
        raise ValueError('expected an exact public desk gap')
    return _read_public(f'/desk/row?gap={gap}', ROW_TIME, ROW_BYTES)


def _preserve_board(root: Path, raw: bytes, digest: str) -> None:
    directory = root / 'desk-board'
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # Lock this directory so concurrent captures compress a particular digest just once.
        fcntl.flock(fd, fcntl.LOCK_EX)
        target = directory / f'{digest}.json.gz'
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError('invalid retained board archive path')
        if target.is_file():
            return
        with NamedTemporaryFile(dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                with gzip.GzipFile(fileobj=stream, mode='wb', filename='', mtime=0) as zipped:
                    zipped.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                os.replace(temporary, target)
                os.fsync(fd)
                parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(parent)
                finally:
                    os.close(parent)
            finally:
                temporary.unlink(missing_ok=True)
    finally:
        os.close(fd)



def capture_board(root, fetch=read_board):
    raw = fetch()
    data = json.loads(raw)
    timestamp, gaps, count = data['updated_at'], data['gaps'], data['open_gaps']
    stamp = datetime.fromisoformat(timestamp)
    if (stamp.tzinfo is None or not isinstance(gaps, list) or type(count) is not int or count != len(gaps)):
        raise ValueError('incomplete public board')
    ids = {row.get('id') for row in gaps}
    if len(ids) != count or not all(valid_gap(gap) for gap in ids):
        raise ValueError('invalid public board gap inventory')
    digest = sha256(raw).hexdigest()
    _preserve_board(root, raw, digest)
    sample = {'status': 'current', 'attempt': int(time.time()), 'observed_at': timestamp,
              'open_gaps': count, 'sha256': digest}
    with journal(root, write=True) as db:
        db.execute(BOARD_DDL)
        db.execute('INSERT OR IGNORE INTO desk_board_capture VALUES (?,?,?)', (digest, timestamp, count))
        put(db, 'desk_board_source', sample)
    return sample


def _project(row, now):
    ordinal, action, mode, gap, sent, received, http_status, outcome = row
    gap = gap if valid_gap(gap) else None
    if outcome is not None:
        kind, _, target = outcome.partition(' ')
        if kind == 'grant' and valid_gap(target):
            gap, outcome = target, kind
        elif kind == 'renewed' and re.fullmatch(r'L-[a-z0-9-]+ until [0-9]+', target):
            outcome = kind
        elif outcome not in OUTCOMES:
            outcome = 'other'
    return ordinal, action, mode, gap, sent, received, http_status, outcome, now


def copy_desk(work, root, *, now=None):
    now = int(time.time()) if now is None else now
    with journal(root, write=True) as archive:
        archive.executescript(JOURNAL_DDL)
        cursor, = archive.execute('SELECT coalesce(max(source_row),0) FROM desk_request_observation').fetchone()
        unsettled = [row[0] for row in archive.execute('SELECT source_row FROM desk_request_observation '
                     'WHERE outcome IS NULL ORDER BY sampled,source_row LIMIT ?', (PENDING_BATCH,))]
    uri = (work / 'desk/state.sqlite3').as_uri() + '?mode=ro'
    select = """SELECT r.rowid,r.action,i.mode,r.gap,r.sent,r.received,r.status,r.outcome
                FROM request r LEFT JOIN request_intake i ON i.request=r.id"""
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as desk:
        desk.execute('BEGIN')
        fresh = desk.execute(select + ' WHERE r.rowid>? ORDER BY r.rowid LIMIT ?', (cursor, DESK_BATCH)).fetchall()
        if unsettled:
            where = ','.join('?' for _ in unsettled)
            older = desk.execute(select + f' WHERE r.rowid IN ({where})', unsettled).fetchall()
        else:
            older = ()
    sample = {'status': 'catching-up' if len(fresh) == DESK_BATCH else 'current', 'attempt': now,
              'new': len(fresh), 'revisited': len(older), 'through': fresh[-1][0] if fresh else cursor}
    with journal(root, write=True) as archive:
        archive.executemany("""INSERT INTO desk_request_observation VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source_row) DO UPDATE SET gap=excluded.gap, received=excluded.received,
                http_status=excluded.http_status, outcome=excluded.outcome, sampled=excluded.sampled""",
                            (_project(row, now) for rows in (fresh, older) for row in rows))
        put(archive, 'desk_journal_source', sample)
    return sample


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('watch-desk', 'watch-board', 'status'))
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == 'status':
        with journal(COLLECTION) as db:
            print(encode({key: get(db, key, {'status': 'unobserved'})
                          for key in ('desk_journal_source', 'desk_board_source')}))
        return
    board = args.command == 'watch-board'
    name, key, interval = ('public board', 'desk_board_source', BOARD_POLL) if board else (
        'desk journal', 'desk_journal_source', DESK_POLL)
    COLLECTION.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(COLLECTION / (key + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print(f'{name} collector ready', flush=True)
        previous = None
        while True:
            try:
                result = capture_board(COLLECTION) if board else copy_desk(WORK, COLLECTION)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, sqlite3.Error) as exc:
                result = {'status': 'stale', 'attempt': int(time.time()), 'error': type(exc).__name__}
                with journal(COLLECTION, write=True) as db:
                    put(db, key, {**get(db, key, {}), **result})
            status = result['status']
            if status != previous or board:
                print(f'{name}: {encode(result)}', flush=True)
            previous = status
            time.sleep(1 if status == 'catching-up' else interval)


if __name__ == '__main__':
    main()
