"""Reserve public method explorations and review exact local receipts; never nominate."""
import argparse
from contextlib import closing, contextmanager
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
_MAX_ACTIVE = 2
_MAX_CAPSULE = 8192
_MAX_FIELD = 1024
_MAX_REPORT_WIRE = 12 * 1024
_OUTCOMES = ('completed', 'failed', 'cancelled')
_DISPOSITIONS = ('promising', 'no-route', 'needs-evidence')
_TEXT_FIELDS = ('finding', 'first_check', 'limits')
_KEY = re.compile(r'[0-9a-f]{64}')
_NATIVE_ID = re.compile(r'[A-Za-z0-9_.-]{1,160}')
_UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.IGNORECASE)
# Defense in depth, not proof that arbitrary opaque text is public. The producer
# must only supply public evidence and must not load private receipts into it.
_CREDENTIAL = re.compile(
    r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'
    r'|\b(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|AIza)[A-Za-z0-9_-]{16,}'
    r'|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'
    r'|\b(?:Bearer|Basic)[ \t]+[A-Za-z0-9+/_.=-]{12,}'
    r'|\b[a-z][a-z0-9+.-]*://[^/\s@]+:[^/\s@]+@'
    r'|\b(?:api[_-]?key|access[_-]?token|lease[_-]?token|client[_-]?secret|password|token|secret|credential)'
    r'''["']?\s*[:=]\s*["']?[^\s"',;:{}\[\]=]+''',
    re.IGNORECASE,
)
_CAPABILITY = re.compile(r'(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])')
_SCHEMA = '''
CREATE TABLE IF NOT EXISTS opportunity_explore (
    id INTEGER PRIMARY KEY, gap TEXT NOT NULL, key TEXT NOT NULL UNIQUE,
    capsule TEXT NOT NULL, queued_at REAL NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('queued','invoking','running','completed','failed','cancelled','resolved','withdrawn')),
    session TEXT, claimed_at REAL, job TEXT, agent TEXT, recorded_at REAL,
    settled_at REAL, report TEXT, reason TEXT,
    UNIQUE(session,job),
    CHECK((session IS NULL) = (phase IN ('queued','withdrawn'))),
    CHECK((session IS NULL) = (claimed_at IS NULL)),
    CHECK((job IS NULL) = (agent IS NULL)),
    CHECK((job IS NULL) = (recorded_at IS NULL)),
    CHECK(phase='resolved' OR (job IS NULL) = (phase IN ('queued','invoking','withdrawn'))),
    CHECK((settled_at IS NOT NULL) = (phase IN ('completed','failed','cancelled','resolved','withdrawn'))),
    CHECK(report IS NULL OR phase IN ('completed','failed','cancelled')),
    CHECK((reason IS NOT NULL) = (phase IN ('resolved','withdrawn'))))
'''
_OPEN_INDEX = '''
CREATE INDEX IF NOT EXISTS opportunity_explore_open ON opportunity_explore(phase,id)
 WHERE phase IN ('queued','invoking','running')
'''
_IDLE = {'state': 'idle'}


def _public_text(value, bound, field, *, blank=False):
    if (not isinstance(value, str) or len(value) > bound or (not blank and not value.strip())
            or any(c not in '\n\t' and unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in value)
            or len(value.encode('utf-8')) > bound or _UUID.search(value)
            or _CREDENTIAL.search(value) or _CAPABILITY.search(value)):
        raise ValueError(f'invalid or unsafe exploration {field}')


def _native_id(value):
    # Native session IDs can be UUID-shaped; they are provenance, not capsule text.
    if (not isinstance(value, str) or not _NATIVE_ID.fullmatch(value)
            or _CREDENTIAL.search(value) or _CAPABILITY.search(value)):
        raise ValueError('invalid native identity')


def _row_id(value):
    if type(value) is not int or not 0 < value <= (1 << 63) - 1:
        raise ValueError('invalid exploration ID')


