"""Reserve standalone method work and review exact local receipts; never nominate."""
import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata

import desk
import frontier
import lifecycle


_MAX_QUEUED = 16
_TABLES = {'scout': 'opportunity_explore', 'execute': 'opportunity_execute'}
_MAX_ACTIVE = {'scout': 2, 'execute': 3}
_MAX_CLAIM_PASSES = 8
# Keep legacy scout IDs intact and the two namespaces disjoint in JSON/JS.
_EXECUTE_BASE = 1 << 52
_MAX_WIRE_ID = 2 * _EXECUTE_BASE - 1
_MAX_CAPSULE = 8192
_MAX_FIELD = 1024
_MAX_REPORT_WIRE = 12 * 1024
_OUTCOMES = ('completed', 'failed', 'cancelled')
_DISPOSITIONS = ('promising', 'no-route', 'needs-evidence')
_TEXT_FIELDS = ('finding', 'first_check', 'limits')
_HELPER_SEPARATOR = '\n--- standalone helper ---\n'
_BINDING_FIELDS = ('statement_sha256', 'imports_sha256')
_KEY = re.compile(r'[0-9a-f]{64}')
_NATIVE_ID = re.compile(r'[A-Za-z0-9_.-]{1,160}')
_RUN_NAME = re.compile(r'[A-Za-z0-9_.-]{1,255}')
_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.IGNORECASE)
# Defense in depth, not proof that arbitrary opaque text is public. The producer
# must only supply public evidence and must not load private receipts into it.
_CREDENTIAL = re.compile(
    r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'
    r'|\b(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|AIza)[A-Za-z0-9_-]{16,}'
    r'|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'
    r'|\b(?:Bearer|Basic)[ \t]+[A-Za-z0-9+/_.=-]{12,}'
    r'|\b[a-z][a-z0-9+.-]*://[^/\s@]+:[^/\s@]+@'
    r'|\b(?:api[_-]?key|access[_-]?token|lease[_ -]?(?:id|token)|capability|client[_-]?secret|password|token|secret|credential)'
    r'''["']?\s*[:=]\s*["']?[^\s"',;:{}\[\]=]+''',
    re.IGNORECASE,
)
_CAPABILITY = re.compile(r'(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])')
_PATH = re.compile(r'[/\\][\w.~%-]+')
_SCHEMA = '''
CREATE TABLE IF NOT EXISTS {table} (
    id INTEGER PRIMARY KEY, gap TEXT NOT NULL, key TEXT NOT NULL UNIQUE,
    capsule TEXT NOT NULL, queued_at REAL NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('queued','invoking','running','completed','failed','cancelled','resolved','withdrawn')),
    session TEXT, claimed_at REAL, job TEXT, agent TEXT, recorded_at REAL,
    settled_at REAL, report TEXT, reason TEXT,
    {fields}
    UNIQUE(session,job),
    CHECK((session IS NULL) = (phase IN ('queued','withdrawn'))),
    CHECK((session IS NULL) = (claimed_at IS NULL)),
    CHECK((job IS NULL) = (agent IS NULL)),
    CHECK((job IS NULL) = (recorded_at IS NULL)),
    CHECK(phase='resolved' OR (job IS NULL) = (phase IN ('queued','invoking','withdrawn'))),
    CHECK((settled_at IS NOT NULL) = (phase IN ('completed','failed','cancelled','resolved','withdrawn'))),
    CHECK(report IS NULL OR phase IN ('completed','failed','cancelled')),
    CHECK((reason IS NOT NULL) = (phase IN ('resolved','withdrawn'))){checks})
'''
_OPEN_INDEX = '''
CREATE INDEX IF NOT EXISTS {table}_open ON {table}(phase,id)
 WHERE phase IN ('queued','invoking','running')
'''
_SCOUT_ROUTE = '''
CREATE TABLE IF NOT EXISTS opportunity_scout_route (
    scout INTEGER PRIMARY KEY REFERENCES opportunity_explore(id),
    execution INTEGER REFERENCES opportunity_execute(id),
    decision TEXT NOT NULL CHECK(decision IN ('queued','duplicate','not-promising','no-report','not-standalone','exact-target')))
'''
_IDLE = {'state': 'idle'}
_FENCE_ERRORS = (OSError, sqlite3.Error, RuntimeError, subprocess.SubprocessError, desk.DeskError)


