"""Follow historical native hand-ins without joining the supervisor's authority."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import fcntl
import json
import math
import os
from pathlib import Path
import sqlite3
from threading import Event
import time

from .client import OgClient, OgResult, _AGENT, _success_shape
from .generations import GenerationStore
from .supervisor import _TERMINAL_STAGES, _hash, _outcome, _private_dir, _private_fd

_ACCEPTED = {'proved', 'passed', 'accepted', 'refuted'}
_KINDS = ('proof', 'split')
_STATUS_EVENTS = {'status-result', 'status-failed', 'control-readback'}
_PAGE = 256
_STATUS_INTERVAL = 30
_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS source (
    id INTEGER PRIMARY KEY CHECK (id=1), cursor INTEGER NOT NULL, seeded INTEGER NOT NULL
);
INSERT OR IGNORE INTO source VALUES (1, 0, 0);
CREATE TABLE IF NOT EXISTS admissions (
    admission TEXT PRIMARY KEY, agent TEXT NOT NULL, task TEXT NOT NULL, generation TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS admission_pair ON admissions(agent, task);
CREATE TABLE IF NOT EXISTS claims (
    receipt TEXT NOT NULL, admission TEXT NOT NULL, kind TEXT NOT NULL,
    PRIMARY KEY (receipt, admission, kind)
);
CREATE TABLE IF NOT EXISTS receipts (
    receipt TEXT PRIMARY KEY, task TEXT NOT NULL, agent TEXT NOT NULL, admission TEXT,
    generation TEXT NOT NULL, kind TEXT NOT NULL, bytes TEXT, stage TEXT,
    observed REAL, first_observed_accepted_at REAL, terminal INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS pending_receipts ON receipts(agent, generation) WHERE terminal=0;
CREATE TABLE IF NOT EXISTS owner_status (agent TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (
    agent TEXT NOT NULL, generation TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY (agent, generation)
);
CREATE TABLE IF NOT EXISTS health (
    agent TEXT PRIMARY KEY, at REAL NOT NULL, failed INTEGER NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL,
    receipt TEXT, stage TEXT, UNIQUE(receipt, stage)
);
PRAGMA user_version=1;
COMMIT;
"""


def _readonly(path: Path):
    return sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)


def _reader(root):
    path = Path(root).resolve() / 'feedback.sqlite'
    try:
        db = _readonly(path)
    except sqlite3.OperationalError:
        if not path.exists():
            return None
        raise
    try:
        if db.execute('PRAGMA user_version').fetchone()[0] == 0:
            db.close()
            return None
    except BaseException:
        db.close()
        raise
    db.row_factory = sqlite3.Row
    return db


def feedback_events(root, after=0, count=100):
    db = _reader(root)
    if db is None:
        return []
    with closing(db):
        rows = db.execute('SELECT seq,at,kind,data FROM events WHERE seq>? ORDER BY seq LIMIT ?',
                          (after, min(max(count, 1), 1000)))
        return [{**r, 'data': json.loads(r['data'])} for r in rows]


def _receipt(row):
    return {k: row[k] for k in row.keys() if k not in ('receipt', 'terminal')}


def feedback_snapshot(root):
    db = _reader(root)
    if db is None:
        return {'receipts': {}}
    with closing(db):
        return {'receipts': {r['receipt']: _receipt(r) for r in db.execute('SELECT * FROM receipts')}}


def _object(value):
    return value if isinstance(value, dict) else {}


def _items(value):
    return value if isinstance(value, list) else ()


def _success(data, payload, verb):
    return (data.get('returncode') == 0 and data.get('failure') is None
            and data.get('uncertain') is False and payload.get('ok') is True
            and payload.get('verb') == verb)


