"""Retained checked artifacts in the desk ledger; only the scheduler installs intents."""
from datetime import datetime
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import time

import desk
import lifecycle_publish as publish
import named_intent

NotAdmissible = named_intent.NotAdmissible
GATE_NAME = 'eligible.lock'
_BARE_EMPTY_RETRY_SECONDS = 30 * 60


def _active(work):
    """The producer holds this lock only while it has current trusted inputs."""
    path = work / named_intent.STATE_DIRECTORY / GATE_NAME
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        pass
    return False

_SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS checked_pool_artifact (
        key TEXT PRIMARY KEY, gap TEXT NOT NULL, statement_sha256 TEXT NOT NULL,
        source_sha256 TEXT NOT NULL, stage TEXT NOT NULL UNIQUE, stage_sha256 TEXT NOT NULL,
        base TEXT NOT NULL, verifier TEXT NOT NULL, ready_at REAL NOT NULL,
        offered_at REAL NOT NULL, origin TEXT NOT NULL REFERENCES lease(id), retired TEXT,
        UNIQUE(gap, statement_sha256, source_sha256)) WITHOUT ROWID''',
    '''CREATE TABLE IF NOT EXISTS checked_pool_attempt (
        artifact TEXT NOT NULL REFERENCES checked_pool_artifact(key), ordinal INTEGER NOT NULL,
        intent TEXT UNIQUE REFERENCES opportunity_intent(id), manual_request TEXT UNIQUE REFERENCES request(id),
        state TEXT NOT NULL, observed_at REAL, retry_at REAL,
        PRIMARY KEY(artifact, ordinal)) WITHOUT ROWID''',
    '''CREATE INDEX IF NOT EXISTS checked_pool_active_attempt ON checked_pool_attempt(state)
        WHERE state IN ('queued','pending','ambiguous')''',
    '''CREATE TABLE IF NOT EXISTS checked_pool_board (
        gap TEXT PRIMARY KEY, offerable INTEGER NOT NULL, observed_at REAL NOT NULL,
        available_after REAL) WITHOUT ROWID''',
    '''CREATE TABLE IF NOT EXISTS checked_pool_snapshot (
        id INTEGER PRIMARY KEY CHECK(id=1), observed_at REAL NOT NULL)''',
)
_ASSIGNMENT = ('id', 'file', 'module', 'statement', 'imports')
_RELEASES = set(desk.REASONS) - {'submitted', 'reduced'}


class _Rejected(NotAdmissible):
    """A stable, redacted artifact rejection suitable for persistence."""


class _Unavailable(NotAdmissible):
    """No trusted local pin can be established for this turn."""


def _tables(db):
    db.execute(named_intent.SCHEMA)
    for sql in _SCHEMA:
        db.execute(sql)


def _identity(pattern, text):
    return isinstance(text, str) and pattern.fullmatch(text) is not None


def _ordinary(posted):
    return (isinstance(posted, dict) and posted.get('kind', 'check') == 'check'
            and not posted.get('shard_spec') and 'search_assignment' not in posted)


def _verify(work, gap, statement, stage, digest):
    # The desk's check does not build or fetch: it verifies the saved build and
    # original bytes against the local accepted ref. Also check the verifier pin.
    accepted = desk.upstream.accepted(work)
    if accepted is None or accepted.stopped:
        raise _Unavailable('trusted-pin-unavailable')
    repo = desk.upstream._base(work)
    if repo is None:
        raise _Unavailable('trusted-pin-unavailable')
    try:
        if desk.upstream._git(repo, 'ls-tree', '-z', '--full-tree', accepted.sha, '--', desk._proof_path(gap)):
            raise _Rejected('accepted')
    except (OSError, subprocess.SubprocessError):
        raise _Unavailable('trusted-pin-unavailable') from None
    try:
        stage = publish._stage(work, stage.absolute())
        record = stage / 'publisher-ready.json'
        raw = desk._private_bytes(record)
        _, metadata, source = desk._checked_intake_stage(work, gap, stage, include_source=True)
        ready = json.loads(raw)['ready']
        if (raw != desk._private_bytes(record) or not _ordinary(metadata)
                or sha256(metadata['statement'].encode()).hexdigest() != statement
                or sha256(source).hexdigest() != digest):
            raise _Rejected('stage-changed')
        checked_at = datetime.fromisoformat(ready['ready_at']).timestamp()
        desk.upstream._git(repo, 'merge-base', '--is-ancestor', ready['verifier'], accepted.sha)
    except desk.DeskError as exc:
        if isinstance(exc.__cause__, subprocess.TimeoutExpired) or desk.upstream.accepted(work) != accepted:
            raise _Unavailable('trusted-pin-unavailable') from None
        raise _Rejected('stage-changed') from None
    except subprocess.TimeoutExpired:
        raise _Unavailable('trusted-pin-unavailable') from None
    except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError,
            RecursionError, subprocess.SubprocessError, publish.PublishError):
        raise _Rejected('stage-changed') from None
    return metadata, (str(stage), sha256(raw).hexdigest(), ready['base'], ready['verifier'], checked_at)


def _latest_origin(db, gap, metadata):
    """Bind a private ledger identity, without copying or exposing its receipt."""
    row = db.execute('SELECT id,receipt,closed FROM lease WHERE gap=? ORDER BY rowid DESC LIMIT 1', (gap,)).fetchone()
    if row is None or row['closed'] not in _RELEASES:
        raise _Rejected('original-assignment-unavailable')
    original = desk.response_object(row['receipt']) or {}
    posted = original.get('gap')
    if (not isinstance(posted, dict) or not _ordinary(posted)
            or any(original.get(k) is not None for k in ('shard', 'shards'))
            or any(k not in posted or k not in metadata or posted[k] != metadata[k] for k in _ASSIGNMENT)):
        raise _Rejected('original-assignment-mismatch')
    return row['id']


def _publication(db, gap):
    return named_intent._exists(db, 'lead_job') and db.execute('''SELECT 1 FROM lead_job j JOIN lease l ON l.id=j.lease
        WHERE l.gap=? AND (j.commit_sha IS NOT NULL OR j.pr IS NOT NULL)''', (gap,)).fetchone() is not None


def _exact_busy(db, gap, *, except_intent=None):
    return db.execute('''SELECT 1 FROM lease WHERE gap=? AND closed IS NULL
        UNION ALL SELECT 1 FROM request WHERE action='next' AND gap=? AND outcome IS NULL
        UNION ALL SELECT 1 FROM checked_pool_attempt t JOIN checked_pool_artifact a ON a.key=t.artifact
        WHERE a.gap=? AND t.state IN ('queued','pending','ambiguous') AND t.intent IS NOT ?
        LIMIT 1''', (gap, gap, gap, except_intent)).fetchone() is not None


def _legacy(db, key, gap, statement, stage, digest):
    # Old controller keys did not include an attempt ordinal. A manually queued
    # proof of this same stage also cannot establish that the artifact is unused.
    old = sha256(json.dumps([gap, statement, {'kind': 'checked', 'source_sha256': digest}],
                            sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    intent = db.execute('SELECT id FROM opportunity_intent WHERE id IN (?,?) AND gap=? AND statement=? '
                        'AND stage IS NOT NULL LIMIT 1', (old, key, gap, statement)).fetchone()
    manual = db.execute('''SELECT p.request FROM intake_proof_request p JOIN request r ON r.id=p.request
        WHERE r.gap=? AND p.stage=? ORDER BY r.rowid DESC LIMIT 1''', (gap, stage)).fetchone()
    queued = db.execute('SELECT 1 FROM intake_proof_target WHERE gap=? AND stage=?', (gap, stage)).fetchone()
    if intent or manual or queued:
        return (intent[0] if intent else None, manual[0] if manual and not intent else None)
    return None


def _same_offer(db, key, gap, statement, stage, digest):
    prior = db.execute('SELECT key,gap,statement_sha256,stage,source_sha256 FROM checked_pool_artifact '
                       'WHERE key=? OR stage=? OR (gap=? AND statement_sha256=? AND source_sha256=?)',
                       (key, str(stage), gap, statement, digest)).fetchall()
    if prior and (len(prior) != 1 or tuple(prior[0]) != (key, gap, statement, str(stage), digest)):
        raise NotAdmissible('checked artifact identity is immutable')
    return bool(prior)


def offer(work, key, gap, statement, stage, digest, *, now=None):
    """Admit an owner-retained build with exact source and statement SHA-256 identities."""
    now = time.time() if now is None else now
    if not (desk.valid_gap(gap) and _identity(named_intent.GAP, gap) and desk.number(now)
            and all(_identity(named_intent.SHA256, x) for x in (key, statement, digest))):
        raise NotAdmissible('invalid checked artifact identity')
    try:
        stage = Path(stage).absolute()
    except TypeError:
        raise NotAdmissible('invalid checked stage path') from None
    # Repeated discovery is read-only. Only genuinely new artifacts pay the local check.
    with named_intent.reader(work) as db:
        if named_intent._exists(db, 'checked_pool_artifact') and _same_offer(db, key, gap, statement, stage, digest):
            return
    try:
        desk._guard_stop(work)
        metadata, provenance = _verify(work, gap, statement, stage, digest)
    except (desk._UpstreamStopped, _Unavailable):
        raise desk.DeskError('trusted-pin-unavailable') from None
    with desk._local_writer(work) as db:
        _tables(db)
        if _same_offer(db, key, gap, statement, stage, digest):
            return
        if desk._latched_stop(db):
            raise desk.DeskError('trusted-pin-unavailable')
        legacy = _legacy(db, key, gap, statement, provenance[0], digest)
        if _publication(db, gap):
            raise _Rejected('publication-recorded')
        if legacy is None:
            _reconcile(db, now)
            if _exact_busy(db, gap):
                raise _Rejected('exact-attempt-active')
        origin = _latest_origin(db, gap, metadata)
        if legacy is None:
            if db.execute('''SELECT 1 FROM checked_pool_artifact WHERE gap=? AND origin=? AND ready_at>=?''',
                          (gap, origin, provenance[-1])).fetchone():
                raise _Rejected('superseded')
            db.execute("UPDATE checked_pool_artifact SET retired='superseded' WHERE gap=? AND retired IS NULL", (gap,))
        db.execute('INSERT INTO checked_pool_artifact VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                   (key, gap, statement, digest, *provenance, now, origin, 'legacy-attempt' if legacy else None))
        if legacy is not None:
            db.execute("INSERT INTO checked_pool_attempt VALUES (?,0,?,?,'legacy',NULL,NULL)", (key, *legacy))


def observe(work, offerable, observed_at):
    """Record a complete board snapshot; missing entries are not negative observations."""
    if not desk.number(observed_at) or not isinstance(offerable, dict) or any(
            not desk.valid_gap(gap) or type(value) is not bool for gap, value in offerable.items()):
        raise ValueError('invalid checked pool board observation')
    with desk._local_writer(work) as db:
        _tables(db)
        if not db.execute('''INSERT INTO checked_pool_snapshot VALUES(1,?) ON CONFLICT(id) DO UPDATE
            SET observed_at=excluded.observed_at WHERE excluded.observed_at>checked_pool_snapshot.observed_at''',
                          (observed_at,)).rowcount:
            return
        db.executemany('''INSERT INTO checked_pool_board VALUES (?,?,?,NULL) ON CONFLICT(gap) DO UPDATE SET
            available_after=CASE WHEN excluded.offerable=0 THEN NULL WHEN checked_pool_board.offerable=0
                THEN checked_pool_board.observed_at ELSE checked_pool_board.available_after END,
            offerable=excluded.offerable, observed_at=excluded.observed_at''',
                       ((gap, value, observed_at) for gap, value in offerable.items()))


def _empty(row, now):
    """Only the desk's durable, correlated 2xx empty establishes a retry clock."""
    if row is None or row['outcome'] != 'empty':
        return None
    status, when = row['status'], row['received']
    if row['evidence'] is not None:
        data = desk.response_object(row['evidence'])
        if (not data or data.get('outcome') != 'reply' or data.get('request') != row['id']
                or data.get('action') != 'next' or 'gap' not in data or data['gap'] != row['gap']
                or 'lease' not in data or data['lease'] is not None or data.get('handle') != desk.HANDLE):
            return None
        status, when, body = data.get('status'), data.get('observed_at'), data.get('body')
    else:
        body = desk.response_object(row['body'])
    if (type(status) is not int or not 200 <= status < 300 or not isinstance(when, (int, float))
            or not desk.number(when)
            or not row['sent'] <= when <= now or not isinstance(body, dict) or 'gap' not in body
            or body['gap'] is not None or body.get('lease') is not None):
        return None
    return when, body


def _request(db, request):
    return db.execute('''SELECT r.*,m.mode,p.stage AS proof_stage FROM request r
        LEFT JOIN request_intake m ON m.request=r.id LEFT JOIN intake_proof_request p ON p.request=r.id
        WHERE r.id=?''', (request,)).fetchone()


def _intent_exact(artifact, intent):
    return intent is not None and (intent['gap'], intent['stage'], intent['statement']) == (
        artifact['gap'], artifact['stage'], artifact['statement_sha256'])


def _attempt_state(db, artifact, attempt, now):
    state, observed_at, retry_at = (attempt[k] for k in ('state', 'observed_at', 'retry_at'))
    if state not in ('queued', 'pending', 'ambiguous'):
        return state, observed_at, retry_at
    intent = db.execute('SELECT * FROM opportunity_intent WHERE id=?', (attempt['intent'],)).fetchone()
    if not _intent_exact(artifact, intent):
        return 'ambiguous', None, None
    if intent['request'] is None:
        if intent['state'] in ('cancelled', 'superseded') and intent['granted_lease'] is None:
            return intent['state'], None, None
        target = db.execute('SELECT gap,stage FROM intake_proof_target WHERE id=1').fetchone()
        if (intent['state'] == 'queued' and intent['granted_lease'] is None and target is not None
                and tuple(target) == (artifact['gap'], artifact['stage'])):
            return 'queued', None, None
        return 'ambiguous', None, None
    req = _request(db, intent['request'])
    if (intent['state'] != 'requested' or req is None or req['action'] != 'next' or req['mode'] != 'named'
            or (req['gap'], req['proof_stage']) != (artifact['gap'], artifact['stage'])):
        return 'ambiguous', None, None
    if intent['granted_lease'] is not None:
        lease = db.execute('SELECT gap FROM lease WHERE id=?', (intent['granted_lease'],)).fetchone()
        if lease is not None and lease['gap'] == artifact['gap'] and req['outcome'] == 'grant ' + artifact['gap']:
            return 'granted', None, None
        return 'ambiguous', None, None
    if req['outcome'] is None:
        return 'pending', None, None
    if req['outcome'] in ('inactive', 'not_applied', 'empty_holding', 'rate_limited', 'already_held'):
        return 'settled', None, None
    reply = _empty(req, now)
    if reply is None:
        return 'ambiguous', None, None
    when, body = reply
    wait = body.get('retry_after_s')
    if type(wait) is int and 1 <= wait <= 3600:
        return 'wait', when, when + wait
    if 'retry_after_s' not in body:
        return 'parked', when, when + _BARE_EMPTY_RETRY_SECONDS
    # A malformed wait is not a bare empty; keep it transition-only.
    return 'parked', when, None


def _reconcile(db, now):
    for attempt in db.execute("SELECT * FROM checked_pool_attempt WHERE state IN ('queued','pending','ambiguous')").fetchall():
        a = db.execute('SELECT * FROM checked_pool_artifact WHERE key=?', (attempt['artifact'],)).fetchone()
        update = _attempt_state(db, a, attempt, now)
        if update != (attempt['state'], attempt['observed_at'], attempt['retry_at']):
            db.execute('UPDATE checked_pool_attempt SET state=?,observed_at=?,retry_at=? WHERE artifact=? AND ordinal=?',
                       (*update, a['key'], attempt['ordinal']))
        if update[0] in ('granted', 'cancelled', 'superseded', 'settled'):
            _retire(db, a, update[0])


def _retire(db, artifact, reason):
    db.execute('UPDATE checked_pool_artifact SET retired=? WHERE key=? AND retired IS NULL', (reason, artifact['key']))


def contains_open(db, gap):
    """An open checked artifact takes precedence over unchecked exact suggestions."""
    return named_intent._exists(db, 'checked_pool_artifact') and db.execute(
        'SELECT 1 FROM checked_pool_artifact WHERE gap=? AND retired IS NULL', (gap,)).fetchone() is not None


def _eligible(db, now):
    if (desk._latched_stop(db) or desk._draining(db) or not db.execute('SELECT armed FROM intake').fetchone()[0]
            or db.execute('SELECT 1 FROM intake_target UNION ALL SELECT 1 FROM intake_proof_target').fetchone()
            or db.execute("SELECT 1 FROM opportunity_intent WHERE state='queued'").fetchone()):
        return None
    latest = desk._latest_next(db)
    if latest is None or latest['gap'] is not None:
        return None
    req = _request(db, latest['id'])
    if req['mode'] != 'ordinary' or _empty(req, now) is None:
        return None
    return db.execute('''SELECT a.*,coalesce(t.ordinal,0)+1 AS next_ordinal FROM checked_pool_artifact a
        JOIN checked_pool_board b ON b.gap=a.gap AND b.offerable=1
        JOIN checked_pool_snapshot s ON s.id=1 AND s.observed_at=b.observed_at
        LEFT JOIN checked_pool_attempt t ON t.artifact=a.key AND t.ordinal=(
            SELECT max(ordinal) FROM checked_pool_attempt WHERE artifact=a.key)
        WHERE a.retired IS NULL AND s.observed_at<=? AND (t.ordinal IS NULL
            OR (t.state='wait' AND t.retry_at<=?)
            OR (t.state='parked' AND (t.retry_at<=? OR b.available_after>t.observed_at)))
        AND NOT EXISTS(SELECT 1 FROM lease l WHERE l.gap=a.gap AND l.closed IS NULL)
        AND NOT EXISTS(SELECT 1 FROM request r WHERE r.gap=a.gap AND r.action='next' AND r.outcome IS NULL)
        AND NOT EXISTS(SELECT 1 FROM checked_pool_attempt x JOIN checked_pool_artifact y ON y.key=x.artifact
                       WHERE y.gap=a.gap AND x.state IN ('queued','pending','ambiguous'))
        ORDER BY coalesce(t.observed_at,a.offered_at),a.offered_at,a.key LIMIT 1''', (now, now, now)).fetchone()


def _verified_artifact(work, artifact):
    metadata, checked = _verify(work, artifact['gap'], artifact['statement_sha256'], Path(artifact['stage']),
                                artifact['source_sha256'])
    if checked != tuple(artifact[k] for k in ('stage', 'stage_sha256', 'base', 'verifier', 'ready_at')):
        raise _Rejected('stage-changed')
    return metadata


def _local_guard(db, artifact, metadata):
    if _publication(db, artifact['gap']):
        raise _Rejected('publication-recorded')
    if db.execute('''SELECT 1 FROM intake_proof_request p JOIN request r ON r.id=p.request
        WHERE r.gap=? AND p.stage=? AND NOT EXISTS(SELECT 1 FROM opportunity_intent i
            JOIN checked_pool_attempt t ON t.intent=i.id WHERE i.request=p.request AND t.artifact=?)''',
                  (artifact['gap'], artifact['stage'], artifact['key'])).fetchone():
        raise _Rejected('manual-attempt')
    if _latest_origin(db, artifact['gap'], metadata) != artifact['origin']:
        raise _Rejected('superseded')


def retire_accepted(work):
    """Settle parked artifacts off the scheduler path, also when the board removed them."""
    with named_intent.reader(work) as db:
        if not named_intent._exists(db, 'checked_pool_artifact'):
            return True
        paths = {desk._proof_path(row['gap']): row['key'] for row in db.execute(
            'SELECT key,gap FROM checked_pool_artifact WHERE retired IS NULL')}
    if not paths:
        return True
    accepted, repo = desk.upstream.accepted(work), desk.upstream._base(work)
    if accepted is None or accepted.stopped or repo is None:
        return False
    names = tuple(paths)
    for start in range(0, len(names), 128):
        try:
            tree = desk.upstream._git(repo, 'ls-tree', '-z', '--full-tree', accepted.sha, '--', *names[start:start+128])
        except (OSError, subprocess.SubprocessError):
            return False
        if tree:
            exact = (entry.partition(b'\t')[2].decode('ascii', errors='replace')
                     for entry in tree.split(b'\0') if entry)
            with desk._local_writer(work) as db:
                db.executemany("UPDATE checked_pool_artifact SET retired='accepted' WHERE key=? AND retired IS NULL",
                               ((paths[path],) for path in exact if path in paths))
    return True


def select(work, db, now):
    """On an eligible ordinary turn, install at most one verified checked intent."""
    if not named_intent._exists(db, 'checked_pool_artifact') or not _active(work):
        return False
    desk.authority(work)
    with db:
        db.execute('BEGIN IMMEDIATE')
        _reconcile(db, now)
        a = _eligible(db, now)
    if a is None:
        return False
    try:
        metadata = _verified_artifact(work, a)
    except _Unavailable:
        return False
    except _Rejected as exc:
        with db:
            _retire(db, a, str(exc))
        return False
    with db:
        db.execute('BEGIN IMMEDIATE')
        desk.authority(work)
        current = _eligible(db, now)
        if (current is None or (current['key'], current['next_ordinal']) != (a['key'], a['next_ordinal'])
                or not _active(work)):
            return False
        try:
            _local_guard(db, a, metadata)
        except _Rejected as exc:
            _retire(db, a, str(exc))
            return False
        ordinal = a['next_ordinal']
        intent = sha256(f"checked-pool:{a['key']}:{ordinal}".encode()).hexdigest()
        db.execute('INSERT INTO intake_proof_target VALUES(1,?,?)', (a['gap'], a['stage']))
        db.execute("INSERT INTO opportunity_intent VALUES (?,?,?,?,?,'queued',NULL,NULL)",
                   (intent, a['gap'], a['stage'], a['statement_sha256'],
                    json.dumps({'source_sha256': a['source_sha256']}, sort_keys=True)))
        db.execute("INSERT INTO checked_pool_attempt VALUES (?,?,?,NULL,'queued',NULL,NULL)",
                   (a['key'], ordinal, intent))
    return True


def _queued(db, gap):
    rows = db.execute('''SELECT a.*,t.intent,t.ordinal,i.request,i.granted_lease,i.state AS intent_state,
        q.stage AS target_stage FROM intake_proof_target q JOIN checked_pool_artifact a ON a.gap=q.gap
        JOIN checked_pool_attempt t ON t.artifact=a.key AND t.ordinal>0
        LEFT JOIN opportunity_intent i ON i.id=t.intent
        WHERE q.id=1 AND q.gap=? AND (i.state='queued' OR
            (i.id IS NULL AND t.state IN ('queued','pending','ambiguous') AND q.stage=a.stage))
        LIMIT 2''', (gap,)).fetchall()
    if len(rows) > 1:
        raise desk._ScheduleChanged
    return rows[0] if rows else None


def validate_queued(work, db, now, gap):
    """Revalidate a resumed own proof-of target, never editing manual or pending requests."""
    if not named_intent._exists(db, 'checked_pool_artifact') or (a := _queued(db, gap)) is None:
        return True
    if a['intent_state'] != 'queued' or a['target_stage'] != a['stage'] or not desk.number(now):
        raise desk._ScheduleChanged
    metadata = None
    failure = a['retired'] or (None if _active(work) else 'producer-inactive')
    if failure is None:
        try:
            metadata = _verified_artifact(work, a)
        except NotAdmissible as exc:
            failure = str(exc)
    with db:
        db.execute('BEGIN IMMEDIATE')
        current = _queued(db, gap)
        if (current is None or current['intent'] != a['intent'] or current['intent_state'] != 'queued'
                or current['target_stage'] != a['stage'] or current['request'] is not None
                or current['granted_lease'] is not None):
            raise desk._ScheduleChanged
        intent = db.execute('SELECT * FROM opportunity_intent WHERE id=?', (a['intent'],)).fetchone()
        if not _intent_exact(a, intent) or _exact_busy(db, gap, except_intent=a['intent']):
            raise desk._ScheduleChanged
        failure = failure or current['retired'] or (None if _active(work) else 'producer-inactive')
        if failure is None:
            assert metadata is not None
            try:
                _local_guard(db, a, metadata)
            except _Rejected as exc:
                failure = str(exc)
        if failure is None:
            return True
        _retire(db, a, failure)
        db.execute("UPDATE checked_pool_attempt SET state='cancelled' WHERE artifact=? AND ordinal=?",
                   (a['key'], a['ordinal']))
        db.execute("UPDATE opportunity_intent SET state='cancelled' WHERE id=?", (a['intent'],))
        db.execute('DELETE FROM intake_proof_target WHERE id=1 AND gap=? AND stage=?', (gap, a['stage']))
        return False


def status(work):
    """Read a redacted projection; never return lease IDs, request bodies or receipts."""
    empty = {'board_at': None, 'artifacts': []}
    try:
        with named_intent.reader(work) as db:
            db.execute('BEGIN')
            if not named_intent._exists(db, 'checked_pool_artifact'):
                return empty
            return _status(db, work, time.time())
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_CANTOPEN or (work / 'desk' / 'state.sqlite3').exists():
            raise
        return empty


def _status(db, work, now):
    board = db.execute('SELECT observed_at FROM checked_pool_snapshot WHERE id=1').fetchone()
    board_at = board[0] if board else None
    lifecycle = named_intent._exists(db, 'lead_job')
    artifacts = []
    for a in db.execute('''SELECT a.*,b.offerable FROM checked_pool_artifact a LEFT JOIN checked_pool_board b
        ON b.gap=a.gap AND b.observed_at=? ORDER BY a.offered_at,a.key''', (board_at,)):
        item = {k: a[k] for k in ('key', 'gap', 'statement_sha256', 'source_sha256', 'base', 'verifier',
                                  'ready_at', 'offered_at', 'retired')}
        item.update(provenance='released-ordinary', stage=str(Path(a['stage']).relative_to(work)),
                    offerable=None if a['offerable'] is None else bool(a['offerable']), attempts=[])
        for row in db.execute('''SELECT t.*,l.closed,i.granted_lease FROM checked_pool_attempt t
            LEFT JOIN opportunity_intent i ON i.id=t.intent LEFT JOIN lease l ON l.id=i.granted_lease
            WHERE t.artifact=? ORDER BY t.ordinal''', (a['key'],)):
            state, when, retry = _attempt_state(db, a, row, now)
            job = (db.execute('SELECT phase,pr FROM lead_job WHERE lease=?', (row['granted_lease'],)).fetchone()
                   if lifecycle and row['granted_lease'] else None)
            item['attempts'].append(dict(ordinal=row['ordinal'], key=row['intent'], state=state,
                                         observed_at=when, retry_at=retry, closed=row['closed'],
                                         lifecycle=job['phase'] if job else None, pr=job['pr'] if job else None))
        artifacts.append(item)
    return {'board_at': board_at, 'artifacts': artifacts}
