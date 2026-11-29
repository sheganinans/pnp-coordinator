"""Run independent proof-method research and offer only checked recovery artifacts."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import ctypes
import fcntl
from functools import partial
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

import checked_pool
import desk
import named_intent
import opportunity_evidence as evidence
import opportunity_feed as feed
import opportunity_worker as worker
import recovery_nomination as nomination
from frontier import COLLECTION, journal

SLOTS = 3
SCHEMA = feed.SCHEMA + '''
CREATE TABLE IF NOT EXISTS research (
    id TEXT PRIMARY KEY, observation INTEGER NOT NULL UNIQUE REFERENCES observation(id),
    phase TEXT NOT NULL, capsule TEXT NOT NULL, result TEXT
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS research_phase ON research(phase, observation);
'''
IN_EVENT = struct.Struct('iIII')
IN_MODIFY, IN_CLOSE_WRITE, IN_MOVED_TO, IN_CREATE, IN_DELETE, IN_Q_OVERFLOW = (2, 8, 128, 256, 512, 16384)
WATCH_FILES = {'frontier.sqlite3', 'state.sqlite3', 'research.sqlite3', 'opportunity-session.json'}
SESSION = re.compile(r'[a-zA-Z0-9_.-]{1,100}')
STOP_READ_BUSY = 'desk-stop-read-busy'
POOL_READ_BUSY = 'desk-projection-read-deferred'
EXPIRY_BUSY = 'research-expiry-deferred'
SQLITE_HOLDS = (STOP_READ_BUSY, POOL_READ_BUSY, EXPIRY_BUSY)


def _sqlite_busy(code):
    return (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _desk_read_blocked(exc):
    code = getattr(exc, 'sqlite_errorcode', 0)
    # In DELETE journal mode a read-only connection must let the writer
    # perform hot rollback. Never follow it into a read-write connection.
    return code == sqlite3.SQLITE_READONLY_ROLLBACK or _sqlite_busy(code)


def connect(path):
    db = sqlite3.connect(path, timeout=3)
    db.row_factory = sqlite3.Row
    return closing(db)


def encode(data):
    return json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(',', ':'))


def emit(event, **fields):
    print(f'proof recovery {event} {encode(fields)}', flush=True)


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
                return  # A pending deadline, not a periodic research poll.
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


def screen(database, collection, row):
    """Resolve public statement and concrete donor provenance before spending model capacity."""
    gap, kind, pin = row['gap'], row['kind'], row['pin']
    statement = evidence.statement(gap)
    if statement is None:
        return None
    data = json.loads(row['data'])
    capsule = {'gap': gap, 'statement': statement['statement'], 'statement_sha256': statement['statement_sha256'],
               'statement_source': statement['source'], 'accepted_pin': pin, 'evidence': {'kind': kind}, 'donors': []}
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
    capsule['donor_blobs'] = {entry['path']: entry['blob'] for entry in candidates}
    return capsule


def key_for(capsule):
    # A new accepted pin or board weight alone cannot replay an unchanged route.
    return sha256(encode([capsule['gap'], capsule['statement_sha256'], capsule['evidence']]).encode()).hexdigest()


def checked_artifact(work, row):
    path = Path(json.loads(row['data'])['stage'])
    try:
        stage, posted, source = desk._checked_intake_stage(work, row['gap'], path, include_source=True)
    except desk.DeskError:
        raise named_intent.NotAdmissible('could not verify the selected pinned build') from None
    digest = sha256(source).hexdigest()
    if digest != row['cause']:
        raise named_intent.NotAdmissible('checked archive source changed')
    statement = evidence.statement(row['gap'])
    if (statement is None or posted['statement'] != statement['statement']
            or posted.get('kind', 'check') != 'check'):
        raise named_intent.NotAdmissible('checked archive differs from the public current statement')
    capsule = {'gap': row['gap'], 'statement_sha256': statement['statement_sha256'],
               'evidence': {'kind': 'checked', 'source_sha256': digest}}
    key = key_for(capsule)
    return key, statement['statement_sha256'], stage, digest


def github_wait(db, now):
    """None when eligible, 0 when waiting for a source observation, otherwise the provider's reset."""
    reset_at = int(feed.setting(db, feed.GH_RETRY) or 0)
    if reset_at > now:
        return reset_at
    attempt = feed.setting(db, 'advisory_attempt') or ''
    return 0 if feed.setting(db, feed.GH_ADVISORY_HOLD) == attempt else None


