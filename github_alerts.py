"""Read participation and mention notifications from the existing GitHub login."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from urllib.parse import urlencode


UPSTREAM = 'open-goat/pequalnp-proofs'
STATE = Path('.workdir/github-alerts/inbox.sqlite3')
POLL_FLOOR = 60
OVERLAP = 120
INITIAL_LOOKBACK = 1800
SUBJECTS = {'Discussion': 'discussions', 'Issue': 'issues', 'PullRequest': 'pulls', 'Commit': 'commits'}
REPO = re.compile(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+')
UTC = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')


class Unavailable(Exception):
    pass


class Inbox:
    def __init__(self):
        self.wait = POLL_FLOOR

    def page(self, since, number):
        query = urlencode(dict(all='true', participating='true', per_page=50, since=since, page=number))
        try:
            proc = subprocess.run(['gh', 'api', '--method', 'GET', '--include', 'notifications?'+query],
                                  capture_output=True, timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Unavailable(type(exc).__name__) from None
        split = re.search(rb'\r?\n\r?\n', proc.stdout)
        head, body = (proc.stdout[:split.start()], proc.stdout[split.end():]) if split else (proc.stdout, b'')
        lines = head.decode('latin1').splitlines()
        status = re.fullmatch(r'HTTP/\S+ (\d{3})(?: .*)?', lines[0]) if lines else None
        headers = dict((name.lower(), value.strip()) for line in lines[1:] if ':' in line
                       for name, value in [line.split(':', 1)])
        floor = headers.get('x-poll-interval', '')
        if floor.isdecimal():
            self.wait = max(POLL_FLOOR, int(floor), self.wait if number > 1 else 0)
        retry = headers.get('retry-after', '')
        if retry.isdecimal():
            self.wait = max(self.wait, int(retry))
        reset = headers.get('x-ratelimit-reset', '')
        if headers.get('x-ratelimit-remaining') == '0' and reset.isdecimal():
            self.wait = max(self.wait, int(reset) - int(time.time()) + 1)
        code = status.group(1) if status else None
        if proc.returncode or code != '200':
            raise Unavailable(f'HTTP {code}' if code else 'gh request failed')
        try:
            rows = json.loads(body)
        except ValueError:
            raise Unavailable('invalid inbox response') from None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise Unavailable('invalid inbox response')
        return rows, 'rel="next"' in headers.get('link', '')


def public_event(row):
    repo = row.get('repository') or {}
    name = repo.get('full_name', '')
    reason = row.get('reason', '')
    if (repo.get('private') is not False or not REPO.fullmatch(name)
            or (name.lower() != UPSTREAM and reason != 'mention')):
        return None
    subject = row.get('subject') or {}
    kind = subject.get('type')
    segment = SUBJECTS.get(kind) if isinstance(kind, str) else None
    if segment is None:
        return None
    prefix = f'https://api.github.com/repos/{name}/{segment}/'
    source = subject.get('url') or ''
    key = source.removeprefix(prefix)
    shape = r'[0-9a-f]{40}' if kind == 'Commit' else r'[1-9][0-9]*'
    at = row.get('updated_at') or ''
    if not source.startswith(prefix) or not re.fullmatch(shape, key) or not UTC.fullmatch(at):
        raise Unavailable('invalid public notification reference')
    web = {'pulls': 'pull', 'commits': 'commit'}.get(segment, segment)
    url = f'https://github.com/{name}/{web}/{key}'
    # GitHub may retain the thread's mention reason after later non-mention updates.
    signal = 'mention thread' if reason == 'mention' else 'participating thread'
    pointer = subject.get('latest_comment_url') or ''
    revision = hashlib.sha256(pointer.encode()).hexdigest() if pointer else ''
    return at, url, revision, signal


def open_state(path):
    db = sqlite3.connect(path)
    db.executescript('''
        CREATE TABLE IF NOT EXISTS coverage (last_scan INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS event (
            seq INTEGER PRIMARY KEY, at TEXT NOT NULL, url TEXT NOT NULL,
            revision TEXT NOT NULL, signal TEXT NOT NULL, UNIQUE(at,url,revision)
        );
    ''')
    return db


def observe(db, inbox, now):
    (last,) = db.execute('SELECT MAX(last_scan) FROM coverage').fetchone()
    baseline = now - INITIAL_LOOKBACK if last is None else last - OVERLAP
    since = datetime.fromtimestamp(baseline, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    pending = set()
    number = 1
    while True:
        rows, more = inbox.page(since, number)
        for row in rows:
            event = public_event(row)
            if event is not None:
                pending.add(event)
        if not more:
            break
        number += 1
    out = []
    with db:
        for event in sorted(pending):
            insert = db.execute('INSERT OR IGNORE INTO event(at,url,revision,signal) VALUES(?,?,?,?)', event)
            if insert.rowcount:
                out.append((insert.lastrowid, event[0], event[1], event[3]))
        db.execute('DELETE FROM coverage')
        db.execute('INSERT INTO coverage VALUES(?)', (max(now, last or now),))
    return out


def emit(rows):
    for seq, at, url, signal in rows:
        print(f'github inbox alert #{seq} {at} {signal}: {url}', flush=True)


def watch(db):
    inbox = Inbox()
    failure = None
    ready = False
    while True:
        try:
            emit(observe(db, inbox, int(time.time())))
            if not ready or failure:
                print(f'github inbox ready; polling every {inbox.wait}s or slower', flush=True)
            ready, failure = True, None
        except Unavailable as exc:
            if str(exc) != failure:
                print(f'github inbox fault: {exc}', flush=True)
            failure = str(exc)
        time.sleep(inbox.wait)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('watch', 'recent'))
    parser.add_argument('--state', type=Path, default=STATE)
    parser.add_argument('--after', type=int, default=0, help='show retained alerts after this sequence number')
    args = parser.parse_args()
    if args.command == 'watch':
        os.umask(0o077)
        args.state.parent.mkdir(parents=True, exist_ok=True)
        with args.state.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with closing(open_state(args.state)) as db:
                watch(db)
    else:
        with closing(sqlite3.connect(args.state.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            emit(db.execute('SELECT seq,at,url,signal FROM event WHERE seq>? ORDER BY seq', (args.after,)))


if __name__ == '__main__':
    main()