def _candidate(hand, agent, task):
    hand = _object(hand)
    receipt = _object(hand.get('receipt'))
    rid, kind, digest = receipt.get('id'), receipt.get('kind'), receipt.get('bytes')
    if not _hash(rid):
        return None
    if (not _hash(task) or kind not in _KINDS or not _hash(digest)
            or hand.get('task', task) != task or receipt.get('task', task) != task
            or hand.get('agent', agent) != agent or receipt.get('agent', agent) != agent
            or hand.get('cause') not in ('pnp', None) or receipt.get('cause') not in ('pnp', None)):
        return rid, None
    stage = hand.get('stage')
    return rid, (task, kind, digest, stage if isinstance(stage, str) and stage else None)


def _hands(payload, agent):
    for key in ('takes', 'recent'):
        for row in _items(payload.get(key)):
            row = _object(row)
            if row.get('cause') in ('pnp', None) and row.get('agent', agent) == agent:
                for hand in _items(row.get('hand_ins')):
                    yield _candidate(hand, agent, row.get('task'))
    # Successful verdict wake events may carry a flat list rather than lease rows.
    for hand in _items(payload.get('hand_ins')):
        hand = _object(hand)
        yield _candidate(hand, agent, hand.get('task', _object(hand.get('receipt')).get('task')))


