"""Narrow, future-only heartbeat recovery evidence and eligibility."""
from datetime import datetime
from email.utils import parsedate_to_datetime
import json
import math
import re

RESTARTED = (
    'the desk could not answer (it restarted while answering). '
    'Ask /desk/lease before taking again if you asked for a lease; otherwise try again in a moment.'
)
READ_TIMEOUT = 6
READ_LIMIT = 65536
MAX_AGE = 30
SCHEMA = '''
CREATE TABLE IF NOT EXISTS beat_recovery (
    original TEXT PRIMARY KEY REFERENCES request(id), next_at REAL NOT NULL,
    read_sent REAL, read_received REAL, read_status INTEGER, read_headers TEXT, read_body BLOB,
    local_expiry REAL, live_expiry REAL, fresh TEXT UNIQUE REFERENCES request(id),
    renewed INTEGER NOT NULL DEFAULT 0);
'''


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate response field')
    return obj


def _object(raw):
    try:
        value = json.loads(raw, object_pairs_hook=_unique)
        return value if isinstance(value, dict) else None
    except (ValueError, TypeError, RecursionError):
        return None


def _http_time(value):
    when = parsedate_to_datetime(value)
    if when.tzinfo is None:
        raise ValueError('date missing time zone')
    return when.timestamp()


def _retry_floor(reply, body, received):
    seconds = body.get('retry_after_s', 0)
    try:
        if type(seconds) not in (int, float) or not 0 <= seconds or not math.isfinite(seconds):
            return None
        floor = received + seconds
        if (header := reply.retry_after) is not None:
            when = received + int(header) if re.fullmatch(r'[0-9]{1,12}', header) else _http_time(header)
            floor = max(floor, when)
        return floor if math.isfinite(floor) else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def has_table(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='beat_recovery'").fetchone() is not None


def enroll(db, request, reply, received):
    if reply.status != 503:
        return
    body = _object(reply.body)
    if body is None or body.get('error') != RESTARTED or body.keys() - {'error', 'retry_after_s'}:
        return
    if (floor := _retry_floor(reply, body, received)) is not None:
        # Live capture only. Do not scan or enroll previous unresolved requests.
        db.execute('''INSERT INTO beat_recovery(original,next_at)
            SELECT ?,? WHERE NOT EXISTS (
                SELECT 1 FROM beat_recovery b JOIN request r ON r.id=b.original WHERE r.lease=?)
        ''', (request['id'], floor, request['lease']))


def candidates(db, now, beat_timeout):
    if not has_table(db):
        return []
    return db.execute('''
        SELECT b.original,b.read_sent,r.lease,r.gap,l.expiry
        FROM beat_recovery b JOIN request r ON r.id=b.original
        JOIN lease l ON l.id=r.lease AND l.gap=r.gap
        WHERE r.action='beat' AND r.outcome IS NULL AND b.fresh IS NULL
          AND l.closed IS NULL AND l.expiry>? AND b.next_at<=?
          AND NOT EXISTS (SELECT 1 FROM retired WHERE id=l.id)
          AND NOT EXISTS (SELECT 1 FROM release_queue WHERE lease=l.id)
          AND NOT EXISTS (SELECT 1 FROM request q
                          WHERE q.lease=l.id AND q.outcome IS NULL AND q.id<>r.id)
          AND (b.read_sent IS NULL OR (b.read_received>=? AND b.live_expiry>? AND b.local_expiry=l.expiry))
        ORDER BY l.expiry,r.sent
    ''', (now + beat_timeout, now, now - MAX_AGE, now + beat_timeout)).fetchall()


def restored(db, lease):
    return has_table(db) and db.execute('''
        SELECT 1 FROM beat_recovery b JOIN request r ON r.id=b.original
        WHERE r.lease=? AND r.outcome IS NULL AND b.renewed=1
          AND NOT EXISTS (SELECT 1 FROM release_queue WHERE lease=r.lease)
          AND NOT EXISTS (SELECT 1 FROM request q
                          WHERE q.lease=r.lease AND q.outcome IS NULL AND q.id<>r.id)
    ''', (lease,)).fetchone() is not None


def _fresh_read(reply, sent, received):
    if reply.status != 200 or reply.cache_control != 'no-store' or reply.age not in (None, '0'):
        return None
    try:
        if not math.floor(sent) <= _http_time(reply.date) <= received:
            return None
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    return _object(reply.body)


def record_read(db, row, reply, handle, sent, received, spacing, beat_timeout):
    expiry = None
    floor = None
    body = _fresh_read(reply, sent, received)
    if (body and body.get('live') is True and body.get('withdrawn', False) is False
            and (body.get('lease'), body.get('gap'), body.get('handle')) == (row['lease'], row['gap'], handle)):
        try:
            dt = datetime.fromisoformat(body['expires_at'])
            if dt.tzinfo is not None and dt.timestamp() > received + beat_timeout:
                expiry = dt.timestamp()
                floor = _retry_floor(reply, body, received)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            pass
    accepted = expiry is not None and floor is not None
    headers = json.dumps({'date': reply.date, 'cache_control': reply.cache_control,
                          'age': reply.age, 'retry_after': reply.retry_after})
    with db:
        db.execute('''UPDATE beat_recovery SET read_received=?,read_status=?,read_headers=?,read_body=?,
            live_expiry=?,next_at=? WHERE original=?''',
                   (received, reply.status, headers, reply.body, expiry if accepted else None,
                    max(received + spacing, floor or 0), row['original']))
    return accepted


def open_step(reply, gap, sent, received):
    body = _fresh_read(reply, sent, received)
    return (body is not None and body.get('gap') == gap and body.get('state') in ('open', 'leased')
            and body.get('withdrawn', False) is False and _retry_floor(reply, body, received) == received)
