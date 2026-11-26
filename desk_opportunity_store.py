"""Archive desk observations locally, without importing lease state or board prose."""
from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from heapq import nsmallest
import json
from math import isfinite
from pathlib import Path
import re
import sqlite3

from desk import uuid_ok, valid_gap
from frontier import journal
from frontier_grants import LEVELS, PIN


MAX_ROWS = 32
KINDS = ('prove', 'refute', 'search', 'cut', 'value')
VERSION = re.compile(r'[0-9a-f]{64}')
ISO_TIME = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
    r'(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])'
)
ORDINARY = "offerable=1 AND kind IN ('prove','refute')"
FIELDS = ('version', 'gap', 'source', 'points', 'observed_at', 'kind', 'level',
          'proof_pin', 'statement_sha256', 'offerable', 'board_sha256')
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS desk_board_capture (
        board_sha256 TEXT PRIMARY KEY, observed_at TEXT NOT NULL, open_gaps INTEGER NOT NULL
    ) WITHOUT ROWID""",
    'CREATE INDEX IF NOT EXISTS desk_board_time ON desk_board_capture(observed_at DESC)',
    """CREATE TABLE IF NOT EXISTS desk_opportunity (
        version TEXT PRIMARY KEY, gap TEXT NOT NULL, source TEXT NOT NULL,
        points NOT NULL CHECK(typeof(points) IN ('integer','real') AND points >= 0),
        observed_at TEXT NOT NULL, kind TEXT, level TEXT, proof_pin TEXT, statement_sha256 TEXT,
        offerable INTEGER CHECK(offerable IN (0,1)),
        board_sha256 TEXT REFERENCES desk_board_capture(board_sha256),
        CHECK((source='frozen_lease' AND board_sha256 IS NULL AND offerable IS NULL)
            OR (source='public_board' AND board_sha256 IS NOT NULL
                AND proof_pin IS NULL AND statement_sha256 IS NULL))
    ) WITHOUT ROWID""",
    'CREATE INDEX IF NOT EXISTS desk_opportunity_gap ON desk_opportunity(gap,observed_at DESC,version DESC)',
    'CREATE INDEX IF NOT EXISTS desk_opportunity_offers ON desk_opportunity(board_sha256,points DESC,gap) '
    f'WHERE {ORDINARY}',
)
INSERT = (f'INSERT INTO desk_opportunity({",".join(FIELDS)}) VALUES ({",".join("?" for _ in FIELDS)}) '
          'ON CONFLICT(version) DO NOTHING')


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


@contextmanager
def _writer(root):
    with journal(Path(root).resolve(), write=True) as db:
        # journal owns commit/rollback; do not use executescript inside this transaction.
        db.execute('BEGIN IMMEDIATE')
        for statement in SCHEMA:
            db.execute(statement)
        yield db


@contextmanager
def _reader(root):
    root = Path(root).resolve()
    if not (root / 'frontier.sqlite3').exists():
        yield None
        return
    with journal(root) as db:
        yield db if _has_table(db, 'desk_opportunity') else None


def _timestamp(value):
    if not isinstance(value, str) or not ISO_TIME.fullmatch(value):
        return None
    try:
        # Fixed-width UTC text sorts chronologically, including across source offsets.
        return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc).isoformat(
            timespec='microseconds').removesuffix('+00:00') + 'Z'
    except (ValueError, OverflowError):
        return None


def _points(value):
    if type(value) is int and 0 <= value < 2**63:
        return value
    if type(value) is float and value >= 0 and isfinite(value):
        return value
    return None


def _revision(source, identity):
    return sha256(f'{source}\0{identity}'.encode('ascii')).hexdigest()


def _record(db, observations):
    return db.executemany(INSERT, (tuple(row.get(field) for field in FIELDS) for row in observations)).rowcount


def _lease_observation(lease_id, gap, raw, pin):
    try:
        receipt = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(receipt, dict) or not uuid_ok(lease_id) or not valid_gap(gap):
        return None
    posted, lease = receipt.get('gap'), receipt.get('lease')
    if not isinstance(posted, dict) or posted.get('id') != gap:
        return None
    if not isinstance(lease, dict) or lease.get('id') != lease_id or not isinstance(lease.get('terms'), dict):
        return None
    terms = lease['terms']
    points, observed_at = _points(terms.get('points')), _timestamp(terms.get('issued_at'))
    if points is None or observed_at is None:
        return None
    kind, level = terms.get('kind'), terms.get('level')
    row = {'version': _revision('frozen_lease', lease_id), 'gap': gap, 'source': 'frozen_lease',
           'points': points, 'observed_at': observed_at, 'kind': kind if kind in KINDS else None,
           'level': level if level in LEVELS else None}
    if isinstance(pin, str) and PIN.fullmatch(pin) and pin != '0' * 40:
        row['proof_pin'] = pin
    statement = posted.get('statement')
    if isinstance(statement, str) and statement.strip():
        try:
            row['statement_sha256'] = sha256(statement.encode('utf-8')).hexdigest()
        except UnicodeEncodeError:
            pass  # The price is still exact; a malformed statement is optional.
    return row


def sync_leases(work, root) -> int:
    """Copy exact historical receipt terms, returning the count of newly archived grants."""
    path = Path(work).resolve() / 'desk' / 'state.sqlite3'
    if not path.exists():
        return 0
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.execute('BEGIN')
        if not _has_table(db, 'lease'):
            return 0
        # Read the optional exact-generation pin from the same SQLite snapshot.
        query = ('SELECT l.id,l.gap,l.receipt,j.base FROM lease l LEFT JOIN lead_job j ON j.lease=l.id'
                 if _has_table(db, 'lead_job') else 'SELECT id,gap,receipt,NULL FROM lease')
        observations = [row for lease in db.execute(query) if (row := _lease_observation(*lease)) is not None]
    if not observations:
        return 0
    with _writer(root) as db:
        return _record(db, observations)


def _strict_json(raw: bytes):
    def unique_object(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError('duplicate JSON member')
        return value

    def invalid_constant(_value):
        raise ValueError('non-JSON number')

    return json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object, parse_constant=invalid_constant)


def import_board(root, path) -> dict:
    """Import a complete saved board and return capture provenance and observation counts."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        raise ValueError('cannot read saved desk board') from None
    return import_board_bytes(root, raw)


