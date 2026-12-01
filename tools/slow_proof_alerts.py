"""Report-only slow phases for the existing native watcher."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import stat

GAP = re.compile(r'L-[A-Za-z0-9-]+')
DIGEST = re.compile(r'[0-9a-f]{64}')
START_MS = 60_000
VERIFY_QUEUE_MS = 60_000
VERIFY_CLAIM_MS = 480_000
CLOSEOUT_MS = 60_000
KEEP_MS = 86_400_000


@contextmanager
def _read(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.05)) as db:
        db.execute('BEGIN')
        yield db


def _identity(path):
    item = path.lstat()
    if not stat.S_ISREG(item.st_mode):
        raise ValueError('expected regular state file')
    return item.st_dev, item.st_ino


def _leases(path, now):
    with _read(path) as db:
        control, = db.execute('SELECT stopped FROM intake_control WHERE singleton=1 AND version=1')
        if control[0]:
            return []
        return db.execute('''
            SELECT l.lease,l.gap,l.take_attempt,t.received,l.admitted,l.expires_at,l.release_reason,
                   p.phase,p.digest,p.pin,p.pr_number,r.id,r.sent
            FROM intake_leases l JOIN intake_attempts t ON t.id=l.take_attempt
            LEFT JOIN intake_publication p ON p.lease=l.lease
            LEFT JOIN intake_attempts r ON r.lease=l.lease AND r.kind='release' AND r.outcome IS NULL
            WHERE l.closed=0 AND l.terminal=0 AND l.halted=0 AND l.expires_at>?
              AND t.kind='take' AND t.reply_status=200 AND json_extract(t.outcome,'$[0]')='taken'
              AND json_extract(t.outcome,'$[1]')=l.lease AND json_extract(t.outcome,'$[2]')=l.gap
            ORDER BY l.take_attempt LIMIT 6
        ''', (now,)).fetchall()


def _routes(path, scopes):
    with _read(path) as db:
        if db.execute('PRAGMA application_id').fetchone() != (0x504E5048,) or db.execute(
                'PRAGMA user_version').fetchone() != (1,):
            raise ValueError('unrecognized handoff schema')
        router, = db.execute('SELECT identity FROM handoff_registry WHERE singleton=1').fetchone()
        marker = path.parent / 'handoff-owner'
        _identity(marker)
        with marker.open('rb') as stream:
            identity = stream.read(33)
        if not re.fullmatch(rb'[0-9a-f]{32}', identity) or identity.decode('ascii') != router:
            raise ValueError('handoff registry marker mismatch')
        rows = {}
        for scope in scopes:
            rows[scope] = db.execute('''
                SELECT g.generation,g.state,g.identity,h.admission_sha256
                FROM handoff_grants h JOIN handoff_generations g USING(generation)
                WHERE h.grant=?
            ''', (scope,)).fetchone()
        return router, rows


def _binding(registry, router, route):
    generation, directory, identity, _ = route
    directory = Path(directory)
    if not directory.is_absolute() or directory.resolve() != directory:
        raise ValueError('noncanonical generation state')
    marker, database = directory / 'managed-generation', directory / 'runtime.sqlite3'
    original = _identity(marker), _identity(database)
    with marker.open('rb') as stream:
        raw = stream.read(4097)
    if len(raw) > 4096 or json.loads(raw) != dict(version='managed-v1', generation=generation,
                                                  identity=identity, router=str(registry.parent),
                                                  router_identity=router):
        raise ValueError('generation marker mismatch')
    return database, original


def _receipt(db, scope, gap, fingerprint):
    receipt = db.execute('''
        SELECT s.phase,r.fingerprint,r.response,a.id,a.phase,a.lane,b.pin
        FROM scopes s JOIN admission_receipts r ON r.grant_id=s.id
        JOIN agents a ON a.scope=s.id AND a.role='lead' AND a.parent=0
        JOIN scope_inputs b ON b.scope=s.id
        WHERE s.id=? AND s.kind='grant' AND s.module=?
    ''', (scope, 'PEqualNP.Outside.' + gap.replace('-', '_'))).fetchall()
    if not receipt:
        if db.execute('SELECT 1 FROM scopes WHERE id=?', (scope,)).fetchone():
            raise ValueError('incomplete admission receipt')
        return None
    (scope_phase, receipt_fp, response, lead, phase, lane, pin), = receipt
    if receipt_fp != fingerprint or json.loads(response) != {'ok': True, 'data': lead}:
        raise ValueError('admission receipt mismatch')
    return scope_phase, lead, phase, lane, pin


def _runtime(registry, router, route, scope, gap):
    database, original = _binding(registry, router, route)
    with _read(database) as db:
        receipt = _receipt(db, scope, gap, route[3])
        if receipt is None:
            return original, None
        scope_phase, lead, phase, lane, pin = receipt
        if scope_phase != 'open':
            return original, ('resolved', pin, None, None, None)
        claim = db.execute('''
            SELECT t.id FROM attempts t JOIN events e ON e.attempt=t.id
            WHERE t.agent=? AND t.lane='model' AND e.scope=? AND e.agent=t.agent
              AND e.kind='started' AND e.detail='model' AND e.at=t.started ORDER BY t.id LIMIT 1
        ''', (lead, scope)).fetchone()
        finished = db.execute('''
            SELECT f.at,t.id FROM events e JOIN events f ON f.seq=e.seq+1
            JOIN attempts t ON t.id=f.attempt AND t.agent=e.agent AND t.lane='control'
            WHERE e.scope=? AND e.agent=? AND e.kind='agent_done' AND e.detail='lead'
              AND f.scope=e.scope AND f.agent=e.agent AND f.kind='finished' AND f.detail='done'
              AND t.phase='finished' AND t.ended IS NOT NULL ORDER BY e.seq DESC LIMIT 1
        ''', (scope, lead)).fetchone() if phase == 'done' else None
        candidate = _candidate(db, scope, lead, phase, lane)
    return original, (scope_phase, pin, claim, finished, candidate)


def _candidate(db, scope, lead, phase, lane):
    rows = db.execute('''
        SELECT digest,attempt,state FROM candidates WHERE scope=? AND state IN ('queued','kernel_checked')
        ORDER BY state DESC,attempt DESC,digest LIMIT 2
    ''', (scope,)).fetchall()
    if not rows:
        return None
    digest, freeze, state = rows[0]
    if not DIGEST.fullmatch(digest) or state == 'queued' and len(rows) > 1 and rows[1][2] == 'queued':
        raise ValueError('ambiguous frozen candidate')
    frozen = db.execute('''
        SELECT e.at,e.seq FROM attempts t JOIN events f ON f.attempt=t.id
        JOIN events e ON e.seq=f.seq-1 AND e.agent=f.agent AND e.scope=f.scope
        WHERE t.id=? AND t.agent=? AND t.lane='freeze' AND t.phase='finished' AND t.ended IS NOT NULL
          AND f.scope=? AND f.agent=t.agent AND f.kind='finished' AND f.detail='candidate frozen'
          AND e.kind='candidate_frozen' AND e.detail=? AND e.attempt IN (0,t.id)
    ''', (freeze, lead, scope, digest)).fetchall()
    ((at, seq),) = frozen
    if state == 'kernel_checked':
        checked = db.execute('''
            SELECT f.at,t.id FROM events v JOIN events m ON m.seq=v.seq+1
            JOIN events f ON f.seq=m.seq+1 JOIN attempts t ON t.id=f.attempt
            WHERE v.scope=? AND v.agent=? AND v.seq>? AND v.kind='candidate_kernel_checked' AND v.detail=?
              AND m.scope=v.scope AND m.agent=v.agent AND m.kind='message' AND m.detail='from 0'
              AND f.scope=v.scope AND f.agent=v.agent AND f.kind='finished' AND f.detail='kernel_checked'
              AND t.agent=v.agent AND t.id>? AND t.lane='verify' AND t.phase='finished' AND t.ended IS NOT NULL
              AND v.attempt IN (0,t.id)
        ''', (scope, lead, seq, digest, freeze)).fetchall()
        ((at, attempt),) = checked
        return state, digest, attempt, at
    if lane != 'verify' or phase not in ('ready', 'running'):
        raise ValueError('queued bytes have no eligible verify lane')
    running = db.execute('''
        SELECT e.at,t.id FROM attempts t JOIN events e ON e.attempt=t.id
        WHERE t.agent=? AND t.id>? AND t.lane='verify' AND t.phase='running'
          AND e.scope=? AND e.agent=t.agent AND e.seq>? AND e.kind='started' AND e.detail='verify'
          AND e.at=t.started
    ''', (lead, freeze, scope, seq)).fetchall()
    if phase == 'ready' and not running:
        return 'verify queued', digest, freeze, at
    ((at, attempt),) = running
    if phase != 'running':
        raise ValueError('verify start disagrees with agent')
    return 'verify claimed', digest, attempt, at


def _episode(row, runtime, now):
    _, gap, _, received, admitted, _, release, pub, digest, pin, number, release_id, sent = row
    if not GAP.fullmatch(gap) or not 0 <= received <= now:
        raise ValueError('invalid grant observation')
    if runtime is None and admitted:
        raise ValueError('recorded admission has no exact worker receipt')
    scope_phase, worker_pin, claim, finished, candidate = runtime or ('open', None, None, None, None)
    if scope_phase != 'open':
        return None
    checked = candidate is not None and candidate[0] == 'kernel_checked'
    if pub and (candidate is None or not checked or (digest, pin) != (candidate[1], worker_pin)):
        raise ValueError('publication and worker candidate disagree')
    if release_id is not None:
        label = 'local release outcome unknown'
        return (label, release_id), label, sent, CLOSEOUT_MS
    if release:
        label = 'local release queued'
        return (label, release), label, None, CLOSEOUT_MS
    if pub == 'confirmed' and type(number) is int and number > 0:
        label = 'PR confirmed; local release not yet recorded'
        return (label, digest), label, None, CLOSEOUT_MS
    if pub in ('push', 'fork', 'pull'):
        label = f'local publication awaiting confirmation ({pub})'
        return (label, digest), label, None, CLOSEOUT_MS
    if pub is not None:
        raise ValueError('invalid publication phase')
    if finished:
        at, attempt = finished
        label = 'lead finished; local release not yet recorded'
        return (label, attempt), label, at, CLOSEOUT_MS
    if candidate:
        state, digest, attempt, at = candidate
        if state == 'kernel_checked':
            label = 'kernel checked; local publication not yet reserved'
        else:
            label = state if state == 'verify queued' else 'verify claimed; build vs kernel unknown'
        budget = VERIFY_CLAIM_MS if state == 'verify claimed' else VERIFY_QUEUE_MS if state == 'verify queued' else CLOSEOUT_MS
        return (state, digest, attempt), label, at, budget
    if not claim:
        label = 'no durable root model claim'
        return (label,), label, received, START_MS
    return None


def observations(owner, registry, now):
    original = _identity(owner), _identity(registry)
    rows = _leases(owner, now)
    if len(rows) > 5:
        raise ValueError('unexpected held capacity')
    scopes = ['lease-' + sha256(row[0].encode()).hexdigest() for row in rows]
    router, routes = _routes(registry, scopes)
    entries, workers = [], {}
    incomplete = False
    for scope, row in zip(scopes, rows):
        route, runtime = routes[scope], None
        try:
            if route is not None:
                ids, runtime = _runtime(registry, router, route, scope, row[1])
                workers[Path(route[1])] = ids
            episode = _episode(row, runtime, now)
            if episode:
                key, label, at, threshold = episode
                if at is not None and not 0 <= at <= now:
                    raise ValueError('invalid phase timestamp')
                generation = route[2] if route and key != ('no durable root model claim',) else None
                identity = json.dumps((scope, row[2], generation, key))
                entries.append((identity, f'{row[1]}: {label}', at, threshold))
        except (OSError, sqlite3.Error, ValueError, TypeError):
            incomplete = True
    if (_leases(owner, now) != rows or _routes(registry, scopes) != (router, routes)
            or (_identity(owner), _identity(registry)) != original
            or any((_identity(p / 'managed-generation'), _identity(p / 'runtime.sqlite3')) != ids
                   for p, ids in workers.items())):
        raise ValueError('live binding changed during read')
    return entries, incomplete


def _remember(state, entries, now):
    if not entries:
        return
    with closing(sqlite3.connect(state, timeout=0.05)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS episodes (
            identity TEXT PRIMARY KEY, first_seen INTEGER NOT NULL, emitted INTEGER NOT NULL DEFAULT 0,
            last_seen INTEGER NOT NULL)''')
        for key, label, stamp, threshold in entries:
            first, emitted = db.execute('''
                INSERT INTO episodes VALUES (?,?,0,?)
                ON CONFLICT(identity) DO UPDATE SET last_seen=excluded.last_seen RETURNING first_seen,emitted
            ''', (key, now, now)).fetchone()
            elapsed = now - (first if stamp is None else stamp)
            if not emitted and elapsed >= threshold:
                db.execute('UPDATE episodes SET emitted=1 WHERE identity=?', (key,))
                yield f'{label} ({elapsed // 1000}s {"since first observed" if stamp is None else "elapsed"}); advisory only'
        db.execute('DELETE FROM episodes WHERE last_seen<?', (now - KEEP_MS,))


def scan(owner, registry, state, now, safe):
    if not safe():
        return [], False
    entries, incomplete = observations(owner, registry, now)
    # STOP or stale trusted feed can arrive while reading the three journals.
    if not safe():
        return [], False
    return list(_remember(state, entries, now)), incomplete
