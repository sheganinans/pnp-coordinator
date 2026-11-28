"""React to retained proof evidence with three isolated research sessions; never call desk transport."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import ctypes
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from selectors import DefaultSelector, EVENT_READ
import socket
import sqlite3
import struct
import subprocess
from threading import Event
import time

import desk
import named_intent
import opportunity_evidence as evidence
import opportunity_feed as feed
import opportunity_worker as worker
from frontier import COLLECTION, journal

SLOTS = 3
SCHEMA = feed.SCHEMA + '''
CREATE TABLE IF NOT EXISTS research (
    id TEXT PRIMARY KEY, observation INTEGER NOT NULL UNIQUE REFERENCES observation(id),
    phase TEXT NOT NULL, capsule TEXT NOT NULL, stage TEXT, result TEXT, projected TEXT
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS research_phase ON research(phase, observation);
'''
IN_EVENT = struct.Struct('iIII')
IN_MODIFY, IN_CLOSE_WRITE, IN_MOVED_TO, IN_CREATE, IN_DELETE, IN_Q_OVERFLOW = (2, 8, 128, 256, 512, 16384)
WATCH_FILES = {'frontier.sqlite3', 'state.sqlite3', 'research.sqlite3', 'opportunity-session.json'}
SESSION = re.compile(r'[a-zA-Z0-9_.-]{1,100}')


def connect(path):
    db = sqlite3.connect(path, timeout=3)
    db.row_factory = sqlite3.Row
    return closing(db)


def encode(data):
    return json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(',', ':'))


def emit(event, **fields):
    print(f'opportunity {event} {encode(fields)}', flush=True)


class Wake:
    """Watch commits and model completion, subscribing before replaying the journals."""
    def __init__(self):
        self.lib = ctypes.CDLL(None, use_errno=True)
        self.fd = self.lib.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), 'inotify_init1')
        self.receive, self.send = socket.socketpair()
        self.receive.setblocking(False)
        self.send.setblocking(False)
        self.select = DefaultSelector()
        self.select.register(self.fd, EVENT_READ)
        self.select.register(self.receive, EVENT_READ)

    def watch(self, path):
        wd = self.lib.inotify_add_watch(self.fd, os.fsencode(path),
            IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE | IN_DELETE)
        if wd < 0:
            raise OSError(ctypes.get_errno(), 'inotify_add_watch')
        return wd

    def unwatch(self, wd):
        if self.lib.inotify_rm_watch(self.fd, wd) < 0:
            raise OSError(ctypes.get_errno(), 'inotify_rm_watch')

    def completed(self, _future):
        try:
            self.send.send(b'x')
        except BlockingIOError:
            pass  # One pending byte already guarantees a wakeup.

    def wait(self, reset_at=None):
        while True:
            events = self.select.select(None if reset_at is None else max(0, reset_at - time.time()))
            if not events:
                return  # An actual provider-declared retry time, not a research polling interval.
            for key, _ in events:
                if key.fileobj == self.receive:
                    self.receive.recv(65536)
                    return
                data = os.read(self.fd, 65536)
                pos = 0
                while pos < len(data):
                    _, mask, _, length = IN_EVENT.unpack_from(data, pos)
                    pos += IN_EVENT.size
                    name = os.fsdecode(data[pos:pos + length].rstrip(b'\0'))
                    pos += length
                    if mask & IN_Q_OVERFLOW or name.removesuffix('-journal').removesuffix('-wal') in WATCH_FILES:
                        # research.sqlite3 is watched only for external checked archive offers (see watch loop).
                        return

    def close(self):
        self.select.close()
        self.receive.close()
        self.send.close()
        os.close(self.fd)


def current(db, collection, row):
    """Current board and Git state are rechecked before admission, not inferred from nominations."""
    if not db.execute('SELECT 1 FROM board WHERE gap=?', (row['gap'],)).fetchone():
        return False
    pinned = feed.setting(db, 'pin')
    if not pinned:
        return False
    store = collection / 'main.git'
    path = desk._proof_path(row['gap'])
    if feed.on_pin(store, pinned, path) or feed.on_pin(store, pinned, 'STOP'):
        return False
    data = json.loads(row['data'])
    if row['kind'] == 'accepted-transfer':
        return bool(db.execute('SELECT 1 FROM donor WHERE path=? AND blob=?', (data['path'], data['blob'])).fetchone())
    if row['kind'] != 'checker-fault':
        return True
    with journal(collection) as source:
        observations = source.execute("SELECT data FROM item WHERE path=? AND kind='advisory' AND current=1", (path,))
        for record in observations:
            claim = json.loads(record[0])
            if claim.get('state') == 'open' and all(claim.get(k) == data[k] for k in ('head', 'blob', 'number')):
                return True
    return False


def screen(database, work, collection, row):
    """Resolve public statement and concrete donor/checked provenance before spending model capacity."""
    gap, kind, pin = row['gap'], row['kind'], row['pin']
    statement = evidence.statement(gap)
    if statement is None:
        return None
    data = json.loads(row['data'])
    capsule = {'gap': gap, 'statement': statement['statement'], 'statement_sha256': statement['statement_sha256'],
               'statement_source': statement['source'], 'accepted_pin': pin, 'evidence': {'kind': kind}, 'donors': []}
    if kind == 'checked':
        try:
            checked, posted, source = desk._checked_intake_stage(work, gap, Path(data['stage']), include_source=True)
        except desk.DeskError:
            raise named_intent.NotAdmissible('could not verify the selected pinned build') from None
        if posted['statement'] != statement['statement'] or posted.get('kind', 'check') != 'check':
            raise named_intent.NotAdmissible('checked archive differs from the public current statement')
        capsule['evidence']['source_sha256'] = sha256(source).hexdigest()
        return capsule, checked
    changed = data if kind == 'accepted-transfer' else None
    candidates = feed.donors(database, collection / 'main.git', pin, gap, statement['statement'], changed)
    if not candidates:
        return None
    capsule['evidence']['donor_blob'] = candidates[0]['blob']
    if kind == 'checker-fault':
        fault = evidence.pr_fault(data['number'], data['head'], data['blob'], data['path'])
        if fault is None:
            return None
        capsule['evidence']['pr'] = fault
    capsule['donors'] = [{k: entry[k] for k in ('path', 'anchor', 'excerpt')} for entry in candidates]
    return capsule, None


def key_for(capsule):
    # A new accepted pin or board weight alone cannot replay an unchanged route.
    return sha256(encode([capsule['gap'], capsule['statement_sha256'], capsule['evidence']]).encode()).hexdigest()


def github_wait(db, now):
    """None when eligible, 0 when waiting for a source observation, otherwise the provider's reset."""
    reset_at = int(feed.setting(db, 'github_retry_at') or 0)
    if reset_at > now:
        return reset_at
    attempt = feed.setting(db, 'advisory_attempt') or ''
    return 0 if feed.setting(db, 'github_advisory_hold') == attempt else None