def import_board_bytes(root, raw: bytes, *, limit: int | None = None,
                       preserve: Callable[[str], None] | None = None) -> dict:
    """Validate a complete board, then optionally preserve its digest before recording.

    The bounded automatic import retains only priced, typed, offerable ordinary rows.
    An explicit import of the same raw board can still archive omitted rows.
    """
    if limit is not None:
        limit = _limit(limit)
    try:
        board = json.loads(raw) if limit is None else _strict_json(raw)
    except (ValueError, RecursionError):
        raise ValueError('expected saved desk board JSON') from None
    if not isinstance(board, dict):
        raise ValueError('expected a desk board object')
    observed_at = _timestamp(board.get('updated_at'))
    if observed_at is None:
        raise ValueError('invalid desk board timestamp')
    gaps, count = board.get('gaps'), board.get('open_gaps')
    if not isinstance(gaps, list) or type(count) is not int or count != len(gaps):
        raise ValueError('incomplete desk board gap count')

    digest = sha256(raw).hexdigest()
    seen, observations = set(), []
    for item in gaps:
        gap = item.get('id') if isinstance(item, dict) else None
        if not valid_gap(gap) or gap in seen:
            raise ValueError('invalid or duplicate desk board gap')
        seen.add(gap)
        points = _points(item.get('points'))
        if points is None:
            continue
        kind, level, offerable = item.get('kind'), item.get('level'), item.get('offerable')
        if limit is not None and (kind not in ('prove', 'refute') or level not in LEVELS or offerable is not True):
            continue
        observations.append({'version': _revision('public_board', f'{digest}\0{gap}'), 'gap': gap,
                             'source': 'public_board', 'points': points, 'observed_at': observed_at,
                             'kind': kind if kind in KINDS else None, 'level': level if level in LEVELS else None,
                             'offerable': offerable if type(offerable) is bool else None, 'board_sha256': digest})

    if limit is not None:
        observations = nsmallest(limit, observations, key=lambda row: (-row['points'], row['gap']))
    if preserve is not None:
        preserve(digest)
    with _writer(root) as db:
        db.execute('INSERT INTO desk_board_capture VALUES (?,?,?) ON CONFLICT(board_sha256) DO NOTHING',
                   (digest, observed_at, count))
        inserted = _record(db, observations)
    return {'board_sha256': digest, 'observed_at': observed_at, 'open_gaps': count,
            'recorded': len(observations), 'inserted': inserted}


def _version(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ValueError('expected an exact desk observation version')
    return value


def _limit(limit):
    if type(limit) is not int or limit < 1:
        raise ValueError('expected a positive desk observation limit')
    return min(limit, MAX_ROWS)


def _read_row(row):
    value = {key: row[key] for key in FIELDS if row[key] is not None}
    if 'offerable' in value:
        value['offerable'] = bool(value['offerable'])
    return value


def history(root, gap, limit=16, before=None) -> list[dict]:
    """Newest observations first; before is an exclusive exact version for this gap."""
    if not valid_gap(gap):
        raise ValueError('expected one canonical desk gap ID')
    query, args = 'SELECT * FROM desk_opportunity WHERE gap=?', (gap,)
    if before is not None:
        query += (' AND (observed_at,version) < (SELECT observed_at,version FROM desk_opportunity '
                  'WHERE gap=? AND version=?)')
        args += (gap, _version(before))
    limit = _limit(limit)
    with _reader(root) as db:
        if db is None:
            return []
        return [_read_row(row) for row in db.execute(query + ' ORDER BY observed_at DESC,version DESC LIMIT ?',
                                                     (*args, limit))]


def shortlist(root, limit=16, *, board_sha256=None) -> list[dict]:
    """Return priced ordinary offers at an exact capture, or the latest unambiguous one."""
    limit = _limit(limit)
    if board_sha256 is not None:
        board_sha256 = _version(board_sha256)
    with _reader(root) as db:
        if db is None:
            return []
        if board_sha256 is None:
            # Equally recent differing captures have no authoritative order; fail closed.
            board = db.execute("""SELECT min(board_sha256) FROM desk_board_capture
                WHERE observed_at=(SELECT max(observed_at) FROM desk_board_capture)
                HAVING count(*)=1""").fetchone()
            if board is None:
                return []
            board_sha256 = board[0]
        rows = db.execute(f"""SELECT * FROM desk_opportunity WHERE {ORDINARY} AND board_sha256=?
                               ORDER BY points DESC,gap LIMIT ?""", (board_sha256, limit))
        return [_read_row(row) for row in rows]


def observation(root, version) -> dict | None:
    """Resolve one exact archived version without consulting the private sources."""
    version = _version(version)
    with _reader(root) as db:
        row = db.execute('SELECT * FROM desk_opportunity WHERE version=?', (version,)).fetchone() if db else None
        return _read_row(row) if row is not None else None
