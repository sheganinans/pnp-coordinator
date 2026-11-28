"""Collect bounded public Frontier observations; never route them to agents."""
import argparse
import fcntl
import json
import os
import sqlite3
from pathlib import Path
import subprocess
import tempfile
import time

from frontier import COLLECTION, DEFAULT, encode, get, journal, put, summary
from frontier_catalog import ACCEPTED_REF
import frontier_sources as sources
from frontier_hub import snapshot as hub_snapshot
from frontier_hub import LIVE_LIMIT, LIVE_MAX_AGE, LIVE_SOURCE, live_snapshot

POLL = 180
CATCH_UP_POLL = 5
ADVISORY_POLL = 600
HUB_POLL = 600
LIVE_EXPORT = Path('/var/lib/pnp-coordination/mailbox/ops/.frontier-live-advisory.json')
_LIVE_PATH = 'live.json'


def observe(db, kind, key, path, data, now):
    old = db.execute('SELECT seq,data FROM item WHERE kind=? AND item_key=? AND current=1',
                     (kind, key)).fetchone()
    serialized = encode(data)
    if old and old['data'] == serialized:
        return
    if old:
        db.execute('UPDATE item SET current=0 WHERE seq=?', (old['seq'],))
    db.execute('INSERT INTO item(kind,item_key,path,data,observed) VALUES (?,?,?,?,?)',
               (kind, key, path, serialized, now))


def watched_proofs(db):
    # Refresh a rotating subset of recently observed PRs.
    rows = db.execute("SELECT path,data FROM item WHERE kind='advisory' AND current=1 "
                      "AND json_extract(data,'$.state') != 'invalidated' "
                      "ORDER BY seq DESC LIMIT 12")
    return {json.loads(row['data'])['number']: row['path'] for row in rows}


def _advance_ref(store, tip):
    refs = sources._git(store, 'for-each-ref', '--format=%(objectname) %(refname)', ACCEPTED_REF)
    current = next((sha for sha, name in (row.split() for row in refs.decode('ascii').splitlines())
                    if name == ACCEPTED_REF), '0' * 40)
    if current == tip:
        return
    if current != '0' * 40:
        try:
            sources._git(store, 'merge-base', '--is-ancestor', current, tip)
        except sources.SourceError:
            # A crash can leave the verified Git ref ahead of the journal.
            # Replay the missing checkpoint without moving that ref backwards.
            sources._git(store, 'merge-base', '--is-ancestor', tip, current)
            return
    sources._git(store, 'update-ref', ACCEPTED_REF, tip, current)


def _collect_accepted(root, previous, now):
    store = root / 'main.git'
    progress = {'tip': previous, 'attempt': now, 'checkpoints': 0, 'changes': 0}
    try:
        for snapshot in sources.main_snapshots(store, previous, set()):
            tip = snapshot.tip
            _advance_ref(store, tip)
            progress = {'status': 'catching-up' if snapshot.remaining else 'current',
                        'attempt': now, 'tip': tip, 'fetched_tip': snapshot.fetched,
                        'remaining_first_parent': snapshot.remaining,
                        'checkpoints': progress['checkpoints'] + int(tip != previous),
                        'changes': progress['changes'] + len(snapshot.changes)}
            with journal(root, write=True) as db:
                for change in snapshot.changes:
                    path = change['path']
                    data = {**change, 'tip': tip, 'baseline': previous is None}
                    if sources.is_research_note(path):
                        data['artifact'] = 'research-note'
                    observe(db, 'accepted', path, path, data, now)
                for path, blob in snapshot.present.items():
                    old = db.execute("SELECT data FROM item WHERE kind='accepted' AND item_key=? AND current=1",
                                     (path,)).fetchone()
                    if not old or json.loads(old['data']).get('blob') != blob:
                        data = {'path': path, 'blob': blob, 'tip': tip, 'change': 'present', 'baseline': True}
                        if sources.is_research_note(path):
                            data['artifact'] = 'research-note'
                        observe(db, 'accepted', path, path, data, now)
                put(db, 'accepted_tip', tip)
                put(db, 'accepted_source', progress)
            previous = tip
    except (sources.SourceError, OSError, ValueError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, sources.SourceError) else 'accepted checkpoint operation failed'
        progress = {**progress, 'status': 'stale', 'tip': previous, 'reason': reason}
        with journal(root, write=True) as db:
            put(db, 'accepted_source', progress)
    return progress


def _live_status(db):
    info = get(db, 'hub_live_source', {'status': 'unobserved', 'coverage': 'unknown'})
    if info['status'] in ('current', 'paused') and time.time() - info['producer_epoch'] > LIVE_MAX_AGE:
        return info | {'status': 'stale'}
    return info


def _live_page(db, after=None):
    db.execute('BEGIN')
    if after is None:
        rows = db.execute("""SELECT seq,data FROM item WHERE path=? AND kind=? AND current=1
                             ORDER BY seq DESC LIMIT ?""", (_LIVE_PATH, LIVE_SOURCE, LIVE_LIMIT + 1)).fetchall()
        omitted = rows[-1]['seq'] if len(rows) > LIVE_LIMIT else 0
        page = reversed(rows[:LIVE_LIMIT])
    else:
        rows = db.execute("""SELECT seq,data FROM item WHERE path=? AND kind=? AND current=1 AND seq>?
                             ORDER BY seq LIMIT ?""", (_LIVE_PATH, LIVE_SOURCE, after, LIVE_LIMIT + 1)).fetchall()
        omitted, page = 0, rows[:LIVE_LIMIT]
    return {'v': 1, 'source': LIVE_SOURCE, 'status': _live_status(db), 'omitted_through': omitted,
            'more_after': after is not None and len(rows) > LIVE_LIMIT,
            'rows': [json.loads(row['data']) | {'seq': row['seq']} for row in page]}