class Controller:
    def __init__(self, db, database, work, collection, attempts, executor, wake):
        self.db, self.database, self.work, self.collection = db, database, work, collection
        self.attempts, self.executor, self.wake = attempts, executor, wake
        self.active = {}
        self.reported = set()
        self.cancel = Event()
        self.github_reported = None

    def recover(self):
        with self.db:
            self.db.execute("UPDATE observation SET phase='new' WHERE phase='screening'")
            rows = self.db.execute("SELECT id,observation FROM research WHERE phase='model'").fetchall()
            for row in rows:
                self.db.execute("UPDATE research SET phase='interrupted' WHERE id=?", (row['id'],))
        for row in rows:
            emit('attention', attempt=row['id'], problem='model invocation interrupted; not replayed')

    def viewing(self, item):
        return current(self.db, self.collection, item)

    def _watch_session(self, key):
        if key in self.reported:
            return
        record = self.attempts / key / 'opportunity-session.json'
        if not record.is_file():
            return
        try:
            data = json.loads(record.read_bytes())
            session_id = data['session_id']
        except (ValueError, OSError, KeyError, TypeError):
            return
        if isinstance(session_id, str) and SESSION.fullmatch(session_id):
            self.reported.add(key)
            emit('session', attempt=key, session=session_id)

    def _launch(self, key, capsule):
        directory = self.attempts / key
        directory.mkdir(mode=0o700)
        watch = self.wake.watch(directory)
        job = self.executor.submit(worker.research, {k: v for k, v in capsule.items() if k != 'statement_source'},
                                   directory, cancel=self.cancel)
        job.add_done_callback(self.wake.completed)
        self.active[job] = ('model', key, capsule['gap'], watch)

    def _prepare(self, item, result):
        if result is None or not self.viewing(item):
            with self.db:
                self.db.execute("UPDATE observation SET phase='ineligible' WHERE id=?", (item['id'],))
            return
        capsule, stage = result
        key = key_for(capsule)
        with self.db:
            inserted = self.db.execute('''INSERT OR IGNORE INTO research(id,observation,phase,capsule,stage)
                VALUES(?,?,?,?,?)''', (key, item['id'], 'model' if stage is None else 'ready', encode(capsule),
                                      str(stage) if stage is not None else None)).rowcount
            self.db.execute('UPDATE observation SET phase=? WHERE id=?',
                            ('routed' if inserted else 'duplicate', item['id']))
        if inserted and stage is None:
            self._launch(key, capsule)

    def _collect(self, allow):
        for future, (kind, value, gap, watch) in tuple(self.active.items()):
            if kind == 'model':
                self._watch_session(value)
            if not future.done():
                continue
            del self.active[future]
            if watch is not None:
                self.wake.unwatch(watch)
            try:
                result = future.result()
            except evidence.EvidenceThrottled as exc:
                with self.db:
                    if exc.retry_at and exc.retry_at > time.time():
                        old = int(feed.setting(self.db, 'github_retry_at') or 0)
                        feed.mark(self.db, 'github_retry_at', str(max(old, exc.retry_at)))
                    else:
                        feed.mark(self.db, 'github_advisory_hold', feed.setting(self.db, 'advisory_attempt') or '')
                    self.db.execute("UPDATE observation SET phase='new' WHERE id=?", (value['id'],))
            except (worker.ResearchError, evidence.EvidenceUnavailable, named_intent.NotAdmissible,
                    OSError, ValueError, subprocess.SubprocessError, sqlite3.Error) as exc:
                problem = getattr(exc, 'code', type(exc).__name__)
                with self.db:
                    if kind == 'model':
                        self.db.execute("UPDATE research SET phase='failed',result=? WHERE id=?",
                                        (encode({'problem': problem}), value))
                    else:
                        self.db.execute("UPDATE observation SET phase='failed' WHERE id=?", (value['id'],))
                emit('attention', gap=gap, problem=problem, attempt=value if kind == 'model' else value['id'])
            else:
                if kind == 'screening':
                    if allow:
                        self._prepare(value, result)
                    else:
                        with self.db:
                            self.db.execute("UPDATE observation SET phase='new' WHERE id=?", (value['id'],))
                else:
                    with self.db:
                        phase = 'ready' if result['decision'] == 'route' else 'skipped'
                        self.db.execute('UPDATE research SET phase=?,result=? WHERE id=?', (phase, encode(result), value))
                    emit('finished', gap=gap, attempt=value, decision=result['decision'])
            if kind == 'model':
                self.reported.discard(value)

    def _fill(self):
        blocked = github_wait(self.db, time.time()) is not None
        for row in self.db.execute('''SELECT * FROM observation WHERE phase='new' AND (NOT ? OR kind!='checker-fault')
            ORDER BY CASE kind WHEN 'checked' THEN 0 WHEN 'accepted-transfer' THEN 1 ELSE 2 END,id''',
            (blocked,)).fetchall():
            if len(self.active) >= SLOTS:
                return
            if any(active[2] == row['gap'] for active in self.active.values()):
                continue
            if not self.viewing(row):
                with self.db:
                    self.db.execute("UPDATE observation SET phase='ineligible' WHERE id=?", (row['id'],))
                continue
            with self.db:
                self.db.execute("UPDATE observation SET phase='screening' WHERE id=?", (row['id'],))
            job = self.executor.submit(screen, self.database, self.work, self.collection, row)
            self.active[job] = ('screening', row, row['gap'], None)
            job.add_done_callback(self.wake.completed)

    def _handoff(self):
        rows = self.db.execute('''SELECT o.*,r.id AS key,r.stage,r.result,r.capsule FROM research r
            JOIN observation o ON o.id=r.observation WHERE r.phase='ready' ORDER BY r.stage IS NULL,o.id''').fetchall()
        for row in rows:
            key = row['key']
            try:
                if named_intent.project(self.work, key) is None:
                    if not self.viewing(row):
                        raise named_intent.NotAdmissible('evidence is no longer current')
                    capsule = json.loads(row['capsule'])
                    hint = {'accepted_pin': capsule['accepted_pin'], 'evidence': capsule['evidence'],
                            'route': json.loads(row['result']) if row['result'] else None}
                    stage = Path(row['stage']) if row['stage'] else None
                    if not named_intent.enqueue(self.work, key, row['gap'], capsule['statement_sha256'], hint, stage=stage):
                        return
            except named_intent.NotAdmissible as exc:
                with self.db:
                    self.db.execute("UPDATE research SET phase='rejected',projected=? WHERE id=?",
                                    (encode({'reason': str(exc)}), key))
                emit('handoff-rejected', gap=row['gap'], attempt=key, reason=str(exc))
            except (desk.DeskError, sqlite3.OperationalError):
                return  # Owner/STOP/write contention; another journal commit wakes the controller.
            else:
                with self.db:
                    self.db.execute("UPDATE research SET phase='handed-off' WHERE id=?", (key,))
                emit('handoff', gap=row['gap'], attempt=key, proof_of=bool(row['stage']))

    def _project(self):
        rows = self.db.execute("SELECT id,projected FROM research WHERE phase='handed-off'").fetchall()
        for row in rows:
            status = named_intent.project(self.work, row['id'])
            if status is None:
                continue
            data = encode(status)
            if row['projected'] != data:
                with self.db:
                    self.db.execute('UPDATE research SET projected=? WHERE id=?', (data, row['id']))
                emit('desk', attempt=row['id'], **status)
            if status['closed'] or status['state'] not in ('queued', 'requested', 'granted'):
                with self.db:
                    self.db.execute("UPDATE research SET phase='complete' WHERE id=?", (row['id'],))

    def step(self):
        source_current = feed.sync(self.db, self.collection)
        try:
            desk._guard_stop(self.work)
            stopped = False
        except desk._UpstreamStopped:
            stopped = True
        if stopped:
            self.cancel.set()
        elif self.cancel.is_set():
            self.cancel = Event()
        self._collect(source_current and not stopped)
        backoff = github_wait(self.db, time.time())
        if backoff != self.github_reported:
            self.github_reported = backoff
            if backoff is not None:
                emit('github-backoff', retry_at=backoff or None)
        self._project()
        if source_current and not stopped:
            pin = feed.setting(self.db, 'pin')
            with self.db:
                for gap, digest, stage in named_intent.checked_stages(self.work):
                    if self.db.execute('SELECT 1 FROM board WHERE gap=?', (gap,)).fetchone():
                        feed._offer(self.db, gap, 'checked', digest, pin, {'stage': str(stage)})
            self._fill()
            self._handoff()
        return 'current' if source_current and not stopped else 'held'


