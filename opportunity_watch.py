"""Watch public desk evidence, then nominate only checked, pinned transfer routes."""
import argparse
import fcntl
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import NamedTemporaryFile
import time

import desk
import desk_opportunities as opportunities
import frontier
import opportunity_source as source
import opportunity_exploration as exploration
import opportunity_transfer as transfer

_BOARD_INTERVAL = 300
_TRIAGE_INTERVAL = 30
_LOCAL_TICK = 2
_ROWS_PER_BOARD = 3
_MAX_BOARD_AGE = 2 * _BOARD_INTERVAL
_SCHEMA = '''
CREATE TABLE IF NOT EXISTS desk_opportunity_check (
    id INTEGER PRIMARY KEY, gap TEXT NOT NULL, board_version TEXT NOT NULL, pin TEXT NOT NULL,
    observed REAL NOT NULL, target TEXT, state TEXT NOT NULL, route TEXT, note INTEGER,
    intent INTEGER, outcome TEXT, queue_blocker TEXT);
CREATE INDEX IF NOT EXISTS opportunity_checked_gap ON desk_opportunity_check(gap,id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS opportunity_route ON desk_opportunity_check(gap,route)
    WHERE route IS NOT NULL AND note IS NOT NULL;
'''
_ERRORS = (OSError, ValueError, sqlite3.Error, RuntimeError, subprocess.SubprocessError, desk.DeskError)


def _write(root, sql, args):
    with frontier.journal(root, write=True) as db:
        db.executescript(_SCHEMA)
        return db.execute(sql, args).lastrowid


def _fresh(observed, now, seconds):
    try:
        at = datetime.fromisoformat(observed)
        return at.tzinfo is not None and -5 <= now - at.astimezone(timezone.utc).timestamp() <= seconds
    except (OSError, TypeError, ValueError, OverflowError):
        return False

def _select(root, ranked, now, *, prefer_ready=False, slot_opened=False, explore=False):
    if not ranked:
        return None
    with frontier.journal(root, write=True) as db:
        db.executescript(_SCHEMA)
    with frontier.journal(root) as db:
        gaps = [r['gap'] for r in ranked]
        slots = ','.join('?' for _ in gaps)
        last = dict(db.execute(f'SELECT gap,max(observed) FROM desk_opportunity_check WHERE gap IN ({slots}) GROUP BY gap', gaps))
        if prefer_ready:
            ready = {row[0] for row in db.execute(
                f'SELECT gap FROM desk_opportunity_check WHERE gap IN ({slots}) AND note IS NOT NULL '
                'AND intent IS NULL AND outcome IS NULL', gaps)}
            candidate = next((row for row in ranked if row['gap'] in ready
                              and (slot_opened or last[row['gap']] + _TRIAGE_INTERVAL <= now)), None)
            if candidate:
                return candidate
        if explore:
            reconsider = next((row for row in db.execute(
                f"SELECT c.gap,max(n.created) AS reviewed FROM proof_card c JOIN note n ON n.id=c.note "
                f"WHERE c.gap IN ({slots}) AND c.statement_sha<>'' GROUP BY c.gap ORDER BY reviewed DESC",
                gaps) if row['reviewed'] > last.get(row['gap'], 0)), None)
            if reconsider:
                return next(row for row in ranked if row['gap'] == reconsider['gap'])
    # Preserve price order for new targets; then rotate rather than repeatedly sampling the top row.
    return min(ranked, key=lambda r: last.get(r['gap'], -1))