class Controller:
    def __init__(self, db, database, work, collection, attempts, executor, wake, *, checked_only=False):
        self.db, self.database, self.work, self.collection = db, database, work, collection
        self.attempts, self.executor, self.wake = attempts, executor, wake
        self.checked_only = checked_only
        self.active = {}
        self.reported = set()
        self.cancel = Event()
        self.github_reported = None
        self.pool_projection = {}
        self.retired_pin = None
        self.policy_path = work / named_intent.STATE_DIRECTORY / worker.POLICY_FILE
        self.policy = worker.DEFAULT_POLICY
        self.policy_fault = False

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

    def _policy_for_start(self):
        try:
            policy = worker.read_policy(self.policy_path)
        except FileNotFoundError:
            if self.policy == worker.DEFAULT_POLICY:
                return self.policy
        except (OSError, ValueError, RecursionError):
            pass
        else:
            self.policy = policy
            self.policy_fault = False
            return policy
        if not self.policy_fault:
            emit('attention', problem='research-policy-rejected', policy_revision=self.policy.revision)
            self.policy_fault = True
        return self.policy

    def _launch(self, key, capsule, policy):
        directory = self.attempts / key
        directory.mkdir(mode=0o700)
        watch = self.wake.watch(directory)
        payload = {k: v for k, v in capsule.items() if k not in ('statement_source', 'donor_blobs')}
        job = self.executor.submit(worker.research, payload, directory, work=self.work, cancel=self.cancel, policy=policy)
        job.add_done_callback(self.wake.completed)
        self.active[job] = ('model', key, capsule['gap'], watch)

    def _prepare(self, item, capsule):
        priority = item['kind'] == nomination.KIND
        if priority and json.loads(item['data'])['expires'] <= time.time():
            with self.db:
                nomination.expire(self.db, time.time())
            return
        if capsule is None or (not priority and not self.viewing(item)):
            with self.db:
                self.db.execute("UPDATE observation SET phase='ineligible' WHERE id=?", (item['id'],))
            return
        key = key_for(capsule)
        with self.db:
            inserted = self.db.execute('INSERT OR IGNORE INTO research(id,observation,phase,capsule) VALUES(?,?,?,?)',
                                       (key, item['id'], 'model', encode(capsule))).rowcount
            self.db.execute('UPDATE observation SET phase=? WHERE id=?',
                            ('routed' if inserted else 'duplicate', item['id']))
            if inserted:
                feed.mark(self.db, 'last_research_lane', 'lead' if priority else 'routine')
        if inserted:
            policy = self._policy_for_start()
            if priority:
                emit('nomination', mail=json.loads(item['data'])['mail'], state='invoking', attempt=key)
            self._launch(key, capsule, policy)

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
                        old = int(feed.setting(self.db, feed.GH_RETRY) or 0)
                        feed.mark(self.db, feed.GH_RETRY, str(max(old, exc.retry_at)))
                    else:
                        feed.mark(self.db, feed.GH_ADVISORY_HOLD, feed.setting(self.db, 'advisory_attempt') or '')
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
                emit('attention', gap=gap, problem=problem, attempt=value if kind == 'model' else value['id'],
                     **getattr(exc, 'fetch', {}))
            else:
                if kind == 'screening':
                    if allow:
                        self._prepare(value, result)
                    else:
                        with self.db:
                            self.db.execute("UPDATE observation SET phase='new' WHERE id=?", (value['id'],))
                else:
                    with self.db:
                        phase = 'finding' if result['decision'] == 'route' else 'skipped'
                        self.db.execute('UPDATE research SET phase=?,result=? WHERE id=?', (phase, encode(result), value))
                    emit('finished', gap=gap, attempt=value, decision=result['decision'])
                    if phase == 'finding':
                        emit('finding', gap=gap, attempt=value, donor=result['donor_path'])
            if kind == 'model':
                self.reported.discard(value)

    def _start_nomination(self):
        row = self.db.execute("SELECT * FROM observation WHERE kind=? AND phase='new' ORDER BY id LIMIT 1",
                              (nomination.KIND,)).fetchone()
        if row is None or len(self.active) >= SLOTS:
            return
        try:
            capsule = nomination.capsule(self.collection, row, time.time())
        except (ValueError, OSError, subprocess.SubprocessError):
            capsule = None
        self._prepare(row, capsule)
        if capsule is None:
            emit('nomination', mail=json.loads(row['data'])['mail'], state='ineligible')

    def _fill(self):
        previous = feed.setting(self.db, 'last_research_lane')
        if previous != 'lead':
            self._start_nomination()
        blocked = github_wait(self.db, time.time()) is not None
        for row in self.db.execute('''SELECT * FROM observation WHERE phase='new'
            AND kind NOT IN ('checked', ?) AND (NOT ? OR kind!='checker-fault')
            ORDER BY CASE kind WHEN 'accepted-transfer' THEN 0 ELSE 1 END,id''',
                                   (nomination.KIND, blocked)).fetchall():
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
            job = self.executor.submit(screen, self.database, self.collection, row)
            self.active[job] = ('screening', row, row['gap'], None)
            job.add_done_callback(self.wake.completed)
        # Following a Lead start, a routine model admission (not just a
        # failed screen) resets fairness if routine work was available.
        if previous == 'lead' and not any(job[0] == 'screening' for job in self.active.values()):
            self._start_nomination()

    def _offer_checked(self, stages):
        pin = feed.setting(self.db, 'pin')
        with self.db:
            for gap, digest, stage in stages:
                if self.db.execute('SELECT 1 FROM board WHERE gap=?', (gap,)).fetchone():
                    feed._offer(self.db, gap, 'checked', digest, pin, {'stage': str(stage)})

        rows = self.db.execute("SELECT * FROM observation WHERE kind='checked' AND phase='new' ORDER BY id").fetchall()
        for row in rows:
            phase = 'pooled'
            try:
                if not self.viewing(row):
                    raise named_intent.NotAdmissible('evidence is no longer current')
                key, statement, stage, digest = checked_artifact(self.work, row)
                checked_pool.offer(self.work, key, row['gap'], statement, stage, digest)
                emit('checked-pool', gap=row['gap'], artifact=key, phase='pooled')
            except (desk.DeskError, sqlite3.OperationalError):
                return  # Leave the observation pending until the next journal wake.
            except (evidence.EvidenceUnavailable, OSError, ValueError, subprocess.SubprocessError) as exc:
                phase = 'rejected'
                emit('checked-rejected', gap=row['gap'], problem=type(exc).__name__)
            with self.db:
                self.db.execute('UPDATE observation SET phase=? WHERE id=?', (phase, row['id']))

    def _project(self):
        changed = {}
        for artifact in checked_pool.status(self.work)['artifacts']:
            for attempt in artifact['attempts']:
                key = artifact['key'], attempt['ordinal']
                state = attempt['state'], attempt['closed'], attempt['lifecycle'], attempt['pr']
                changed[key] = state
                if self.pool_projection.get(key) != state:
                    emit('desk', gap=artifact['gap'], artifact=key[0], ordinal=key[1],
                         state=state[0], closed=state[1], lifecycle=state[2], pr=state[3])
        self.pool_projection = changed

    def step(self):
        if not self.checked_only:
            now = time.time()
            try:
                expires = nomination.next_expiry(self.db)
                if expires is not None and expires <= now:
                    with self.db:
                        nomination.expire(self.db, now)
            except sqlite3.OperationalError as exc:
                if not _sqlite_busy(getattr(exc, 'sqlite_errorcode', 0)):
                    raise
                # A failed expiry transaction rolls back before this hold. Do not
                # start any work or replay a larger step across external effects.
                return EXPIRY_BUSY
        try:
            desk._guard_stop(self.work)
            stopped = False
        except desk._UpstreamStopped:
            stopped = True
        except sqlite3.OperationalError as exc:
            if not _desk_read_blocked(exc):
                raise
            # No checked-pool offer, new study, or completion routing until
            # the trusted STOP guard can run. Keep existing futures intact.
            return STOP_READ_BUSY
        # Replay the same passive archive in either mode; only full watch routes its study observations.
        source_current = feed.sync(
            self.db, self.collection, observe=None if stopped else partial(checked_pool.observe, self.work))
        if not self.checked_only:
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
        try:
            self._project()
            stages = named_intent.checked_stages(self.work) if source_current and not stopped else ()
        except sqlite3.OperationalError as exc:
            if not _desk_read_blocked(exc):
                raise
            return POOL_READ_BUSY
        if source_current and not stopped:
            if not self.checked_only:
                self._fill()
            self._offer_checked(stages)
            pin = feed.setting(self.db, 'pin')
            if pin != self.retired_pin and checked_pool.retire_accepted(self.work):
                self.retired_pin = pin
        return 'current' if source_current and not stopped else 'held'


