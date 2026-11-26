"""Review desk value beside pinned proof evidence; nominate work to the sole scheduler."""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

import _upstream_controls as upstream
import desk
import desk_opportunity_store as archive
import frontier

_SETTLEMENT = """CREATE TABLE IF NOT EXISTS desk_settlement (
    gap TEXT NOT NULL, source TEXT NOT NULL, proof_pin TEXT NOT NULL, blob TEXT NOT NULL,
    observed_at REAL NOT NULL, PRIMARY KEY(gap,source,proof_pin,blob))"""


def _settlements(root, gap):
    with frontier.journal(root) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_settlement'").fetchone():
            return []
        return [dict(row) for row in db.execute(
            'SELECT source,proof_pin,nullif(blob,\'\') AS blob,observed_at FROM desk_settlement '
            'WHERE gap=? ORDER BY observed_at DESC LIMIT 16', (gap,))]


def _record_settlement(root, gap, source, pin, blob, now):
    with frontier.journal(root, write=True) as db:
        db.execute(_SETTLEMENT)
        db.execute('INSERT OR IGNORE INTO desk_settlement VALUES (?,?,?,?,?)', (gap, source, pin, blob, now))


def _note_anchors(root, note_id):
    with frontier.journal(root) as db:
        row = db.execute('SELECT evidence FROM note WHERE id=?', (note_id,)).fetchone()
        if row is None:
            raise ValueError('unknown reviewed frontier note')
        if frontier._has_cards(db) and db.execute(
                'SELECT 1 FROM proof_card old JOIN proof_card new USING (gap,method) '
                'WHERE old.note=? AND new.note>old.note', (note_id,)).fetchone():
            raise ValueError('reviewed proof card has been superseded')
    entries = json.loads(row[0])
    if not isinstance(entries, list) or not 1 <= len(entries) <= 8:
        raise ValueError('nomination requires a bounded reviewed note')
    anchors = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get('kind') != 'accepted':
            raise ValueError('nomination note must cite accepted proof sources only')
        path, blob = entry.get('path'), entry.get('blob')
        if (not isinstance(path, str) or not frontier.sources.is_proof_path(path)
                or not isinstance(blob, str) or not frontier.SHA.fullmatch(blob)
                or (path in anchors and anchors[path] != blob)):
            raise ValueError('invalid or conflicting reviewed proof source')
        anchors[path] = blob
    return anchors


def _nominate(work, root, version, note, premise, clock, *, binding=None, expected_path=None, expected_blob=None):
    # Do not read raw authorities, receipts or board descriptions into the review.
    desk.authority(work)
    if (not re.fullmatch(r'[0-9a-f]{64}', version) or note <= 0 or not premise.strip()
            or len(premise.encode()) > 512 or any(not c.isprintable() for c in premise)
            or frontier.UUID.search(premise)):
        raise ValueError('expected an exact desk version, positive note ID and bounded credential-free premise')
    observed = archive.observation(root, version)
    if (not observed or observed.get('kind') not in ('check', 'prove', 'refute')
            or (observed['source'] == 'public_board' and not observed.get('offerable'))):
        raise ValueError('expected an observed ordinary proof/refutation opportunity')
    gap = observed['gap']
    path = frontier.proof_path(gap)
    if any(row['source'] == 'desk-terminal' for row in _settlements(root, gap)):
        return {'gap': gap, 'state': 'settled', 'source': 'desk-terminal'}
    accepted = upstream.refresh(work)
    if accepted is None or accepted.stopped:
        raise ValueError('need fresh trusted upstream main without STOP; no named request queued')
    pin = accepted.sha
    blobs = upstream.pinned_proof_blobs(work, pin, (path,))
    if path in blobs:
        _record_settlement(root, gap, 'accepted-proof', pin, blobs[path], clock())
        return {'gap': gap, 'state': 'settled', 'source': 'accepted-proof', 'proof_pin': pin, 'blob': blobs[path]}
    if upstream.terminal_step(gap):
        _record_settlement(root, gap, 'desk-terminal', pin, '', clock())
        return {'gap': gap, 'state': 'settled', 'source': 'desk-terminal', 'proof_pin': pin}
    anchors = _note_anchors(root, note)
    if binding is not None and (expected_path not in anchors or anchors[expected_path] != expected_blob):
        raise ValueError('the reviewed transfer source no longer matches its checked blob')
    if upstream.pinned_proof_blobs(work, pin, anchors) != anchors:
        raise ValueError('one or more reviewed proof anchors are changed or absent at fresh main')
    review = {'desk_version': version, 'note': note, 'premise': premise, 'proof_pin': pin}
    if binding is not None:
        review['target'] = binding
    intent = desk.queue_named(work, gap, review, clock())
    return {'gap': gap, 'state': 'queued', 'intent': intent}


