"""Local reservation and receipt journal for native Main-owned proof dispatch."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import time

import desk
import lifecycle


_SCHEMA = """
CREATE TABLE IF NOT EXISTS native_dispatch (
    lease TEXT PRIMARY KEY REFERENCES lease(id), run TEXT NOT NULL, ref TEXT NOT NULL,
    attempt TEXT NOT NULL UNIQUE, session TEXT NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('reserved','invoking','dispatched','stale')),
    job TEXT, agent TEXT,
    CHECK((phase IN ('dispatched','stale') AND job IS NOT NULL AND agent IS NOT NULL)
          OR (phase IN ('reserved','invoking') AND job IS NULL AND agent IS NULL)))
"""
_ATTEMPT = re.compile(r'[0-9a-f]{32}')
_NATIVE_ID = re.compile(r'[A-Za-z0-9_.-]{1,160}')
_POLICY_BYTES = 16 * 1024


def _policy(work):
    path = work.parent / 'ops' / 'native-proof-policy.json'
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
        desk.require(stat.S_ISREG(os.fstat(handle.fileno()).st_mode), 'invalid proof policy file')
        raw = handle.read(_POLICY_BYTES + 1)
    desk.require(0 < len(raw) <= _POLICY_BYTES, 'invalid proof policy size')
    data = json.loads(raw)
    desk.require(isinstance(data, dict) and data.keys() == {'version', 'order', 'retained_notes', 'guidance'}
                 and type(data['version']) is int and data['version'] == 1
                 and data['order'] in ('ledger', 'expiry') and type(data['retained_notes']) is int
                 and 0 <= data['retained_notes'] <= 5 and isinstance(data['guidance'], str)
                 and data['guidance'].strip() and data['guidance'].isprintable(), 'unsupported proof policy')
    return data | {'revision': sha256(raw).hexdigest()}


def _has_table(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_dispatch'").fetchone() is not None


def _eligible_lease(db, work, run, ref, now, observed_stop, *, recording=False):
    # The local Git read is outside the writer; check the durable latch and
    # all lease and binding fences again in the caller's transaction.
    if observed_stop or desk._latched_stop(db) or not desk._has_lead_jobs(db):
        return None
    retired = lifecycle._authorization(work)
    if retired is None or not db.execute('SELECT 1 FROM intake WHERE armed=1').fetchone():
        return None
    row = db.execute("""
        SELECT l.id AS lease, l.gap, l.receipt FROM lead_job j JOIN lease l ON l.id=j.lease
         WHERE j.run=? AND j.base=? AND j.phase='working' AND l.closed IS NULL AND l.expiry>?
           AND NOT EXISTS(SELECT 1 FROM retired t WHERE t.id=l.id)
           AND NOT EXISTS(SELECT 1 FROM dispatched d WHERE d.lease=l.id)
           AND NOT EXISTS(SELECT 1 FROM release_queue q WHERE q.lease=l.id)
           AND NOT EXISTS(SELECT 1 FROM request r WHERE r.lease=l.id AND r.outcome IS NULL
                          AND (NOT ? OR r.action='release'))
    """, (run, ref, now, recording)).fetchone()
    if row is None or row['lease'] in retired:
        return None
    try:
        lifecycle._posted(row)
    except desk.DeskError:
        return None
    return row['lease']


def _claim(db, run, attempt, session):
    row = (db.execute('SELECT * FROM native_dispatch WHERE attempt=?', (attempt,)).fetchone()
           if _has_table(db) else None)
    if row is None or row['run'] != run or row['session'] != session:
        raise desk.DeskError('no matching native dispatch attempt')
    return row


def _reserve(db, work, run, ref, session, now, observed_stop):
    lease = _eligible_lease(db, work, run, ref, now, observed_stop)
    if lease is None:
        return {'state': 'ineligible'}
    # Status reports the Main session id, never the identity of any lease.
    desk.require(not db.execute('SELECT 1 FROM lease WHERE id=?', (session,)).fetchone(),
                 'expected a native Main session identity')
    db.execute(_SCHEMA)
    attempt = secrets.token_hex(16)
    inserted = db.execute("""
        INSERT INTO native_dispatch(lease,run,ref,attempt,session,phase) VALUES(?,?,?,?,?,'reserved')
        ON CONFLICT(lease) DO NOTHING
    """, (lease, run, ref, attempt, session)).rowcount
    return {'state': 'reserved', 'attempt': attempt} if inserted else {'state': 'ineligible'}


def _begin(db, work, claim, now, observed_stop, policy_revision):
    if claim['phase'] != 'reserved':
        raise desk.DeskError('native dispatch attempt is no longer reserved')
    lease = _eligible_lease(db, work, claim['run'], claim['ref'], now, observed_stop)
    if lease != claim['lease']:
        return {'state': 'ineligible'}
    if policy_revision is not None:
        desk.require(re.fullmatch(r'[0-9a-f]{64}', policy_revision), 'expected a proof policy revision')
        if 'policy_revision' not in claim.keys():
            db.execute("ALTER TABLE native_dispatch ADD COLUMN policy_revision TEXT")
        db.execute("UPDATE native_dispatch SET phase='invoking',policy_revision=? WHERE attempt=?",
                   (policy_revision, claim['attempt']))
    else:
        db.execute("UPDATE native_dispatch SET phase='invoking' WHERE attempt=?", (claim['attempt'],))
    return {'state': 'invoking'}


def _cancel(db, claim):
    if claim['phase'] != 'reserved':
        raise desk.DeskError('cannot cancel after native invocation may have started')
    db.execute('DELETE FROM native_dispatch WHERE attempt=?', (claim['attempt'],))
    return {'state': 'cancelled'}


def _record(db, work, claim, job, agent, now, observed_stop):
    phase = claim['phase']
    if phase in ('dispatched', 'stale'):
        if (claim['job'], claim['agent']) != (job, agent):
            raise desk.DeskError('different native receipt already recorded for this attempt')
    elif phase == 'invoking':
        lease = _eligible_lease(db, work, claim['run'], claim['ref'], now, observed_stop, recording=True)
        phase = 'stale'
        if lease == claim['lease']:
            db.execute('INSERT INTO dispatched(lease,at) VALUES(?,?)', (lease, now))
            phase = 'dispatched'
        db.execute('UPDATE native_dispatch SET phase=?, job=?, agent=? WHERE attempt=?',
                   (phase, job, agent, claim['attempt']))
    else:
        raise desk.DeskError('cannot record a native receipt before invocation')
    return {'state': phase, 'job': job, 'agent': agent}


def _helper_route(work, run, revision, session, now):
    """Read the exact live lead receipt; no reservation or desk transport."""
    desk.require(0 <= revision <= (1 << 53) - 1, 'expected an exact helper revision')
    with lifecycle._reader(work) as db:
        if db is not None and _has_table(db):
            row = db.execute(lifecycle.SELECT_JOB + ' WHERE j.run=? AND j.revision=?',
                             (str(run), revision)).fetchone()
            if row is not None and lifecycle._helper_target(work, db, row, now) is not None:
                native = db.execute("SELECT job,agent FROM native_dispatch WHERE lease=? AND run=? "
                                    "AND session=? AND phase='dispatched'",
                                    (row['lease'], str(run), session)).fetchone()
                if native is not None:
                    return {'state': 'current', 'job': native['job'], 'agent': native['agent']}
    return {'state': 'ineligible'}


def _execute(args, work, clock):
    desk.require(Path(args.run).is_absolute(), 'expected an absolute prepared run')
    work, run = lifecycle._run_paths(work, args.run)
    desk.require(_NATIVE_ID.fullmatch(args.session), 'expected a native Main session identity')
    if args.command == 'helper-route':
        return _helper_route(work, run, args.revision, args.session, clock())
    if args.command == 'reserve':
        desk.require(lifecycle.BASE_SHA.fullmatch(args.ref), 'expected a full accepted base SHA')
        if not (work / 'desk' / 'state.sqlite3').exists():
            return {'state': 'ineligible'}
    else:
        desk.require(_ATTEMPT.fullmatch(args.attempt), 'expected a native dispatch attempt')
        if args.command == 'record':
            desk.require(_NATIVE_ID.fullmatch(args.job) and _NATIVE_ID.fullmatch(args.agent),
                         'expected native job and agent identities')
    observed_stop = desk._observed_stop(work) if args.command != 'cancel' else None
    with desk._local_writer(work) as db:
        now = clock()
        if args.command == 'reserve':
            return _reserve(db, work, str(run), args.ref, args.session, now, observed_stop)
        claim = _claim(db, str(run), args.attempt, args.session)
        if args.command == 'begin':
            return _begin(db, work, claim, now, observed_stop, args.policy_revision)
        if args.command == 'cancel':
            return _cancel(db, claim)
        return _record(db, work, claim, args.job, args.agent, now, observed_stop)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'invalid native dispatch arguments\n')


def main(argv=None, *, work=desk.WORK, clock=time.time):
    parser = _Parser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('policy', help='read the bounded proposal for future dispatch only')
    for command in ('reserve', 'begin', 'cancel', 'record'):
        action = sub.add_parser(command)
        action.add_argument('run')
        action.add_argument('ref' if command == 'reserve' else 'attempt')
        action.add_argument('session')
        if command == 'begin':
            action.add_argument('--policy-revision')
        if command == 'record':
            action.add_argument('job')
            action.add_argument('agent')
    helper = sub.add_parser('helper-route', help='read the exact live native lead receipt')
    helper.add_argument('run')
    helper.add_argument('revision', type=int)
    helper.add_argument('session')
    args = parser.parse_args(argv)
    try:
        print(json.dumps(_policy(work) if args.command == 'policy' else _execute(args, work, clock)))
    except desk.DeskError as exc:
        print(exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, sqlite3.Error, RecursionError):
        print('could not access or update the native dispatch journal', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    os.umask(0o077)
    raise SystemExit(main())