def status(db, work):
    counts = dict(db.execute('SELECT phase,count(*) FROM observation GROUP BY phase'))
    rows = db.execute('''SELECT r.id,o.gap,r.phase
        FROM research r JOIN observation o ON o.id=r.observation ORDER BY o.id DESC LIMIT 20''')
    return {'slots': SLOTS, 'active': db.execute("SELECT count(*) FROM research WHERE phase='model'").fetchone()[0],
            'pending': counts.get('new', 0), 'observations': counts,
            'checked_pool': checked_pool.status(work),
            'pool_enabled': checked_pool._active(work),
            'lead_nomination': nomination.status(db),
            'github_backoff': github_wait(db, time.time()),
            'cursor': feed.setting(db, 'cursor'), 'board_at': feed.setting(db, 'board_at'),
            'accepted_pin': feed.setting(db, 'pin'), 'attempts': [
               {'id': r['id'], 'gap': r['gap'], 'phase': r['phase']} for r in rows]}


def watch(db, database, work, collection, directory, *, checked_only=False):
    lock = os.open(directory / 'owner.lock', os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(lock, 'rb') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        attempts = directory / 'attempts'
        if not checked_only:
            attempts.mkdir(mode=0o700, exist_ok=True)
        wake = Wake()
        try:
            for path in (collection, work / 'desk', directory):
                wake.watch(path)
            gate = os.open(directory / checked_pool.GATE_NAME, os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            with (os.fdopen(gate, 'rb') as gate_stream,
                  (nullcontext() if checked_only else ThreadPoolExecutor(max_workers=SLOTS)) as executor):
                controller = Controller(db, database, work, collection, attempts, executor, wake,
                                        checked_only=checked_only)
                if not checked_only:
                    controller.recover()
                previous = None
                while True:
                    sources = controller.step()
                    journal_busy = sources == EXPIRY_BUSY
                    board = feed.setting(db, 'board') if sources == 'current' else None
                    pool_ready = bool(board) and board == feed.setting(db, 'checked_board')
                    if (sources, pool_ready) != previous:
                        fcntl.flock(gate_stream, fcntl.LOCK_EX if pool_ready else fcntl.LOCK_UN)
                        problem = {'problem': sources} if sources in SQLITE_HOLDS else {}
                        cursor = {} if journal_busy else {key: feed.setting(db, key)
                                                         for key in ('cursor', 'board_at', 'pin')}
                        emit('ready' if sources == 'current' else 'source-hold', slots=SLOTS, pool_enabled=pool_ready,
                             **cursor, **problem)
                        previous = sources, pool_ready
                    due = []
                    if not checked_only and not journal_busy:
                        due.extend(t for t in (github_wait(db, time.time()), nomination.next_expiry(db)) if t)
                    if sources in SQLITE_HOLDS:
                        # Lock release or hot rollback may not produce a matching journal event.
                        due.append(time.time() + 1)
                    wake.wait(min(due) if due else None)
        finally:
            wake.close()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=f'Optional next-study guidance: atomically replace {named_intent.STATE_DIRECTORY}/{worker.POLICY_FILE} '
               'under --work with JSON {"version":1,"guidance":"..."}. Running studies retain their revision. '
               'Invalid replacements keep the last valid policy in the running controller; '
               'on startup without a valid file, the fixed role runs with no additive guidance. '
               'Restore prior bytes to roll back future starts.',
    )
    parser.add_argument('--work', type=Path, default=desk.WORK)
    sub = parser.add_subparsers(dest='command', required=True)
    watch_parser = sub.add_parser('watch')
    watch_parser.add_argument('--checked-only', action='store_true',
                              help='offer released checked artifacts without running independent studies')
    sub.add_parser('status')
    finding = sub.add_parser('finding', help='read an exact independent research finding')
    finding.add_argument('attempt')
    nominate = sub.add_parser('nominate', help='queue one independent study from authenticated Lead mail')
    nominate.add_argument('mail')
    ready = sub.add_parser('offer-checked', help='submit a retained pinned build for checked-pool verification')
    ready.add_argument('gap')
    ready.add_argument('stage', type=Path)
    args = parser.parse_args(argv)
    work = args.work.resolve()
    collection = work / COLLECTION.relative_to(desk.WORK)
    directory = work / named_intent.STATE_DIRECTORY
    database = directory / 'research.sqlite3'
    if not database.exists() and args.command != 'watch':
        parser.error('proof recovery watcher has no journal')
    directory.mkdir(mode=0o700, exist_ok=True)
    with connect(database) as db:
        if args.command == 'watch':
            db.executescript(SCHEMA)
            watch(db, database, work, collection, directory, checked_only=args.checked_only)
        elif args.command == 'status':
            print(encode(status(db, work)))
        elif args.command == 'nominate':
            try:
                state = nomination.enqueue(db, collection, nomination.read(args.mail), args.mail, time.time())
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                parser.error(str(exc) if isinstance(exc, ValueError) else 'could not verify the accepted study source')
            print(encode({'mail': args.mail, 'state': state}))
        elif args.command == 'finding':
            row = db.execute("SELECT capsule,result FROM research WHERE id=? AND phase='finding'",
                             (args.attempt,)).fetchone()
            if row is None:
                parser.error('no finding for this attempt')
            capsule = json.loads(row['capsule'])
            print(encode({'gap': capsule['gap'], 'accepted_pin': capsule['accepted_pin'],
                          'statement_sha256': capsule['statement_sha256'], **json.loads(row['result'])}))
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
