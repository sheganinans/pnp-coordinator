"""Collect bounded public Frontier observations; never route them to agents."""
import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
import time

from frontier import COLLECTION, DEFAULT, encode, get, journal, put, summary
from frontier_catalog import ACCEPTED_REF
import frontier_sources as sources
from frontier_hub import snapshot as hub_snapshot

POLL = 180
CATCH_UP_POLL = 5
ADVISORY_POLL = 600
HUB_POLL = 600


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


def scan(root, *, seed=None):
    now = int(time.time())
    with journal(root, write=True) as db:
        previous = get(db, 'accepted_tip', seed)
        tracked = watched_proofs(db)
        advisory = get(db, 'advisory_source', {})
        hub = get(db, 'hub_source', {})
        hub_due = now >= hub.get('attempt', -HUB_POLL) + HUB_POLL
        known_hub = {row['item_key']: row['ref'] for row in db.execute(
            "SELECT item_key,json_extract(data,'$.ref') AS ref FROM item WHERE kind='hub' AND current=1"
        )} if hub_due else {}
        retry_at = (max(advisory.get('retry_at') or 0, advisory.get('attempt', 0) + ADVISORY_POLL)
                    if advisory.get('transport') == sources.PR_TRANSPORT else 0)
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
            put(db, 'advisory_source', {**info, 'attempt': now, 'transport': sources.PR_TRANSPORT})
    if hub_due:
        rows, info = hub_snapshot(known_hub)
        with journal(root, write=True) as db:
            for row in rows:
                resource = row['resource']
                observe(db, 'hub', resource, resource, row, now)
            put(db, 'hub_source', {**info, 'attempt': now})
    return accepted


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('scan', 'status', 'watch'))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.command == 'status':
            with journal(COLLECTION) as db:
                status = summary(db)
            print(encode({key: status[key] for key in ('accepted', 'advisory', 'hub')}))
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
                accepted = scan(COLLECTION, seed=seed)
                with journal(COLLECTION) as db:
                    status = summary(db)
                print(encode({key: status[key] for key in ('accepted', 'advisory', 'hub')}), flush=True)
                if args.command == 'scan':
                    return int(accepted['status'] == 'stale')
                time.sleep(CATCH_UP_POLL if accepted['status'] == 'catching-up' else POLL)
    except BlockingIOError:
        parser.exit(1, 'frontier collector: another collector owns the archive\n')
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f'frontier collector: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
