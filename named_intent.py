"""Read exact checked handoffs and optional proof-method findings; never contact the desk."""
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
STATE_DIRECTORY = 'proof-recovery'
DONOR_PATH = re.compile(r'lean/PEqualNP/Outside/L_[a-z]+_[0-9]+\.lean')
GIT_SHA = re.compile(r'[a-f0-9]{40}')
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


def for_grant(work, posted, lease, scratch):
    """Only the matching generation can receive the exact checked archive."""
    with reader(work) as db:
        row = (db.execute('''SELECT i.id,i.stage,i.statement,i.hint FROM opportunity_intent i
            JOIN request r ON r.id=i.request WHERE i.granted_lease=? AND i.gap=?
            AND r.outcome=?''', (lease, posted['id'], 'grant ' + posted['id'])).fetchone()
            if _exists(db, 'opportunity_intent') else None)
    if (row is None or row['stage'] is None or posted.get('kind', 'check') != 'check' or posted.get('shard_spec')
            or 'search_assignment' in posted
            or sha256(posted['statement'].encode()).hexdigest() != row['statement']):
        return None
    _, meta, source = desk._checked_intake_stage(work, posted['id'], Path(row['stage']), include_source=True)
    expected = json.loads(row['hint']).get('source_sha256')
    if expected is not None and sha256(source).hexdigest() != expected:
        return None
    if any(meta.get(field) != posted.get(field) for field in ('id', 'file', 'module', 'statement', 'imports')):
        return None
    path = scratch / (posted['file'].rsplit('/', 1)[-1])
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as out:
        out.write(source)
    return ('This generation was acquired with `--proof-of`. The independently checked archived '
            f'bytes for this exact statement and imports are in `scratch/{path.name}`. Submit those bytes '
            'through your scoped completion tool to the current isolated checker; do not push directly.')


def finding(work, posted, ref):
    """An independent method test is optional and must match statement and donor bytes."""
    if (not GAP.fullmatch(posted['id']) or posted.get('kind', 'check') != 'check'
            or posted.get('shard_spec') or 'search_assignment' in posted):
        return None
    database = work / STATE_DIRECTORY / 'research.sqlite3'
    if not database.is_file():
        return None
    digest = sha256(posted['statement'].encode()).hexdigest()
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
        rows = db.execute('''SELECT r.capsule,r.result FROM observation o JOIN research r ON r.observation=o.id
            WHERE o.gap=? AND r.phase='finding' AND json_extract(r.capsule,'$.statement_sha256')=?
            ORDER BY o.id DESC LIMIT 3''', (posted['id'], digest)).fetchall()
    for raw_capsule, raw_result in rows:
        capsule, result = json.loads(raw_capsule), json.loads(raw_result)
        donor = result['donor_path']
        blob = capsule['donor_blobs'].get(donor, '')
        if not DONOR_PATH.fullmatch(donor) or not GIT_SHA.fullmatch(blob):
            continue
        if upstream._git(work / 'proofs', 'ls-tree', '-z', '--full-tree', ref, '--', donor,
                         timeout=0.5) != f'100644 blob {blob}\t{donor}\0'.encode():
            continue
        return ('Independent method test, not a checked proof. Re-test transfer against this lease.\n\n'
                + json.dumps(result, ensure_ascii=True, sort_keys=True, indent=2))
    return None