@contextmanager
def _read(root):
    if not (root / 'frontier.sqlite3').is_file():
        yield None
        return
    with frontier.journal(root) as db:
        db.execute('BEGIN')
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='opportunity_explore'")
        yield db if exists.fetchone() else None


@contextmanager
def _write(root, *, create=False):
    if not create and not (root / 'frontier.sqlite3').is_file():
        raise ValueError('no exploration journal')
    with frontier.journal(root, write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        if create:
            db.execute(_SCHEMA)
            db.execute(_OPEN_INDEX)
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


def _next_id(db):
    return db.execute('''
        SELECT q.id,q.gap,q.capsule FROM opportunity_explore q WHERE q.phase='queued'
         AND (SELECT count(*) FROM opportunity_explore WHERE phase IN ('invoking','running')) < ?
         AND NOT EXISTS (SELECT 1 FROM opportunity_explore active WHERE active.gap=q.gap
                         AND active.phase IN ('invoking','running'))
         ORDER BY q.id LIMIT 1
    ''', (_MAX_ACTIVE,)).fetchone()


def _claim(root, session, work=None):
    _native_id(session)
    # No writes or Git reads on empty/saturated state. Don't hold a frontier
    # write lock across local Git or lifecycle reads.
    with _read(root) as db:
        picked = _next_id(db) if db is not None else None
    if picked is None:
        return _IDLE.copy()
    reason = None
    if work is not None:
        accepted = _accepted_for_claim(work)
        if accepted is None:
            return _IDLE.copy()
        gap, pin = picked['gap'], accepted.sha
        path = frontier.proof_path(gap)
        if path in desk.upstream.pinned_proof_blobs(work, pin, (path,)):
            reason = 'accepted-proof'
        else:
            try:
                binding = json.loads(picked['capsule'])['target_binding']
                if lifecycle.has_ready_candidate(work, gap, binding):
                    reason = 'locally-checked'
            except (ValueError, TypeError, KeyError):
                raise ValueError('missing exact exploration target binding') from None
    with _write(root) as db:
        row = _next_id(db)
        if row is None or (work is not None and row['id'] != picked['id']):
            return _IDLE.copy()
        ident = row['id']
        if work is not None and reason is None:
            has_settlements = db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_settlement'").fetchone()
            if has_settlements and db.execute("SELECT 1 FROM desk_settlement WHERE gap=? AND source='desk-terminal'",
                                             (row['gap'],)).fetchone():
                reason = 'desk-terminal'
        if reason:
            db.execute("UPDATE opportunity_explore SET phase='withdrawn',reason=?,settled_at=? WHERE id=?",
                       (reason, time.time(), ident))
            return _IDLE.copy()
        db.execute("UPDATE opportunity_explore SET phase='invoking',session=?,claimed_at=? WHERE id=?",
                   (session, time.time(), ident))
        return {'state': 'invoking', 'id': ident, 'capsule': row['capsule']}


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


def _owned(db, session, ident):
    row = db.execute('SELECT * FROM opportunity_explore WHERE id=? AND session=?', (ident, session)).fetchone()
    if row is None:
        raise ValueError('no matching owned exploration')
    return row


def record(root, session, ident, job, agent):
    for value in (session, job, agent):
        _native_id(value)
    _row_id(ident)
    with _write(Path(root).absolute()) as db:
        row = _owned(db, session, ident)
        if row['phase'] == 'invoking':
            db.execute('''
                UPDATE opportunity_explore SET phase='running',job=?,agent=?,recorded_at=? WHERE id=?
            ''', (job, agent, time.time(), ident))
        elif row['phase'] == 'resolved' or (row['job'], row['agent']) != (job, agent):
            raise ValueError('exploration receipt is stale or conflicts')
        return {'state': 'running', 'job': job, 'agent': agent}


class _ReportRejected(ValueError):
    """Validation failed before the settlement writer opened."""


def _report(report, outcome):
    if report is None:
        return None
    if (not isinstance(report, dict) or report.keys() != {'disposition', *_TEXT_FIELDS}
            or report['disposition'] not in _DISPOSITIONS):
        raise _ReportRejected('invalid exploration report schema')
    try:
        for field in _TEXT_FIELDS:
            _public_text(report[field], _MAX_FIELD, field, blank=outcome != 'completed')
    except ValueError as exc:
        raise _ReportRejected(str(exc)) from None
    return frontier.encode(report)


def settle(root, session, ident, job, outcome, report=None):
    _native_id(session)
    _native_id(job)
    _row_id(ident)
    if outcome not in _OUTCOMES:
        raise ValueError('invalid exploration outcome')
    encoded = _report(report, outcome)
    with _write(Path(root).absolute()) as db:
        row = _owned(db, session, ident)
        if row['job'] != job:
            raise ValueError('no matching recorded exploration job')
        if row['phase'] == 'running':
            db.execute('''
                UPDATE opportunity_explore SET phase=?,report=?,settled_at=? WHERE id=?
            ''', (outcome, encoded, time.time(), ident))
        elif (row['phase'], row['report']) != (outcome, encoded):
            raise ValueError('exploration settlement is stale or conflicts')
        return {'state': outcome}


def resolve(root, session, ident, reason):
    """Operator attestation only: use after confirming no job is live or may start."""
    _native_id(session)
    _row_id(ident)
    _public_text(reason, _MAX_FIELD, 'resolution reason')
    with _write(Path(root).absolute()) as db:
        row = _owned(db, session, ident)
        if row['phase'] in ('invoking', 'running'):
            db.execute('''
                UPDATE opportunity_explore SET phase='resolved',reason=?,settled_at=? WHERE id=?
            ''', (reason, time.time(), ident))
        elif (row['phase'], row['reason']) != ('resolved', reason):
            raise ValueError('exploration resolution is stale or conflicts')
        return {'state': 'resolved'}


def previous_outcome(root, gap):
    """Return the latest completed local method assessment, not a desk disposition."""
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


def inbox(root, *, limit=8, before=None):
    if type(limit) is not int or not 1 <= limit <= 32:
        raise ValueError('invalid exploration inbox limit')
    if before is not None:
        _row_id(before)
    result = {'active_ids': [], 'queued': 0, 'items': [], 'next_before': None}
    with _read(Path(root).absolute()) as db:
        if db is None:
            return result
        result['active_ids'] = [r[0] for r in db.execute(
            "SELECT id FROM opportunity_explore WHERE phase IN ('invoking','running') ORDER BY id")]
        result['queued'] = db.execute("SELECT count(*) FROM opportunity_explore WHERE phase='queued'").fetchone()[0]
        rows = db.execute('SELECT * FROM opportunity_explore '
                          + ('WHERE id < ? ' if before is not None else '') + 'ORDER BY id DESC LIMIT ?',
                          (before, limit + 1) if before is not None else (limit + 1,)).fetchall()
        for row in rows[:limit]:
            item = dict(row)
            if item['report'] is not None:
                item['report'] = json.loads(item['report'])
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
        if command != 'claim':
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
            result = _claim(root, args.session, work=work)
        elif args.command == 'record':
            result = record(root, args.session, args.id, args.job, args.agent)
        elif args.command == 'settle':
            result = settle(root, args.session, args.id, args.job, args.outcome,
                            _read_report(sys.stdin.buffer if stdin is None else stdin))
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
    except (OSError, sqlite3.Error, RuntimeError, subprocess.SubprocessError, desk.DeskError):
        print('opportunity explore: journal or local fence unavailable', file=sys.stderr)
        return 2
    print(frontier.encode(result))
    return 0


if __name__ == '__main__':
    os.umask(0o077)
    raise SystemExit(main())
