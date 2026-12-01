"""Read committed, code-only diagnostics for actively admitted native proof scopes."""

from contextlib import closing
from hashlib import sha256
import json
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
PAGE_SIZE = 64
ALERTS_PER_SCOPE = 2
PAGE = f'''
    SELECT e.seq, CASE WHEN e.kind COLLATE BINARY = ?
                  AND e.detail COLLATE BINARY IN ({','.join('?' for _ in CODES)})
                  AND e.attempt>0 AND t.lane='model' AND a.scope=e.scope
                  THEN CASE WHEN t.phase='running' THEN 0
                            WHEN t.phase='finished' AND typeof(t.ended)='integer' AND t.ended>0
                            THEN e.detail END
             END
    FROM events AS e INDEXED BY timeline
    LEFT JOIN attempts t ON t.id=e.attempt AND t.agent=e.agent
    LEFT JOIN agents a ON a.id=t.agent
    WHERE e.scope=? AND e.seq>? ORDER BY e.seq LIMIT ?
'''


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


def _page(db, registry, router, scope, gap, take, route):
    if route is None or not GAP.fullmatch(gap):
        raise ValueError('unbound native admission')
    database, files = _binding(registry, router, route)
    with _read(database) as worker:
        receipt = _open_receipt(worker, scope, gap, route)
        if receipt is None:
            return None
        binding = json.dumps((router, route, files, take, receipt), separators=(',', ':'))
        cursor = db.execute('SELECT binding,seq,anchor FROM provider_error_cursor WHERE scope=?',
                            (scope,)).fetchone()
        seq = 0
        if cursor is not None:
            previous, seq, anchor = cursor
            if (previous != binding or type(seq) is not int or seq < 0
                    or _anchor(worker, scope, seq) != anchor):
                raise ValueError('worker cursor binding changed')
        events = worker.execute(PAGE, (KIND, *CODES, scope, seq, PAGE_SIZE)).fetchall()
        end, codes = seq, []
        for event_seq, code in events:
            # A diagnostic cannot precede its finish in the producer transaction.
            # If such a row is visible, leave it unconsumed rather than assuming a finish.
            if code == 0:
                break
            if code in CODES:
                if len(codes) >= ALERTS_PER_SCOPE:
                    break  # Leave the next diagnostic for the following scan.
                codes.append(code)
            end = event_seq
        return database, files, receipt, binding, end, _anchor(worker, scope, end), codes


def scan(owner, registry, state, now_ms, safe):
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
    router, routes = _routes(registry, admitted)
    pending, incomplete = {}, False
    with closing(sqlite3.connect(state, timeout=0.05)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        # Never write observer state into a source database, even through an alias.
        if db.execute('''SELECT 1 FROM sqlite_schema WHERE name IN
                         ('intake_control','handoff_registry','scopes') LIMIT 1''').fetchone():
            raise ValueError('alert state is a source database')
        db.execute('''CREATE TABLE IF NOT EXISTS provider_error_cursor (
            scope TEXT PRIMARY KEY, binding TEXT NOT NULL, seq INTEGER NOT NULL CHECK (seq>=0),
            anchor TEXT NOT NULL
        )''')
        for scope, (gap, take) in admitted.items():
            try:
                page = _page(db, registry, router, scope, gap, take, routes[scope])
                if page is not None:
                    pending[scope] = page
            except (OSError, sqlite3.Error, ValueError, TypeError):
                incomplete = True
        alerts = []
        for scope, (database, files, receipt, binding, seq, anchor, codes) in pending.items():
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
            db.execute('''INSERT INTO provider_error_cursor VALUES (?,?,?,?)
                ON CONFLICT(scope) DO UPDATE SET seq=excluded.seq,anchor=excluded.anchor
                WHERE binding=excluded.binding AND seq<excluded.seq''', (scope, binding, seq, anchor))
            alerts.extend(codes)
        finalized_at = now_ms + int((time.monotonic() - started) * 1000)
        if (_leases(owner, finalized_at) != rows or _routes(registry, admitted) != (router, routes)
                or (_identity(owner), _identity(registry)) != original):
            raise ValueError('native binding changed during read')
        if not safe():
            db.rollback()
            return [], False
        # Commit before handing off to stdout. A crash or broken pipe after this point
        # may lose an alert; it must not cause that diagnostic to be emitted again.
    return alerts, incomplete
