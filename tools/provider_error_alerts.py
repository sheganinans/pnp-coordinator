"""Read committed, code-only diagnostics for actively admitted native proof scopes."""

from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3
import time

from slow_proof_alerts import GAP, _binding, _identity, _leases, _read, _receipt, _routes

KIND = 'native_provider_diagnostic_v1'
# proof_runtime/store.gleam at 0a5cbd6f4e6a4cbc6f11bac764702b9fc7c9f58d (ABI15).
CODES = (
    'broker_credential_preflight', 'broker_credential_refresh', 'provider_preflight',
    'http_status', 'http_protocol', 'transport', 'timeout', 'quota', 'idle_timeout',
    'total_timeout', 'response_verification', 'stream_verification', 'stream_incomplete',
    'stream_identity_mismatch', 'post_terminal_output', 'unclassified_provider_failure',
    'malformed_action', 'action_structure_rejected', 'action_role_rejected',
    'action_schema_rejected', 'action_schema_unsupported',
    'action_policy_rejected', 'action_rejected', 'model_worker_unavailable', 'model_worker_exited',
)
TOOL_KIND = 'native_tool_diagnostic_v1'
TOOL_CODES = ('deadline', 'output_limit', 'runtime_refused')
CHECKER_CODE = 'checker_infrastructure_fault'
PAGE_SIZE = 64
ALERTS_PER_SCOPE = 2
PENDING_PAGE = 24
TOOL_ID = re.compile(r'[a-f0-9]{64}\Z')


def _page_query(codes, lane_predicate, end_predicate='', checker_branch=''):
    return f'''
    SELECT e.seq, CASE {checker_branch} WHEN e.kind COLLATE BINARY = ?
                  AND e.detail COLLATE BINARY IN ({','.join('?' for _ in codes)})
                  AND e.attempt>0 AND {lane_predicate} AND a.scope=e.scope
                  THEN CASE WHEN t.phase='running' THEN 0
                            WHEN t.phase='finished' AND typeof(t.ended)='integer' AND t.ended>0
                                 {end_predicate}
                            THEN e.detail END
             END
    FROM events AS e INDEXED BY timeline
    LEFT JOIN attempts t ON t.id=e.attempt AND t.agent=e.agent
    LEFT JOIN agents a ON a.id=t.agent
    WHERE e.scope=? AND e.seq>? ORDER BY e.seq LIMIT ?
'''


PAGE = _page_query(CODES, "t.lane='model'")
TOOL_PAGE = _page_query(
    TOOL_CODES, "t.lane COLLATE BINARY IN ('cheap','diagnostic','solver','build')",
    "AND typeof(e.at)='integer' AND e.at=t.ended",
    # complete_observed writes the Verify verdict on the attempt-keyed finish.
    # Its event time is sampled separately from the attempt end time.
    f"""WHEN e.kind COLLATE BINARY='finished' AND e.detail COLLATE BINARY='infrastructure_fault'
             AND e.attempt>0 AND a.scope=e.scope AND t.lane COLLATE BINARY='verify'
             AND t.phase COLLATE BINARY='finished' AND typeof(t.ended)='integer' AND t.ended>0
        THEN '{CHECKER_CODE}'""")


def _open_receipt(db, scope, gap, route):
    # This producer does not set a runtime schema version; the registry has its own v1 check.
    if db.execute('PRAGMA user_version').fetchone() != (0,):
        raise ValueError('unrecognized worker schema')
    receipt = _receipt(db, scope, gap, route[3])
    if receipt is None:
        raise ValueError('missing worker receipt')
    phase, lead, _, _, pin = receipt
    return (lead, pin) if phase == 'open' else None


def _anchor(worker, scope, seq):
    if seq == 0:
        return ''
    row = worker.execute('SELECT agent,at,attempt FROM events WHERE seq=? AND scope=?',
                         (seq, scope)).fetchone()
    if row is None or any(type(value) is not int for value in row):
        raise ValueError('missing or invalid worker cursor anchor')
    return sha256(json.dumps((seq, *row)).encode()).hexdigest()