def _save_review(root, row, pin, target, route, state, now):
    gap, version = row['gap'], row['version']
    target_data = frontier.encode(target) if target else None
    if route is None:
        _write(root, 'INSERT INTO desk_opportunity_check(gap,board_version,pin,observed,target,state) VALUES (?,?,?,?,?,?)',
               (gap, version, pin, now, target_data, state))
        return None
    binding = desk.target_binding(target)
    key = frontier.encode({'binding': binding, **route})
    with frontier.journal(root, write=True) as db:
        db.executescript(_SCHEMA)
        db.execute('BEGIN IMMEDIATE')
        prior = db.execute('SELECT id,note,intent,outcome FROM desk_opportunity_check WHERE gap=? AND route=? AND note IS NOT NULL',
                           (gap, key)).fetchone()
        if prior:
            pending = prior['intent'] is None and prior['outcome'] is None
            db.execute('INSERT INTO desk_opportunity_check(gap,board_version,pin,observed,target,state,route) '
                       'VALUES (?,?,?,?,?,?,?)', (gap, version, pin, now, target_data,
                                                  'route-rechecked' if pending else 'route-already-used', key))
            return (prior['id'], prior['note']) if pending else None
        anchor_pin = frontier.get(db, 'accepted_tip')
        if not isinstance(anchor_pin, str) or not frontier.SHA.fullmatch(anchor_pin):
            raise ValueError('accepted frontier checkpoint is not available')
        anchor_ref = f"{anchor_pin}:{route['path']}"
        if frontier.pinned_source(root, anchor_ref)['blob'] != route['blob']:
            raise ValueError('the accepted frontier checkpoint has not observed this proof version')
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=root) as doc:
            doc.write(f"Checked reuse route for {gap}: {route['rule']} against the exact public proposition. "
                      f"First check: {route['premise']} This is a transfer lead, not a proof or a grant. "
                      'Recheck the current statement and the allowed imports under the normal lifecycle.\n')
            doc.flush()
            note = frontier.record(db, root, f"Checked transfer route for {gap}",
                                   Path(doc.name), [], [anchor_ref])
        cursor = db.execute('INSERT INTO desk_opportunity_check(gap,board_version,pin,observed,target,state,route,note) '
                            'VALUES (?,?,?,?,?,?,?,?)', (gap, version, pin, now, target_data, state, key, note))
        if cursor.lastrowid is None:
            raise ValueError('missing opportunity review receipt')
        return cursor.lastrowid, note


def _ready_for_nomination(work, now):
    desk_state = desk.status(work, now)
    if (not desk_state['intake_armed'] or desk_state['intake_draining'] or desk_state['pending']
            or desk_state['authority'] != 'authorized'
            or desk_state['upstream_stop'] or len(desk_state['active']) >= desk.CAPACITY):
        return False
    return not any(r['state'] in ('queued', 'pending') for r in desk.named_history(work, limit=16))


def _waiting_route(root, board_sha256, now):
    with frontier.journal(root) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_opportunity_check'").fetchone():
            return False
        row = db.execute('SELECT 1 FROM desk_opportunity_check c JOIN desk_opportunity b ON b.gap=c.gap '
                         'WHERE b.board_sha256=? AND c.note IS NOT NULL AND c.intent IS NULL AND c.outcome IS NULL '
                         'AND c.observed>=? LIMIT 1', (board_sha256, now - _MAX_BOARD_AGE)).fetchone()
        return row is not None


def _queue(work, root, observed, route, target, review, clock):
    review_id, note = review
    gap, current_version = observed['gap'], observed['version']
    # The exact review note is created once. The scheduler and queue ledger retain the linked
    # intent even if this process dies between local queue commit and recording its return value.
    prior = next((r for r in desk.named_history(work, gap=gap, limit=32) if r['review']['note'] == note), None)
    if prior is None:
        if not _ready_for_nomination(work, clock()):
            _write(root, 'UPDATE desk_opportunity_check SET queue_blocker=? WHERE id=?',
                   ('desk-not-eligible', review_id))
            return {'state': 'ready-intake-fenced', 'gap': gap, 'review': review_id}
        result = opportunities._nominate(work, root, current_version, note, route['premise'], clock,
                                         binding=desk.target_binding(target), expected_path=route['path'],
                                         expected_blob=route['blob'])
    else:
        result = {'gap': gap, 'state': 'existing-intent', 'intent': prior['id']}
    _write(root, 'UPDATE desk_opportunity_check SET intent=?,outcome=?,queue_blocker=NULL WHERE id=?',
           (result.get('intent'), result['state'], review_id))
    return {**result, 'review': review_id}