class FeedbackFollower:
    def __init__(self, root, og_home, *, poll_seconds=30, parallel=4):
        if not math.isfinite(poll_seconds) or poll_seconds <= 0:
            raise ValueError('poll_seconds must be positive and finite')
        if type(parallel) is not int or not 1 <= parallel <= 4:
            raise ValueError('parallel must be an integer from 1 to 4')
        self.root = Path(root).resolve()
        self.home = Path(og_home).resolve()
        self.store = GenerationStore(self.root / 'generations')
        self.stop = Event()
        self.poll_seconds = poll_seconds
        self.parallel = parallel
        _private_dir(self.root)
        self.lock = _private_fd(self.root / 'feedback.lock')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = self.root / 'feedback.sqlite'
            os.close(_private_fd(path))
            db = sqlite3.connect(path)
            try:
                db.row_factory = sqlite3.Row
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('PRAGMA synchronous=FULL')
                db.executescript(_SCHEMA)
            except BaseException:
                db.close()
                raise
            self.db = db
        except BaseException:
            os.close(self.lock)
            raise

    def close(self):
        self.stop.set()
        if self.lock is not None:
            try:
                self.db.close()
            finally:
                os.close(self.lock)
                self.lock = None

    def run(self):
        while not self.stop.is_set():
            self.poll()
            self.stop.wait(self.poll_seconds)

    def _alert(self, at, kind, data, receipt=None, stage=None):
        self.db.execute('INSERT OR IGNORE INTO events(at,kind,data,receipt,stage) VALUES (?,?,?,?,?)',
                        (at, kind, json.dumps(data), receipt, stage))

    def _health(self, agent, at, source, failure=None, **details):
        previous = self.db.execute('SELECT at,failed,data FROM health WHERE agent=?', (agent,)).fetchone()
        if previous is not None and previous['at'] > at:
            return
        failed = failure is not None
        data = {'agent': agent or None, 'source': source, **details}
        if failed:
            data['failure'] = failure
        old_failure = json.loads(previous['data']) if previous and previous['failed'] else {}
        if (failed != bool(old_failure) or (failed and
                (failure, data.get('receipts')) != (old_failure.get('failure'), old_failure.get('receipts')))):
            self._alert(at, 'feedback-error' if failed else 'feedback-recovered', data)
        self.db.execute('INSERT OR REPLACE INTO health VALUES (?,?,?,?)',
                        (agent, at, failed, json.dumps(data)))

    def _association(self, receipt, agent, task, kind, generation):
        matches = self.db.execute('''
            SELECT a.admission,a.generation FROM claims c JOIN admissions a USING(admission)
            WHERE c.receipt=? AND a.agent=? AND a.task=? AND c.kind=? LIMIT 2
        ''', (receipt, agent, task, kind)).fetchall()
        if len(matches) == 1:
            return matches[0]['admission'], matches[0]['generation']
        return None, generation

    def _remember(self, admission, agent, data):
        if not isinstance(admission, str) or not admission:
            return None
        task, generation = data.get('task'), data.get('generation')
        if _hash(task) and _hash(generation):
            self.db.execute('INSERT OR IGNORE INTO admissions VALUES (?,?,?,?)',
                            (admission, agent, task, generation))
        row = self.db.execute('SELECT * FROM admissions WHERE admission=?', (admission,)).fetchone()
        if (row is None or row['agent'] != agent or (task is not None and row['task'] != task)
                or (generation is not None and row['generation'] != generation)):
            return None
        rid, kind = data.get('receipt'), data.get('receipt_kind', 'proof')
        if not _hash(rid) or kind not in _KINDS:
            return None
        if not self.db.execute('INSERT OR IGNORE INTO claims VALUES (?,?,?)', (rid, admission, kind)).rowcount:
            return rid, row['task'], kind
        self.db.execute('INSERT OR IGNORE INTO receipts(receipt,task,agent,admission,generation,kind) VALUES (?,?,?,?,?,?)',
                        (rid, row['task'], agent, admission, row['generation'], kind))
        current = self.db.execute('SELECT agent,task,kind,generation FROM receipts WHERE receipt=?', (rid,)).fetchone()
        if (current['agent'], current['task'], current['kind']) == (agent, row['task'], kind):
            bound = self._association(rid, agent, row['task'], kind, current['generation'])
            self.db.execute('UPDATE receipts SET admission=?,generation=? WHERE receipt=?', (*bound, rid))
        return rid, row['task'], kind

    def _observe(self, agent, candidates, at, source, owner_seq=None, provenance=None):
        seen = {}
        for candidate in candidates:
            if candidate is not None:
                rid, evidence = candidate
                seen.setdefault(rid, set()).add(evidence)
        conflicts = []
        for rid, entries in seen.items():
            row = self.db.execute('SELECT * FROM receipts WHERE receipt=?', (rid,)).fetchone()
            if None in entries or len({entry[:3] for entry in entries}) != 1:
                if row is not None:
                    conflicts.append(rid)
                continue
            task, kind, digest, _ = next(iter(entries))
            if row is not None and (
                (row['agent'], row['task'], row['kind']) != (agent, task, kind)
                or row['bytes'] not in (None, digest)
            ):
                conflicts.append(rid)
                continue
            stages = {entry[3] for entry in entries if entry[3] is not None}
            stage = next(iter(stages)) if len(stages) == 1 else None
            self._observe_receipt(row, rid, agent, task, kind, digest, stage, at, source, owner_seq, provenance)
        return sorted(conflicts)

    def _observe_receipt(self, row, rid, agent, task, kind, digest, stage, at, source, owner_seq, provenance):
        if row is not None:
            generation = row['generation']
        else:
            # An authoritative native one-off is local evidence, not a registered admission hand-in.
            local = self.db.execute('SELECT generation FROM admissions WHERE agent=? AND task=? LIMIT 1',
                                    (agent, task)).fetchone()
            if local is None:
                return
            generation = local['generation']
        admission, generation = self._association(rid, agent, task, kind, generation)
        accepted = row['first_observed_accepted_at'] if row else None
        if stage in _ACCEPTED and (accepted is None or at < accepted):
            accepted = at
        old_stage, old_at = (row['stage'], row['observed']) if row else (None, None)
        terminal = stage in _TERMINAL_STAGES
        old_terminal = old_stage in _TERMINAL_STAGES
        advance = stage is not None and (
            (terminal and not old_terminal)
            or (terminal == old_terminal and (old_stage is None or at >= old_at))
        )
        effective = stage if advance else old_stage
        observed = at if advance or old_at is None else old_at
        self.db.execute('INSERT OR REPLACE INTO receipts VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                        (rid, task, agent, admission, generation, kind, digest, effective, observed,
                         accepted, effective in _TERMINAL_STAGES))
        if terminal and advance and stage != old_stage:
            self._alert(at, 'verdict', {'receipt': rid, 'task': task, 'agent': agent, 'admission': admission,
                                      'association': 'registered' if admission is not None else 'unlinked',
                                      'generation': generation, 'kind': kind, 'bytes': digest, 'stage': stage,
                                      'observed': at, 'first_observed_accepted_at': accepted,
                                      'source': source, 'owner_seq': owner_seq, **(provenance or {})}, rid, stage)

    def _observe_status(self, agent, data, at, source, generation=None, owner_seq=None):
        payload = _object(data.get('payload'))
        details = {'generation': generation, 'owner_seq': owner_seq,
                   **{key: data[key] for key in ('stdout', 'stderr', 'stdout_preview', 'stderr_preview')
                      if key in data}}
        if _success(data, payload, 'status') and _success_shape(payload, ('status',)):
            if source == 'owner':
                self.db.execute('''INSERT INTO owner_status VALUES (?,?) ON CONFLICT(agent)
                                   DO UPDATE SET at=max(at,excluded.at)''', (agent, at))
            provenance = {key: data[key] for key in ('stdout', 'stderr') if key in data}
            conflicts = self._observe(agent, _hands(payload, agent), at, source, owner_seq, provenance)
            if conflicts:
                self._health(agent, at, source, 'receipt-identity-mismatch', receipts=conflicts, **details)
                return False
            self._health(agent, at, source, **details)
            return True
        failure = data.get('failure') or payload.get('refused') or 'invalid-status'
        self._health(agent, at, source, failure, returncode=data.get('returncode'),
                     error=data.get('error'), **details)
        return False

    def _owner_event(self, seq, at, agent, kind, raw):
        if not isinstance(agent, str) or not _AGENT.fullmatch(agent):
            return
        data = _object(json.loads(raw))
        claim = self._remember(data.get('admission'), agent, data)
        payload = _object(data.get('payload'))
        if (kind in _STATUS_EVENTS or payload.get('verb') == 'status'
                or (kind in ('verdict', 'worker-halted') and 'returncode' in data and not data.get('operation'))):
            self._observe_status(agent, data, at, 'owner', data.get('generation'), seq)
        elif (kind in ('handed-in', 'split-handed-in') and claim is not None
              and _success(data, payload, 'submit' if kind == 'handed-in' else 'add')):
            receipt = _object(payload.get('receipt'))
            # Older submit acknowledgements omitted bytes; the owner recorded the exact checker bytes.
            operation = _object(data.get('operation'))
            if (kind == 'handed-in' and 'bytes' not in receipt and operation.get('task') == claim[1]
                    and _hash(operation.get('judge_bytes'))):
                receipt = {**receipt, 'bytes': operation['judge_bytes']}
            if (receipt.get('id') != claim[0] or payload.get('task') != claim[1]
                    or payload.get('cause') != 'pnp' or receipt.get('kind', claim[2]) != claim[2]):
                conflicts = [claim[0]]
            elif 'kind' in receipt and 'bytes' in receipt:
                candidate = _candidate({**payload, 'receipt': receipt}, agent, claim[1])
                conflicts = self._observe(agent, [candidate], at, 'owner', seq)
            else:
                conflicts = []
            if conflicts:
                self._health(agent, at, 'owner', 'receipt-identity-mismatch', receipts=conflicts, owner_seq=seq)
        elif payload.get('woke') == 'verdict' and _success(data, payload, 'wait'):
            conflicts = self._observe(agent, _hands(payload, agent), at, 'owner', seq)
            if conflicts:
                self._health(agent, at, 'owner', 'receipt-identity-mismatch', receipts=conflicts, owner_seq=seq)

    def _consume_owner(self):
        cursor, seeded = self.db.execute('SELECT cursor,seeded FROM source').fetchone()
        moved = 0
        with closing(_readonly(self.root / 'runtime.sqlite')) as owner:
            if not seeded:
                with self.db:
                    for admission, agent, raw in owner.execute('SELECT admission,agent,data FROM admissions'):
                        if self.stop.is_set():
                            return cursor, moved
                        if isinstance(agent, str) and _AGENT.fullmatch(agent):
                            self._remember(admission, agent, _object(json.loads(raw)))
                    self.db.execute('UPDATE source SET seeded=1')
            upper = owner.execute('SELECT coalesce(max(seq),0) FROM events').fetchone()[0]
            if upper < cursor:
                raise ValueError('owner event sequence is behind the feedback cursor')
            while cursor < upper and not self.stop.is_set():
                page = owner.execute('''SELECT seq,at,agent,kind,data FROM events
                    WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?''', (cursor, upper, _PAGE))
                previous = cursor
                with closing(page), self.db:
                    for seq, at, agent, kind, raw in page:
                        self._owner_event(seq, at, agent, kind, raw)
                        cursor = seq
                        moved += 1
                    if cursor == previous:
                        raise ValueError('owner event history changed during collection')
                    self.db.execute('UPDATE source SET cursor=?', (cursor,))
        return cursor, moved

    def _consume(self, summary):
        try:
            cursor, moved = self._consume_owner()
        except (sqlite3.Error, ValueError) as exc:
            with self.db:
                self._health('', time.time(), 'journal', 'owner-history-unavailable', error=str(exc))
            return False
        with self.db:
            self._health('', time.time(), 'journal')
        summary['owner_cursor'] = cursor
        summary['owner_events'] += moved
        return True

    def _due(self, now):
        cutoff = now - _STATUS_INTERVAL
        return self.db.execute('''
            SELECT DISTINCT r.agent,r.generation,p.at FROM receipts r
            LEFT JOIN attempts p ON p.agent=r.agent AND p.generation=r.generation
            LEFT JOIN owner_status s ON s.agent=r.agent
            WHERE r.terminal=0 AND (s.at IS NULL OR s.at<=?) AND NOT EXISTS (
                SELECT 1 FROM attempts recent WHERE recent.agent=r.agent AND recent.at>?
            ) ORDER BY p.at,r.agent,r.generation
        ''', (cutoff, cutoff))

    def _status(self, agent, generation) -> OgResult:
        pin = self.store.get(generation)
        client = OgClient(pin.ogzip, self.home, self.root / 'raw', python=pin.python)
        return client.run(agent, ['status'], timeout=45, cancel=self.stop)

    def _read_status(self, agent, generation):
        try:
            result = self._status(agent, generation)
            return time.time(), _outcome(result)
        except Exception as exc:
            return time.time(), {'failure': 'status-exception', 'error': f'{type(exc).__name__}: {exc}'}

    def poll(self):
        summary = {'owner_cursor': self.db.execute('SELECT cursor FROM source').fetchone()[0],
                   'owner_events': 0, 'status_reads': 0, 'status_failures': 0}
        if not self._consume(summary) or self.stop.is_set():
            return summary
        # One batch at a time: don't enqueue stale work behind a long native read.
        remaining = {r['agent'] for r in self._due(time.time())}
        if not remaining:
            return summary
        with ThreadPoolExecutor(max_workers=self.parallel, thread_name_prefix='feedback') as pool:
            while remaining and not self.stop.is_set():
                now = time.time()
                batch = {}
                for agent, generation, _ in self._due(now):
                    if agent in remaining:
                        batch.setdefault(agent, generation)
                        if len(batch) == self.parallel:
                            break
                if not batch:
                    break
                with self.db:
                    self.db.executemany('INSERT OR REPLACE INTO attempts VALUES (?,?,?)',
                                        ((agent, generation, now) for agent, generation in batch.items()))
                remaining.difference_update(batch)
                futures = {agent: pool.submit(self._read_status, agent, generation)
                           for agent, generation in batch.items()}
                results = {agent: future.result() for agent, future in futures.items()}
                # Prefer owner evidence appended while the fallback reads were in flight.
                owner_available = self._consume(summary)
                for agent, (at, data) in results.items():
                    generation = batch[agent]
                    with self.db:
                        self.db.execute('UPDATE attempts SET at=max(at,?) WHERE agent=? AND generation=?',
                                        (at, agent, generation))
                        success = self._observe_status(agent, data, at, 'fallback', generation)
                    summary['status_reads'] += 1
                    summary['status_failures'] += not success
                if not owner_available:
                    break
        return summary
