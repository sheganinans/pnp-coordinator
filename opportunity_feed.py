"""Read passive artifacts and nominate exact evidence, without network or model calls."""
from contextlib import closing
from datetime import datetime
import gzip
from hashlib import sha256
import json
from heapq import nlargest
import os
import re
import sqlite3
import subprocess

import brief
from frontier import get, journal
from frontier_catalog import ACCEPTED_REF
from frontier_sources import PR_TRANSPORT
from frontier_grants import valid_gap
from named_intent import GAP

PATH = re.compile(r'lean/PEqualNP/Outside/(L_[a-z]+_[0-9]+)\.lean')
SHA = re.compile(r'[a-f0-9]{40}')
BOARD_LIMIT = 4 * 1024 * 1024
PROOF_LIMIT = 2 * 1024 * 1024
NOMINATIONS = 3
GH_RETRY = 'github_gh_retry_at'
GH_ADVISORY_HOLD = 'github_gh_advisory_hold'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS checkpoint (name TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS board (gap TEXT PRIMARY KEY, title TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS donor (
    path TEXT PRIMARY KEY, blob TEXT NOT NULL, seq INTEGER NOT NULL, signature TEXT NOT NULL,
    line INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS observation (
    id INTEGER PRIMARY KEY, gap TEXT NOT NULL, kind TEXT NOT NULL, cause TEXT NOT NULL,
    pin TEXT NOT NULL, data TEXT NOT NULL, phase TEXT NOT NULL DEFAULT 'new',
    UNIQUE(gap, kind, cause));
CREATE INDEX IF NOT EXISTS observation_ready ON observation(phase, id);
'''


def setting(db, key):
    row = db.execute('SELECT value FROM checkpoint WHERE name=?', (key,)).fetchone()
    return row[0] if row else None


def mark(db, key, value):
    db.execute('INSERT INTO checkpoint VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value '
               'WHERE value<>excluded.value', (key, value))


def git(store, *args):
    return subprocess.check_output(['git', '--git-dir', store, *args], stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=3,
        env={'PATH': os.environ.get('PATH', os.defpath), 'LC_ALL': 'C', 'GIT_CONFIG_GLOBAL': '/dev/null',
             'GIT_CONFIG_NOSYSTEM': '1', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1',
             'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0'})


def on_pin(store, pin, path):
    return git(store, 'ls-tree', '-z', '--full-tree', pin, '--', path)


def _proof(store, path, blob, pin):
    if (not PATH.fullmatch(path) or not SHA.fullmatch(blob or '') or not SHA.fullmatch(pin or '')
            or on_pin(store, pin, path) != f'100644 blob {blob}\t{path}\0'.encode()):
        return None
    if int(git(store, 'cat-file', '-s', blob)) > PROOF_LIMIT:
        return None
    return git(store, 'cat-file', 'blob', blob)


def _board(root, digest):
    if not re.fullmatch('[a-f0-9]{64}', digest):
        raise ValueError('invalid archived board digest')
    with gzip.GzipFile(filename=root / 'desk-board' / f'{digest}.json.gz', mode='rb') as source:
        raw = source.read(BOARD_LIMIT + 1)
    if len(raw) > BOARD_LIMIT or sha256(raw).hexdigest() != digest:
        raise ValueError('archived board digest does not match')
    data = json.loads(raw)
    rows = data['gaps']
    if not isinstance(rows, list) or type(data['open_gaps']) is not int or len(rows) != data['open_gaps']:
        raise ValueError('archived board inventory incomplete')
    inventory, offerable, seen = {}, {}, set()
    complete = True
    for row in rows:
        gap, title = row.get('id'), row.get('title')
        if not valid_gap(gap) or gap in seen:
            raise ValueError('invalid archived board gap inventory')
        seen.add(gap)
        available = row.get('offerable')
        if type(available) is not bool:
            complete = False
        elif GAP.fullmatch(gap):
            offerable[gap] = available
        if (GAP.fullmatch(gap) and isinstance(title, str)
                and row.get('kind') == 'prove' and row.get('level') in ('warmup', 'solid', 'hard', 'open')):
            inventory[gap] = title[:1000]
    return inventory, offerable if complete else None, data['updated_at']


_GENERIC = {'due', 'proved', 'proof', 'that', 'with', 'there', 'some', 'given', 'each', 'every',
            'from', 'then', 'case', 'only', 'same', 'input', 'inputs', 'circuit', 'circuits', 'gate',
            'gates', 'size', 'list', 'when', 'must', 'such', 'true', 'false', 'bound', 'comparison'}


def _words(text):
    return {word for token in re.findall(r'[A-Za-z][a-zA-Z]{2,}', text)
            for group in re.findall(r'[A-Z]?[a-z]+|[A-Z]{2,}', token)
            if len(word := group.lower()) >= 4 and word not in _GENERIC}


def _similar(signature, statement):
    family = brief.family_signature(statement)
    if family is not None and family == brief.family_signature(signature):
        return 1000
    shared = (brief.terms(statement) & brief.terms(signature)) - brief.COMMON
    title_shared = _words(signature) & _words(statement)
    return len(shared) * 4 + len(title_shared) if len(shared) >= 2 or len(title_shared) >= 2 else 0


def _offer(db, gap, kind, cause, pin, data):
    db.execute('INSERT OR IGNORE INTO observation(gap,kind,cause,pin,data) VALUES(?,?,?,?,?)',
               (gap, kind, cause, pin, json.dumps(data, sort_keys=True)))


def _accepted(db, store, row, data):
    path, blob, pin = row['path'], data.get('blob'), data.get('tip')
    if not PATH.fullmatch(path) or not SHA.fullmatch(pin or ''):
        return None
    if blob is None:
        db.execute('DELETE FROM donor WHERE path=?', (path,))
        return None
    if not SHA.fullmatch(blob) or db.execute('SELECT 1 FROM donor WHERE path=? AND blob=?', (path, blob)).fetchone():
        return None
    source = _proof(store, path, blob, pin)
    decl = brief._declaration(path, source) if source is not None else None
    if decl is None or len(decl[1]) > 16000:
        db.execute('DELETE FROM donor WHERE path=?', (path,))
        return None
    line, signature = decl
    db.execute('INSERT OR REPLACE INTO donor VALUES(?,?,?,?,?)', (path, blob, row['seq'], signature, line))
    return path, blob, signature


def _propose_transfers(db, pin, changed, additions, old_open):
    for path, blob, signature in changed:
        words = _words(signature)
        targets = ((len(words & tokens), gap) for gap, tokens in old_open.items()
                   if path != 'lean/PEqualNP/Outside/' + gap.replace('-', '_') + '.lean')
        for score, gap in nlargest(NOMINATIONS, targets):
            if score >= 2:
                _offer(db, gap, 'accepted-transfer', blob, pin, {'path': path, 'blob': blob})
    if not additions:
        return
    donors = [(row['path'], row['blob'], _words(row['signature']))
              for row in db.execute('SELECT path,blob,signature FROM donor')]
    for gap, title in additions.items():
        tokens = _words(title)
        score, path, blob = max(((len(words & tokens), path, blob) for path, blob, words in donors
                                 if path != 'lean/PEqualNP/Outside/' + gap.replace('-', '_') + '.lean'),
                                default=(0, '', ''))
        if score >= 2:
            _offer(db, gap, 'accepted-transfer', blob, pin, {'path': path, 'blob': blob})


def _advisory(db, rows, pin, attempt, additions, old_attempt, cursor):
    for row in rows:
        path = row['path']
        match = PATH.fullmatch(path)
        if not match:
            continue
        gap = match[1].replace('_', '-')
        if not db.execute('SELECT 1 FROM board WHERE gap=?', (gap,)).fetchone():
            continue
        data = json.loads(row['data'])
        head, blob, number = data.get('head'), data.get('blob'), data.get('number')
        if (data.get('state') != 'open' or not SHA.fullmatch(head or '') or not SHA.fullmatch(blob or '')
                or type(number) is not int or number < 1):
            continue
        if old_attempt != attempt or gap in additions or cursor is None or row['seq'] > cursor:
            _offer(db, gap, 'checker-fault', f'{row["seq"]}:{attempt}', pin,
                   {'number': number, 'head': head, 'blob': blob, 'path': path})


def sync(db, collection, *, observe=None):
    """Advance the cursor only after durable board notification and nominations."""
    cursor = setting(db, 'cursor')
    cursor = int(cursor) if cursor is not None else None
    previous_retry = int(setting(db, GH_RETRY) or 0)
    old_digest, old_attempt = setting(db, 'board'), setting(db, 'advisory_attempt')
    store = collection / 'main.git'
    with journal(collection) as source:
        source.execute('BEGIN')
        accepted = get(source, 'accepted_tip')
        board = get(source, 'desk_board_source', {})
        advisory = get(source, 'advisory_source', {})
        retry = advisory.get('retry_at') if advisory.get('transport') == PR_TRANSPORT else None
        retry = max(previous_retry, retry) if type(retry) is int else previous_retry
        digest = board.get('sha256')
        board_pending = observe is not None and digest not in (
            setting(db, 'checked_board'), setting(db, 'legacy_board'))
        if not SHA.fullmatch(accepted or '') or not digest or board.get('status') != 'current':
            return False
        attempt = str(advisory.get('attempt', 'initial'))
        latest = source.execute('SELECT coalesce(max(seq),0) FROM item').fetchone()[0]
        if cursor is not None and latest < cursor:
            raise ValueError('retained observation journal moved backwards')
        if (not board_pending and retry == previous_retry
                and (cursor, old_digest, old_attempt, setting(db, 'pin')) == (latest, digest, attempt, accepted)):
            return True
        if cursor is None:
            # Seed recent donors without launching work from the historical backlog on activation.
            accepted_rows = list(reversed(source.execute("SELECT seq,path,data FROM item WHERE kind='accepted' "
                "AND current=1 ORDER BY seq DESC LIMIT 32").fetchall()))
        else:
            accepted_rows = source.execute("SELECT seq,path,data FROM item WHERE kind='accepted' AND seq>? "
                                           "ORDER BY seq", (cursor,)).fetchall()
        advisory_rows = source.execute("SELECT seq,path,data FROM item WHERE kind='advisory' AND current=1 "
                                      "ORDER BY seq DESC").fetchall()
    current_pin = git(store, 'rev-parse', '--verify', ACCEPTED_REF + '^{commit}').decode().strip()
    if current_pin != accepted or on_pin(store, accepted, 'STOP'):
        return False  # Neither a half-committed accepted snapshot nor a STOP starts research.
    if digest != old_digest or board_pending:
        inventory, offerable, timestamp = _board(collection, digest)
    if board_pending and offerable is not None:
        stamp = datetime.fromisoformat(timestamp)
        if stamp.tzinfo is None or timestamp != board.get('observed_at'):
            raise ValueError('unverified archived board observation time')
        try:
            observe(offerable, stamp.timestamp())
        except sqlite3.OperationalError:
            return False  # The same archived snapshot is still pending on the next wake.
    additions, changes = {}, []
    with db:
        if board_pending:
            mark(db, 'checked_board' if offerable is not None else 'legacy_board', digest)
        if digest != old_digest:
            prior = dict(db.execute('SELECT gap,title FROM board'))
            additions = {gap: title for gap, title in inventory.items() if prior.get(gap) != title}
            db.executemany('DELETE FROM board WHERE gap=?', ((gap,) for gap in prior.keys() - inventory.keys()))
            db.executemany('INSERT OR REPLACE INTO board VALUES(?,?)', additions.items())
            mark(db, 'board', digest)
            mark(db, 'board_at', board.get('observed_at', 'unknown'))
        for row in accepted_rows:
            added = _accepted(db, store, row, json.loads(row['data']))
            if added and cursor is not None:
                changes.append(added)
        if cursor is not None and (changes or additions):
            opens = {gap: _words(title) for gap, title in db.execute('SELECT gap,title FROM board')}
            _propose_transfers(db, accepted, changes, additions, opens)
        _advisory(db, advisory_rows, accepted, attempt, additions, old_attempt, cursor)
        mark(db, 'cursor', str(latest))
        mark(db, 'pin', accepted)
        mark(db, 'advisory_attempt', attempt)
        if retry > previous_retry:
            mark(db, GH_RETRY, str(retry))
    return True


def donors(database, store, pin, gap, statement, changed=None):
    """Recheck shortlisted donor bytes at this exact accepted pin."""
    path = 'lean/PEqualNP/Outside/' + gap.replace('-', '_') + '.lean'
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT path,blob,line,signature FROM donor WHERE path<>?', (path,)).fetchall()
    result = []
    ranked = sorted(((_similar(signature, statement), name, blob, line) for name, blob, line, signature in rows
                     if changed is None or (name, blob) == (changed['path'], changed['blob'])), reverse=True)
    for score, name, blob, line in ranked[:NOMINATIONS]:
        if not score:
            continue
        raw = _proof(store, name, blob, pin)
        if raw is None:
            continue
        excerpt = '\n'.join(raw.decode('utf-8', errors='replace').splitlines()[max(0, line - 1):line + 32])[:3500]
        if excerpt:
            result.append({'path': name, 'anchor': f'{name}:{line}', 'excerpt': excerpt, 'blob': blob})
    return result