def triage(work, root, *, admit, clock=time.time, board_sha256=None, explore=False, slot_opened=False):
    now = clock()
    ranking = opportunities._rank(work, root, limit=32, board_sha256=board_sha256)
    ranked = [row for row in ranking['observations'] if _fresh(row['observed_at'], now, _MAX_BOARD_AGE)]
    if not ranked:
        return {'state': 'no-fresh-ranked-board'}
    pin = ranking['proof_pin']
    picked = _select(root, ranked, now, prefer_ready=admit and _ready_for_nomination(work, now),
                     slot_opened=slot_opened, explore=explore)
    if picked is None:
        return {'state': 'no-opportunity'}
    gap = picked['gap']
    try:
        target = source.fetch_target(gap)
    except _ERRORS:
        _save_review(root, picked, pin, None, None, 'row-unavailable', now)
        raise
    if not target or target.get('id') != gap or not _fresh(target.get('observed_at'), clock(), _MAX_BOARD_AGE):
        state, route = 'no-fresh-exact-row', None
    elif target.get('settled'):
        state, route = 'desk-settled', None
        opportunities._record_settlement(root, gap, 'desk-terminal', pin, '', clock())
    elif not target.get('offerable'):
        state, route = 'row-not-offerable', None
    else:
        try:
            route = transfer.find_route(work, pin, target)
        except _ERRORS:
            _save_review(root, picked, pin, target, None, 'frontier-unavailable', now)
            raise
        state = 'checked-transfer' if route else 'no-checked-transfer'
    review = _save_review(root, picked, pin, target, route, state, now)
    queued = (explore and state in ('no-checked-transfer', 'row-not-offerable')
              and exploration.seed(work, root, pin, picked, target))
    if review is not None and admit:
        try:
            result = _queue(work, root, picked, route, target, review, clock)
        except _ERRORS as exc:
            # Transient Git/authority/queue issues never alter the scheduler or discard evidence.
            _write(root, 'UPDATE desk_opportunity_check SET queue_blocker=? WHERE id=?',
                   (type(exc).__name__, review[0]))
            return {'gap': gap, 'state': 'nomination-deferred', 'review': review[0], 'reason': type(exc).__name__}
        return result
    return {'gap': gap, 'state': state, **({'review': review[0]} if review else {}),
            **({'method_queued': True} if queued else {})}


def _inbox(root, limit, gap):
    with frontier.journal(root) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_opportunity_check'").fetchone():
            return {'reviews': []}
        sql = ('SELECT c.*,b.points AS listed_points,b.observed_at AS board_observed_at '
               'FROM desk_opportunity_check c LEFT JOIN desk_opportunity b ON b.version=c.board_version'
               + (' WHERE c.gap=?' if gap else '') + ' ORDER BY c.id DESC LIMIT ?')
        rows = db.execute(sql, (gap, limit) if gap else (limit,)).fetchall()
        return {'reviews': [{**dict(row), 'target': json.loads(row['target']) if row['target'] else None,
                             'route': json.loads(row['route']) if row['route'] else None} for row in rows]}


def _revisit(work, root, board_sha256, previous, clock=time.time):
    with frontier.journal(root) as db:
        checkpoint = (board_sha256, frontier.get(db, 'accepted_tip'),
                      db.execute('SELECT max(note) FROM proof_card').fetchone()[0])
        if checkpoint == previous:
            return previous
        has_checks = db.execute("SELECT 1 FROM sqlite_master WHERE name='desk_opportunity_check'").fetchone()
    ranked = opportunities._rank(work, root, limit=32, board_sha256=board_sha256)
    pin = ranked.get('proof_pin')
    if pin is None:
        return previous
    now = clock()
    rows = {row['gap']: row for row in ranked['observations']
            if _fresh(row['observed_at'], now, _MAX_BOARD_AGE)}
    if rows and has_checks:
        with frontier.journal(root) as db:
            targets = db.execute(f'''
                SELECT c.gap,c.state,c.target FROM desk_opportunity_check c
                 WHERE c.id IN (SELECT max(id) FROM desk_opportunity_check
                                 WHERE gap IN ({','.join('?' for _ in rows)}) GROUP BY gap)
            ''', tuple(rows)).fetchall()
        for record in targets:
            target = json.loads(record['target']) if record['target'] else None
            if (target and record['state'] in ('no-checked-transfer', 'row-not-offerable')
                    and _fresh(target.get('observed_at'), now, _MAX_BOARD_AGE)
                    and exploration.seed(work, root, pin, rows[record['gap']], target)):
                print('opportunity method queued ' + record['gap'], flush=True)
    return checkpoint


