"""Report-only reviewed evidence queue; no desk or worker authority."""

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

from proof_evidence_premise import review_premise
from proof_evidence_public import review_method, review_pair

MAILBOX = Path(__file__).with_name('coord-mail.py')
CURSOR = Path.home() / '.local/state/pnp/proof-evidence-alerts/evidence.sqlite3'
CAP = 512 * 1024
APP_ID = 0x504E4541
MAX_RECORD = 16 * 1024
SHA = re.compile(r'[0-9a-f]{64}')
GAP = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+')


@contextmanager
def journal(path):
    with closing(sqlite3.connect(path, timeout=0.1)) as db:
        yield db


def certificate(record):
    common = {'gap', 'candidate_sha256', 'check_evidence_sha256', 'basis'}
    basis = record.get('basis')
    fields = {'bytes': {'bytes'}, 'cold_dependency': {'dependency_ms', 'build_ms', 'full_ms'}}
    if (not isinstance(basis, str) or basis not in fields or record.keys() != common | fields[basis]
            or not isinstance(record['gap'], str) or len(record['gap']) > 64 or not GAP.fullmatch(record['gap'])
            or any(not isinstance(record[k], str) or not SHA.fullmatch(record[k])
                   for k in ('candidate_sha256', 'check_evidence_sha256'))):
        raise ValueError('invalid certificate evidence identity')
    gap = record['gap']
    if basis == 'bytes':
        size = record['bytes']
        if type(size) is not int or not 0 < size <= 2**63 - 1:
            raise ValueError('invalid exact candidate byte length')
        if size <= CAP:
            return None
        reason = f'{size} bytes exceeds the {CAP}-byte candidate cap'
        identity = (gap, record['candidate_sha256'], basis)
    else:
        dependency, build, full = (record[k] for k in ('dependency_ms', 'build_ms', 'full_ms'))
        if (any(type(v) is not int for v in (dependency, build, full))
                or not 0 <= dependency <= build <= full <= 2**63 - 1):
            raise ValueError('invalid trusted cold-check phase times')
        # A material lower bound on dependency rebuild, not slow whole-build elapsed time.
        if dependency < 60_000 or dependency * 2 <= full:
            return None
        reason = f'cold dependency rebuild {dependency} ms of {full} ms total'
        identity = (gap, record['candidate_sha256'], basis, record['check_evidence_sha256'])
    digest = sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()
    return 'certificate:' + digest, 'ops', (
        f'{gap}: certificate budget evidence: {reason}; candidate {record["candidate_sha256"][:12]}'
    )


def record(db, event):
    if not isinstance(event, dict) or event.keys() != {'kind', 'reviewed'} or not isinstance(event['reviewed'], dict):
        raise ValueError('expected kind and reviewed evidence object')
    kind, payload = event['kind'], event['reviewed']
    with db:
        db.execute('BEGIN IMMEDIATE')
        app_id, = db.execute('PRAGMA application_id').fetchone()
        if app_id != APP_ID:
            if app_id != 0 or db.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone():
                raise ValueError('not a reviewed proof evidence database')
            db.execute(f'PRAGMA application_id={APP_ID}')
        db.execute('''CREATE TABLE IF NOT EXISTS evidence_outbox (
            id TEXT PRIMARY KEY, audience TEXT NOT NULL, message TEXT NOT NULL,
            delivered INTEGER NOT NULL DEFAULT 0)''')
        if kind == 'pair':
            notice = review_pair(payload)
        elif kind == 'method':
            notice = review_method(payload)
        elif kind == 'premise':
            notice = review_premise(db, payload)
        elif kind == 'certificate':
            notice = certificate(payload)
        else:
            raise ValueError('unrecognized evidence kind')
        if notice is None:
            return None
        key, audience, message = notice
        if audience not in ('ops', 'lead') or not 0 < len(message) <= 2000 or any(ord(c) < 32 or ord(c) == 127 for c in message):
            raise ValueError('invalid rendered evidence')
        event_id = 'proof-evidence-' + sha256(key.encode()).hexdigest()[:40]
        db.execute('INSERT OR IGNORE INTO evidence_outbox(id,audience,message) VALUES (?,?,?)',
                   (event_id, audience, message))
        return event_id


def lead_mail(event_id, message):
    subprocess.run([sys.executable, str(MAILBOX), 'ops', 'send', event_id, 'result', message,
                    '--ref', 'Reviewed public proof evidence; exact public links in summary.',
                    '--action', 'Use as advisory evidence for a bounded accepted-control benchmark.'],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=0.5, check=True)


def deliver(path, emit, *, send=lead_mail):
    if not path.exists():
        return
    fault = None
    with journal(path) as db:
        if db.execute('PRAGMA application_id').fetchone() != (APP_ID,):
            raise ValueError('not a reviewed proof evidence database')
        for eid, audience, message in db.execute('''SELECT id,audience,message FROM evidence_outbox
                                                  WHERE delivered=0 ORDER BY audience DESC,rowid LIMIT 2''').fetchall():
            try:
                if audience == 'lead':
                    send(eid, message)
                else:
                    emit('proof-evidence', f'{eid}: {message}; advisory only')
            except (OSError, subprocess.SubprocessError) as exc:
                fault = exc
                continue
            with db:
                db.execute('UPDATE evidence_outbox SET delivered=1 WHERE id=? AND delivered=0', (eid,))
    if fault is not None:
        raise fault


def _json(stream):
    def object_pairs(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('duplicate evidence fields')
        return obj

    raw = stream.read(MAX_RECORD + 1)
    if len(raw) > MAX_RECORD:
        raise ValueError('reviewed evidence exceeds the byte limit')
    return json.loads(raw, object_pairs_hook=object_pairs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=CURSOR)
    parser.add_argument('command', choices=('review', 'status'))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.command == 'status':
            if not args.state.exists():
                print('{}')
                return 0
            with closing(sqlite3.connect(args.state.absolute().as_uri() + '?mode=ro', uri=True, timeout=0.1)) as db:
                rows = db.execute('SELECT audience,delivered,count(*) FROM evidence_outbox GROUP BY audience,delivered')
                print(json.dumps({f'{audience}_{"delivered" if sent else "pending"}': n for audience, sent, n in rows}))
            return 0
        event = _json(sys.stdin.buffer)
        args.state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with journal(args.state) as db:
            notice = record(db, event)
        print(json.dumps({'alert': notice}))
        return 0
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError) as exc:
        parser.exit(1, f'proof evidence: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