def status(db):
    counts = dict(db.execute('SELECT phase,count(*) FROM observation GROUP BY phase'))
    rows = db.execute('''SELECT r.id,o.gap,r.stage IS NOT NULL AS proof_of,r.phase,r.projected
        FROM research r JOIN observation o ON o.id=r.observation ORDER BY o.id DESC LIMIT 20''')
    return {'slots': SLOTS, 'active': db.execute("SELECT count(*) FROM research WHERE phase='model'").fetchone()[0],
            'pending': counts.get('new', 0), 'observations': counts,
            'github_backoff': github_wait(db, time.time()),
            'cursor': feed.setting(db, 'cursor'), 'board_at': feed.setting(db, 'board_at'),
            'accepted_pin': feed.setting(db, 'pin'), 'attempts': [
               {'id': r['id'], 'gap': r['gap'], 'proof_of': bool(r['proof_of']), 'phase': r['phase'],
                'desk': json.loads(r['projected']) if r['projected'] else None} for r in rows]}


def watch(db, database, work, collection, directory):
    lock = os.open(directory / 'owner.lock', os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(lock, 'rb') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        attempts = directory / 'attempts'
        attempts.mkdir(mode=0o700, exist_ok=True)
        wake = Wake()
        try:
            for path in (collection, work / 'desk', directory):
                wake.watch(path)
            with ThreadPoolExecutor(max_workers=SLOTS) as executor:
                controller = Controller(db, database, work, collection, attempts, executor, wake)
                controller.recover()
                sources = controller.step()
                emit('ready' if sources == 'current' else 'source-hold', slots=SLOTS, **{
                    key: feed.setting(db, key) for key in ('cursor', 'board_at', 'pin')})
                while True:
                    wake.wait(github_wait(db, time.time()) or None)
                    next_state = controller.step()
                    if next_state != sources:
                        sources = next_state
                        emit('ready' if sources == 'current' else 'source-hold', slots=SLOTS, **{
                            key: feed.setting(db, key) for key in ('cursor', 'board_at', 'pin')})
        finally:
            wake.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, default=desk.WORK)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('watch')
    sub.add_parser('status')
    ready = sub.add_parser('offer-checked', help='evaluate a retained pinned build using the existing proof-of gate')
    ready.add_argument('gap')
    ready.add_argument('stage', type=Path)
    args = parser.parse_args(argv)
    work = args.work.resolve()
    collection = work / COLLECTION.relative_to(desk.WORK)
    directory = work / 'opportunity-events'
    database = directory / 'research.sqlite3'
    if not database.exists() and args.command != 'watch':
        parser.error('opportunity watcher has no journal')
    directory.mkdir(mode=0o700, exist_ok=True)
    with connect(database) as db:
        if args.command == 'watch':
            db.executescript(SCHEMA)
            watch(db, database, work, collection, directory)
        elif args.command == 'status':
            print(encode(status(db)))
        else:
            if not named_intent.GAP.fullmatch(args.gap):
                parser.error('invalid gap ID')
            stage, _, data = desk._checked_intake_stage(work, args.gap, args.stage, include_source=True)
            pin = feed.setting(db, 'pin')
            if not pin:
                parser.error('controller has no current pinned observation')
            with db:
                feed._offer(db, args.gap, 'checked', sha256(data).hexdigest(), pin, {'stage': str(stage)})
            print(encode({'gap': args.gap, 'state': 'offered'}))


if __name__ == '__main__':
    main()