def _page(db, registry, router, scope, gap, take, route, tools):
    if route is None or not GAP.fullmatch(gap):
        raise ValueError('unbound native admission')
    database, files = _binding(registry, router, route)
    with _read(database) as worker:
        receipt = _open_receipt(worker, scope, gap, route)
        if receipt is None:
            return None
        binding = json.dumps((router, route, files, take, receipt), separators=(',', ':'))
        if tools:
            cursor = db.execute('SELECT binding,seq,anchor,seen FROM tool_diagnostic_cursor WHERE scope=?',
                                (scope,)).fetchone()
            query, kind, allowed = TOOL_PAGE, TOOL_KIND, TOOL_CODES
        else:
            cursor = db.execute('SELECT binding,seq,anchor,0 FROM provider_error_cursor WHERE scope=?',
                                (scope,)).fetchone()
            query, kind, allowed = PAGE, KIND, CODES
        seq, seen = 0, 0
        if cursor is not None:
            previous, seq, anchor, seen = cursor
            if (previous != binding or type(seq) is not int or seq < 0
                    or type(seen) is not int or not 0 <= seen < (1 << len(TOOL_CODES))
                    or _anchor(worker, scope, seq) != anchor):
                raise ValueError('worker cursor binding changed')
        events = worker.execute(query, (kind, *allowed, scope, seq, PAGE_SIZE)).fetchall()
        end, codes = seq, []
        for event_seq, code in events:
            # A diagnostic cannot precede its finish in the producer transaction.
            # If such a row is visible, leave it unconsumed rather than assuming a finish.
            if code == 0:
                break
            if code in allowed or (tools and code == CHECKER_CODE):
                bit = (1 << TOOL_CODES.index(code)) if tools and code in TOOL_CODES else 0
                if not (seen & bit):
                    if len(codes) >= ALERTS_PER_SCOPE:
                        break  # Leave the next diagnostic for the following scan.
                    codes.append((event_seq, code))
                    seen |= bit
            end = event_seq
        return database, files, receipt, binding, end, _anchor(worker, scope, end), codes, seen


def scan(owner, registry, state, now_ms, safe):
    return _scan(owner, registry, state, now_ms, safe, tools=False)


def scan_tools(owner, registry, state, now_ms, safe):
    return _scan(owner, registry, state, now_ms, safe, tools=True)

def pending_tools(state):
    """Return one ordered redacted page without advancing or acknowledging it."""
    with _read(state) as db:
        if not _tool_outbox(db):
            return []
        rows = db.execute(
            'SELECT id, code FROM tool_diagnostic_pending ORDER BY rowid LIMIT ?', (PENDING_PAGE,),
        ).fetchall()
        if any(not TOOL_ID.fullmatch(event_id) or code not in (*TOOL_CODES, CHECKER_CODE)
               for event_id, code in rows):
            raise ValueError('invalid pending tool diagnostic')
        return [{'id': event_id, 'code': code} for event_id, code in rows]


def ack_tools(state, ids):
    """Forget only exact handled IDs; retries never affect another event."""
    if (not 0 < len(ids) <= PENDING_PAGE or len(set(ids)) != len(ids)
            or any(not TOOL_ID.fullmatch(event_id) for event_id in ids)):
        raise ValueError('invalid tool diagnostic acknowledgment batch')
    with closing(sqlite3.connect(state.resolve().as_uri() + '?mode=rw', uri=True, timeout=0.05)) as db, db:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN IMMEDIATE')
        if not _tool_outbox(db):
            raise ValueError('missing tool diagnostic outbox')
        placeholders = ','.join('?' for _ in ids)
        return db.execute(f'DELETE FROM tool_diagnostic_pending WHERE id IN ({placeholders})', ids).rowcount


def _tool_outbox(db):
    tables = {name for name, in db.execute('''SELECT name FROM sqlite_schema WHERE type='table' AND name IN
        ('tool_diagnostic_pending','intake_control','handoff_registry','scopes')''')}
    if tables - {'tool_diagnostic_pending'}:
        raise ValueError('alert state is a source database')
    return 'tool_diagnostic_pending' in tables


def _tool_event_id(scope, binding, seq, code):
    return sha256(json.dumps(('native_tool_alert_v1', scope, binding, seq, code),
                             separators=(',', ':')).encode()).hexdigest()



