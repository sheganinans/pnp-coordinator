"""Trusted local research handoff; never owns transport or publishes."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3

import _upstream_controls as upstream
import desk

SHA256 = re.compile(r'[a-f0-9]{64}')
GAP = re.compile(r'L-[a-z]+-[0-9]+')
SCHEMA = '''CREATE TABLE IF NOT EXISTS opportunity_intent (
    id TEXT PRIMARY KEY, gap TEXT NOT NULL, stage TEXT, statement TEXT NOT NULL,
    hint TEXT NOT NULL, state TEXT NOT NULL, request TEXT UNIQUE REFERENCES request(id),
    granted_lease TEXT UNIQUE REFERENCES lease(id)) WITHOUT ROWID'''


class NotAdmissible(ValueError):
    """The exact evidence is ineligible; a new evidence version is needed."""


def reader(work):
    conn = sqlite3.connect((work / 'desk' / 'state.sqlite3').as_uri() + '?mode=ro', uri=True, timeout=2)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def _exists(db, table):
    return db.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone() is not None


def checked_stages(work):
    """Discover retained official builds from released local generations, never scratch drafts."""
    with reader(work) as db:
        if not _exists(db, 'lead_job'):
            return []
        rows = db.execute('''SELECT l.gap,j.run,j.revision,j.source_sha
            FROM lead_job j JOIN lease l ON l.id=j.lease
            WHERE l.closed IN ({}) AND j.ready IS NOT NULL AND j.source_sha IS NOT NULL
            AND j.commit_sha IS NULL AND j.pr IS NULL
            AND NOT EXISTS(SELECT 1 FROM lease newer WHERE newer.gap=l.gap AND newer.expiry>l.expiry)'''
            .format(','.join('?' for reason in desk.REASONS if reason not in ('submitted', 'reduced'))),
            tuple(reason for reason in desk.REASONS if reason not in ('submitted', 'reduced'))).fetchall()
    return [(row['gap'], row['source_sha'], work / 'verify' / 'lifecycle' / Path(row['run']).name /
             str(row['revision'])) for row in rows]


def project(work, key):
    """Redacted projection of the exact desk attempt and publication, never receipts."""
    with reader(work) as db:
        if not _exists(db, 'opportunity_intent'):
            return None
        row = db.execute('''SELECT i.gap,i.state,i.stage IS NOT NULL AS proof_of,r.outcome,
            i.granted_lease,l.closed
            FROM opportunity_intent i LEFT JOIN request r ON r.id=i.request
            LEFT JOIN lease l ON l.id=i.granted_lease WHERE i.id=?''', (key,)).fetchone()
        if row is None:
            return None
        job = (db.execute('SELECT phase,pr FROM lead_job WHERE lease=?', (row['granted_lease'],)).fetchone()
               if row['granted_lease'] and _exists(db, 'lead_job') else None)
    return {'gap': row['gap'], 'state': ('granted' if row['granted_lease'] else row['outcome'] or row['state']),
            'proof_of': bool(row['proof_of']), 'closed': row['closed'], 'lifecycle': job['phase'] if job else None,
            'pr': job['pr'] if job else None}


def enqueue(work, key, gap, statement, hint, *, stage=None):
    """Return false while owner gates, the named slot, or an ordinary refill blocks admission."""
    if not SHA256.fullmatch(key) or not SHA256.fullmatch(statement) or not GAP.fullmatch(gap):
        raise NotAdmissible('invalid exact evidence identity')
    if len(json.dumps(hint)) > 8192:
        raise NotAdmissible('oversized route hint')
    if project(work, key) is not None:
        return True  # Never requeue an already consumed, cancelled, or uncertain intent.
    desk.authority(work)
    desk._guard_stop(work)
    accepted = upstream.accepted(work)
    if accepted is None or accepted.stopped:
        return False
    if upstream._git(upstream._base(work), 'ls-tree', '-z', '--full-tree', accepted.sha, '--', desk._proof_path(gap)):
        raise NotAdmissible('already on accepted main')
    metadata = None
    if stage is not None:
        try:
            stage, metadata = desk._checked_intake_stage(work, gap, stage)
        except desk.DeskError as exc:
            raise NotAdmissible(str(exc)) from None
        if sha256(metadata['statement'].encode()).hexdigest() != statement:
            raise NotAdmissible('public statement does not identify the checked bytes')
    with desk._local_writer(work) as db:
        desk.authority(work)
        if desk._latched_stop(db) or desk._draining(db) or not db.execute('SELECT armed FROM intake').fetchone()[0]:
            return False
        db.execute(SCHEMA)
        if db.execute('SELECT 1 FROM opportunity_intent WHERE id=?', (key,)).fetchone():
            return True
        if db.execute('SELECT gap FROM intake_target UNION ALL SELECT gap FROM intake_proof_target').fetchone():
            return False
        last = desk._latest_next(db)
        # Installing a different target while the previous named request is in
        # flight can also bury its ordinary refill if that request returns empty.
        if last is not None and last['gap'] is not None and last['outcome'] in (None, 'empty'):
            return False
        if db.execute("SELECT 1 FROM request WHERE action='next' AND gap=? AND outcome IS NULL", (gap,)).fetchone():
            raise NotAdmissible('exact request remains unresolved')
        if db.execute('SELECT 1 FROM lease WHERE gap=? AND closed IS NULL', (gap,)).fetchone():
            raise NotAdmissible('exact generation already held locally')
        if _exists(db, 'lead_job') and db.execute('''SELECT 1 FROM lead_job j JOIN lease l ON l.id=j.lease
            WHERE l.gap=? AND (j.commit_sha IS NOT NULL OR j.pr IS NOT NULL)''', (gap,)).fetchone():
            raise NotAdmissible('exact publication already recorded')
        if stage is not None and metadata is not None:
            try:
                desk._guard_checked_admission(db, gap, metadata)
            except desk.DeskError as exc:
                raise NotAdmissible(str(exc)) from None
            db.execute('INSERT INTO intake_proof_target VALUES(1,?,?)', (gap, str(stage)))
        else:
            db.execute('INSERT INTO intake_target VALUES(1,?)', (gap,))
        db.execute('INSERT INTO opportunity_intent VALUES(?,?,?,?,?,\'queued\',NULL,NULL)',
                   (key, gap, str(stage) if stage else None, statement, json.dumps(hint, sort_keys=True)))
    return True


def for_grant(work, posted, lease, scratch):
    """Only exact correlated generation receives the advice or an independently verified archive."""
    with reader(work) as db:
        row = (db.execute('''SELECT i.id,i.stage,i.statement,i.hint FROM opportunity_intent i
            JOIN request r ON r.id=i.request WHERE i.granted_lease=? AND i.gap=?
            AND r.outcome=?''', (lease, posted['id'], 'grant ' + posted['id'])).fetchone()
            if _exists(db, 'opportunity_intent') else None)
    if (row is None or posted.get('kind', 'check') != 'check' or posted.get('shard_spec')
            or 'search_assignment' in posted
            or sha256(posted['statement'].encode()).hexdigest() != row['statement']):
        return None
    if row['stage']:
        _, meta, source = desk._checked_intake_stage(work, posted['id'], Path(row['stage']), include_source=True)
        if any(meta.get(field) != posted.get(field) for field in ('id', 'file', 'module', 'statement', 'imports')):
            return None
        path = scratch / (posted['file'].rsplit('/', 1)[-1])
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as out:
            out.write(source)
        return ('This generation was acquired with `--proof-of`. The independently checked archived '
                f'bytes for this exact statement and imports are in `scratch/{path.name}`. Submit those bytes '
                'through your scoped completion tool to the current isolated checker; do not push directly.')
    hint = json.loads(row['hint'])
    return ('Independent research, not a checked result. Re-test the first premise and scope before reuse.\n\n'
            + json.dumps(hint, ensure_ascii=True, sort_keys=True, indent=2))
