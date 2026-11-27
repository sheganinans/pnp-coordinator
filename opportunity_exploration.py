"""Prepare small, deduplicated method questions; not proof or lease assignments."""
from hashlib import sha256
import json
import re
import sqlite3
import subprocess

import _upstream_controls as upstream
import brief
import desk
import frontier
import frontier_catalog
import frontier_structure
import lifecycle
import opportunity_explore as journal

_GENERIC = frozenset('true false nat bool fin list finset set prop exists forall mathlib p equalnp decide testbit'.split())


def _sources(root, work, pin, target):
    terms = [t for t in sorted(brief.terms(target['statement']), key=lambda t: (-len(t), t))
             if re.fullmatch(r'[A-Za-z][A-Za-z0-9]{3,47}', t) and t.lower() not in _GENERIC][:3]
    if not terms:
        return []
    with frontier.journal(root) as db:
        catalog_pin = frontier.get(db, 'catalog_source', {}).get('pin')
    if not catalog_pin:
        return []
    candidates = frontier_catalog.method_candidates(root, catalog_pin, terms, target['file'])
    blobs = upstream.pinned_proof_blobs(work, pin, [r['path'] for r in candidates]) if candidates else {}
    return [r for r in candidates if blobs.get(r['path']) == r['blob']][:2]


def _review(root, work, pin, target, binding):
    with frontier.journal(root) as db:
        cards = frontier_structure._cards(db, target['id'], 0, 6)
    for note, method, digest, _, text, raw, _, superseded in cards[:6]:
        if superseded or digest != binding['statement_sha256']:
            continue
        premise = ' '.join(text.split())
        if len(premise.encode()) > 1400:
            continue
        try:
            journal._public_text(premise, 1400, 'reviewed premise')
            anchors = sorted((a['path'], a['blob']) for a in frontier_structure._anchors(raw))
        except ValueError:
            continue
        if target['file'] not in dict(anchors) and upstream.pinned_proof_blobs(work, pin, dict(anchors)) == dict(anchors):
            return {'note': note, 'method': method, 'premise': premise,
                    'anchors': [{'path': p, 'blob': b} for p, b in anchors]}
    return None


def seed(work, root, pin, row, target):
    if not target or target.get('settled') or target.get('kind') != 'check' or target['id'] != row['gap']:
        return False
    if not frontier.SHA.fullmatch(pin) or upstream._base(work) is None:
        return False
    if target['file'] in upstream.pinned_proof_blobs(work, pin, [target['file']]):
        return False
    binding = desk.target_binding(target)
    if lifecycle.has_ready_candidate(work, target['id'], binding):
        return False
    gap = target['id']
    reviewed = _review(root, work, pin, target, binding)
    # Board churn and new lexical matches are not agent-reviewed evidence.
    # The initial scout is once per binding; a reviewed premise can reopen it.
    revision = {k: v for k, v in reviewed.items() if k != 'note'} if reviewed else None
    key = sha256(frontier.encode(['method-boundary-v3', gap, binding, revision]).encode()).hexdigest()
    try:
        evidence = _sources(root, work, pin, target) if not reviewed else []
    except (OSError, sqlite3.Error, frontier_catalog.CatalogError, subprocess.SubprocessError):
        evidence = []
    statement = ' '.join(target['statement'].split())
    if len(statement.encode()) > 2350 or any(x in statement for x in ('--', '/-', '-/', '```', '"')):
        return False
    capsule = json.dumps({
        'gap': gap, 'accepted_pin': pin, 'board_version': row['version'], 'listed_points': row['points'],
        'desk_row_version': target['version'], 'target_binding': binding, 'public_proposition': statement,
        'accepted_shapes': evidence,
        'reviewed_method': reviewed,
        'previous_assessment': journal.previous_outcome(root, gap) if reviewed else None,
        'question': 'Find a reusable invariant or method and its applicability boundary. '
                    'Name one small discriminating check on a different or abstract instance. '
                    'Accepted declaration shapes are lexical hints, not statements or proof procedures. '
                    'This is pre-lease research; do not produce the target proof.',
    }, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return journal.enqueue(root, gap=gap, key=key, capsule=capsule)