def _scan(owner, registry, state, now_ms, safe, *, tools):
    if not safe():
        return [], False
    started = time.monotonic()
    original = _identity(owner), _identity(registry)
    rows = _leases(owner, now_ms)
    if len(rows) > 5:
        raise ValueError('unexpected held capacity')
    admitted = {'lease-' + sha256(row[0].encode()).hexdigest(): (row[1], row[2])
                for row in rows if row[4] == 1}
    if not admitted:
        return [], False
    # An expired grant can still receive an exact renewal. Retain its cursor
    # until the grant is terminal/halted/closed rather than allowing replay.
    held_rows = _leases(owner, 0) if tools else rows
    if len(held_rows) > 5:
        raise ValueError('unexpected held capacity')
    router, routes = _routes(registry, admitted)
    pending, incomplete = {}, False
    with closing(sqlite3.connect(state, timeout=0.05)) as db, db:
        if tools:
            db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN IMMEDIATE')
        # Never write observer state into a source database, even through an alias.
        _tool_outbox(db)
        if tools:
            db.execute('''CREATE TABLE IF NOT EXISTS tool_diagnostic_cursor (
                scope TEXT PRIMARY KEY, binding TEXT NOT NULL, seq INTEGER NOT NULL CHECK (seq>=0),
                anchor TEXT NOT NULL, seen INTEGER NOT NULL CHECK (seen BETWEEN 0 AND 7)
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS tool_diagnostic_pending (
                id TEXT NOT NULL UNIQUE, code TEXT NOT NULL
            )''')
            # A scope is the hash of a particular grant. Retain dedup for all held
            # grants (even if not admitted), with at most five rows and three bits
            # per row. A terminated grant is no longer eligible for observation.
            held = ['lease-' + sha256(row[0].encode()).hexdigest() for row in held_rows]
            db.execute(f"DELETE FROM tool_diagnostic_cursor WHERE scope NOT IN ({','.join('?' for _ in held)})",
                       held)
        else:
            db.execute('''CREATE TABLE IF NOT EXISTS provider_error_cursor (
                scope TEXT PRIMARY KEY, binding TEXT NOT NULL, seq INTEGER NOT NULL CHECK (seq>=0),
                anchor TEXT NOT NULL
            )''')
        for scope, (gap, take) in admitted.items():
            try:
                page = _page(db, registry, router, scope, gap, take, routes[scope], tools)
                if page is not None:
                    pending[scope] = page
            except (OSError, sqlite3.Error, ValueError, TypeError):
                incomplete = True
        alerts = []
        for scope, (database, files, receipt, binding, seq, anchor, codes, seen) in pending.items():
            gap, _ = admitted[scope]
            route = routes[scope]
            try:
                if _binding(registry, router, route) != (database, files):
                    raise ValueError('worker binding changed during read')
                with _read(database) as worker:
                    if _open_receipt(worker, scope, gap, route) != receipt:
                        raise ValueError('admission changed during read')
                    if _anchor(worker, scope, seq) != anchor:
                        raise ValueError('worker cursor changed during read')
            except (OSError, sqlite3.Error, ValueError, TypeError):
                incomplete = True
                continue
            if tools:
                db.execute('''INSERT INTO tool_diagnostic_cursor VALUES (?,?,?,?,?)
                    ON CONFLICT(scope) DO UPDATE SET seq=excluded.seq,anchor=excluded.anchor,seen=excluded.seen
                    WHERE binding=excluded.binding AND seq<excluded.seq''', (scope, binding, seq, anchor, seen))
                db.executemany('INSERT INTO tool_diagnostic_pending VALUES (?,?)', (
                    (_tool_event_id(scope, binding, event_seq, code), code)
                    for event_seq, code in codes
                ))
            else:
                db.execute('''INSERT INTO provider_error_cursor VALUES (?,?,?,?)
                    ON CONFLICT(scope) DO UPDATE SET seq=excluded.seq,anchor=excluded.anchor
                    WHERE binding=excluded.binding AND seq<excluded.seq''', (scope, binding, seq, anchor))
            alerts.extend(code for _, code in codes)
        finalized_at = now_ms + int((time.monotonic() - started) * 1000)
        if (_leases(owner, finalized_at) != rows or _routes(registry, admitted) != (router, routes)
                or (tools and _leases(owner, 0) != held_rows)
                or (_identity(owner), _identity(registry)) != original):
            raise ValueError('native binding changed during read')
        if not safe():
            db.rollback()
            return [], False
        # Keep the coalescing cursor and pending records in one commit. Stdout
        # is advisory; only a receiver's exact acknowledgment drains pending.
    return alerts, incomplete
