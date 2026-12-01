#!/usr/bin/env python3
"""Join public leaderboard credits to first-parent additions in a trusted local mirror."""

import argparse
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

LIVE = 'https://data.pequalnp.com/live.json'
COMMITS = 'https://github.com/open-goat/pequalnp-proofs/commit/'
REF = 'refs/frontier/accepted-main'
PATH = 'lean/PEqualNP/Outside/'
SHA = re.compile(r'[a-f0-9]{40}')
LEMMA = re.compile(r'L-[a-z0-9]{1,12}-[0-9]{1,9}')
ADDED = re.compile(r':000000 100(?:644|755) 0{40} [a-f0-9]{40} A\t' + PATH
                   + r'L_([a-z0-9]{1,12})_([0-9]{1,9})\.lean')
UTC = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z', re.ASCII)
CAP = 1024 * 1024
POLL = 60
RETENTION = 24 * 60 * 60
PAGE = 128


def _epoch(value):
    if isinstance(value, str) and UTC.fullmatch(value):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            pass
    return None


def _credits(frame, now, floor):
    at = _epoch(frame.get('at')) if isinstance(frame, dict) else None
    if at is None or not now - 900 <= at <= now + 60:
        raise ValueError('stale or invalid live frame')
    rows = frame.get('credits_since_export')
    if not isinstance(rows, list) or len(rows) > 200:
        raise ValueError('invalid live credit window')
    credits, ambiguous = {}, set()
    for row in rows:
        if not isinstance(row, dict) or row.get('kind') != 'proof':
            continue
        gap, points, stamp = row.get('lemma_id'), row.get('points'), _epoch(row.get('at'))
        if (not isinstance(gap, str) or not LEMMA.fullmatch(gap) or type(points) is not int
                or not 0 <= points <= 1_000_000 or stamp is None or not floor <= stamp <= at):
            continue
        item = (points, stamp)
        if gap in credits and credits[gap] != item:
            ambiguous.add(gap)
        credits[gap] = item
    return [(gap, *item) for gap, item in credits.items() if gap not in ambiguous]


def _live():
    data = subprocess.check_output(
        ['curl', '-q', '--silent', '--fail', '--proto', '=https', '--noproxy', '*',
         '--connect-timeout', '3', '--max-time', '5', '--max-filesize', str(CAP),
         '--write-out', '\n%{response_code}', LIVE], stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=6)
    if len(data) > CAP + 4 or not data.endswith(b'\n200'):
        raise ValueError('invalid public HTTP response')
    return json.loads(data[:-4])


def _git(mirror, *args):
    return subprocess.check_output(['git', '--git-dir', str(mirror), '--no-pager', *args],
                                   stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=20).decode('ascii', errors='replace')


def _additions(mirror, cursor, tip):
    if cursor == tip:
        return cursor, []
    _git(mirror, 'merge-base', '--is-ancestor', cursor, tip)
    history = ('--first-parent', '--ancestry-path', f'{cursor}..{tip}')
    count = int(_git(mirror, 'rev-list', '--count', *history))
    if count == 0:
        raise ValueError('accepted first-parent chain did not advance')
    # Process the oldest bounded page without skipping additions after downtime.
    checkpoint = _git(mirror, 'rev-list', f'--skip={max(0, count - PAGE)}', '-1', *history).strip()
    if not SHA.fullmatch(checkpoint):
        raise ValueError('invalid accepted checkpoint')
    raw = _git(mirror, 'log', '--first-parent', '--diff-merges=first-parent', '--raw',
               '--no-abbrev', '--diff-filter=A', '--no-renames', '--format=%H',
               f'{cursor}..{checkpoint}', '--', PATH)
    commit, additions = None, []
    for line in raw.splitlines():
        if SHA.fullmatch(line):
            commit = line
        elif commit and (match := ADDED.fullmatch(line)):
            additions.append((f'L-{match[1]}-{match[2]}', commit))
    additions.reverse()
    return checkpoint, additions