def _publish_live_export(path, page):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.live-advisory-')
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as output:
            os.fchmod(output.fileno(), 0o644)  # Only this explicit public-metadata projection is shared.
            output.write(encode(page) + '\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _collect_live(root, previous, now, export):
    rows, info = live_snapshot(now=time.time(), checkpoint_at=previous.get('checkpoint_at'))
    checkpoint = (info['producer_at'] if info['status'] in ('current', 'paused')
                  else previous.get('checkpoint_at'))
    with journal(root, write=True) as db:
        old_changes = db.total_changes
        db.executemany("""INSERT OR IGNORE INTO item(kind,item_key,path,data,observed)
                          VALUES (?,?,?,?,?)""",
                       ((LIVE_SOURCE, row['id'], _LIVE_PATH, encode(row), now) for row in rows))
        put(db, 'hub_live_source', info | {'attempt': now, 'checkpoint_at': checkpoint,
                                          'new': db.total_changes - old_changes})
    if export is not None:
        try:
            with journal(root) as db:
                page = _live_page(db)
            _publish_live_export(export, page)
        except OSError:
            with journal(root, write=True) as db:
                put(db, 'hub_live_source', get(db, 'hub_live_source') | {'export_status': 'unavailable'})


def _status(db):
    status = summary(db)
    return {key: status[key] for key in ('accepted', 'advisory', 'hub')} | {'hub_live': _live_status(db)}


def scan(root, *, seed=None, export=None):
    now = int(time.time())
    with journal(root, write=True) as db:
        previous = get(db, 'accepted_tip', seed)
        tracked = watched_proofs(db)
        advisory = get(db, 'advisory_source', {})
        hub = get(db, 'hub_source', {})
        hub_due = now >= hub.get('attempt', -HUB_POLL) + HUB_POLL
        live = get(db, 'hub_live_source', {})
        known_hub = {row['item_key']: row['ref'] for row in db.execute(
            "SELECT item_key,json_extract(data,'$.ref') AS ref FROM item WHERE kind='hub' AND current=1"
        )} if hub_due else {}
        retry_at = max(advisory.get('retry_at') or 0, advisory.get('attempt', -ADVISORY_POLL) + ADVISORY_POLL)
    # Never hold a journal write lock during network I/O.
    accepted = _collect_accepted(root, previous, now)
    if not retry_at or now >= retry_at:
        try:
            rows, info = sources.pr_snapshot(set(), tracked)
        except (sources.SourceError, OSError, ValueError, subprocess.SubprocessError):
            rows, info = [], {'status': 'unavailable'}
        with journal(root, write=True) as db:
            for row in rows:
                # Timestamps and discovery order are not changes in what was observed.
                data = {k: v for k, v in row.items() if k not in ('observed_at', 'updated_at')}
                observe(db, 'advisory', f"{row['number']}:{row['path']}", row['path'], data, now)
            put(db, 'advisory_source', {**info, 'attempt': now})
    if hub_due:
        rows, info = hub_snapshot(known_hub)
        with journal(root, write=True) as db:
            for row in rows:
                resource = row['resource']
                observe(db, 'hub', resource, resource, row, now)
            put(db, 'hub_source', {**info, 'attempt': now})
    if hub_due or not live:
        _collect_live(root, live, now, export)
    return accepted


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('scan', 'status', 'watch', 'hub-live'))
    parser.add_argument('--after', type=int, help='page retained live advisories after this sequence')
    parser.add_argument('--export-live-advisory', action='store_true',
                        help='publish bounded public link metadata to the existing Lead mailbox directory')
    args = parser.parse_args()
    if args.after is not None and (args.command != 'hub-live' or not 0 <= args.after < 2**63):
        parser.error('--after requires hub-live and a nonnegative sequence')
    if args.export_live_advisory and args.command not in ('scan', 'watch'):
        parser.error('--export-live-advisory requires scan or watch')
    os.umask(0o077)
    try:
        if args.command in ('status', 'hub-live'):
            with journal(COLLECTION) as db:
                result = _status(db) if args.command == 'status' else _live_page(db, args.after)
            print(encode(result))
            return 0
        COLLECTION.mkdir(mode=0o700, parents=True, exist_ok=True)
        seed = None
        if (DEFAULT / 'frontier.sqlite3').is_file():
            with journal(DEFAULT) as db:
                seed = get(db, 'accepted_tip')
        fd = os.open(COLLECTION / 'collector.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.command == 'watch':
                print('frontier collector ready', flush=True)
            while True:
                accepted = scan(COLLECTION, seed=seed, export=LIVE_EXPORT if args.export_live_advisory else None)
                with journal(COLLECTION) as db:
                    status = _status(db)
                print(encode(status), flush=True)
                if args.command == 'scan':
                    return int(accepted['status'] == 'stale')
                time.sleep(CATCH_UP_POLL if accepted['status'] == 'catching-up' else POLL)
    except BlockingIOError:
        parser.exit(1, 'frontier collector: another collector owns the archive\n')
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f'frontier collector: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