def _has_table(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _ensure_table(db, lane):
    table = _TABLES[lane]
    if lane == 'execute':
        # A separate table lets a still-running pre-migration watcher count only
        # scouts against its original backlog cap. New readers accept either schema.
        fields = f'''
            parent_id INTEGER UNIQUE REFERENCES {_TABLES['scout']}(id),
            run TEXT, revision INTEGER,
        '''
        checks = f''',
            UNIQUE(run,revision), CHECK((run IS NULL) = (revision IS NULL)),
            CHECK((run IS NULL) != (parent_id IS NULL)),
            CHECK(revision BETWEEN 0 AND {_MAX_WIRE_ID}),
            CHECK(id > 0 AND id < {_EXECUTE_BASE})
        '''
    else:
        fields = checks = ''
    db.execute(_SCHEMA.format(table=table, fields=fields, checks=checks))
    db.execute(_OPEN_INDEX.format(table=table))


def _public_text(value, bound, field, *, blank=False):
    if (not isinstance(value, str) or len(value) > bound or (not blank and not value.strip())
            or any(c not in '\n\t' and unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in value)
            or len(value.encode('utf-8')) > bound or _UUID.search(value)
            or _CREDENTIAL.search(value) or _CAPABILITY.search(value)):
        raise ValueError(f'invalid or unsafe exploration {field}')


def _helper_text(value, field, *, blank=False):
    _public_text(value, _MAX_FIELD, field, blank=blank)
    if _PATH.search(value) or desk.GAP.search(value):
        raise ValueError(f'invalid or unsafe exploration {field}')


def _premise(fields):
    if not isinstance(fields, dict) or fields.keys() != set(_TEXT_FIELDS):
        raise ValueError('invalid exploration premise schema')
    for field in _TEXT_FIELDS:
        _helper_text(fields[field], field)
    return json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _native_id(value):
    # Native session IDs can be UUID-shaped; they are provenance, not capsule text.
    if (not isinstance(value, str) or not _NATIVE_ID.fullmatch(value)
            or _CREDENTIAL.search(value) or _CAPABILITY.search(value)):
        raise ValueError('invalid native identity')


def _wire_id(lane, ident):
    return ident + (_EXECUTE_BASE if lane == 'execute' else 0)


def _row_id(value):
    if type(value) is not int or not 0 < value <= _MAX_WIRE_ID or value == _EXECUTE_BASE:
        raise ValueError('invalid exploration ID')
    return ('execute', value - _EXECUTE_BASE) if value > _EXECUTE_BASE else ('scout', value)


def _held_key(work, run, revision):
    if not isinstance(run, (str, Path)) or type(revision) is not int or not 0 <= revision <= _MAX_WIRE_ID:
        raise ValueError('invalid held exploration route')
    path = Path(run)
    if (str(path) != str(run) or path.parent != work.resolve() / 'runs'
            or path.name in ('.', '..') or not _RUN_NAME.fullmatch(path.name)
            or _UUID.search(path.name) or _CREDENTIAL.search(path.name) or _CAPABILITY.search(path.name)):
        raise ValueError('invalid held exploration route')
    return str(path), revision


@contextmanager
def _read(root, lane='scout'):
    if not (root / 'frontier.sqlite3').is_file():
        yield None
        return
    with frontier.journal(root) as db:
        db.execute('BEGIN')
        yield db if _has_table(db, _TABLES[lane]) else None


@contextmanager
def _write(root, *, create=False):
    if not create and not (root / 'frontier.sqlite3').is_file():
        raise ValueError('no exploration journal')
    with frontier.journal(root, write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        if create:
            _ensure_table(db, 'scout')
        yield db


def enqueue(root, *, gap, key, capsule) -> bool:
    """Keep one immutable candidate per producer-computed gap/evidence SHA-256."""
    if not desk.valid_gap(gap) or not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ValueError('invalid exploration gap or evidence key')
    _public_text(capsule, _MAX_CAPSULE, 'capsule')
    with _write(Path(root).absolute(), create=True) as db:
        return db.execute('''
            INSERT INTO opportunity_explore(gap,key,capsule,queued_at,phase)
            SELECT ?,?,?,?,'queued'
             WHERE (SELECT count(*) FROM opportunity_explore WHERE phase='queued') < ?
            ON CONFLICT(key) DO NOTHING
        ''', (gap, key, capsule, time.time(), _MAX_QUEUED)).rowcount == 1


def enqueue_held(work, *, gap, run, revision, premise, now=None) -> dict:
    """Queue one immutable private premise after exact-run authorization by lifecycle."""
    work = Path(work).absolute()
    run, revision = _held_key(work, run, revision)
    if not desk.valid_gap(gap):
        raise ValueError('invalid exploration gap')
    capsule = _premise(premise)
    stamp = time.time() if now is None else now
    if type(stamp) not in (int, float) or not 0 <= stamp <= _MAX_WIRE_ID:
        raise ValueError('invalid held exploration timestamp')
    table = _TABLES['execute']
    with _write(work / 'frontier', create=True) as db:
        _ensure_table(db, 'execute')
        row = db.execute(f'SELECT id,gap,phase,capsule FROM {table} WHERE run=? AND revision=?',
                         (run, revision)).fetchone()
        if row is not None:
            if (row['gap'], row['capsule']) != (gap, capsule):
                raise ValueError('held exploration already has a different premise for this revision')
            return {'state': row['phase'], 'id': _wire_id('execute', row['id'])}
        key = _execution_key('held', run, revision)
        ident = db.execute(f'''
            INSERT INTO {table}(gap,key,capsule,queued_at,phase,run,revision)
            VALUES (?,?,?,?,'queued',?,?)
        ''', (gap, key, capsule, stamp, run, revision)).lastrowid
        return {'state': 'queued', 'id': _wire_id('execute', ident)}


def held_status(work, *, run, revision) -> dict:
    """Read only the exact run/revision; the caller must authorize access."""
    work = Path(work).absolute()
    run, revision = _held_key(work, run, revision)
    table = _TABLES['execute']
    with _read(work / 'frontier', 'execute') as db:
        row = (db.execute(f'''SELECT id,phase,report,reason,queued_at,claimed_at,recorded_at,settled_at
                                FROM {table} WHERE run=? AND revision=?''', (run, revision)).fetchone()
               if db is not None else None)
        if row is None:
            return _IDLE.copy()
        item = dict(row)
        item['id'] = _wire_id('execute', item['id'])
        item['state'] = item.pop('phase')
        if item['report'] is not None:
            item['report'] = json.loads(item['report'])
        return item


def _execution_key(*parts):
    return sha256(frontier.encode(['method-execute-v1', *parts]).encode()).hexdigest()


def _next_id(db, lane):
    table = _TABLES[lane]
    if lane == 'scout':
        eligible = f'''AND NOT EXISTS (SELECT 1 FROM {table} active WHERE active.gap=q.gap
                                      AND active.phase IN ('invoking','running'))'''
        order = 'q.id'
    else:
        eligible = ''
        order = '(q.run IS NULL),q.id'
    return db.execute(f'''
        SELECT q.* FROM {table} q WHERE q.phase='queued'
         AND (SELECT count(*) FROM {table} WHERE phase IN ('invoking','running')) < ?
         {eligible}
         ORDER BY {order} LIMIT 1
    ''', (_MAX_ACTIVE[lane],)).fetchone()


def _route(lane, row):
    if lane == 'execute' and row['run'] is not None:
        return {'run': row['run'], 'revision': row['revision']}
    return None


def _accepted_proof(work, accepted, gap):
    path = frontier.proof_path(gap)
    return path in desk.upstream.pinned_proof_blobs(work, accepted.sha, (path,))


def _terminal(db, gap):
    return _has_table(db, 'desk_settlement') and db.execute(
        "SELECT 1 FROM desk_settlement WHERE gap=? AND source='desk-terminal'", (gap,)).fetchone() is not None


def _withdrawal_reason(work, accepted, row, lane, route):
    if route is not None and not lifecycle.helper_route_is_current(work, **route):
        return 'stale-held-run'
    if _accepted_proof(work, accepted, row['gap']):
        return 'accepted-proof'
    if lane == 'scout':
        try:
            binding = json.loads(row['capsule'])['target_binding']
            if lifecycle.has_ready_candidate(work, row['gap'], binding):
                return 'locally-checked'
        except (ValueError, TypeError, KeyError):
            raise ValueError('missing exact exploration target binding') from None
    return None


def _claim(root, session, work=None, *, lane='scout'):
    _native_id(session)
    if lane not in _TABLES:
        raise ValueError('invalid exploration lane')
    table = _TABLES[lane]
    for _ in range(_MAX_CLAIM_PASSES):
        # No writes or Git reads on empty/saturated state. Avoid holding the
        # frontier writer across local Git/lifecycle reads, then reselect exactly.
        with _read(root, lane) as db:
            picked = _next_id(db, lane) if db is not None else None
        if picked is None:
            return _IDLE.copy()
        route = _route(lane, picked)
        reason = None
        if work is not None:
            accepted = _accepted_for_claim(work)
            if accepted is None:
                return _IDLE.copy()
            reason = _withdrawal_reason(work, accepted, picked, lane, route)
        with _write(root) as db:
            row = _next_id(db, lane)
            if row is None:
                return _IDLE.copy()
            if work is not None and row['id'] != picked['id']:
                if lane == 'scout':
                    return _IDLE.copy()
                continue
            ident = row['id']
            if work is not None and reason is None and _terminal(db, row['gap']):
                reason = 'desk-terminal'
            if reason:
                db.execute(f"UPDATE {table} SET phase='withdrawn',reason=?,settled_at=? WHERE id=?",
                           (reason, time.time(), ident))
            else:
                db.execute(f"UPDATE {table} SET phase='invoking',session=?,claimed_at=? WHERE id=?",
                           (session, time.time(), ident))
                return {'state': 'invoking', 'id': _wire_id(lane, ident), 'capsule': row['capsule'],
                        **({'route': route} if route is not None else {})}
        if lane == 'scout':
            return _IDLE.copy()
        # A stale request must not cost a slot or indefinitely block the queue.
    return _IDLE.copy()


def claim(root, session) -> dict:
    """Atomically reserve a slot; production callers use the fenced CLI."""
    return _claim(Path(root).absolute(), session)


def _accepted_for_claim(work):
    try:
        desk.authority(work)
    except desk.DeskError:
        return None
    path = work / 'desk' / 'state.sqlite3'
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            if desk._latched_stop(db):
                return None
    accepted = desk.upstream.accepted(work)
    return accepted if accepted is not None and not accepted.stopped else None


def _owned(db, table, session, ident):
    row = (db.execute(f'SELECT * FROM {table} WHERE id=? AND session=?', (ident, session)).fetchone()
           if _has_table(db, table) else None)
    if row is None:
        raise ValueError('no matching owned exploration')
    return row


def record(root, session, ident, job, agent):
    for value in (session, job, agent):
        _native_id(value)
    lane, ident = _row_id(ident)
    table = _TABLES[lane]
    with _write(Path(root).absolute()) as db:
        row = _owned(db, table, session, ident)
        if row['phase'] == 'invoking':
            # Keep one owner for the same exact native job across both lanes.
            other = _TABLES['execute' if lane == 'scout' else 'scout']
            if _has_table(db, other) and db.execute(f'SELECT 1 FROM {other} WHERE session=? AND job=?',
                                                    (session, job)).fetchone():
                raise ValueError('exploration receipt is stale or conflicts')
            db.execute(f'''
                UPDATE {table} SET phase='running',job=?,agent=?,recorded_at=? WHERE id=?
            ''', (job, agent, time.time(), ident))
        elif row['phase'] == 'resolved' or (row['job'], row['agent']) != (job, agent):
            raise ValueError('exploration receipt is stale or conflicts')
        return {'state': 'running', 'job': job, 'agent': agent}


class _ReportRejected(ValueError):
    """Validation failed before the settlement writer opened."""


def _report(report, outcome, lane):
    if report is None:
        return None
    if (not isinstance(report, dict) or report.keys() != {'disposition', *_TEXT_FIELDS}
            or report['disposition'] not in _DISPOSITIONS):
        raise _ReportRejected('invalid exploration report schema')
    try:
        for field in _TEXT_FIELDS:
            if lane == 'execute':
                _helper_text(report[field], field, blank=outcome != 'completed')
            else:
                _public_text(report[field], _MAX_FIELD, field, blank=outcome != 'completed')
    except ValueError as exc:
        raise _ReportRejected(str(exc)) from None
    return frontier.encode(report)


def _scout_target(capsule):
    try:
        decoded = json.loads(capsule)
    except (ValueError, RecursionError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _queue_from_scout(db, row, encoded, stamp):
    table = _TABLES['execute']
    _ensure_table(db, 'execute')
    db.execute(_SCOUT_ROUTE)

    def record_route(decision, execution=None):
        db.execute("INSERT INTO opportunity_scout_route VALUES (?,?,?)", (row['id'], execution, decision))

    if encoded is None:
        return record_route('no-report')
    report = json.loads(encoded)
    if report['disposition'] != 'promising':
        return record_route('not-promising')
    fields = {field: report[field] for field in _TEXT_FIELDS}
    parts = {field: text.split(_HELPER_SEPARATOR) for field, text in fields.items()}
    if any(len(pair) != 1 for pair in parts.values()):
        # Framing is additive to the native four-field report contract.
        if any(len(pair) != 2 or not pair[0].strip() for pair in parts.values()):
            return record_route('not-standalone')
        fields = {field: pair[1].strip() for field, pair in parts.items()}
    try:
        capsule = _premise(fields)
    except ValueError:
        return record_route('not-standalone')
    scout = _scout_target(row['capsule'])
    proposition = scout.get('public_proposition')
    if isinstance(proposition, str):
        exact = ' '.join(proposition.split())
        if exact and any(exact in ' '.join(text.split()) for text in fields.values()):
            return record_route('exact-target')
    target = scout.get('target_binding')
    for existing in db.execute(f'''
        SELECT e.id,s.capsule FROM {table} e JOIN {_TABLES['scout']} s ON s.id=e.parent_id
         WHERE e.gap=? AND e.capsule=? AND e.phase NOT IN ('withdrawn','resolved')
         ORDER BY e.id DESC
    ''', (row['gap'], capsule)):
        if _scout_target(existing['capsule']).get('target_binding') == target:
            return record_route('duplicate', existing['id'])
    execution = db.execute(f'''
        INSERT INTO {table}(gap,key,capsule,queued_at,phase,parent_id)
        VALUES (?,?,?,?,'queued',?)
    ''', (row['gap'], _execution_key('scout', row['id']), capsule, stamp, row['id'])).lastrowid
    record_route('queued', execution)


def settle(root, session, ident, job, outcome, report=None, *, work=None):
    _native_id(session)
    _native_id(job)
    lane, ident = _row_id(ident)
    if outcome not in _OUTCOMES:
        raise ValueError('invalid exploration outcome')
    encoded = _report(report, outcome, lane)
    table = _TABLES[lane]
    with _write(Path(root).absolute()) as db:
        row = _owned(db, table, session, ident)
        if row['job'] != job:
            raise ValueError('no matching recorded exploration job')
        if row['phase'] == 'running':
            stamp = time.time()
            db.execute(f'''
                UPDATE {table} SET phase=?,report=?,settled_at=? WHERE id=?
            ''', (outcome, encoded, stamp, ident))
            if lane == 'scout' and outcome == 'completed':
                _queue_from_scout(db, row, encoded, stamp)
        elif (row['phase'], row['report']) != (outcome, encoded):
            raise ValueError('exploration settlement is stale or conflicts')
        route = _route(lane, row) if work is not None and encoded is not None else None
    ack = {'state': outcome}
    if route is not None:
        # Delivery is advisory and must not obscure a durable settlement. Recheck
        # outside the writer; any unavailable route is omitted, never replayed.
        try:
            accepted = _accepted_for_claim(work)
            if accepted is not None and _withdrawal_reason(work, accepted, row, lane, route) is None:
                with _read(Path(root).absolute(), lane) as db:
                    if db is not None and not _terminal(db, row['gap']):
                        ack['route'] = route
        except _FENCE_ERRORS:
            pass
    return ack


def resolve(root, session, ident, reason):
    """Operator attestation only: use after confirming no job is live or may start."""
    _native_id(session)
    lane, ident = _row_id(ident)
    table = _TABLES[lane]
    _public_text(reason, _MAX_FIELD, 'resolution reason')
    with _write(Path(root).absolute()) as db:
        row = _owned(db, table, session, ident)
        if row['phase'] in ('invoking', 'running'):
            db.execute(f'''
                UPDATE {table} SET phase='resolved',reason=?,settled_at=? WHERE id=?
            ''', (reason, time.time(), ident))
        elif (row['phase'], row['reason']) != ('resolved', reason):
            raise ValueError('exploration resolution is stale or conflicts')
        return {'state': 'resolved'}


def previous_outcome(root, gap):
    """Return the latest public scout assessment, never a private execution result."""
    with _read(Path(root).absolute()) as db:
        if db is None:
            return None
        row = db.execute("SELECT id,phase,report FROM opportunity_explore WHERE gap=? "
                         "AND phase IN ('completed','failed','cancelled') ORDER BY id DESC LIMIT 1", (gap,)).fetchone()
        if row is None:
            return None
        report = json.loads(row['report']) if row['report'] else None
        return {'attempt': row['id'], 'outcome': report['disposition'] if report else row['phase'],
                **({'finding': report['finding']} if report else {})}


def reusable_for(work, *, gap, binding) -> dict | None:
    """Return the newest promising standalone result for this exact posted binding."""
    if (not desk.valid_gap(gap) or not isinstance(binding, dict)
            or binding.keys() != {'mode', *_BINDING_FIELDS} or binding['mode'] not in ('check', 'refute')
            or any(not isinstance(binding[field], str) or not _KEY.fullmatch(binding[field])
                   for field in _BINDING_FIELDS)):
        return None
    with _read(Path(work).absolute() / 'frontier', 'execute') as db:
        if db is None:
            return None
        rows = db.execute(f'''
            SELECT e.id,e.parent_id,e.report,s.capsule FROM {_TABLES['execute']} e
              JOIN {_TABLES['scout']} s ON s.id=e.parent_id AND s.gap=e.gap
             WHERE e.gap=? AND e.phase='completed' AND json_extract(e.report,'$.disposition')='promising'
             ORDER BY e.settled_at DESC,e.id DESC
        ''', (gap,))
        for row in rows:
            try:
                scout = json.loads(row['capsule'])
            except (ValueError, RecursionError):
                continue
            if isinstance(scout, dict) and scout.get('target_binding') == binding:
                return {'id': _wire_id('execute', row['id']), 'parent_id': row['parent_id'],
                        'report': json.loads(row['report'])}
    return None


def inbox(root, *, limit=8, before=None):
    if type(limit) is not int or not 1 <= limit <= 32:
        raise ValueError('invalid exploration inbox limit')
    cursor = _row_id(before) if before is not None else None
    lanes = {lane: {'active_ids': [], 'queued': 0} for lane in _TABLES}
    result = {'active_ids': [], 'queued': 0, 'lanes': lanes, 'items': [], 'next_before': None}
    with _read(Path(root).absolute()) as db:
        if db is None:
            return result
        selects = []
        for lane, table in _TABLES.items():
            if not _has_table(db, table):
                continue
            counts = lanes[lane]
            counts['active_ids'] = [_wire_id(lane, r[0]) for r in db.execute(
                f"SELECT id FROM {table} WHERE phase IN ('invoking','running') ORDER BY id")]
            counts['queued'] = db.execute(f"SELECT count(*) FROM {table} WHERE phase='queued'").fetchone()[0]
            result['active_ids'].extend(counts['active_ids'])
            result['queued'] += counts['queued']
            if lane == 'execute':
                fields = f"""id+{_EXECUTE_BASE} AS id,parent_id,
                    CASE WHEN run IS NULL THEN 'scout-report' ELSE 'held' END AS origin,
                    CASE WHEN run IS NULL THEN key END AS key,
                    CASE WHEN run IS NULL THEN capsule END AS capsule,
                    CASE WHEN run IS NULL THEN report END AS report,
                    CASE WHEN run IS NULL OR phase='withdrawn' THEN reason END AS reason"""
            else:
                fields = "id,NULL AS parent_id,'board' AS origin,key,capsule,report,reason"
            selects.append(f"""SELECT {fields},'{lane}' AS lane,gap,phase,
                               session,job,agent,queued_at,claimed_at,recorded_at,settled_at FROM {table}""")
        query = 'SELECT * FROM (' + ' UNION ALL '.join(selects) + ')'
        params = []
        if cursor is not None:
            table = _TABLES[cursor[0]]
            stamp = (db.execute(f'SELECT queued_at FROM {table} WHERE id=?', (cursor[1],)).fetchone()
                     if _has_table(db, table) else None)
            if stamp is None:
                raise ValueError('no matching exploration inbox cursor')
            query += ' WHERE (queued_at,id) < (?,?)'
            params.extend((stamp['queued_at'], before))
        rows = db.execute(query + ' ORDER BY queued_at DESC,id DESC LIMIT ?', (*params, limit + 1)).fetchall()
        has_scout_routes = _has_table(db, 'opportunity_scout_route')
        for row in rows[:limit]:
            item = dict(row)
            if item['report'] is not None:
                item['report'] = json.loads(item['report'])
            item['outcome'] = item['phase'] if item['phase'] in _OUTCOMES else None
            if item['lane'] == 'scout' and has_scout_routes:
                route = db.execute('SELECT execution,decision FROM opportunity_scout_route WHERE scout=?',
                                   (item['id'],)).fetchone()
                if route is not None:
                    execution, decision = route
                    item['helper_route'] = {'decision': decision,
                                            'id': _wire_id('execute', execution) if execution is not None else None}
            result['items'].append(item)
        if len(rows) > limit:
            result['next_before'] = rows[limit - 1]['id']
    return result


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate exploration report keys')
    return result


def _read_report(source):
    if source.isatty():
        return None
    raw = source.read(_MAX_REPORT_WIRE + 1)
    if len(raw) > _MAX_REPORT_WIRE:
        raise _ReportRejected('exploration report exceeds input bound')
    if not raw.strip():
        return None
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise _ReportRejected('invalid exploration report JSON') from None


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'invalid exploration journal arguments\n')


def main(argv=None, *, work=desk.WORK, stdin=None):
    parser = _Parser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for command in ('claim', 'record', 'settle', 'resolve'):
        action = sub.add_parser(command)
        action.add_argument('session')
        if command == 'claim':
            action.add_argument('--lane', choices=tuple(_TABLES), default='scout')
        else:
            action.add_argument('id', type=int)
        if command in ('record', 'settle'):
            action.add_argument('job')
        if command == 'record':
            action.add_argument('agent')
        elif command == 'settle':
            action.add_argument('outcome', choices=_OUTCOMES)
        elif command == 'resolve':
            action.add_argument('reason', help='operator confirmation: job is dead or no invocation can start')
    review = sub.add_parser('inbox', help='read provenance and advisory reports; phases do not attest liveness')
    review.add_argument('--limit', type=int, default=8)
    review.add_argument('--before', type=int)
    args = parser.parse_args(argv)
    work = Path(work).absolute()
    root = work / 'frontier'
    try:
        if args.command == 'claim':
            result = _claim(root, args.session, work=work, lane=args.lane)
        elif args.command == 'record':
            result = record(root, args.session, args.id, args.job, args.agent)
        elif args.command == 'settle':
            result = settle(root, args.session, args.id, args.job, args.outcome,
                            _read_report(sys.stdin.buffer if stdin is None else stdin), work=work)
        elif args.command == 'resolve':
            result = resolve(root, args.session, args.id, args.reason)
        else:
            result = inbox(root, limit=args.limit, before=args.before)
    except _ReportRejected as exc:
        print(f'opportunity explore: {exc}', file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f'opportunity explore: {exc}', file=sys.stderr)
        return 2
    except _FENCE_ERRORS:
        print('opportunity explore: journal or local fence unavailable', file=sys.stderr)
        return 2
    print(frontier.encode(result))
    return 0


if __name__ == '__main__':
    os.umask(0o077)
    raise SystemExit(main())