def _open(state):
    db = sqlite3.connect(state)
    db.executescript('''
        CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY, tip TEXT, started REAL);
        CREATE TABLE IF NOT EXISTS credits (gap TEXT PRIMARY KEY, points INTEGER, stamp REAL);
        CREATE TABLE IF NOT EXISTS accepted (gap TEXT PRIMARY KEY, sha TEXT, observed REAL,
                                             noticed INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS batches (sha TEXT PRIMARY KEY, noticed REAL);
    ''')
    return db


def _report(db, now, single, batch):
    commits = {}
    for sha, gap, points, noticed in db.execute('''
        SELECT accepted.sha, accepted.gap, credits.points, accepted.noticed
        FROM accepted JOIN credits USING(gap) ORDER BY accepted.sha, credits.points DESC, accepted.gap
    '''):
        commits.setdefault(sha, []).append((gap, points, noticed))
    for sha, rows in commits.items():
        total = sum(points for _, points, _ in rows)
        if len(rows) >= 2 and total >= batch and not db.execute(
                'SELECT 1 FROM batches WHERE sha=?', (sha,)).fetchone():
            gap, points, _ = rows[0]
            print(f'high-point proof alert batch: {total} public points across {len(rows)} listed proofs; '
                  f'largest {gap} ({points}); {COMMITS}{sha}', flush=True)
            db.execute('INSERT INTO batches VALUES (?, ?)', (sha, now))
            db.executemany('UPDATE accepted SET noticed=1 WHERE gap=?', ((gap,) for gap, _, _ in rows))
            continue
        for gap, points, noticed in rows:
            if not noticed and points >= single:
                print(f'high-point proof alert {gap}: {points} public points; {COMMITS}{sha}', flush=True)
                db.execute('UPDATE accepted SET noticed=1 WHERE gap=?', (gap,))


def _scan(db, mirror, now, single, batch):
    tip = _git(mirror, 'rev-parse', '--verify', REF).strip()
    if not SHA.fullmatch(tip):
        raise ValueError('invalid accepted mirror ref')
    cursor, started = db.execute('SELECT tip, started FROM checkpoint WHERE id=1').fetchone() or (tip, now)
    checkpoint, additions = _additions(mirror, cursor, tip)
    # Keep Git progress even when the independently published credits are temporarily unavailable.
    try:
        credits = _credits(_live(), now, max(started, now - RETENTION))
        status = 'current'
    except (ValueError, OSError, subprocess.SubprocessError, RecursionError):
        credits, status = [], 'unavailable'
    with db:
        db.execute('INSERT OR REPLACE INTO checkpoint VALUES (1, ?, ?)', (checkpoint, started))
        db.executemany('INSERT OR REPLACE INTO credits VALUES (?, ?, ?)', credits)
        db.executemany('INSERT OR IGNORE INTO accepted(gap, sha, observed) VALUES (?, ?, ?)',
                       ((gap, sha, now) for gap, sha in additions))
        for table, column in (('credits', 'stamp'), ('accepted', 'observed'), ('batches', 'noticed')):
            db.execute(f'DELETE FROM {table} WHERE {column} < ?', (now - RETENTION,))
        _report(db, now, single, batch)
    return {'credits': status, 'credit_rows': len(credits), 'accepted': checkpoint,
            'catching_up': checkpoint != tip, 'new_additions': len(additions)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mirror', type=Path, required=True)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--single', type=int, default=120)
    parser.add_argument('--batch', type=int, default=500)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if not 0 < args.single < args.batch:
        parser.error('require 0 < --single < --batch')
    os.umask(0o077)
    last = None
    with closing(_open(args.state)) as db:
        while True:
            try:
                result = _scan(db, args.mirror, time.time(), args.single, args.batch)
            except (ValueError, OSError, subprocess.SubprocessError):
                result = {'credits': 'mirror-unavailable'}
            status = result['credits']
            if status != last:
                print(f'high-point proof {"ready" if status == "current" else "fault: " + status}', flush=True)
                last = status
            if args.once:
                print(json.dumps(result))
                return int(status != 'current')
            time.sleep(POLL)


if __name__ == '__main__':
    raise SystemExit(main())
