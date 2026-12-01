"""Alert on public GitHub Discussions mentioning any retained desk gap."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from github_alerts import open_state
from github_discussion_alerts import PAGE, REPO, pages, query


WORK = Path('.workdir')
STATE = WORK/'github-alerts/gap-mentions.sqlite3'
REPOSITORY = 'repository(owner:"open-goat",name:"pequalnp-proofs")'
GAP = re.compile(r'(?<![a-z0-9_-])L[-_][a-z0-9]+(?:[-_][a-z0-9]+)+(?![a-z0-9_-])', re.IGNORECASE | re.ASCII)
COMMENT = 'id url createdAt lastEditedAt bodyText'
REPLY_PAGE = f'{{ {PAGE} nodes {{ {COMMENT} }} }}'
COMMENT_PAGE = f'{{ {PAGE} nodes {{ {COMMENT} replies(first:30) {REPLY_PAGE} }} }}'
DISCUSSION = f'{COMMENT} number title comments(first:30) {COMMENT_PAGE}'
POLL = 30
OVERLAP = 180
INITIAL_LOOKBACK = 1800
COMMENT_PERMALINK = re.compile(rf'https://github\.com/{re.escape(REPO)}/discussions/[1-9][0-9]*#discussioncomment-[1-9][0-9]*')
SUMMARY_URL_LIMIT = 160


def canonical(value):
    if isinstance(value, str) and len(value) <= 160 and GAP.fullmatch(value):
        return 'L-'+value[2:].lower().replace('_', '-')
    return None


def retired_gaps(work):
    root = work/'retirement/checkouts'
    result = set()
    for name in ('pequalnp', 'pequalnp2', 'pequalnp3', 'pequalnp4', 'pequalnp5'):
        for area in ('.workdir', '.pnp'):
            for path in (root/name/'files'/area).glob('*.json'):
                try:
                    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024*1024:
                        continue
                    data = json.loads(path.read_bytes())
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                gap, lease = data.get('gap'), data.get('lease')
                if isinstance(gap, dict) and isinstance(lease, dict) and isinstance(lease.get('id'), str) and lease['id']:
                    value = gap.get('id')
                elif isinstance(data.get('reason'), str) and data['reason']:
                    value = data.get('released')
                else:
                    continue
                if key := canonical(value):
                    result.add(key)
    return result


def held_gaps(work):
    uri = (work/'desk/state.sqlite3').resolve().as_uri()+'?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
        return {key for (value,) in db.execute('SELECT DISTINCT gap FROM lease') if (key := canonical(value))}


def _active_gaps(journal, now_ms):
    try:
        uri = journal.resolve().as_uri()+'?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
            return {key for (value,) in db.execute(
                '''SELECT DISTINCT gap FROM intake_leases
                   WHERE closed=0 AND terminal=0 AND admitted=1 AND halted=0 AND expires_at>?''',
                (now_ms,)) if (key := canonical(value))}
    except (OSError, ValueError, sqlite3.Error):
        return None


def changed_threads(since):
    cursor = None
    text = ('query($cursor:String) { '+REPOSITORY+
            f' {{ discussions(first:40,after:$cursor,orderBy:{{field:UPDATED_AT,direction:DESC}}) '
            f'{{ {PAGE} nodes {{ number updatedAt }} }} }} }}')
    while True:
        response = query(text, **({'cursor': cursor} if cursor else {}))['repository']['discussions']
        for row in response['nodes']:
            if row['updatedAt'] < since:
                return
            yield row['number'], row['updatedAt']
        info = response['pageInfo']
        if not info['hasNextPage']:
            return
        if not info['endCursor'] or info['endCursor'] == cursor:
            raise ValueError('invalid Discussion discovery cursor')
        cursor = info['endCursor']


def read_threads(numbers):
    fields = ' '.join(f'd{n}:discussion(number:{n}) {{ {DISCUSSION} }}' for n in numbers)
    result = query('query { '+REPOSITORY+' { '+fields+' } }')['repository']
    for n in numbers:
        row = result[f'd{n}']
        if row is None:  # Deleted between discovery and read.
            yield n, ()
            continue
        base = f'https://github.com/{REPO}/discussions/{n}'
        if row['number'] != n or row['url'] != base:
            raise ValueError('wrong Discussion URL')
        entries = [row]
        for comment in pages(row['comments'], 'comments', 'Discussion', row['id'], COMMENT_PAGE):
            entries.append(comment)
            entries.extend(pages(comment['replies'], 'replies', 'DiscussionComment', comment['id'], REPLY_PAGE))
        if any(not re.fullmatch(re.escape(base)+r'#discussioncomment-[1-9][0-9]*', entry['url']) for entry in entries[1:]):
            raise ValueError('wrong Discussion comment URL')
        yield n, entries


def matches(entries, gaps, since):
    for entry in entries:
        at = entry.get('lastEditedAt') or entry['createdAt']
        if at >= since:
            text = (entry.get('title') or '')+'\n'+(entry.get('bodyText') or '')
            for key in sorted({canonical(m.group()) for m in GAP.finditer(text)} & gaps):
                yield at, entry['url'], key


def observe(db, gaps, now, emit, *, active_journal=None):
    last, = db.execute('SELECT MAX(last_scan) FROM coverage').fetchone()
    since = datetime.fromtimestamp((last-OVERLAP) if last is not None else (now-INITIAL_LOOKBACK),
                                  timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    already = dict(db.execute('SELECT number,updated FROM scanned'))
    pending = {n: at for n, at in changed_threads(since) if already.get(n) != at}
    numbers = tuple(pending)
    # No journal read this scan is distinct from a successful empty snapshot.
    active_unavailable = None
    for pos in range(0, len(numbers), 4):
        active = None
        if active_journal is not None:
            active = _active_gaps(active_journal, time.time_ns() // 1_000_000)
            active_unavailable = active_unavailable or active is None
        candidates = gaps if active is None else gaps | active
        for n, entries in read_threads(numbers[pos:pos+4]):
            found = []
            with db:
                for at, url, gap in matches(entries, candidates, since):
                    record = db.execute('INSERT OR IGNORE INTO event(at,url,revision,signal) VALUES (?,?,?,?)',
                                        (at, url, gap, f'gap mention {gap}'))
                    if record.rowcount:
                        found.append((record.lastrowid, at, gap, url))
                db.execute('INSERT OR REPLACE INTO scanned VALUES (?,?)', (n, pending[n]))
            _emit_committed(found, active, emit)
    with db:
        db.execute('DELETE FROM coverage')
        db.execute('INSERT INTO coverage VALUES (?)', (max(last or now, now),))
    return active_unavailable


def emit(seq, at, gap, url):
    print(f'github gap alert #{seq} {at} {gap}: {url}', flush=True)


def _emit_committed(found, active, emit):
    if active is None:
        for event in found:
            emit(*event)
        return

    by_source = {}
    for event in found:
        if event[2] in active:
            emit(*event)
        by_source.setdefault(event[3], []).append(event)

    for url, events in by_source.items():
        ordinary = [event for event in events if event[2] not in active]
        if len(ordinary) < 2 or len(url) > SUMMARY_URL_LIMIT or not COMMENT_PERMALINK.fullmatch(url):
            for event in ordinary:
                emit(*event)
            continue
        # Bound the source's committed cohort, including separately alerted active rows.
        first, last = events[0][0], events[-1][0]
        print(f'github gap alert outbox #{first}..#{last}: {len(ordinary)} ordinary gaps '
              f'({len(events)} total): {url}', flush=True)


def watch(db, work, *, active_journal=None):
    legacy = retired_gaps(work)
    previous = None
    gaps = set()
    active_unavailable = False
    while True:
        failed = False
        try:
            gaps = legacy | held_gaps(work)
            batch_unavailable = observe(db, gaps, int(time.time()), emit, active_journal=active_journal)
            if batch_unavailable is not None:
                active_unavailable = batch_unavailable
            state = 'active intake journal unavailable; delivering individual gap alerts' if active_unavailable else ''
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
            failed = True
            state = type(exc).__name__
        if state != previous:
            if state:
                print(f'github gap fault: {state}', flush=True)
            else:
                print(f'github gap ready; matching {len(gaps)} retained public gaps every {POLL}s', flush=True)
            previous = state
        time.sleep(60 if failed else POLL)


def setup(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS scanned(number INTEGER PRIMARY KEY, updated TEXT NOT NULL);
                        CREATE UNIQUE INDEX IF NOT EXISTS gap_mentions_by_location ON event(url,revision);''')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, default=WORK)
    parser.add_argument('--active-journal', type=Path,
                        help='authoritative native intake SQLite journal for active-gap delivery')
    args = parser.parse_args()
    state = args.work / STATE.relative_to(WORK)
    os.umask(0o077)
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(open_state(state)) as db:
            setup(db)
            watch(db, args.work, active_journal=args.active_journal)


if __name__ == '__main__':
    main()