def _rank(work, root, limit, *, board_sha256=None):
    observed = archive.shortlist(root, limit=archive.MAX_ROWS, board_sha256=board_sha256)
    accepted = upstream.accepted(work)
    if accepted is None or accepted.stopped:
        return {'state': 'accepted pin unavailable or STOP', 'observations': []}
    paths = {row['gap']: frontier.proof_path(row['gap']) for row in observed}
    proofs = upstream.pinned_proof_blobs(work, accepted.sha, paths.values())
    with frontier.journal(root) as db:
        terminal = ({row[0] for row in db.execute("SELECT DISTINCT gap FROM desk_settlement WHERE source='desk-terminal'")}
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_settlement'").fetchone() else set())
    return {'proof_pin': accepted.sha, 'source': 'archived public board; not current availability',
            'observations': [row for row in observed if paths[row['gap']] not in proofs and row['gap'] not in terminal][:limit]}


def _review(work, root, gap, term, limit):
    path = frontier.proof_path(gap)
    desk.require(desk.valid_gap(gap), 'expected an exact gap ID')
    accepted = upstream.accepted(work)
    pin, blob = None, None
    if accepted is not None:
        pin = accepted.sha
        blob = upstream.pinned_proof_blobs(work, pin, (path,)).get(path)
    return {'gap': gap, 'accepted_main': {'proof_pin': pin, 'canonical_blob': blob,
                                          'stopped': accepted.stopped if accepted is not None else None},
            'observations': archive.history(root, gap, limit=limit), 'settlement_history': _settlements(root, gap),
            'named_requests': desk.named_history(work, gap=gap, limit=limit),
            'frontier_history': frontier.lookup(root, 'history', gap, limit=min(limit, 8)),
            'reviewed_methods': frontier.lookup(root, 'notes', term, limit=min(limit, 4)) if term else None}


def main(argv=None, *, work=desk.WORK, clock=time.time):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('sync', help='retain typed versions from the existing private receipt ledger')
    sub.add_parser('board', help='retain a complete previously captured official board snapshot').add_argument('file', type=Path)
    rank = sub.add_parser('rank', help='shortlist high-value ordinary targets in the latest archived board')
    review = sub.add_parser('review', help='join durable versions and frontier evidence for one exact gap')
    for cmd in (rank, review):
        cmd.add_argument('--limit', type=int, choices=range(1, 33), default=16, metavar='1..32')
    review.add_argument('gap')
    review.add_argument('--term', help='optional literal reviewed-method search')
    nominate = sub.add_parser('nominate', help='preflight and queue one reviewed named request; never sends next')
    nominate.add_argument('version', help='exact desk observation version from rank or review')
    nominate.add_argument('--note', type=int, required=True, help='reviewed frontier note with accepted source anchors')
    nominate.add_argument('--premise', required=True, help='first target-specific premise to check after grant')
    args = parser.parse_args(argv)
    os.umask(0o077)
    root = work / 'frontier'
    try:
        if args.command == 'sync':
            output = {'new_frozen_observations': archive.sync_leases(work, root)}
        elif args.command == 'board':
            output = archive.import_board(root, args.file)
        elif args.command == 'rank':
            output = _rank(work, root, args.limit)
        elif args.command == 'review':
            output = _review(work, root, args.gap, args.term, args.limit)
        else:
            output = _nominate(work, root, args.version, args.note, args.premise, clock)
        print(frontier.encode(output))
        return 3 if output.get('state') == 'settled' else 0
    except (ValueError, desk.DeskError) as exc:
        parser.exit(2, f'desk opportunities: {exc}\n')
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.exit(2, f'desk opportunities: {type(exc).__name__}; source unavailable or local I/O failed\n')


if __name__ == '__main__':
    raise SystemExit(main())
