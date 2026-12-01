"""Mirror exact passive accepted and sampled advisory observations into the review archive."""
import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import time

from frontier import encode, get, put
from frontier_catalog import ACCEPTED_REF
import frontier_sources as sources

IDLE_SECONDS = 2
LOCAL_TRANSFER_TIMEOUT = 1800
ZERO = '0' * 40
MARK = 'review_feed_v1'
KINDS = "kind IN ('accepted','advisory')"
OBSERVATION = 'seq,kind,item_key,path,data,observed'
ORIGIN_DDL = '''CREATE TABLE IF NOT EXISTS review_feed_origin (
    source_seq INTEGER PRIMARY KEY, archive_seq INTEGER NOT NULL UNIQUE REFERENCES item(seq),
    source_observed INTEGER NOT NULL)'''


class FeedError(RuntimeError):
    """Incompatible or unavailable local feed evidence."""


@dataclass(frozen=True)
class Snapshot:
    identity: tuple[int, int]
    schema: str
    high: int
    tip: str | None
    anchor: list | None
    rows: list[sqlite3.Row]


@contextmanager
def _db(root, mode):
    path = root / 'frontier.sqlite3'
    with closing(sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        with db:
            yield db


def _identity(root):
    path = root / 'frontier.sqlite3'
    if path.is_symlink() or not path.is_file():
        raise FeedError('expected an existing local journal')
    stat = path.stat()
    return stat.st_dev, stat.st_ino


def _check_roots(collection, archive):
    if (not collection.is_absolute() or not archive.is_absolute()
            or collection.resolve() == archive.resolve()
            or _identity(collection) == _identity(archive)):
        raise FeedError('expected distinct absolute collection and archive directories')


def _tip(db):
    tip = get(db, 'accepted_tip')
    if tip is not None and not sources._sha(tip):
        raise FeedError('invalid accepted journal checkpoint')
    return tip


def _digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def _load_mark(db):
    mark = get(db, MARK)
    has_origins = db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='review_feed_origin'").fetchone()
    if (mark is not None) != bool(has_origins):
        raise FeedError('archive feed watermark and origin mapping disagree')
    if mark is not None and (not isinstance(mark, dict)
            or mark.keys() != {'identity', 'schema', 'high', 'tip', 'anchor', 'legacy_max'}
            or type(mark['high']) is not int or mark['high'] < 0
            or type(mark['legacy_max']) is not int or mark['legacy_max'] < 0
            or (mark['tip'] is not None and not sources._sha(mark['tip']))):
        raise FeedError('invalid archive feed watermark')
    return mark


def _snapshot(collection, mark, *, include_rows):
    identity = _identity(collection)
    if mark and list(identity) != mark['identity']:
        raise FeedError('passive journal was replaced')
    with _db(collection, 'ro') as db:
        db.execute('BEGIN')
        # The first read fixes a single SQLite snapshot for checkpoint, high water and rows.
        ddl = db.execute("SELECT name, sql FROM sqlite_schema WHERE type='table' "
                         "AND name IN ('item','state') ORDER BY name").fetchall()
        if len(ddl) != 2 or 'AUTOINCREMENT' not in ddl[0]['sql'].upper():
            raise FeedError('incompatible passive journal schema')
        db.execute(f'SELECT {OBSERVATION},current FROM item LIMIT 0')
        schema = _digest([tuple(row) for row in ddl])
        if mark and schema != mark['schema']:
            raise FeedError('passive journal schema changed')
        tip = _tip(db)
        high = db.execute('SELECT coalesce(max(seq),0) FROM item').fetchone()[0]
        seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name='item'").fetchone()
        low = mark['high'] if mark else 0
        # The passive Hub collector uses INSERT OR IGNORE, which can allocate an
        # AUTOINCREMENT value without adding a row. The visible rows are the cursor.
        if high > (seq[0] if seq else 0) or high < low or (mark and mark['tip'] and not tip):
            raise FeedError('passive journal regressed')
        anchor = mark['anchor'] if mark else None
        if anchor:
            row = db.execute(f'SELECT {OBSERVATION} FROM item WHERE seq=? AND {KINDS}', (anchor[0],)).fetchone()
            if row is None or _digest(tuple(row)) != anchor[1]:
                raise FeedError('passive journal history changed')
        rows = (db.execute(f'SELECT {OBSERVATION},current FROM item WHERE seq>? AND seq<=? AND {KINDS} '
                           'ORDER BY seq', (low, high)).fetchall() if include_rows and high > low else [])
        if rows:
            anchor = [rows[-1]['seq'], _digest(tuple(rows[-1])[:-1])]
    if _identity(collection) != identity:
        raise FeedError('passive journal was replaced during the snapshot')
    return Snapshot(identity, schema, high, tip, anchor, rows)


def _unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise FeedError('duplicate field in public observation')
    return data


def _public_rows(rows):
    """Keep exact typed collector JSON, but do not let new or private fields through."""
    pins = {}
    for row in rows:
        if type(row['observed']) is not int or row['observed'] < 0 or row['current'] not in (0, 1):
            raise FeedError('invalid public observation metadata')
        raw, path = row['data'], row['path']
        if not isinstance(raw, str) or len(raw) > 4096 or not isinstance(path, str):
            raise FeedError('invalid public observation format')
        data = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(data, dict) or data.get('path') != path:
            raise FeedError('invalid public observation path')
        blob = data.get('blob')
        if row['kind'] == 'accepted':
            fields = {'path', 'blob', 'tip', 'change', 'baseline'}
            if sources.is_research_note(path):
                fields.add('artifact')
                if data.get('artifact') != 'research-note':
                    raise FeedError('invalid accepted research note')
            change, tip = data.get('change'), data.get('tip')
            if (data.keys() != fields or not sources.is_frontier_path(path) or row['item_key'] != path
                    or not sources._sha(tip) or type(data.get('baseline')) is not bool
                    or change not in ('added', 'modified', 'removed', 'present')
                    or (blob is not None if change == 'removed' else not sources._sha(blob))):
                raise FeedError('invalid accepted observation')
            at_pin = pins.setdefault(tip, {})
            if path in at_pin and at_pin[path] != blob:
                raise FeedError('conflicting accepted observations at one pin')
            at_pin[path] = blob
        else:
            number, state, head = data.get('number'), data.get('state'), data.get('head')
            if (data.keys() != {'number', 'path', 'state', 'head', 'blob', 'attribution'}
                    or not sources._number(number) or not sources.is_proof_path(path)
                    or row['item_key'] != f'{number}:{path}' or data.get('attribution') != 'unknown'
                    or state not in ('open', 'closed', 'merged', 'invalidated', 'unavailable')
                    or (head is not None if state == 'unavailable' else not sources._sha(head))
                    or (blob is not None if state in ('invalidated', 'unavailable') else not sources._sha(blob))):
                raise FeedError('invalid sampled advisory observation')
    return pins


def _ref(store):
    raw = sources._git(store, 'for-each-ref', '--format=%(objectname) %(refname) %(symref)', ACCEPTED_REF)
    for line in raw.decode('ascii').splitlines():
        oid, name, symbolic = line.split(' ', 2)
        if name == ACCEPTED_REF:
            if symbolic or not sources._sha(oid):
                raise FeedError('expected a direct accepted Git ref')
            return oid
    return None


def _commit(store, pin):
    if sources._git(store, 'cat-file', '-t', pin) != b'commit\n':
        raise FeedError('accepted checkpoint is not an exact commit')


def _ancestor(store, old, new):
    if old != new:
        sources._git(store, 'merge-base', '--is-ancestor', old, new)


def _later(store, left, right):
    if left is None or left == right:
        return right
    if right is None:
        return left
    try:
        _ancestor(store, left, right)
        return right
    except sources.SourceError:
        _ancestor(store, right, left)
        return left


def _local_fetch(source, target, pin):
    # No refspec destination, tracking refs, FETCH_HEAD, or network protocols. Fetching by
    # exact SHA keeps a collector ref update after the SQLite snapshot from moving our pin.
    env = dict(sources._env(), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null',
               GIT_ALLOW_PROTOCOL='file', GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1',
               GIT_TERMINAL_PROMPT='0')
    command = ['git', '--git-dir', str(target), '-c', 'core.hooksPath=/dev/null',
               '-c', 'fetch.fsckObjects=true', '-c', 'fetch.writeCommitGraph=false',
               'fetch', '--quiet', '--no-tags', '--no-write-fetch-head', '--refmap=',
               '--upload-pack=git -c uploadpack.allowReachableSHA1InWant=true upload-pack',
               '--no-recurse-submodules', '--no-auto-maintenance', source.as_uri(), pin]
    try:
        child = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        raise FeedError('local accepted object transfer: could not start command') from None
    with child:
        try:
            code = child.wait(timeout=LOCAL_TRANSFER_TIMEOUT)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            # Pack and file-transport helpers are owned by this transfer.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise FeedError(f'local accepted object transfer: timed out after {LOCAL_TRANSFER_TIMEOUT:g}s') from None
        if code:
            raise FeedError(f'local accepted object transfer: command failed (exit {code})')


def _verify_pins(store, tip, pins):
    blobs = set()
    for pin, paths in pins.items():
        _commit(store, pin)
        _ancestor(store, pin, tip)
        # Literal paths, including tracked paths that ceased to be regular blobs.
        found = {}
        raw = sources._git(store, 'ls-tree', '-z', '--full-tree', pin, '--', *paths)
        for entry in raw.split(b'\0')[:-1]:
            fields, sep, name = entry.partition(b'\t')
            mode, kind, oid = fields.split()
            if not sep or name.decode('ascii') not in paths:
                raise FeedError('unexpected accepted tree entry')
            if mode in sources.REGULAR and kind == b'blob':
                found[name.decode('ascii')] = oid.decode('ascii')
        if any(found.get(path) != blob for path, blob in paths.items()):
            raise FeedError('accepted observation does not match its exact public tree pin')
        blobs.update(found.values())
    if blobs:
        # Confirm the archive has the actual objects, not just the tree entries.
        ordered = sorted(blobs)
        actual = sources._git(store, 'cat-file', '--batch-check=%(objectname) %(objecttype)',
                              stdin=''.join(f'{blob}\n' for blob in ordered).encode('ascii'))
        if actual != ''.join(f'{blob} blob\n' for blob in ordered).encode('ascii'):
            raise FeedError('missing or invalid accepted blob objects')


def _source_checkpoint(collection, target, tip, previous):
    source = collection / 'main.git'
    sources.validate_store(source)
    if source.samefile(target):
        raise FeedError('expected independently stored accepted objects')
    upstream = _ref(source)
    if upstream is None:
        raise FeedError('passive accepted ref is missing')
    _commit(source, upstream)
    if tip != upstream:
        _commit(source, tip)
        _ancestor(source, tip, upstream)
    if previous:
        _ancestor(source, previous, tip)
    return source, upstream


def _prepare_archive_git(collection, archive, snapshot, mark, archive_tip, pins):
    target = archive / 'main.git'
    sources.validate_store(target)
    before = _ref(target)
    if before:
        _commit(target, before)
    if archive_tip:
        _commit(target, archive_tip)
        if before is None:
            raise FeedError('archive accepted ref is missing')
        _ancestor(target, archive_tip, before)
    if snapshot.tip is None:
        if pins or before != archive_tip:
            raise FeedError('missing passive checkpoint for accepted evidence')
        return before, archive_tip

    source, upstream = _source_checkpoint(collection, target, snapshot.tip, mark['tip'] if mark else None)
    try:
        _commit(target, snapshot.tip)
    except sources.SourceError:
        _local_fetch(source, target, snapshot.tip)
        _commit(target, snapshot.tip)
    if sources._git(target, 'cat-file', '-t', f'{snapshot.tip}^{{tree}}') != b'tree\n':
        raise FeedError('accepted checkpoint has no local tree')
    target_tip = _later(target, archive_tip, snapshot.tip)
    if before:
        later = _later(target, before, target_tip)
        if later != target_tip:
            # A crashed feed can leave the ref ahead of this DB, but only within the
            # collection's locally verified history. Never promote the DB to that ref.
            _commit(source, before)
            _ancestor(source, before, upstream)
    _verify_pins(target, snapshot.tip, pins)
    return before, target_tip


def _newer(store, row, current, legacy_max):
    if current is None:
        return True
    if row['kind'] == 'accepted':
        new, old = json.loads(row['data'])['tip'], json.loads(current['data']).get('tip')
        if not sources._sha(old):
            raise FeedError('invalid existing accepted archive observation')
        if old != new:
            return _later(store, old, new) == new
    # Source seq, not observation time, orders versions appended by this feed.
    return current['seq'] > legacy_max or row['observed'] >= current['observed']


def _mirror(db, store, rows, legacy_max):
    inserted = reused = 0
    for row in rows:
        key = row['kind'], row['item_key']
        current = db.execute('SELECT seq,data,observed FROM item WHERE kind=? AND item_key=? AND current=1',
                             key).fetchone()
        wins = row['current'] and _newer(store, row, current, legacy_max)
        # One source version per archive row. Reuse identical pre-feed evidence, but
        # don't reuse a retired historical row for a recurrence that should be live.
        overlap = db.execute('''SELECT i.seq FROM item i
            WHERE i.kind=? AND i.item_key=? AND i.path=? AND i.data=? AND i.seq<=?
              AND (NOT ? OR i.current=1)
              AND NOT EXISTS (SELECT 1 FROM review_feed_origin o WHERE o.archive_seq=i.seq)
            ORDER BY CASE WHEN ? THEN i.current ELSE 0 END DESC, i.seq LIMIT 1''',
                             (*key, row['path'], row['data'], legacy_max, wins, row['current'])).fetchone()
        if overlap:
            archive_seq = overlap[0]
            reused += 1
        else:
            if wins and current:
                db.execute('UPDATE item SET current=0 WHERE seq=?', (current['seq'],))
            archive_seq = db.execute('INSERT INTO item(kind,item_key,path,data,observed,current) VALUES (?,?,?,?,?,?)',
                                     (*key, row['path'], row['data'], row['observed'], int(wins))).lastrowid
            inserted += 1
        db.execute('INSERT INTO review_feed_origin VALUES (?,?,?)', (row['seq'], archive_seq, row['observed']))
    return inserted, reused


def _progress(snapshot, archive_tip, inserted=0, reused=0, *, advanced=False):
    return {'source_seq': snapshot.high, 'source_tip': snapshot.tip, 'archive_tip': archive_tip,
            'inserted': inserted, 'reused': reused, 'advanced': advanced}


def sync(collection, archive):
    """Replay one committed passive snapshot. Ref first, then publish archive rows and watermark."""
    _check_roots(collection, archive)
    fd = os.open(archive / 'review-feed.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FeedError('another review feed is updating the archive') from None
        with _db(archive, 'rw') as db:
            mark, archive_tip = _load_mark(db), _tip(db)
            snapshot = _snapshot(collection, mark, include_rows=True)
            pins = _public_rows(snapshot.rows)
            before, target_tip = _prepare_archive_git(collection, archive, snapshot, mark, archive_tip, pins)
            advanced = target_tip != archive_tip or snapshot.tip != (mark['tip'] if mark else None)
            if mark and snapshot.high == mark['high'] and not advanced:
                return _progress(snapshot, archive_tip)
            db.execute('BEGIN IMMEDIATE')
            if _load_mark(db) != mark or _tip(db) != archive_tip:
                raise FeedError('archive checkpoint changed during replay')
            if _identity(collection) != snapshot.identity:
                raise FeedError('passive journal was replaced during replay')
            store = archive / 'main.git'
            if _ref(store) != before:
                raise FeedError('archive accepted ref changed during replay')
            if mark is None:
                db.execute(ORIGIN_DDL)
            legacy_max = mark['legacy_max'] if mark else db.execute('SELECT coalesce(max(seq),0) FROM item').fetchone()[0]
            inserted, reused = _mirror(db, store, snapshot.rows, legacy_max)
            if target_tip != archive_tip:
                # If before is already ahead, this is a replay after the ref-first crash window.
                if before != target_tip and (before is None or _later(store, before, target_tip) == target_tip):
                    sources._git(store, 'update-ref', '--no-deref', ACCEPTED_REF, target_tip, before or ZERO)
                put(db, 'accepted_tip', target_tip)
            put(db, MARK, {'identity': snapshot.identity, 'schema': snapshot.schema, 'high': snapshot.high,
                           'tip': snapshot.tip, 'anchor': snapshot.anchor, 'legacy_max': legacy_max})
            return _progress(snapshot, target_tip, inserted, reused, advanced=advanced)


def status(collection, archive):
    """Read only journal checkpoints; the analyzer's review cursor is independent."""
    _check_roots(collection, archive)
    with _db(archive, 'ro') as db:
        db.execute('BEGIN')
        mark, archive_tip = _load_mark(db), _tip(db)
    snapshot = _snapshot(collection, mark, include_rows=False)
    if snapshot.tip:
        target = archive / 'main.git'
        sources.validate_store(target)
        _source_checkpoint(collection, target, snapshot.tip, mark['tip'] if mark else None)
    return {'source_seq': snapshot.high, 'source_tip': snapshot.tip, 'archive_tip': archive_tip,
            'mirrored_through': mark['high'] if mark else None, 'mirrored_source_tip': mark['tip'] if mark else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('once', 'watch', 'status'))
    parser.add_argument('--collection', type=Path, required=True)
    parser.add_argument('--archive', type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == 'status':
            print(encode(status(args.collection, args.archive)))
        elif args.command == 'once':
            print(encode(sync(args.collection, args.archive)))
        else:
            ready = False
            while True:
                progress = sync(args.collection, args.archive)
                if not ready:
                    print('frontier review feed ready', flush=True)
                    ready = True
                if progress['inserted'] or progress['reused'] or progress['advanced']:
                    print(f'frontier review feed {encode(progress)}', flush=True)
                else:
                    time.sleep(IDLE_SECONDS)
    except (FeedError, sources.SourceError) as exc:
        parser.exit(2, f'frontier review feed: {exc}\n')
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        parser.exit(1, 'frontier review feed: invalid or unavailable local state\n')
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