def _watch(work, root, admit, explore):
    print('opportunity watcher ready', flush=True)
    board_at = triage_at = 0.0
    board_sha256 = last_checkpoint = None
    remaining = 0
    was_eligible = False
    while True:
        now = time.monotonic()
        if now >= board_at:
            board_at = now + _BOARD_INTERVAL
            try:
                result = source.capture_board(root)
                board_sha256 = result['board_sha256']
                remaining = _ROWS_PER_BOARD
                triage_at = now
                archive_count = opportunities.archive.sync_leases(work, root)
                print('opportunity board ' + frontier.encode({**result, 'new_frozen': archive_count}), flush=True)
            except _ERRORS as exc:
                print('opportunity source unavailable ' + type(exc).__name__, flush=True)
        try:
            eligible = admit and bool(board_sha256) and _ready_for_nomination(work, time.time())
            slot_opened = eligible and not was_eligible and remaining and _waiting_route(root, board_sha256, time.time())
            if slot_opened:
                triage_at = now  # Use the capture's existing row budget.
            was_eligible = eligible
            if remaining and now >= triage_at:
                remaining -= 1
                triage_at = time.monotonic() + _TRIAGE_INTERVAL
                result = triage(work, root, admit=admit, board_sha256=board_sha256, explore=explore,
                                slot_opened=bool(slot_opened))
                print('opportunity ' + frontier.encode(result), flush=True)
            if explore and board_sha256:
                last_checkpoint = _revisit(work, root, board_sha256, last_checkpoint)
        except _ERRORS as exc:
            print('opportunity review unavailable ' + type(exc).__name__, flush=True)
        time.sleep(_LOCAL_TICK)


def main(argv=None, *, work=desk.WORK):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    watch = sub.add_parser('watch', help='sample the public board and exact target rows at bounded intervals')
    watch.add_argument('--admit', action='store_true', help='put a verified route in the existing scheduler queue')
    watch.add_argument('--explore', action='store_true', help='prepare bounded method questions for native Main')
    sub.add_parser('once', help='capture one board and triage without nominating')
    review = sub.add_parser('inbox', help='read exact saved opportunity reviews and nomination receipts')
    review.add_argument('gap', nargs='?')
    review.add_argument('--limit', type=int, choices=range(1, 33), metavar='1..32', default=8)
    args = p.parse_args(argv)
    os.umask(0o077)
    root = work / 'frontier'
    try:
        if args.command == 'inbox':
            if args.gap and not desk.valid_gap(args.gap):
                raise ValueError('invalid exact gap')
            print(frontier.encode(_inbox(root, args.limit, args.gap)))
        else:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with os.fdopen(os.open(root / 'opportunity-watch.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 'wb') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if args.command == 'watch':
                    _watch(work, root, args.admit, args.explore)
                else:
                    board = source.capture_board(root)
                    print(frontier.encode({'board': board, 'new_frozen': opportunities.archive.sync_leases(work, root),
                                           'review': triage(work, root, admit=False, board_sha256=board['board_sha256'])}))
        return 0
    except _ERRORS as exc:
        p.exit(2, f'opportunity watch: {type(exc).__name__}; inspect source or state\n')


if __name__ == '__main__':
    raise SystemExit(main())
