"""Collect public proof-frontier evidence for operator-reviewed omp delegation."""
import argparse
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from uuid import uuid4

import frontier_sources as sources
from frontier_hub import snapshot as hub_snapshot
from frontier_structure import STRUCTURE_SCHEMA, link_card, page as structure_page
from brief import UUID
from frontier_resume import DISPOSITIONS, resume as resume_frontier, review as review_alert
from frontier_catalog import ACCEPTED_REF, build as build_catalog, git_history, query as query_catalog

WORK = Path(__file__).resolve().parent / '.workdir'
DEFAULT = WORK / 'frontier'
POLL = 180
CATCH_UP_POLL = 5
WAKE_GAP = 300
WAKE_BUDGET = 24  # Leave room below omp's 30 service notices per launch.
ADVISORY_POLL = 600
HUB_POLL = 600
HUB_RESOURCES = ('map', 'graveyard', 'papers')
GAP = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+')
SHA = re.compile(r'[0-9a-f]{40}')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS item (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL, item_key TEXT NOT NULL, path TEXT NOT NULL,
    data TEXT NOT NULL, observed INTEGER NOT NULL, disposition TEXT,
    current INTEGER NOT NULL DEFAULT 1 CHECK(current IN (0,1)));
CREATE UNIQUE INDEX IF NOT EXISTS item_current ON item(kind,item_key) WHERE current=1;
CREATE INDEX IF NOT EXISTS item_path ON item(path,seq DESC);
CREATE TABLE IF NOT EXISTS target (path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS note (
    id INTEGER PRIMARY KEY, title TEXT NOT NULL, text TEXT NOT NULL,
    evidence TEXT NOT NULL, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS core_note (
    note INTEGER PRIMARY KEY REFERENCES note(id), pin TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alert_review (
    attempt TEXT NOT NULL, revision TEXT NOT NULL, disposition TEXT NOT NULL, reviewed INTEGER NOT NULL,
    PRIMARY KEY (attempt, revision));
''' + STRUCTURE_SCHEMA


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'))


@contextmanager
def journal(root, *, write=False):
    path = root / 'frontier.sqlite3'
    if write:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=5)
    else:
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)
    with closing(db):
        db.row_factory = sqlite3.Row
        if write:
            db.executescript(SCHEMA)
        with db:
            yield db


def get(db, key, default=None):
    row = db.execute('SELECT value FROM state WHERE name=?', (key,)).fetchone()
    return json.loads(row['value']) if row else default


def put(db, key, value):
    db.execute('INSERT INTO state VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value',
               (key, encode(value)))


def targets(db):
    return {row['path'] for row in db.execute('SELECT path FROM target')}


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
    # Prioritize targeted paths, then refresh a rotating subset of this bounded set.
    rows = db.execute("SELECT path,data FROM item WHERE kind='advisory' AND current=1 "
                      "AND json_extract(data,'$.state') != 'invalidated' "
                      "ORDER BY (path IN (SELECT path FROM target)) DESC, seq DESC LIMIT 12")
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


def _collect_accepted(root, previous, paths, baseline, indexed, now):
    store = root / 'main.git'
    progress = {'tip': previous, 'attempt': now, 'checkpoints': 0, 'changes': 0}
    try:
        for snapshot in sources.main_snapshots(store, previous, paths):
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
            if baseline and (indexed.get('pin') != tip or indexed.get('status') != 'current'):
                try:
                    indexed = {**build_catalog(root, tip), 'status': 'current'}
                except (sources.SourceError, OSError, sqlite3.Error, ValueError):
                    indexed = {**indexed, 'status': 'stale', 'attempted_pin': tip}
                with journal(root, write=True) as db:
                    put(db, 'catalog_source', indexed)
    except (sources.SourceError, OSError, ValueError, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, sources.SourceError) else 'accepted checkpoint operation failed'
        progress = {**progress, 'status': 'stale', 'tip': previous, 'reason': reason}
        with journal(root, write=True) as db:
            put(db, 'accepted_source', progress)
    return progress


def scan(root):
    now = int(time.time())
    with journal(root, write=True) as db:
        previous = get(db, 'accepted_tip')
        paths = targets(db)
        tracked = watched_proofs(db)
        advisory = get(db, 'advisory_source', {})
        hub = get(db, 'hub_source', {})
        hub_due = now >= hub.get('attempt', -HUB_POLL) + HUB_POLL
        known_hub = {row['item_key']: row['ref'] for row in db.execute(
            "SELECT item_key,json_extract(data,'$.ref') AS ref FROM item WHERE kind='hub' AND current=1"
        )} if hub_due else {}
        baseline = get(db, 'bootstrap')
        indexed = get(db, 'catalog_source', {})
        retry_at = max(advisory.get('retry_at') or 0, advisory.get('attempt', -ADVISORY_POLL) + ADVISORY_POLL)
    # No SQLite write lock while fetching; Main can review or acknowledge in parallel.
    accepted = _collect_accepted(root, previous, paths, baseline, indexed, now)
    if not retry_at or now >= retry_at:
        try:
            rows, info = sources.pr_snapshot(paths, tracked)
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
    return accepted


def _has_cards(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='proof_card'").fetchone()


def summary(db):
    return {'accepted': get(db, 'accepted_source', {'status': 'unobserved'}),
            'advisory': get(db, 'advisory_source', {'status': 'unobserved'}),
            'hub': get(db, 'hub_source', {'status': 'unobserved'}),
            'wake': get(db, 'wake'), 'targets': sorted(targets(db)),
            'bootstrap': get(db, 'bootstrap'),
            'proof_cards': db.execute('SELECT count(*) FROM proof_card').fetchone()[0] if _has_cards(db) else 0,
            'catalog': get(db, 'catalog_source'),
            'pending': db.execute('SELECT count(*) FROM item WHERE current=1 AND disposition IS NULL').fetchone()[0]}


def evidence_row(row):
    return {**json.loads(row['data']), 'seq': row['seq'], 'kind': row['kind'],
            'observed': row['observed'], 'current': bool(row['current']), 'disposition': row['disposition']}


def inbox(db, limit):
    rows = db.execute('SELECT i.* FROM item i LEFT JOIN target t ON t.path=i.path '
                      'WHERE i.current=1 AND i.disposition IS NULL ORDER BY t.path IS NULL, i.kind, i.seq LIMIT ?',
                      (limit + 1,)).fetchall()
    return {'observations': [evidence_row(r) for r in rows[:limit]],
            'more': len(rows) > limit, **summary(db)}


def proof_path(key):
    if GAP.fullmatch(key) and len(key) <= 160:
        return f"lean/PEqualNP/Outside/{key.replace('-', '_')}.lean"
    if sources.is_proof_path(key):
        return key
    raise ValueError('expected a canonical proof path or gap ID')


def history(db, key, before, limit):
    number = key.removeprefix('#')
    if re.fullmatch(r'[1-9][0-9]{0,8}', number):
        clause, value = "kind='advisory' AND item_key LIKE ?", f'{number}:%'
    else:
        clause, value = 'path=?', proof_path(key)
    rows = db.execute(f'SELECT * FROM item WHERE {clause} AND seq<? ORDER BY seq DESC LIMIT ?',
                      (value, before or 2**63 - 1, limit + 1)).fetchall()
    return {'observations': [evidence_row(r) for r in rows[:limit]],
            'next_before': rows[limit - 1]['seq'] if len(rows) > limit else None,
            'coverage': 'locally observed versions only; absence is not evidence'}


def publications(db, view, key, before, limit):
    """Page retained upstream versions, not their untrusted prose."""
    if view == 'hub':
        if key and key not in HUB_RESOURCES:
            raise ValueError('expected map, graveyard or papers')
        clause = "kind='hub'" if not key else "kind='hub' AND item_key=?"
    else:
        if key and not sources.is_research_note(key):
            raise ValueError('expected a canonical upstream research-note path')
        clause = "kind='accepted' AND path GLOB 'notes/*'" if not key else "kind='accepted' AND path=?"
    args = (key,) if key else ()
    rows = db.execute(f'SELECT * FROM item WHERE {clause} AND seq<? ORDER BY seq DESC LIMIT ?',
                      (*args, before or 2**63 - 1, limit + 1)).fetchall()
    return {'observations': [evidence_row(r) for r in rows[:limit]],
            'next_before': rows[limit - 1]['seq'] if len(rows) > limit else None,
            'coverage': 'locally observed versions only; absence is not evidence'}


def notes(db, query, before, limit, *, core_only=False):
    if len(query) > 160:
        raise ValueError('note search accepts a term of at most 160 characters')
    pin = (get(db, 'bootstrap') or {}).get('pin')
    core_filter = 'AND c0.pin=?' if core_only else ''
    extra = (pin,) if core_only else ()
    fields, join, text = '', '', 'n.title || char(10) || n.text'
    if not core_only and _has_cards(db):
        fields = (', c.gap AS card_gap, c.method AS card_method, c.statement_sha AS card_statement_sha, '
                  'CASE WHEN c.note IS NOT NULL THEN EXISTS (SELECT 1 FROM proof_card newer '
                  'WHERE newer.gap=c.gap AND newer.method=c.method AND newer.note>c.note) END AS card_superseded')
        join = 'LEFT JOIN proof_card c ON c.note=n.id '
        text += " || char(10) || coalesce(c.method,'') || char(10) || coalesce(c.gap,'')"
    rows = db.execute(f'SELECT n.*,c0.pin AS core_pin {fields} FROM note n '
                      f'LEFT JOIN core_note c0 ON c0.note=n.id {join}'
                      f'WHERE n.id<? AND instr(lower({text}),lower(?)) {core_filter} '
                      'ORDER BY n.id DESC LIMIT ?', (before or 2**63 - 1, query, *extra, limit + 1)).fetchall()
    return {'notes': [{**dict(r), 'evidence': json.loads(r['evidence'])} for r in rows[:limit]],
            'next_before': rows[limit - 1]['id'] if len(rows) > limit else None}


def pinned_source(root, ref):
    pin, separator, path = ref.partition(':')
    if not separator or not SHA.fullmatch(pin) or not sources.is_proof_path(path):
        raise ValueError('source must be an exact accepted SHA and canonical proof path')
    store = root / 'main.git'
    sources.validate_store(store)
    if sources._git(store, 'cat-file', '-t', pin) != b'commit\n':
        raise ValueError('source pin must name an exact accepted commit')
    sources._git(store, 'merge-base', '--is-ancestor', pin, 'refs/frontier/accepted-main')
    entry = sources._git(store, 'ls-tree', '-z', pin, '--', path).split(b'\0')[0]
    fields, _, name = entry.partition(b'\t')
    fields = fields.split()
    if (name != path.encode() or len(fields) != 3 or fields[0] not in sources.REGULAR
            or fields[1] != b'blob' or not SHA.fullmatch(fields[2].decode('ascii'))
            or sources._git(store, 'cat-file', '-t', fields[2].decode('ascii')) != b'blob\n'):
        raise ValueError('source does not name a regular proof blob at that pin')
    return {'kind': 'accepted', 'tip': pin, 'path': path, 'blob': fields[2].decode()}


def record(db, root, title, file, ids, refs, *, core=False):
    with file.open('rb') as src:
        text = src.read(8193).decode()
    if (not 1 <= len(title) <= 140 or not text.strip() or len(text.encode()) > 8192
            or UUID.search(title + text) or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', title + text)):
        raise ValueError('expected bounded, reviewed text without private identifiers or controls')
    if not 1 <= len(set(ids)) + len(set(refs)) <= 8:
        raise ValueError('a note needs 1–8 exact observation IDs or accepted source pins')
    evidence = [pinned_source(root, ref) for ref in sorted(set(refs))]
    for seq in sorted(set(ids)):
        row = db.execute('SELECT * FROM item WHERE seq=?', (seq,)).fetchone()
        if not row:
            raise ValueError(f'unknown observation {seq}')
        evidence.append(evidence_row(row))
    pin = (get(db, 'bootstrap') or {}).get('pin') if core else None
    if core and (not pin or not any(e.get('kind') == 'accepted' and e.get('tip') == pin for e in evidence)):
        raise ValueError('a core note needs accepted evidence at the exact bootstrap pin')
    cur = db.execute('INSERT INTO note(title,text,evidence,created) VALUES(?,?,?,?)',
                     (title, text, encode(evidence), int(time.time())))
    if core:
        db.execute('INSERT INTO core_note VALUES (?, ?)', (cur.lastrowid, pin))
    return cur.lastrowid


def lookup(root, view, key, cursor='', pin='', limit=8):
    """Bounded, local-only access; do not expose arbitrary files or active targets."""
    if not 1 <= limit <= 32 or len(key) > 240 or len(cursor) > 240:
        raise ValueError('frontier lookup exceeds its query bounds')
    if not (root / 'frontier.sqlite3').exists():
        return {'state': 'standby'}
    with journal(root) as db:
        if (view in ('history', 'core', 'notes', 'commits', 'structure', 'research', 'hub')
                and cursor and not re.fullmatch(r'[0-9]{1,12}', cursor)):
            raise ValueError('expected a numeric cursor')
        if view == 'history':
            return history(db, key, int(cursor or 0), limit)
        if view in ('notes', 'core'):
            return notes(db, key, int(cursor or 0), limit, core_only=view == 'core')
        if view in ('research', 'hub'):
            if pin:
                raise ValueError('publication observations use exact versions, not a proof pin')
            return publications(db, view, key, int(cursor or 0), limit)
        indexed = view in ('catalog', 'structure')
        chosen = pin or ((get(db, 'catalog_source') or {}).get('pin') if indexed else get(db, 'accepted_tip'))
        if not chosen:
            return {'state': 'no accepted catalog pin' if indexed else 'no accepted main pin'}
        if view == 'structure':
            return structure_page(root, db, key, chosen, int(cursor or 0), limit)
    if not SHA.fullmatch(chosen):
        raise ValueError('expected an exact accepted SHA')
    if view == 'commits':
        return git_history(root, proof_path(key), chosen, skip=int(cursor or 0), limit=limit)
    if view == 'catalog':
        return query_catalog(root, chosen, term=key, after=cursor, limit=limit)
    raise ValueError('expected a known read-only frontier view')


def announce(root):
    now = int(time.time())
    with journal(root, write=True) as db:
        wake = get(db, 'wake')
        if wake is None:
            return
        high = db.execute('SELECT coalesce(max(seq),0) FROM item WHERE current=1 AND disposition IS NULL').fetchone()[0]
        has_new = high > wake['high']
        if not has_new or wake['count'] >= WAKE_BUDGET or now - wake['at'] < WAKE_GAP:
            return
        wake.update(high=high, count=wake['count'] + 1, at=now)
        put(db, 'wake', wake)
    # Commit the queue before issuing this lossy wake-up, never raw PR data.
    kind = 'budget' if wake['count'] == WAKE_BUDGET else 'wake'
    print(f"frontier {kind} {wake['generation']} {high}", flush=True)


def run(root, *, watch):
    with journal(root, write=True):
        pass
    with (root / 'collector.lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not watch:
            scan(root)
            with journal(root) as db:
                print(encode(summary(db)))
            return
        with journal(root, write=True) as db:
            put(db, 'wake', {'generation': uuid4().hex[:12], 'count': 0, 'high': 0, 'at': 0})
        print('frontier ready', flush=True)
        prior = None
        while True:
            accepted = scan(root)
            announce(root)
            status = accepted['status']
            if status == 'catching-up' or status != prior:
                print(f'frontier accepted {encode(accepted)}', flush=True)
            prior = status
            time.sleep(CATCH_UP_POLL if status == 'catching-up' else POLL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=DEFAULT,
                        help='override only within .workdir/verify for a separate replay')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('watch', help='supervised collector; keep proofs and desk untouched')
    sub.add_parser('scan', help='collect once without notifying or launching a model')
    sub.add_parser('status', help='read source freshness and unreviewed count')
    resume = sub.add_parser('resume', help='read bounded compaction state and unread saved alerts')
    resume.add_argument('--limit', type=int, choices=range(1, 9), metavar='1..8', default=4)
    review = sub.add_parser('alert-review', help='mark this exact saved push reviewed by Main')
    review.add_argument('attempt')
    review.add_argument('revision')
    review.add_argument('disposition', choices=DISPOSITIONS)
    peek = sub.add_parser('inbox', help='read a bounded page of current unreviewed evidence')
    peek.add_argument('--limit', type=int, choices=range(1, 33), metavar='1..32', default=16)
    focus = sub.add_parser('targets', help='set the public gap IDs to prioritize; no desk reads')
    focus.add_argument('gaps', nargs='*')
    ack = sub.add_parser('ack', help='record review of these exact observation versions, not their replacements')
    ack.add_argument('disposition', choices=('irrelevant', 'retained', 'applied'))
    ack.add_argument('seq', nargs='+', type=int)
    seed = sub.add_parser('bootstrap', help='index the full accepted proof inventory at one exact pin')
    seed.add_argument('--pin', help='accepted SHA; defaults to the most recent verified tip')
    seed.add_argument('--caught-up', action='store_true',
                      help='mark the indexed bootstrap reviewed; requires an operator-recorded synthesis')
    for name in ('history', 'commits', 'catalog', 'notes', 'core', 'structure', 'research', 'hub'):
        query = sub.add_parser(name, help=f'page through {name} evidence without network access')
        query.add_argument('key', nargs='?' if name in ('catalog', 'notes', 'core', 'research', 'hub') else None, default='')
        query.add_argument('--cursor', default='')
        query.add_argument('--pin', default='')
        query.add_argument('--limit', type=int, choices=range(1, 33), metavar='1..32', default=8)
    store = sub.add_parser('record', help='retain one operator-reviewed reusable result')
    store.add_argument('title')
    store.add_argument('file', type=Path)
    store.add_argument('--observation', action='append', type=int, default=[])
    store.add_argument('--source', action='append', default=[], metavar='PIN:PROOF_PATH')
    store.add_argument('--core', action='store_true', help='retain part of the reviewed bootstrap core')
    store.add_argument('--gap', help='make this note a proof card for the exact public gap')
    store.add_argument('--method', help='short reusable method key for a proof card')
    store.add_argument('--statement-sha', default='', help='optional exact posted-statement SHA-256')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        root = args.state_dir.resolve()
        if root != DEFAULT and not root.is_relative_to(WORK / 'verify'):
            raise ValueError('state must be in .workdir/frontier or an isolated .workdir/verify directory')
        if args.command in ('scan', 'watch'):
            run(root, watch=args.command == 'watch')
        elif args.command == 'bootstrap':
            with journal(root) as db:
                current = get(db, 'bootstrap', {})
                pin = args.pin or (current.get('pin') if args.caught_up else get(db, 'accepted_tip'))
                if not pin or not SHA.fullmatch(pin):
                    raise ValueError('bootstrap requires an exact, accepted local main pin; scan first')
                if args.caught_up:
                    if pin != current.get('pin') or not db.execute(
                        'SELECT 1 FROM core_note WHERE pin=? LIMIT 1', (pin,),
                    ).fetchone():
                        raise ValueError('record a reviewed synthesis citing this bootstrap pin first')
            updated = {**current, 'phase': 'incremental'} if args.caught_up else {
                **build_catalog(root, pin), 'phase': 'bootstrap', 'pin': pin}
            with journal(root, write=True) as db:
                put(db, 'bootstrap', updated)
                if not args.caught_up:
                    put(db, 'catalog_source', {**updated, 'status': 'current'})
            print(encode(updated))
        elif args.command in ('history', 'commits', 'catalog', 'notes', 'core', 'structure', 'research', 'hub'):
            print(encode(lookup(root, args.command, args.key, args.cursor, args.pin, args.limit)))
        elif args.command == 'record':
            if (bool(args.gap) != bool(args.method) or (args.statement_sha and not args.gap)
                    or (args.gap and args.core)):
                raise ValueError('a proof card needs --gap and --method and is not a core note')
            with journal(root, write=True) as db:
                note = record(db, root, args.title, args.file, args.observation, args.source, core=args.core)
                if args.gap:
                    link_card(db, note, args.gap, args.method, args.statement_sha)
                print(encode({'note': note}))
        elif args.command == 'alert-review':
            with journal(root, write=True) as db:
                review_alert(root, db, args.attempt, args.revision, args.disposition)
        elif args.command == 'targets':
            if len(args.gaps) > 32 or any(not GAP.fullmatch(gap) or len(gap) > 160 for gap in args.gaps):
                raise ValueError('expected at most 32 canonical public gap IDs')
            with journal(root, write=True) as db:
                db.execute('DELETE FROM target')
                db.executemany('INSERT INTO target VALUES (?)', [(f"lean/PEqualNP/Outside/{g.replace('-', '_')}.lean",)
                               for g in sorted(set(args.gaps))])
        elif args.command == 'ack':
            with journal(root, write=True) as db:
                for seq in set(args.seq):
                    if db.execute('UPDATE item SET disposition=? WHERE seq=? AND current=1 AND disposition IS NULL',
                                  (args.disposition, seq)).rowcount != 1:
                        raise ValueError(f'observation {seq} is no longer pending; reread the inbox')
        else:
            if not (root / 'frontier.sqlite3').exists():
                print(encode({'state': 'standby', 'pending': 0}))
            else:
                with journal(root) as db:
                    if args.command == 'resume':
                        result = resume_frontier(root, db, summary(db), args.limit)
                    else:
                        result = inbox(db, args.limit) if args.command == 'inbox' else summary(db)
                    print(encode(result))
    except BlockingIOError:
        parser.exit(1, 'frontier: a collector already owns this state\n')
    except (sources.SourceError, OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f'frontier: {exc}\n')


if __name__ == '__main__':
    main()
