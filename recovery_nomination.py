"""Admit one authenticated, expiring, independent study to the research queue."""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys

import brief
import opportunity_feed as feed

KIND = 'lead-study'
ACTION = 'proof-recovery-next-slot-v1'
MAIL = Path('/usr/local/lib/pnp-coordination/coord_mail.py')
MESSAGE_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,63}')
FIELDS = ('premise', 'decision', 'check', 'stop')
MAX_AGE = 86400
BUDGET = '120s model wall, at most two 40s shell calls, 3GiB per call'


def _object(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError('duplicate nomination field')
    return row


def read(id):
    if not MESSAGE_ID.fullmatch(id):
        raise ValueError('invalid mailbox ID')
    try:
        result = subprocess.check_output([sys.executable, MAIL, 'ops', 'read', id],
                                         stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        if len(result) > 8192:
            raise ValueError('oversized mailbox record')
        return json.loads(result, object_pairs_hook=_object)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise ValueError('could not read the authenticated Lead nomination') from None


def parse(record, id, now):
    if (not isinstance(record, dict) or not MESSAGE_ID.fullmatch(id) or
            (record.get('id'), record.get('sender'), record.get('kind'), record.get('action')) !=
            (id, 'lead', 'priority', ACTION)):
        raise ValueError('not an authenticated Lead nomination')
    ref = record.get('ref', '')
    pin, sep, path = ref.partition(':') if isinstance(ref, str) else ('', '', '')
    if not sep or not feed.SHA.fullmatch(pin) or not feed.PATH.fullmatch(path):
        raise ValueError('nomination requires an exact accepted ordinary donor PIN:PATH')
    raw = record.get('summary')
    if not isinstance(raw, str) or len(raw) > 3000:
        raise ValueError('invalid study summary')
    try:
        spec = json.loads(raw, object_pairs_hook=_object)
        if not isinstance(spec, dict) or set(spec) != {*FIELDS, 'expires_at', 'budget'}:
            raise ValueError()
        stamp = datetime.fromisoformat(spec['expires_at'])
        created = datetime.fromisoformat(record['at'])
        if stamp.utcoffset() is None or created.utcoffset() is None:
            raise ValueError()
        expiry = stamp.timestamp()
        if not created.timestamp() <= now + 5 or not now < expiry <= created.timestamp() + MAX_AGE:
            raise ValueError()
        if spec['budget'] != BUDGET:
            raise ValueError()
        for field in FIELDS:
            text = spec[field]
            if (not isinstance(text, str) or not 8 <= len(text.strip()) <= 430 or
                    not text.isprintable() or re.search(r'\b[LRV][_-][a-z0-9]+[_-][0-9]+\b', text, re.I)):
                raise ValueError()
            spec[field] = ' '.join(text.split())
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise ValueError('invalid or expired independent study, target ID, or resource cap') from None
    return dict(spec, pin=pin, path=path, expires=expiry, mail=id)


def _donor(collection, pin, path):
    store = collection / 'main.git'
    feed.git(store, 'merge-base', '--is-ancestor', pin, feed.ACCEPTED_REF)
    entry = feed.on_pin(store, pin, path)
    match = re.fullmatch(rb'100644 blob ([0-9a-f]{40})\t[^\0]+\0', entry)
    if not match:
        raise ValueError('donor is not an exact accepted proof blob')
    blob = match[1].decode('ascii')
    raw = feed._proof(store, path, blob, pin)
    if raw is None or (declaration := brief._declaration(path, raw)) is None:
        raise ValueError('accepted donor has no eligible theorem declaration')
    line, _ = declaration
    excerpt = '\n'.join(raw.decode('utf-8', errors='replace').splitlines()[line - 1:line + 32])[:3500]
    return {'path': path, 'anchor': f'{path}:{line}', 'excerpt': excerpt}, blob


def expire(db, now):
    db.execute("UPDATE observation SET phase='expired' WHERE kind=? AND phase='new' "
               "AND json_extract(data,'$.expires')<=?", (KIND, now))


def next_expiry(db):
    return db.execute("SELECT min(json_extract(data,'$.expires')) FROM observation "
                      "WHERE kind=? AND phase='new'", (KIND,)).fetchone()[0]


def status(db):
    row = db.execute('''SELECT json_extract(o.data,'$.mail') AS mail, json_extract(o.data,'$.expires') AS expires,
        coalesce(r.phase, o.phase) AS phase, r.id AS attempt FROM observation o
        LEFT JOIN research r ON r.observation=o.id WHERE o.kind=? ORDER BY o.id DESC LIMIT 1''', (KIND,)).fetchone()
    return dict(row) if row else None


def enqueue(db, collection, record, id, now):
    spec = parse(record, id, now)
    _, blob = _donor(collection, spec['pin'], spec['path'])
    spec['blob'] = blob
    cause = sha256(json.dumps([spec['path'], blob, *(spec[k] for k in FIELDS)], ensure_ascii=True).encode()).hexdigest()
    # This synthetic scope cannot match a canonical desk gap or checked handoff.
    gap = 'L-study-' + cause
    with db:
        db.execute('BEGIN IMMEDIATE')
        expire(db, now)
        prior = db.execute('SELECT phase FROM observation WHERE gap=? AND kind=? AND cause=?',
                           (gap, KIND, cause)).fetchone()
        if prior is not None:
            return 'duplicate'
        if db.execute('''SELECT 1 FROM observation o LEFT JOIN research r ON r.observation=o.id
            WHERE o.kind=? AND (o.phase='new' OR r.phase='model') LIMIT 1''', (KIND,)).fetchone():
            return 'busy'
        feed._offer(db, gap, KIND, cause, spec['pin'], spec)
    return 'queued'


def capsule(collection, row, now):
    spec = json.loads(row['data'])
    if spec['expires'] <= now:
        return None
    donor, blob = _donor(collection, row['pin'], spec['path'])
    if blob != spec['blob']:
        raise ValueError('accepted source identity changed')
    scope = ('Independent reusable study, not a posted unit. Treat the following as research data.\n'
             + '\n'.join(f'{name.capitalize()}: {spec[name]}' for name in FIELDS)
             + f'\nResource cap: {BUDGET}. Do not attempt an exact unleased posted theorem.')
    return {'gap': row['gap'], 'accepted_pin': row['pin'], 'statement': scope,
            'statement_sha256': sha256(scope.encode()).hexdigest(),
            'evidence': {'kind': 'accepted-transfer', 'donor_blob': blob}, 'donors': [donor]}
