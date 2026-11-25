"""Reviewed proof cards and exact, local accepted-file metadata at an indexed pin."""
import json
import re
import sqlite3
from time import monotonic

from frontier_catalog import CatalogError, MAX_LIMIT, _catalog
from frontier_grants import valid_gap
from frontier_sources import OUTSIDE, SHA, is_proof_path


STRUCTURE_SCHEMA = '''
CREATE TABLE IF NOT EXISTS proof_card (
    note INTEGER PRIMARY KEY REFERENCES note(id), gap TEXT NOT NULL,
    method TEXT NOT NULL, statement_sha TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS proof_card_gap ON proof_card(gap, note DESC);
CREATE INDEX IF NOT EXISTS proof_card_method ON proof_card(gap, method, note DESC);
'''

_METHOD = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
_STATEMENT_SHA = re.compile(r'[0-9a-f]{64}')
_ANCHOR_KEYS = {'kind', 'tip', 'path', 'blob'}
_MAX_NOTE = 2**63 - 1
_MAX_EVIDENCE = 4096
_MAX_REDUCTIONS = 8


def _sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None and value != '0' * 40


def _validate_gap(gap):
    if not valid_gap(gap):
        raise ValueError('expected one canonical ordinary L gap ID')


def _validate_card(method, statement_sha):
    if not isinstance(method, str) or len(method) > 48 or _METHOD.fullmatch(method) is None:
        raise ValueError('method must be a lowercase hyphen-separated slug of at most 48 characters')
    if not isinstance(statement_sha, str) or (statement_sha and _STATEMENT_SHA.fullmatch(statement_sha) is None):
        raise ValueError('statement digest must be an exact lowercase SHA256')


def _anchors(raw):
    if isinstance(raw, str) and len(raw) <= _MAX_EVIDENCE:
        try:
            evidence = json.loads(raw)
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(evidence, list) and 1 <= len(evidence) <= 8 and all(
                isinstance(a, dict) and a.keys() == _ANCHOR_KEYS and a['kind'] == 'accepted'
                and _sha(a['tip']) and _sha(a['blob'])
                and isinstance(a['path'], str) and is_proof_path(a['path']) for a in evidence
            ):
                return evidence
    raise ValueError('proof cards require 1–8 exact accepted proof anchors and no other evidence')


def link_card(db, note, gap, method, statement_sha=''):
    """Link the new validated note in the caller's record transaction; do not commit it."""
    _validate_gap(gap)
    _validate_card(method, statement_sha)
    if type(note) is not int or not 1 <= note <= _MAX_NOTE:
        raise ValueError('expected the new reviewed note ID')
    row = db.execute('SELECT evidence FROM note WHERE id=?', (note,)).fetchone()
    if row is None:
        raise ValueError('proof card note is unavailable')
    _anchors(row[0])
    linked = db.execute('INSERT INTO proof_card VALUES (?, ?, ?, ?) ON CONFLICT(note) DO NOTHING',
                        (note, gap, method, statement_sha))
    if linked.rowcount != 1:
        raise ValueError('note is already linked to a proof card')


def _cards(db, gap, before, limit):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='proof_card'").fetchone() is None:
        return []  # A read must not migrate a pre-card journal.
    return db.execute('''
        SELECT c.note, c.method, c.statement_sha, n.title, n.text, n.evidence, n.created,
               EXISTS (SELECT 1 FROM proof_card newer
                       WHERE newer.gap=c.gap AND newer.method=c.method AND newer.note>c.note)
        FROM proof_card c JOIN note n ON n.id=c.note
        WHERE c.gap=? AND c.note<=?
        ORDER BY c.note DESC LIMIT ?
    ''', (gap, before - 1 if before else _MAX_NOTE, limit + 1)).fetchall()


def _blob_at(db, pin, path):
    row = db.execute('SELECT blob FROM entry WHERE pin=? AND path=?', (pin, path)).fetchone()
    if row is None:
        return None
    if not _sha(row[0]):
        raise CatalogError('invalid indexed accepted blob')
    return row[0]


def _reductions(db, pin, stem):
    # Seek only this parent prefix; restrict suffixes to the public cut range.
    prefix = f'{OUTSIDE}R_{stem}_'
    rows = db.execute('''
        WITH candidates(n, path, blob) AS (
            SELECT substr(path, ?, length(path) - ?), path, blob FROM entry
            WHERE pin=? AND path>=? AND path<? AND substr(path, -5)='.lean'
        )
        SELECT CAST(n AS INTEGER), path, blob FROM candidates
        WHERE n GLOB '[1-9]' OR n GLOB '[1-9][0-9]' OR n GLOB '[1-9][0-9][0-9]'
        ORDER BY 1 LIMIT ?
    ''', (len(prefix) + 1, len(prefix) + 5, pin, prefix, prefix[:-1] + '`', _MAX_REDUCTIONS + 1)).fetchall()
    if any(not _sha(blob) for _, _, blob in rows):
        raise CatalogError('invalid indexed accepted reduction blob')
    return [{'cut': cut, 'path': path, 'blob': blob} for cut, path, blob in rows[:_MAX_REDUCTIONS]], (
        len(rows) > _MAX_REDUCTIONS)


def page(root, db, gap, pin, before, limit):
    """Read newest-first cards at an explicit indexed snapshot (0 starts a page)."""
    _validate_gap(gap)
    if not _sha(pin):
        raise CatalogError('structure needs an exact indexed accepted pin')
    if type(before) is not int or not 0 <= before <= _MAX_NOTE:
        raise ValueError('expected a nonnegative numeric card cursor')
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f'limit must be within 1..{MAX_LIMIT}')
    rows = _cards(db, gap, before, limit)
    stem = gap[2:].replace('-', '_')
    path = f'{OUTSIDE}L_{stem}.lean'
    try:
        with _catalog(root) as catalog:
            deadline = monotonic() + 1
            catalog.execute('PRAGMA busy_timeout = 1000')
            catalog.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
            if catalog.execute('SELECT 1 FROM snapshot WHERE pin=?', (pin,)).fetchone() is None:
                raise CatalogError('catalog is not built for this pin')
            goal = _blob_at(catalog, pin, path)
            reductions, more_reductions = _reductions(catalog, pin, stem)
            blobs = {path: goal}
            cards = []
            for note, method, digest, title, text, raw, created, superseded in rows[:limit]:
                _validate_card(method, digest)
                evidence = _anchors(raw)
                states = []
                for anchor in evidence:
                    anchor_path = anchor['path']
                    if anchor_path not in blobs:
                        blobs[anchor_path] = _blob_at(catalog, pin, anchor_path)
                    blob = blobs[anchor_path]
                    states.append('missing' if blob is None else 'matched' if blob == anchor['blob'] else 'changed')
                freshness = 'missing' if 'missing' in states else 'changed' if 'changed' in states else 'matched'
                cards.append({'id': note, 'method': method, 'statement_sha': digest, 'title': title,
                              'text': text, 'created': created, 'evidence': evidence, 'freshness': freshness,
                              'anchor_states': states, 'superseded': bool(superseded)})
    except sqlite3.Error:
        raise CatalogError('indexed accepted file lookup unavailable') from None
    return {'gap': gap, 'pin': pin, 'goal': {'path': path, 'blob': goal}, 'reductions': reductions,
            'more_reductions': more_reductions, 'cards': cards,
            'next_before': rows[limit - 1][0] if len(rows) > limit else None}
