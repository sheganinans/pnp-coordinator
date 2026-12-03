"""Observe public offer changes in a private journal. Never take or dispatch work."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import time

from desk_observer import BOARD_BYTES, read_board, read_row
from frontier_grants import project_target, valid_gap

INTERVAL = 30
DB = 'family-offers.sqlite3'
FAMILY_HINTS = ('has an and/or one no larger', 'none smaller')
DDL = '''
CREATE TABLE IF NOT EXISTS cursor (
    one INTEGER PRIMARY KEY CHECK (one = 1), updated_at TEXT NOT NULL, digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS board_seen (digest TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS event (
    seq INTEGER PRIMARY KEY, type TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS offer (
    gap TEXT PRIMARY KEY, observation TEXT NOT NULL, seq INTEGER NOT NULL,
    looked_up INTEGER NOT NULL) WITHOUT ROWID;
'''


def timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError('invalid observation timestamp')
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError('observation timestamp has no timezone')
    return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def encode(value):
    return json.dumps(value, separators=(',', ':'), sort_keys=True)


def document(raw):
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('expected public object')
    return value


def offer_projection(row):
    if (not isinstance(row, dict) or not valid_gap(row.get('id'))
            or not isinstance(row.get('kind'), str) or not row['kind'].isalpha()
            or len(row['kind']) > 24 or type(row.get('offerable')) is not bool):
        raise ValueError('invalid listed offer')
    title = row.get('title')
    if not isinstance(title, str) or len(title) > 4096:
        raise ValueError('invalid listed title')
    posted_at = row.get('posted_at')
    return {'id': row['id'], 'kind': row['kind'], 'offerable': row['offerable'],
            'posted_at': timestamp(posted_at) if posted_at is not None else None, 'title': title}


def board_projection(raw):
    board = document(raw)
    stamp = timestamp(board.get('updated_at'))
    listed, count = board.get('gaps'), board.get('open_gaps')
    if not isinstance(listed, list) or type(count) is not int or count < len(listed):
        raise ValueError('invalid public projection counts')
    rows = [offer_projection(row) for row in listed]
    if len({row['id'] for row in rows}) != len(rows):
        raise ValueError('duplicate listed offer')
    return stamp, count, rows


def shortlist(row):
    if row['kind'] != 'prove' or not row['offerable'] or row['posted_at'] is None:
        return False
    title = row['title'].lower()
    return any(hint in title for hint in FAMILY_HINTS)


def append(db, kind, payload):
    return db.execute('INSERT INTO event(type,payload) VALUES (?,?)', (kind, encode(payload))).lastrowid


def exact_statement(raw, offer):
    data = document(raw)
    stamp = timestamp(data.get('updated_at'))
    rows = data.get('gaps')
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or data.get('checked') or data.get('withdrawn')):
        return None
    row = rows[0]
    if (row.get('id') != offer['id'] or row.get('offerable_now') is not True
            or row.get('kind', 'check') != 'check' or row.get('twin_of') is not None
            or row.get('template') is not None or row.get('find') is not None
            or timestamp(row.get('posted_at')) != offer['posted_at']):
        return None
    exact = project_target(row)
    if exact is None:
        return None
    return {**exact, 'statement_sha256': sha256(exact['statement'].encode()).hexdigest(),
            'offer_kind': 'prove', 'posted_at': offer['posted_at'], 'row_updated_at': stamp}


def capture(db, raw, *, fetch_row=None, clock=now):
    stamp, count, rows = board_projection(raw)
    digest = sha256(raw).hexdigest()
    observed = timestamp(clock())
    result = {'status': 'observed', 'board_updated_at': stamp, 'observed_at': observed,
              'listed_rows': len(rows), 'open_gaps': count, 'changes': 0, 'shortlisted': 0}
    waiting = None
    with db:
        previous = db.execute('SELECT updated_at,digest FROM cursor WHERE one=1').fetchone()
        if previous is not None and stamp < previous[0]:
            return {**result, 'status': 'older-observation'}
        if previous != (stamp, digest):
            if previous is not None and stamp > previous[0]:
                db.execute('DELETE FROM board_seen')
            if not db.execute('INSERT OR IGNORE INTO board_seen VALUES (?)', (digest,)).rowcount:
                return {**result, 'status': 'replayed-observation'}
            db.execute('INSERT OR REPLACE INTO cursor VALUES (1,?,?)', (stamp, digest))
        for row in rows:
            gap = row['id']
            data = encode(row)
            last = db.execute('SELECT observation,seq,looked_up FROM offer WHERE gap=?', (gap,)).fetchone()
            if last is None or last[0] != data:
                seq = append(db, 'offer-observed', {**row, 'board_updated_at': stamp, 'observed_at': observed})
                db.execute('INSERT OR REPLACE INTO offer VALUES (?,?,?,0)', (gap, data, seq))
                result['changes'] += 1
                attempted = False
            else:
                _, seq, attempted = last
            if shortlist(row):
                result['shortlisted'] += 1
                if not attempted and (waiting is None or seq < waiting[0]):
                    waiting = seq, row
    if fetch_row is not None and waiting is not None:
        seq, row = waiting
        with db:
            # Claim before transport so a restart does not repeat a read for this observation.
            db.execute('UPDATE offer SET looked_up=1 WHERE gap=? AND seq=?', (row['id'], seq))
            append(db, 'statement-lookup', {'id': row['id'], 'offer_seq': seq, 'observed_at': observed})
        try:
            exact = exact_statement(fetch_row(row['id']), row)
        except (OSError, ValueError, RecursionError):
            exact = None
        with db:
            kind = 'statement-observed' if exact is not None else 'statement-unconfirmed'
            payload = {'id': row['id'], 'offer_seq': seq, 'observed_at': timestamp(clock())}
            if exact is not None:
                payload.update(exact)
            append(db, kind, payload)
        result['lookup'] = kind
    return result


@contextmanager
def writer(root):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink() or (root / DB).is_symlink():
        raise ValueError('redirected observation workspace')
    fd = os.open(root / 'watch.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(sqlite3.connect(root / DB)) as db:
            db.executescript(DDL)
            yield db


def events(root, after):
    uri = (root / DB).absolute().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return [{'seq': seq, 'type': kind, **json.loads(data)} for seq, kind, data in db.execute(
            'SELECT seq,type,payload FROM event WHERE seq>? ORDER BY seq LIMIT 100', (after,))]


def fixture(path):
    with path.open('rb') as stream:
        data = stream.read(BOARD_BYTES + 1)
    if len(data) > BOARD_BYTES:
        raise ValueError('recorded board exceeded byte limit')
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True, help='private watcher-owned directory')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('watch', help='fetch only unauthenticated public observations')
    replay = commands.add_parser('replay', help='apply recorded boards without network or row enrichment')
    replay.add_argument('board', type=Path, nargs='+')
    readback = commands.add_parser('events', help='read up to 100 local observations after a cursor')
    readback.add_argument('--after', type=int, default=0)
    args = parser.parse_args()
    if args.command == 'events':
        if args.after < 0:
            parser.error('--after cannot be negative')
        print(encode(events(args.state, args.after)))
        return
    os.umask(0o077)
    with writer(args.state) as db:
        if args.command == 'replay':
            for path in args.board:
                print(encode(capture(db, fixture(path))), flush=True)
            return
        while True:
            try:
                print(encode(capture(db, read_board(), fetch_row=read_row)), flush=True)
            except (OSError, ValueError, RecursionError):
                print(encode({'status': 'unobserved', 'observed_at': now()}), flush=True)
            time.sleep(INTERVAL)


if __name__ == '__main__':
    main()
