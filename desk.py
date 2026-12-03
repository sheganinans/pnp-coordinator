"""Sole coordinator's desk client. All network calls are single-shot, including next (GET).

`recover REQUEST` is LOCAL ONLY. A request ID in status means the original
call may have changed desk state. Never clear the DB, resend the original
request, or infer loss from an expired clock. Recovery consumes the saved
HTTP reply, if complete. The scheduler applies saved successful replies
locally and can make a separate documented recovery take after an exact
ordinary restart-503. The original request's historical effect stays unknown.
The scheduler retries SQLite contention locally, never by repeating a sent
request. Status uses a read-only snapshot in the normal case. If SQLite reports
that a hot rollback journal needs recovery, it opens the existing ledger only
to let SQLite roll it back before reading. Other state I/O errors fail closed.
For a lost/invalid reply, obtain an original correlated response or an explicit
desk-side confirmation. Supply it via `recover REQUEST --evidence PRIVATE.json`:

  {"request":"<status request ID>","handle":"sheganinans","action":"next",
   "gap":null,"lease":null,"source":"<where the desk evidence was obtained>",
   "observed_at":<Unix seconds>,"outcome":"reply","status":200,
   "body":<full original reply>,"retry_after":null}

For beat/release, gap and lease must be the originally addressed pair.
For named next, gap must be the originally requested gap and lease is null.
`not_applied` attests the desk confirmed NO change from this request;
`inactive` attests the desk confirmed a particular lease is no longer held and
requires `affected_gap` and `affected_lease`. Preserve the actual confirmation
in `source`, or reference the retained private record there. The coordinator,
not this offline parser, authenticates that evidence. A guess, a local timeout,
or an unrelated grant is not evidence. Always beat again just before submission.
A usable saved response always wins over external evidence; a recovered grant
is held, not discarded. If an original reply names a lease and gap, a corrected
grant or a confirmation of inactivity must identify that same pair.

After a fully received Cloudflare Worker 1101 response to next, `recover REQUEST
--board PRIVATE.json` can attest that we hold nothing now, not that the request
had no effect. Save the full, fresh /desk/board JSON and its response headers;
the operator authenticates the source. The snapshot must postdate the failed
response and account for every reported gap and holder. The ledger must have
no open leases or other pending requests. This is not recovery for timeouts.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
import fcntl
from hashlib import sha256
import http.client
import json
import math
import os
from pathlib import Path
import re
import secrets
import selectors
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
from uuid import UUID

import _upstream_controls as upstream
from brief import BriefError, _receipt_fields
import research_signal


HANDLE = "sheganinans"
WORK = Path(__file__).resolve().parent / ".workdir"
SPACING = 2
REQUEST_TIMEOUT = 30
INTAKE_TIMEOUT = 15
_LEASE_ORIGIN = "https://pequalnp.com"
_LEASE_REPLY_LIMIT = 2 * 1024 * 1024
_LEASE_TRAILER_LIMIT = 128 * 1024  # curl's HTTP header limit plus the status delimiter.
BEAT_INTERVAL = 600
POLL_INTERVAL = 2
SLOW_SIGNAL = 600
SLOW_POLL_INTERVAL = 60
RESTART_READBACK_INTERVAL = 30
_SQLITE_RETRY_DELAY = 0.25
_RESTART_ERROR = ("the desk could not answer (it restarted while answering). Ask /desk/lease before taking again "
                  "if you asked for a lease; otherwise try again in a moment.")
_RESTART_AUTHORITY = "https://pequalnp.com/join.txt"
REASONS = ("submitted", "reduced", "exhausted", "hypothesis_too_weak", "missing_lemma",
           "statement_seems_false", "does_not_elaborate", "out_of_time", "other")
GAP = re.compile(r"L-[a-z0-9]+(?:-[a-z0-9]+)+")
STOP_REFRESH_INTERVAL = 60
_STOP_TABLE = "CREATE TABLE IF NOT EXISTS upstream_stop (id INTEGER PRIMARY KEY CHECK(id=1), sha TEXT NOT NULL)"
_STOPPED = "upstream STOP is latched; inspect status and explicitly arm after removal"


class _UpstreamStopped(Exception):
    """The trusted global stop admitted no new operation."""


class DeskError(Exception):
    """Messages must contain no remote text, URLs, private UUIDs or credentials."""


class _UncertainRequest(DeskError):
    """A send may have changed desk state; the pending row must survive."""


class _ScheduleChanged(Exception):
    """Replan when a higher-priority operation or owner gate changes."""


def require(ok, message):
    if not ok:
        raise DeskError(message)


def uuid_ok(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def valid_gap(value):
    return isinstance(value, str) and len(value) <= 160 and bool(GAP.fullmatch(value))


def _proof_path(gap):
    return f"lean/PEqualNP/Outside/{gap.replace('-', '_')}.lean"


def number(value):
    return type(value) in (float, int) and 0 <= value <= sys.float_info.max


def _private_bytes(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and not info.st_mode & 0o077, "expected an owner-only regular evidence/authority file")
        return f.read()


def private_json(path):
    data = json.loads(_private_bytes(path))
    require(isinstance(data, dict), "expected a JSON object")
    return data


def authority(work):
    try:
        a = private_json(work / "authority.json")
    except FileNotFoundError:
        raise DeskError("standby: no handoff authority") from None
    except (ValueError, OSError, RecursionError):
        raise DeskError("standby: unreadable handoff authority") from None
    retired = a.get("retired")
    require(a.get("handle") == HANDLE and number(a.get("not_before"))
            and isinstance(a.get("handoff"), str) and a["handoff"].strip()
            and isinstance(retired, list) and all(map(uuid_ok, retired))
            and len(retired) == len(set(retired)), "standby: invalid handoff authority")
    if "legacy_fences" in a:
        fences = a["legacy_fences"]
        require(isinstance(fences, dict) and set(fences) == {"another", "leases", "publication_gaps"}
                and type(fences["another"]) is bool
                and isinstance(fences["leases"], list) and all(map(uuid_ok, fences["leases"]))
                and len(set(fences["leases"])) == len(fences["leases"])
                and set(fences["leases"]).issubset(retired)
                and isinstance(fences["publication_gaps"], list)
                and all(map(valid_gap, fences["publication_gaps"]))
                and len(set(fences["publication_gaps"])) == len(fences["publication_gaps"]),
                "standby: invalid legacy handoff fences")
    return a


def _publication_fenced(a, gap):
    return gap in a.get("legacy_fences", {}).get("publication_gaps", ())


def require_unfenced_publication(work, gap):
    a = authority(work)
    require(not _publication_fenced(a, gap), "gap has an outstanding legacy publication fence")
    return a


SCHEMA = """
CREATE TABLE IF NOT EXISTS lease (
    id TEXT PRIMARY KEY, gap TEXT NOT NULL, receipt BLOB NOT NULL,
    expiry REAL NOT NULL, beat REAL, closed TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS held ON lease(gap) WHERE closed IS NULL;
CREATE TABLE IF NOT EXISTS dispatched (
    lease TEXT PRIMARY KEY REFERENCES lease(id), at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS release_queue (
    lease TEXT PRIMARY KEY REFERENCES lease(id), reason TEXT NOT NULL, program TEXT, queued REAL NOT NULL);
CREATE TABLE IF NOT EXISTS retired (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS request (
    id TEXT PRIMARY KEY, action TEXT NOT NULL, gap TEXT, lease TEXT, reason TEXT,
    sent REAL NOT NULL, floor REAL NOT NULL, received REAL, status INTEGER, body BLOB,
    evidence TEXT, outcome TEXT);
CREATE INDEX IF NOT EXISTS release_retry ON request(lease,floor)
    WHERE action='release' AND outcome='rate_limited';
CREATE INDEX IF NOT EXISTS address_throttles ON request(received)
    WHERE outcome='rate_limited';
-- Keep the historical named mode distinguishable from ordinary and hard.
CREATE TABLE IF NOT EXISTS request_intake (
    request TEXT PRIMARY KEY REFERENCES request(id),
    mode TEXT NOT NULL CHECK(mode IN ('ordinary','hard','named')));
CREATE TABLE IF NOT EXISTS request_ordinary_level (
    request TEXT PRIMARY KEY REFERENCES request(id),
    level TEXT NOT NULL CHECK(level IN ('solid','warmup')));
CREATE TABLE IF NOT EXISTS request_proof_default (
    request TEXT PRIMARY KEY REFERENCES request(id));
CREATE TABLE IF NOT EXISTS research_intake (
    signal TEXT PRIMARY KEY, request TEXT NOT NULL UNIQUE REFERENCES request(id),
    header BLOB NOT NULL, lease TEXT UNIQUE REFERENCES lease(id));
CREATE TABLE IF NOT EXISTS intake_quarantine (
    request TEXT PRIMARY KEY REFERENCES request(id), recorded REAL NOT NULL);
CREATE TABLE IF NOT EXISTS intake_restart_readback (
    request TEXT PRIMARY KEY REFERENCES request(id),
    original TEXT NOT NULL REFERENCES request(id));
CREATE INDEX IF NOT EXISTS intake_restart_original ON intake_restart_readback(original);
CREATE INDEX IF NOT EXISTS unresolved ON request(sent) WHERE outcome IS NULL;
CREATE TABLE IF NOT EXISTS intake (armed INTEGER NOT NULL CHECK(armed IN (0,1)));
INSERT INTO intake SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM intake);
CREATE TABLE IF NOT EXISTS intake_drain (id INTEGER PRIMARY KEY CHECK(id=1));
""" + _STOP_TABLE + ";"


def _desk_directory(work):
    directory = work / "desk"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            "unsafe desk directory permissions")
    return directory


@contextmanager
def _desk_lock(work, name, busy_message, *, blocking=False):
    directory = _desk_directory(work)
    with os.fdopen(os.open(directory / name, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o600), "rb+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeskError(busy_message) from None
        yield directory


@contextmanager
def _journal(directory, *, create=False):
    path = directory / "state.sqlite3"
    flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0)
    os.close(os.open(path, flags, 0o600))
    filename = path if create else path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(filename, uri=not create)) as db:
        db.row_factory = sqlite3.Row
        if create:
            db.executescript(SCHEMA)
        yield db


@contextmanager
def writer(work, *, blocking=False):
    with _desk_lock(work, "lock", "another desk command is in progress", blocking=blocking) as directory:
        with _journal(directory, create=True) as db:
            yield db


def _sqlite_busy(exc):
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & 0xff == sqlite3.SQLITE_BUSY


@contextmanager
def _replan_on_busy(sleep):
    try:
        yield
    except sqlite3.OperationalError as exc:
        if not _sqlite_busy(exc):
            raise
        sleep(_SQLITE_RETRY_DELAY)


def _write_after_reply(db, sleep, operation, *args):
    # This scope is strictly local: the request was sent exactly once. A BUSY
    # at either the statement or commit rolls back the transaction before retry.
    while True:
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                return operation(*args)
        except sqlite3.OperationalError as exc:
            if sleep is None or not _sqlite_busy(exc):
                raise
            if db.in_transaction:
                raise sqlite3.DatabaseError("desk reply transaction did not roll back") from exc
            sleep(_SQLITE_RETRY_DELAY)


def _capture_reply(db, rid, reply, received, sleep):
    _write_after_reply(db, sleep, db.execute, "UPDATE request SET received=?,status=?,body=? WHERE id=?",
                       (received, reply.status, reply.body, rid))


@contextmanager
def _local_writer(work, *, acquire_timeout_ms: int | None = None):
    # Local decisions only need a short SQLite transaction. The network lock
    # can be held across transport, after the request transaction has committed.
    with _journal(_desk_directory(work)) as db, db:
        default_timeout = None
        if acquire_timeout_ms is not None:
            default_timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
            db.execute(f"PRAGMA busy_timeout={acquire_timeout_ms:d}")
        db.execute("BEGIN IMMEDIATE")
        # Wait longer only to acquire the writer. Do not extend commit waits
        # after the caller has checked the current lease.
        if default_timeout is not None:
            db.execute(f"PRAGMA busy_timeout={default_timeout:d}")
        yield db


def _latched_stop(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='upstream_stop'").fetchone():
        row = db.execute("SELECT sha FROM upstream_stop WHERE id=1").fetchone()
        if row is not None:
            return row["sha"]
    return None


def _latch_stop(db, sha):
    db.execute(_STOP_TABLE)
    db.execute("INSERT OR IGNORE INTO upstream_stop(id,sha) VALUES(1,?)", (sha,))
    db.execute("UPDATE intake SET armed=0 WHERE armed=1")


def _observed_stop(work):
    accepted = upstream.accepted(work)
    return accepted.sha if accepted is not None and accepted.stopped else None


def _observe_stop(work, refreshed=None):
    """Persist a confirmed notice outside the transport lock, and return its SHA."""
    sha = refreshed.sha if refreshed is not None and refreshed.stopped else _observed_stop(work)
    if sha is not None:
        directory = _desk_directory(work)
        with _journal(directory, create=not (directory / "state.sqlite3").exists()) as db:
            if existing := _latched_stop(db):
                return existing
            with db:
                db.execute("BEGIN IMMEDIATE")
                _latch_stop(db, sha)
                return _latched_stop(db)
    return None


def _guard_stop(work, refreshed=None):
    path = work / "desk" / "state.sqlite3"
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if _latched_stop(db):
                raise _UpstreamStopped(_STOPPED)
    if _observe_stop(work, refreshed):
        raise _UpstreamStopped(_STOPPED)


def _quarantine_rows(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='intake_quarantine'").fetchone():
        return []
    return [row[0] for row in db.execute("SELECT q.request FROM intake_quarantine q JOIN request r ON r.id=q.request "
                                        "WHERE r.outcome IS NULL ORDER BY r.sent,r.id")]


def _blocking_pending(db, permitted=()):
    return any(row[0] not in permitted for row in db.execute("SELECT id FROM request WHERE outcome IS NULL"))


def _quarantine_next(db, rid, now):
    """Record that an ordinary intake transport ended without a reply."""
    pending = db.execute("""
        SELECT 1 FROM request r JOIN request_intake i ON i.request=r.id
        WHERE r.id=? AND r.outcome IS NULL AND r.action='next' AND i.mode='ordinary'
          AND r.gap IS NULL AND r.lease IS NULL AND r.status IS NULL AND r.received IS NULL AND r.body IS NULL
    """, (rid,)).fetchone()
    if not pending:
        return False
    db.execute("INSERT OR IGNORE INTO intake_quarantine VALUES (?,?)", (rid, now))
    return True


def _restart_takes(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='intake_restart_readback'").fetchone():
        return {}
    return {
        row["id"]: max(row["retry_at"], min(row["received"] + body.get("retry_after_s", 0), sys.float_info.max))
        for row in db.execute("""
            SELECT r.id,r.sent,r.received,r.body,coalesce((
                SELECT max(c.floor) FROM intake_restart_readback k JOIN request c ON c.id=k.request
                WHERE k.original=r.id AND c.action='lease' AND c.outcome='read_only'
            ),0) AS retry_at
            FROM request r JOIN request_intake i ON i.request=r.id
            WHERE r.outcome IS NULL AND r.action='next' AND r.gap IS NULL AND r.lease IS NULL
              AND r.status=503 AND r.received IS NOT NULL AND r.body IS NOT NULL AND i.mode='ordinary'
              AND NOT EXISTS (
                  SELECT 1 FROM intake_restart_readback k JOIN request c ON c.id=k.request
                  WHERE k.original=r.id AND c.action='next' AND c.outcome IS NOT 'rate_limited'
              )
            ORDER BY r.sent,r.id
        """)
        if number(row["received"]) and row["sent"] <= row["received"]
        and (body := _strict_desk_object(row["body"])) is not None
        and body.get("error") == _RESTART_ERROR
        and body.keys() <= {"error", "retry_after_s"} and number(body.get("retry_after_s", 0))
    }


def _is_restart_release(row):
    if row["action"] != "release" or row["status"] != 503 or row["received"] is None or row["body"] is None:
        return False
    try:
        body = research_signal.read_object(row["body"])
    except (ValueError, RecursionError):
        return False
    return body.get("error") == _RESTART_ERROR and not body.keys() & {"released", "lease", "gap"}


def _lease_fences(db):
    # A pending request still fences its exact generation. The sole transport
    # lock prevents a fresh send until the previous call has ended.
    return [r for r in db.execute("""
        SELECT r.id,r.lease,r.gap,r.sent,r.action,r.status,r.received,r.body,l.expiry
        FROM request r JOIN lease l ON l.id=r.lease AND l.gap=r.gap
        WHERE r.action IN ('beat','release') AND r.outcome IS NULL
          AND (l.closed IS NULL OR l.closed='superseded')
          AND ((r.action='release' AND r.status IS NULL AND r.received IS NULL AND r.body IS NULL)
            OR (r.status=500 AND r.received IS NOT NULL AND r.body=?)
            OR (r.action='release' AND r.status=503 AND r.received IS NOT NULL))
        ORDER BY r.sent,r.id
    """, (b"error code: 1101\n",)) if r["status"] != 503 or _is_restart_release(r)]


def _isolated_requests(db, fences):
    return set(_quarantine_rows(db)) | {r["id"] for r in fences}


def _slots_used(active, pending):
    # A beat or release belongs to an existing hold; an unresolved take can
    # represent an additional lease until there is exact no-effect evidence.
    return len(active) + sum(r["action"] == "next" for r in pending)


def _pending_takes(db):
    return db.execute("SELECT id,action FROM request WHERE outcome IS NULL AND action='next'")


def _draining(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='intake_drain'").fetchone()
                and db.execute("SELECT 1 FROM intake_drain WHERE id=1").fetchone())


def _arm(work, refreshed):
    # Recheck the local accepted ref while serializing against local STOP observations.
    # Only the caller's fresh successful fetch can clear a durable latch.
    with writer(work, blocking=True) as db, db:
        db.execute("BEGIN IMMEDIATE")
        authority(work)
        current = upstream.accepted(work)
        stopped = ((refreshed is not None and refreshed.stopped)
                   or (current is not None and current.stopped))
        if stopped:
            noticed = refreshed if refreshed is not None and refreshed.stopped else current
            assert noticed is not None
            _latch_stop(db, noticed.sha)
        else:
            require(not _latched_stop(db) or (current is not None and refreshed == current), _STOPPED)
            require(not _blocking_pending(db, _isolated_requests(db, _lease_fences(db))),
                    "reconcile pending requests first")
            db.execute("DELETE FROM upstream_stop")
            db.execute("UPDATE intake SET armed=1")
    if stopped:
        raise _UpstreamStopped(_STOPPED)


def _turn_at(db, authority_floor, *, address_retry_at=None):
    if address_retry_at is None:
        address_retry_at = _address_retry_at(db)
    row = db.execute("SELECT coalesce(received,sent) FROM request ORDER BY rowid DESC LIMIT 1").fetchone()
    return max(authority_floor, address_retry_at, row[0] + SPACING if row is not None else 0)


def _poll_delay(body):
    return SLOW_POLL_INTERVAL if body and body.get("retry_after_s") == SLOW_SIGNAL else POLL_INTERVAL


def _latest_next(db):
    return db.execute("SELECT sent,received,status,body,evidence,outcome FROM request "
                      "WHERE action='next' ORDER BY rowid DESC LIMIT 1").fetchone()


def _reply_observation(row):
    evidence = response_object(row["evidence"])
    if evidence and evidence.get("outcome") == "reply":
        body = evidence["body"]
        return evidence["status"], evidence["observed_at"], body if isinstance(body, dict) else None
    return row["status"], row["received"], response_object(row["body"])


def _server_retry_at(status, received, body):
    delay = body.get("retry_after_s") if status == 429 and body is not None else None
    if number(received) and number(delay):
        return min(received + delay, sys.float_info.max)
    return 0


def _address_retry_at(db):
    # Read settled replies, including older rows whose saved floor did not
    # honor the body hint. An unresolved/contradictory response stays fenced.
    return max((_server_retry_at(*_reply_observation(row)) for row in db.execute("""
        SELECT status,received,body,evidence FROM request WHERE outcome='rate_limited'
    """)), default=0)


def _next_observation(row):
    if row is None:
        return 0, None
    status, received, body = _reply_observation(row)
    return row["sent"] if received is None else received, None if status == 429 else body


def _intake_capacity(db, authority_state):
    worker = authority_state.get("worker_slots")
    if type(worker) is not int or worker < 1:
        worker = None
    upstream_slots = observed = None
    if db is not None:
        # Use an original, settled next receipt, never a quarantined body or
        # a reconstruction of an unknown request. Missing capacity is not zero.
        for row in db.execute("""
            SELECT received,body FROM request
            WHERE action='next' AND status=200 AND received IS NOT NULL
                  AND outcome IS NOT NULL AND evidence IS NULL AND body IS NOT NULL
            ORDER BY rowid DESC
        """):
            body = response_object(row["body"])
            slots = body.get("capacity") if body is not None else None
            if type(slots) is int and slots >= 0:
                upstream_slots, observed = slots, row["received"]
                break
    effective = min(worker, upstream_slots) if worker is not None and upstream_slots is not None else worker
    return {"worker_slots": worker, "upstream_slots": upstream_slots,
            "observed_at": observed, "effective": effective}


def _poll_at(db):
    row = _latest_next(db)
    if row is None:
        return 0
    observed, body = _next_observation(row)
    return observed + _poll_delay(body)


def _intake_summary(row, body):
    if row is None:
        return None
    outcome = row["outcome"]
    gap = None
    if outcome is None:
        outcome = "unresolved"
    elif outcome == "empty":
        outcome = "checker_pressure" if _poll_delay(body) == SLOW_POLL_INTERVAL else "no_offer"
    elif outcome.startswith("grant "):
        gap = outcome.removeprefix("grant ")
        outcome = "grant"
    return {"outcome": outcome, "gap": gap, "sent_at": row["sent"], "http_status": row["status"]}


@contextmanager
def _status_snapshot(work, path):
    request_table = "SELECT 1 FROM sqlite_master WHERE name='request'"
    with ExitStack() as connections:
        db = connections.enter_context(closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)))
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        try:
            initialized = db.execute(request_table).fetchone()
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_READONLY_ROLLBACK:
                raise
            # mode=ro cannot recover a hot rollback journal. Do not use
            # immutable=1, delete the journal, or initialize schema here.
            connections.close()
            db = connections.enter_context(_journal(_desk_directory(work)))
            db.execute("BEGIN")
            initialized = db.execute(request_table).fetchone()
        yield db, initialized


def status(work, now, *, _read_ref=True, _intake_detail=False):
    try:
        a = authority(work)
        mode, floor = "authorized", a["not_before"]
    except DeskError as exc:
        mode, floor = str(exc), 0
        a = {}
    out = {"authority": mode, "turn_at": floor, "not_before": floor, "address_retry_at": 0,
           "active": [], "undispatched": [], "pending": [], "intake_armed": False,
           "intake_draining": False, "upstream_stop": None}
    if a.get("legacy_fences", {}).get("another", False):
        out["legacy_intake_fence"] = True
    out["last_next_at"] = 0
    out["capacity"] = _intake_capacity(None, a)
    if _intake_detail:
        out["last_intake"] = None
    path = work / "desk" / "state.sqlite3"
    if path.exists():
        with _status_snapshot(work, path) as (db, initialized):
            # A first invocation may still be creating the schema.
            if initialized:
                address_retry_at = out["address_retry_at"] = _address_retry_at(db)
                out["turn_at"] = _turn_at(db, floor, address_retry_at=address_retry_at)
                out["capacity"] = _intake_capacity(db, a)
                latest = _latest_next(db)
                observed, body = _next_observation(latest)
                if latest is not None:
                    if latest["outcome"] is not None:
                        out["last_next_at"] = observed
                    out["not_before"] = max(out["turn_at"], observed + _poll_delay(body))
                else:
                    out["not_before"] = out["turn_at"]
                if _intake_detail:
                    out["last_intake"] = _intake_summary(latest, body)
                fences = _lease_fences(db)
                by_lease = {r["lease"]: r for r in fences}
                out["active"] = []
                for row in db.execute("SELECT id,gap,expiry,beat FROM lease WHERE closed IS NULL ORDER BY gap"):
                    lease = {key: row[key] for key in ("gap", "expiry", "beat")}
                    if fence := by_lease.get(row["id"]):
                        lease[f"{fence['action']}_fenced"] = fence["id"]
                    out["active"].append(lease)
                out["pending_on_active"] = [r[0] for r in db.execute("""
                    SELECT l.gap FROM lease l WHERE l.closed IS NULL
                    AND EXISTS (SELECT 1 FROM request r WHERE r.lease=l.id AND r.outcome IS NULL)
                """)]
                for action in ("beat", "release"):
                    incidents = [r["id"] for r in fences if r["action"] == action]
                    if incidents:
                        out[f"fenced_{action}s"] = incidents
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='dispatched'").fetchone():
                    out["undispatched"] = [r[0] for r in db.execute("""
                        SELECT l.gap FROM lease l LEFT JOIN dispatched d ON d.lease=l.id
                        WHERE l.closed IS NULL AND d.lease IS NULL AND NOT EXISTS (
                            SELECT 1 FROM release_queue q WHERE q.lease=l.id AND q.reason='wrong_kind'
                        ) ORDER BY l.gap
                    """)]
                else:
                    out["undispatched"] = [r["gap"] for r in out["active"]]
                out["pending"] = [dict(r) for r in db.execute(
                    "SELECT id,action,gap,sent,status FROM request WHERE outcome IS NULL ORDER BY sent")]
                if quarantine := _quarantine_rows(db):
                    out["quarantined_intake"] = quarantine
                if restart := _restart_takes(db):
                    out["restart_intake"] = restart
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='intake_restart_readback'").fetchone():
                    if throttled := [row[0] for row in db.execute("""
                        SELECT r.id FROM request r JOIN intake_restart_readback k ON k.request=r.id
                        WHERE r.outcome IS NULL AND r.action='next' AND r.status=429
                    """)]:
                        out["restart_throttles"] = throttled
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='release_queue'").fetchone():
                out["queued_releases"] = [dict(r) for r in db.execute("""
                    SELECT l.gap,q.reason,q.program,
                        (SELECT max(r.floor) FROM request r WHERE r.lease=q.lease
                         AND r.action='release' AND r.outcome='rate_limited') AS retry_at
                    FROM release_queue q JOIN lease l ON l.id=q.lease
                    WHERE l.closed IS NULL AND NOT EXISTS (
                        SELECT 1 FROM request r WHERE r.lease=q.lease AND r.action='release' AND r.outcome IS NULL
                    ) ORDER BY q.queued,l.gap
                """)]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='intake'").fetchone():
                out["intake_armed"] = bool(db.execute("SELECT coalesce(max(armed),0) FROM intake").fetchone()[0])
            out["intake_draining"] = _draining(db)
            out["upstream_stop"] = _latched_stop(db)
    if not out["upstream_stop"] and _read_ref:
        out["upstream_stop"] = _observed_stop(work)
    if out["upstream_stop"]:
        out["intake_armed"] = False
    out["wait_seconds"] = math.ceil(max(0, out["not_before"] - now))
    return out


@dataclass(frozen=True)
class Reply:
    status: int
    retry_after: str | None
    body: bytes | None


def send(action, params):
    # Fixed origin. Do not follow receipt URLs, redirects, or perform HTTP retries.
    if action == "next":
        url = "https://pequalnp.com/desk/next?" + urlencode({"model": "gpt-6.2-sol", **params})
        try:
            payload = subprocess.check_output(
                ["curl", "-q", "--proto", "=https", "--silent", "--noproxy", "*",
                 "--max-time", str(INTAKE_TIMEOUT), "--max-filesize", str(2 * 1024 * 1024),
                 "--write-out", "\n%{response_code}", url],
                timeout=INTAKE_TIMEOUT + 1, stderr=subprocess.DEVNULL,
                env={"PATH": os.environ.get("PATH", "")})
        except subprocess.SubprocessError:
            raise OSError("intake response unavailable") from None
        body, _, status = payload.rpartition(b"\n")
        if not re.fullmatch(rb"[1-5][0-9]{2}", status):
            raise OSError("intake response unavailable")
        return Reply(int(status), None, body)
    if action not in ("beat", "release", "lease"):
        raise ValueError("invalid desk action")
    method = "GET" if action == "lease" else "POST"
    url = f"{_LEASE_ORIGIN}/desk/{action}?{urlencode({'model': 'gpt-6.2-sol', **params})}"
    command = ["curl", "-q", "--proto", "=https", "--http1.1", "--silent", "--noproxy", "*",
               "--request", method, "--max-time", str(REQUEST_TIMEOUT),
               "--max-filesize", str(_LEASE_REPLY_LIMIT),
               "--write-out", "\n%{response_code}\n%header{retry-after}\n", "--config", "-"]
    if method == "POST":
        command.extend(("--header", "Content-Length: 0"))
    deadline = time.monotonic() + REQUEST_TIMEOUT
    wire_limit = _LEASE_REPLY_LIMIT + _LEASE_TRAILER_LIMIT
    payload = bytearray()
    try:
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env={"PATH": os.environ.get("PATH", "")}) as child:
            try:
                assert child.stdin is not None and child.stdout is not None
                # Only the small, URL-encoded request goes down stdin, never into argv.
                child.stdin.write(f'url = "{url}"\n'.encode("ascii"))
                child.stdin.close()
                with selectors.DefaultSelector() as ready:
                    ready.register(child.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not ready.select(remaining):
                            raise TimeoutError
                        chunk = os.read(child.stdout.fileno(), min(65536, wire_limit + 1 - len(payload)))
                        if not chunk:
                            break
                        payload.extend(chunk)
                        if len(payload) > wire_limit:
                            raise OSError
                if child.wait(timeout=max(0, deadline - time.monotonic())):
                    raise OSError
            finally:
                if child.returncode is None:
                    child.kill()
    except (OSError, subprocess.SubprocessError):
        # A status or body from a failed transfer cannot settle the pending effect.
        raise OSError("desk response unavailable") from None
    parts = payload.rsplit(b"\n", 3)
    if len(parts) != 4 or parts[3] or not re.fullmatch(rb"[1-5][0-9]{2}", parts[1]):
        raise OSError("desk response unavailable")
    body, status, retry_after, _ = parts
    if len(body) > _LEASE_REPLY_LIMIT:
        raise OSError("desk response unavailable")
    return Reply(int(status), retry_after.decode("latin-1") or None, bytes(body))


def lease_info(data):
    lease = data.get("lease")
    require(isinstance(lease, dict) and uuid_ok(lease.get("id")), "invalid lease identity")
    try:
        dt = datetime.fromisoformat(lease["expires_at"])
        require(dt.tzinfo is not None, "invalid lease expiration")
        return lease["id"], dt.timestamp()
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        raise DeskError("invalid lease expiration") from None


def grant(data):
    gap = data.get("gap")
    require(isinstance(gap, dict) and valid_gap(gap.get("id")), "invalid grant gap")
    name = gap["id"].replace("-", "_")
    require(gap.get("file") == _proof_path(gap["id"]) and
            gap.get("module") == f"PEqualNP.Outside.{name}", "grant gap, path and module do not match")
    require(isinstance(gap.get("statement"), str) and gap["statement"].strip()
            and isinstance(gap.get("imports"), list) and all(isinstance(i, str) for i in gap["imports"]),
            "incomplete grant")
    token, expiry = lease_info(data)
    return gap["id"], token, expiry


def _release_program(reason, program):
    if reason == "exhausted":
        require(isinstance(program, str) and re.fullmatch(r"[0-9a-fA-F]{64}", program),
                "exhausted requires --program with a SHA-256 digest")
        return program.lower()
    require(program is None, "--program is only for exhausted")
    return None


def _has_lead_jobs(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_job'").fetchone() is not None


def _publication_busy(db, token):
    return _has_lead_jobs(db) and db.execute(
        "SELECT 1 FROM lead_job WHERE lease=? AND phase IN ('push_pending','pushed','pr_wait','pr_pending')", (token,)
    ).fetchone() is not None


def _queue_release(db, gap, reason, program, now):
    program = _release_program(reason, program)
    row = db.execute("SELECT id FROM lease WHERE gap=? AND closed IS NULL", (gap,)).fetchone()
    require(row is not None, "gap is not held")
    token = row["id"]
    require(not _publication_busy(db, token), "target has a publication in progress")
    # A beat in flight (or uncertain) still fences the release itself. Let the
    # operator record intent now; a confirmed loss will clear it with the lease.
    require(not db.execute(
        "SELECT 1 FROM request WHERE outcome IS NULL AND lease=? AND action!='beat'", (token,)
    ).fetchone(), "target has an unresolved release")
    existing = db.execute("SELECT reason,program FROM release_queue WHERE lease=?", (token,)).fetchone()
    if existing is not None:
        require(tuple(existing) == (reason, program), "different release decision already queued for this lease")
        return
    db.execute("INSERT INTO release_queue(lease,reason,program,queued) VALUES(?,?,?,?)",
               (token, reason, program, now))


def held(db):
    return db.execute("SELECT id,gap FROM lease WHERE closed IS NULL").fetchall()


def close_lease(db, req, why):
    changes = db.execute("""
        UPDATE lease SET closed=? WHERE id=? AND gap=?
        AND (closed IS NULL OR (? IN ('beat','release') AND closed='superseded'))
    """, (why, req["lease"], req["gap"], req["action"] if "action" in req.keys() else None)).rowcount
    require(changes == 1, "target no longer held; cannot apply reply")
    db.execute("DELETE FROM release_queue WHERE lease=?", (req["lease"],))


def response_object(raw):
    try:
        obj = json.loads(raw) if raw is not None else None
    except (ValueError, RecursionError):
        obj = None
    return obj if isinstance(obj, dict) else None


def _selected_take(body, level, handle, *, empty, throttled=False):
    def matches(data, **fields):
        return all(data.get(key, value) == value for key, value in fields.items())

    def owner(data):
        return matches(data, handle=handle, owner=handle, owner_handle=handle)

    def marked(data, granted):
        return data.get("granted", granted) is granted

    require(isinstance(body, dict) and owner(body) and marked(body, not empty),
            "selected take response has conflicting binding")
    if empty:
        require(all(body.get(key) is None for key in ("gap", "lease", "gap_id", "lease_id", "grant"))
                and (throttled or body.get("error") is None)
                and type(body.get("paused", False)) is bool,
                "selected empty response carries possible grant")
        return

    gap, lease = body.get("gap"), body.get("lease")
    require(isinstance(gap, dict) and isinstance(lease, dict), "selected take is missing its grant")
    terms = lease.get("terms")
    actual_level = terms.get("level") if isinstance(terms, dict) else None
    require(isinstance(terms, dict) and terms.get("kind") == "prove"
            and (actual_level == level if level is not None else actual_level in ("warmup", "solid", "hard", "open")),
            "take did not grant a supported prove level")
    bound = lease.get("gap")
    fields = (body, gap, lease, terms)
    if level is None and isinstance(bound, dict):
        fields += (bound,)
    for data in fields:
        require(owner(data) and marked(data, True) and matches(data, kind="prove", level=actual_level)
                and data.get("sharded", False) is False
                and (data.get("shards") is None or type(data["shards"]) is int and data["shards"] == 1)
                and all(data.get(key) is None for key in
                        ("shard", "shard_id", "shard_index", "shard_count", "shard_total")),
                "selected take has contradictory or sharded grant details")
        if level is None:
            require(data.get("shards") is None and not data.get("shard_spec")
                    and matches(data, gap_id=gap.get("id"), lease_id=lease.get("id")),
                    "default prove take returned a conflicting or sharded assignment")
    require(matches(body, gap_id=gap.get("id"), lease_id=lease.get("id"))
            and matches(lease, gap_id=gap.get("id"), lease_id=lease.get("id")),
            "selected take has conflicting lease or gap identity")
    if "gap" in lease:
        require(bound == gap.get("id") or isinstance(bound, dict) and bound.get("id") == gap.get("id")
                and owner(bound), "selected take has a conflicting nested gap")
    if level is None:
        try:
            _receipt_fields(body)
        except BriefError:
            raise DeskError("default prove receipt cannot be prepared") from None


def _captured_proof_identity(original, known_token, known_gap):
    lease = original.get("lease")
    fields = (original, original.get("gap"), lease)
    if isinstance(lease, dict):
        bound = lease.get("gap")
        fields += (lease.get("terms"), bound)
        bound_id = bound.get("id") if isinstance(bound, dict) else bound
    else:
        bound_id = None
    tokens = {k for k in (known_token, *(d.get("lease_id") for d in fields if isinstance(d, dict))) if uuid_ok(k)}
    gaps = {k for k in (known_gap, bound_id, *(d.get("gap_id") for d in fields if isinstance(d, dict))) if valid_gap(k)}
    require(len(tokens) <= 1 and len(gaps) <= 1, "conflicting captured proof identities require reconciliation")
    return next(iter(tokens), None), next(iter(gaps), None)


def apply_reply(db, req, reply, received, a, now, *, level=None, proof_default=False, research=None):
    """Apply one correlated response in the caller's transaction. Return result and CLI code."""
    action = req["action"]
    if reply.status == 429:
        body = response_object(reply.body)
        require(not body or not (body.get("lease") or body.get("gap")), "throttle response carries possible grant")
        if action == "release":
            require(not body or "released" not in body, "throttle response carries possible release")
        if level is not None or proof_default:
            _selected_take(body, level, a["handle"], empty=True, throttled=True)
        return "rate_limited", 1
    if reply.status == 410 and action in ("beat", "release"):
        close_lease(db, req, "gone")
        return "gone", 1
    require(200 <= reply.status < 300, "inconclusive HTTP status")
    body = response_object(reply.body)
    require(isinstance(body, dict), "missing or invalid reply body")
    if action == "next":
        if level is not None or proof_default:
            require(reply.status == 200, "selected take did not return HTTP 200")
            _selected_take(body, level, a["handle"], empty="gap" in body and body["gap"] is None)
        if "gap" in body and body["gap"] is None and body.get("lease") is None:
            return "empty", 1
        gap, token, expiry = grant(body)
        require(token not in a["retired"], "duplicate or retired lease identity")
        requested = req["gap"] if "gap" in req.keys() else None
        require(requested is None or gap == requested, "named next granted a different gap")
        existing = db.execute("SELECT receipt FROM lease WHERE id=? AND gap=? AND closed IS NULL",
                              (token, gap)).fetchone()
        if existing:
            require(research is None, "Research take returned an independently held lease")
            old = json.loads(existing[0])
            if proof_default:
                old_terms, terms = old["lease"].get("terms"), body["lease"]["terms"]
                require(isinstance(old_terms, dict) and (old_terms.get("kind"), old_terms.get("level"))
                        == (terms["kind"], terms["level"]), "held proof returned with different immutable terms")
            assigned = ("file", "module", "statement", "imports", "kind", "shard_spec")
            if (all(old["gap"].get(k) == body["gap"].get(k) for k in assigned)
                    and all(old.get(k) == body.get(k) for k in ("shard", "shards"))):
                return "already_held", 1
        require(not db.execute(
            "SELECT id FROM lease WHERE id=? UNION ALL SELECT id FROM retired WHERE id=?", (token, token)).fetchone(),
            "duplicate or retired lease identity")
        fences = {r["lease"]: r for r in _lease_fences(db)}
        active = held(db)
        for old in active:
            if old["gap"].replace("-", "_") != gap.replace("-", "_"):
                continue
            fence = fences.get(old["id"])
            # A fresh generation can replace the old local binding without
            # resolving its old request or claiming the remote release landed.
            require(old["gap"] == gap and fence is not None
                    and (fence["action"] == "release" or fence["expiry"] <= now) and expiry > now
                    and requested is None and "sent" in req.keys() and req["sent"] > fence["sent"], "duplicate gap")
            db.execute("UPDATE lease SET closed='superseded' WHERE id=? AND closed IS NULL", (old["id"],))
        # Admission limits decide whether to send next, not whether to own an
        # already returned grant. Keep its receipt even if a limit just fell.
        db.execute("INSERT INTO lease(id,gap,expiry,receipt) VALUES(?,?,?,?)", (token, gap, expiry, reply.body))
        if research is not None:
            changed = db.execute("UPDATE research_intake SET lease=? WHERE request=? AND signal=? AND lease IS NULL",
                                 (token, req["id"], research)).rowcount
            require(changed == 1, "Research request has no unlinked attempt")
        elif requested is not None:
            # A historical named request can still be recovered in place.
            changed = db.execute("UPDATE named_intent SET granted_lease=? WHERE request=?",
                                 (token, req["id"])).rowcount
            require(changed == 1, "named request has no linked review")
        if _publication_fenced(a, gap):
            # Preserve the actual new lease and queue its exact release in
            # the same transaction, before preparation can observe a grant.
            _queue_release(db, gap, "other", None, received)
            return "fenced grant queued for release " + gap, 1
        return "grant " + gap, 0 if expiry > now else 1
    if action == "beat":
        token, expiry = lease_info(body)
        require(token == req["lease"], "beat acknowledged a different lease")
        changes = db.execute("UPDATE lease SET expiry=?,beat=? WHERE id=? AND gap=? AND closed IS NULL",
                             (expiry, received, token, req["gap"])).rowcount
        if not changes and db.execute("SELECT 1 FROM lease WHERE id=? AND gap=? AND closed='superseded'",
                                      (token, req["gap"])).fetchone():
            return "superseded_renewal", 1
        require(changes == 1, "target no longer held; cannot apply beat")
        return (f"renewed {req['gap']} until {expiry:.0f}", 0) if expiry > now else ("renewal_expired", 1)
    require(body.get("released") == req["gap"] and body.get("reason") == req["reason"],
            "release acknowledgment does not match request")
    close_lease(db, req, req["reason"])
    return "released", 0


@contextmanager
def _reply_savepoint(db):
    # SQLite resolves duplicate names to the innermost active savepoint.
    db.execute("SAVEPOINT apply_desk_reply")
    try:
        yield
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK TO apply_desk_reply")
            db.execute("RELEASE apply_desk_reply")
        raise
    else:
        db.execute("RELEASE apply_desk_reply")


def _strict_desk_object(raw):
    if raw is None:
        return None
    try:
        return research_signal.read_object(raw)
    except (ValueError, RecursionError):
        return None


def _record_recovered_value(db, body, raw, a, received):
    # A valid pathless value lease is custody for return, not a proof receipt.
    gap, lease = body["gap"], body.get("lease")
    token, expiry = lease_info(body)
    terms = lease.get("terms")
    gap_id = gap.get("id")
    require(valid_gap(gap_id) and isinstance(terms, dict) and terms.get("kind") == "value"
            and terms.get("level") in ("warmup", "solid", "hard", "open")
            and gap.get("level", terms["level"]) == terms["level"]
            and gap.get("file_form") == f"lean/PEqualNP/Outside/V_{gap_id[2:].replace('-', '_')}__k<k>.lean"
            and all(gap.get(k) is None for k in ("file", "module", "statement", "shard_spec"))
            and isinstance(gap.get("imports"), list) and all(isinstance(x, str) for x in gap["imports"])
            and isinstance(gap.get("template"), str) and type(gap.get("value_holes")) is int
            and 1 <= gap["value_holes"] == gap["template"].count("@@VALUE@@")
            and type(gap.get("value_max")) is int and 0 <= gap["value_max"] <= 9999,
            "invalid recovered value grant")
    require(all(
        data.get("kind", "value") == "value"
        and all(data.get(key, a["handle"]) == a["handle"] for key in ("handle", "owner", "owner_handle"))
        and data.get("gap_id", gap_id) == gap_id and data.get("lease_id", token) == token
        and data.get("granted", True) is True and data.get("sharded", False) is False
        and all(data.get(key) is None for key in ("shard", "shards", "shard_id", "shard_index",
                                                  "shard_count", "shard_total"))
        for data in (body, gap, lease, terms)
    ) and lease.get("gap", gap_id) == gap_id and body.get("error") is None,
        "recovered value receipt has a conflicting binding")
    require(token not in a["retired"] and not db.execute("""
        SELECT 1 FROM lease WHERE id=? OR (gap=? AND closed IS NULL)
        UNION ALL SELECT 1 FROM retired WHERE id=?
    """, (token, gap_id, token)).fetchone(), "recovered value conflicts with existing custody")
    db.execute("INSERT INTO lease(id,gap,expiry,receipt) VALUES(?,?,?,?)", (token, gap_id, expiry, raw))
    _queue_release(db, gap_id, "wrong_kind", None, received)
    return "wrong_kind"


def _finish_restart_take(db, req, original, reply, received, a, now, evidence):
    body = _strict_desk_object(reply.body)
    require(body is not None and number(received) and req["sent"] <= received <= now,
            "invalid captured recovery take response")
    outcome_message = None
    if reply.status == 429:
        _selected_take(body, None, a["handle"], empty=True, throttled=True)
        outcome, code = "rate_limited", 1
    else:
        require(reply.status == 200 and body.get("error") is None, "inconclusive recovery take status")
        gap = body.get("gap")
        if isinstance(gap, dict) and gap.get("kind") == "value":
            outcome, code = _record_recovered_value(db, body, reply.body, a, received), 1
        else:
            outcome, code = apply_reply(db, req, reply, received, a, now, proof_default=True)
        # The readback can itself issue a grant. Never attribute its receipt
        # to the earlier 503; reconcile only a complete present custody count.
        count = body.get("holding")
        known = held(db)
        # A stale local lease cannot stand in for an unobserved remote hold.
        # Except for the exact returned grant, known generations must not
        # have an uncertain action or a contrary readback.
        returned = body.get("lease")
        token = returned.get("id") if isinstance(returned, dict) else None
        uncertain = db.execute("""
            SELECT 1 FROM lease l WHERE l.closed IS NULL AND l.id IS NOT ?
            AND (l.expiry<=? OR EXISTS (
                SELECT 1 FROM request r WHERE r.lease=l.id AND r.outcome IS NULL
            ) OR EXISTS (
                SELECT 1 FROM intake_restart_readback k JOIN request r ON r.id=k.request
                WHERE k.original=? AND r.lease=l.id AND r.outcome='restart_lease_ended'
            ))
        """, (token, received, original)).fetchone()
        if (type(count) is int and count == len(known)
                and body.get("paused", False) is False and uncertain is None):
            observation = json.dumps({"recovery_request": req["id"], "authority": _RESTART_AUTHORITY,
                                      "original_outcome": "unknown", "holding": count})
            db.execute("UPDATE request SET outcome='holdings_observed',evidence=? WHERE id=? AND outcome IS NULL",
                       (observation, original))
        else:
            outcome_message = f"restart take {outcome}; holdings not reconciled"
    floor = max(received + _poll_delay(body if reply.status != 429 else None),
                _server_retry_at(reply.status, received, body))
    db.execute("UPDATE request SET outcome=?,floor=?,evidence=? WHERE id=?", (outcome, floor, evidence, req["id"]))
    return code, outcome_message or f"restart take {outcome}"

def finish(db, req, reply, received, a, now, evidence=None, *, work=None):
    with _reply_savepoint(db):
        if req["action"] == "next":
            recovery = db.execute("SELECT original FROM intake_restart_readback WHERE request=?",
                                  (req["id"],)).fetchone()
            if recovery is not None:
                return _finish_restart_take(db, req, recovery[0], reply, received, a, now, evidence)
        policy = (db.execute("""SELECT l.level,p.request,s.signal,s.header,i.mode,s.lease FROM request r
                    LEFT JOIN request_ordinary_level l ON l.request=r.id
                    LEFT JOIN request_proof_default p ON p.request=r.id
                    LEFT JOIN request_intake i ON i.request=r.id
                    LEFT JOIN research_intake s ON s.request=r.id WHERE r.id=?""",
                    (req["id"],)).fetchone() if req["action"] == "next" else None)
        research = policy[2] if policy else None
        if research is not None:
            require(policy[0] is None and policy[1] and policy[4] == "named" and policy[5] is None
                    and valid_gap(req["gap"]) and req["lease"] is None, "invalid Research request policy")
            body = None
            if reply.status in (200, 429) and reply.body is not None:
                try:
                    body = research_signal.read_object(reply.body)
                except (ValueError, RecursionError):
                    raise DeskError("ambiguous captured Research response") from None
            if reply.status == 200 and body is not None and body.get("gap") is not None:
                # Verify the immutable artifact, not current intake readiness:
                # a later accepted pin cannot reinterpret a transmitted take.
                artifact = research_signal.artifact(work, research) if work is not None else None
                require(artifact is not None and research_signal.canonical(artifact[0]) == policy[3]
                        and research_signal.matches_grant(artifact[0], body),
                        "Research grant does not match the original signal")
        outcome, code = apply_reply(db, req, reply, received, a, now,
                                    level=policy[0] if policy else None,
                                    proof_default=bool(policy and policy[1]), research=research)
        body = response_object(reply.body) if req["action"] == "next" or outcome == "rate_limited" else None
        delay = _poll_delay(body if reply.status != 429 else None) if req["action"] == "next" else SPACING
        floor = max(received + delay, _server_retry_at(reply.status, received, body))
        message = f"empty ({delay}-second poll)" if outcome == "empty" else outcome
        db.execute("UPDATE request SET outcome=?, floor=?, evidence=? WHERE id=?",
                   (outcome, floor, evidence, req["id"]))
    return code, message


def _ready_research(work, active, a):
    signal = research_signal.activation_signal(work)
    if signal is None:
        return None
    path = (work / "desk" / "state.sqlite3").absolute().as_uri()
    try:
        with closing(sqlite3.connect(path + "?mode=ro", uri=True, timeout=0.05)) as db:
            if db.execute("SELECT 1 FROM research_intake LIMIT 1").fetchone():
                return None
    except sqlite3.Error:
        return None
    excluded = {row["gap"] for row in active}
    excluded.update(a.get("legacy_fences", {}).get("publication_gaps", ()))
    selected = research_signal.ready(work, signal, excluded=excluded)
    if selected is None:
        return None
    row, _ = selected
    return row["id"], row["unit"], research_signal.canonical(row)


def dispatch(db, args, a, clock, transport, *, schedule_work=None, reply_sleep=None):
    action, now = args.command, clock()
    scheduled = schedule_work is not None
    active = held(db)
    require(all(r["id"] not in a["retired"] for r in active), "handoff conflicts with locally held lease")
    target = reason = gap = selector = None
    proof_default = False
    isolated = set()
    if action == "next":
        fences = _lease_fences(db) if scheduled else ()
        isolated = _isolated_requests(db, fences) if scheduled else set()
        if not scheduled:
            limit = _intake_capacity(db, a)["effective"]
            require(limit is not None, "runnable worker capacity unavailable")
            require(_slots_used(active, _pending_takes(db)) < limit, "intake capacity occupied or uncertain")
        require(not _blocking_pending(db, isolated), "reconcile other pending requests first")
        carried = a.get("legacy_fences", {}).get("another", False)
        require(not (isolated or carried) or not args.hard,
                "only ordinary intake while legacy or isolated requests are fenced")
        params = {"handle": HANDLE}
        if active or isolated or carried:
            params["another"] = "1"
        proof_default = not args.hard and getattr(args, "proof_default", False)
        if args.hard:
            params["hard"] = "1"
        else:
            params["kind"] = "prove"
            if not proof_default:
                selector = getattr(args, "level", None) or "solid"
                require(selector in ("solid", "warmup"), "invalid ordinary take level")
                params["level"] = selector
    else:
        gap = args.gap
        target = next((r["id"] for r in active if r["gap"] == gap), None)
        require(target is not None, "gap is not held")
        require(not db.execute("SELECT 1 FROM request WHERE outcome IS NULL AND lease=?", (target,)).fetchone(),
                "target has an unresolved request")
        params = {"lease": target}
        if action == "release":
            reason = args.reason
            params["reason"] = reason
            program = _release_program(reason, args.program)
            if program is not None:
                params["program"] = program
    if action == "release":
        floor = _address_retry_at(db)
    else:
        floor = _turn_at(db, a["not_before"])
        if action == "next":
            floor = max(floor, _poll_at(db))
    require(now >= floor, f"retry floor: wait {math.ceil(max(0, floor - now))} seconds")
    rid = secrets.token_hex(12)
    with db:
        research = None
        db.execute("BEGIN IMMEDIATE")
        if action == "release":
            require(not _publication_busy(db, target), "target has a publication in progress")
            # Keep the exact queued decision while its request is in flight.
            # Pending fences it; only a definitive rejection makes it runnable again.
            queued = db.execute("SELECT reason,program FROM release_queue WHERE lease=?", (target,)).fetchone()
            require(queued is None or tuple(queued) == (reason, program),
                    "different release decision already queued for this lease")
            retry_at = db.execute("""
                SELECT max(floor) FROM request WHERE lease=? AND action='release' AND outcome='rate_limited'
            """, (target,)).fetchone()[0]
            if retry_at is not None and now < retry_at:
                if scheduled:
                    raise _ScheduleChanged
                raise DeskError(f"release retry floor: wait {math.ceil(retry_at - now)} seconds")
        elif _latched_stop(db):
            raise _UpstreamStopped(_STOPPED)
        if action == "next" and _draining(db):
            if scheduled:
                raise _ScheduleChanged
            raise DeskError("new grants paused for drain")
        if scheduled and action == "next":
            now = clock()
            plan = _schedule_plan(status(schedule_work, now, _read_ref=False), now)
            if plan.action is None or plan.action.command != "next":
                raise _ScheduleChanged
            if proof_default and not (isolated or carried or plan.action.ordinary_only):
                chosen = getattr(args, "research_offer", None)
                if chosen is not None:
                    signal, unit, header = chosen
                    if (research_signal.activation_signal(schedule_work) == signal and not _publication_fenced(a, unit)
                            and all(r["gap"].replace("-", "_") != unit.replace("-", "_") for r in active)
                            and not db.execute("SELECT 1 FROM research_intake LIMIT 1").fetchone()):
                        research, gap = signal, unit
                        params.update(gap=gap, have="proof")
        db.execute("INSERT INTO request(id,action,gap,lease,reason,sent,floor) VALUES(?,?,?,?,?,?,?)",
                   (rid, action, gap, target, reason, now, now))
        if action == "next":
            intake_mode = "named" if research is not None else "hard" if args.hard else "ordinary"
            db.execute("INSERT INTO request_intake VALUES (?,?)", (rid, intake_mode))
            if selector is not None:
                db.execute("INSERT INTO request_ordinary_level VALUES (?,?)", (rid, selector))
            elif proof_default:
                db.execute("INSERT INTO request_proof_default VALUES (?)", (rid,))
            if research is not None:
                db.execute("INSERT INTO research_intake(signal,request,header) VALUES (?,?,?)",
                           (research, rid, header))
        req = db.execute("SELECT * FROM request WHERE id=?", (rid,)).fetchone()
    try:
        reply = transport(action, params)
    except (OSError, http.client.HTTPException):
        if scheduled and action == "next" and intake_mode == "ordinary":
            _write_after_reply(db, reply_sleep, lambda: _quarantine_next(db, rid, clock()))
        raise _UncertainRequest(f"request {rid} uncertain; obtain desk evidence before recovery") from None
    received = clock()
    # Retain the original response before interpreting it. Recovery can
    # apply the exact correlated reply once even if this process stops here.
    _capture_reply(db, rid, reply, received, reply_sleep)
    try:
        return _write_after_reply(db, reply_sleep,
                                  lambda: finish(db, req, reply, received, a, clock(), work=schedule_work))
    except DeskError as exc:
        raise _UncertainRequest(f"request {rid} uncertain: {exc}; reconcile first") from None


def _empty_board(path, after, now):
    raw = _private_bytes(path)
    board = json.loads(raw)
    require(isinstance(board, dict), "expected a board object")
    try:
        updated = datetime.fromisoformat(board["updated_at"])
        require(updated.tzinfo is not None and after < updated.timestamp() <= now,
                "board must postdate the failed response")
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        raise DeskError("invalid board timestamp") from None
    gaps, open_gaps, held_now = (board.get(key) for key in ("gaps", "open_gaps", "held_now"))
    require(isinstance(gaps, list) and type(open_gaps) is int and len(gaps) == open_gaps
            and type(held_now) is int, "incomplete desk board")
    seen = set()
    counted = 0
    for row in gaps:
        require(isinstance(row, dict) and valid_gap(row.get("id")) and row["id"] not in seen,
                "invalid or duplicate board gap")
        seen.add(row["id"])
        count, holders = row.get("held"), row.get("holders")
        require(type(count) is int and isinstance(holders, list) and len(holders) == count,
                "incomplete board holder list")
        for holder in holders:
            name = holder.get("handle") if isinstance(holder, dict) else None
            require(isinstance(name, str) and name and name == name.strip(), "unnamed board holder")
            require(name.casefold() != HANDLE.casefold(), "board still reports a holding for this handle")
        counted += count
    require(counted == held_now, "board holder total does not reconcile")
    return {"source": "https://pequalnp.com/desk/board", "handle": HANDLE, "path": str(path.resolve()),
            "sha256": sha256(raw).hexdigest(), "updated_at": board["updated_at"],
            "open_gaps": open_gaps, "held_now": held_now}


def _recover_empty_holding(db, req, path, now):
    require(req["action"] == "next" and req["status"] == 500 and req["received"] is not None
            and req["body"] == b"error code: 1101\n", "board recovery requires a captured Worker 1101 next reply")
    require(not held(db) and not db.execute(
        "SELECT 1 FROM request WHERE outcome IS NULL AND id!=?", (req["id"],)
    ).fetchone(), "board recovery requires no open leases or other pending requests")
    evidence = _empty_board(path, req["received"], now)
    with db:
        db.execute("UPDATE request SET outcome='empty_holding',evidence=? WHERE id=?",
                   (json.dumps(evidence), req["id"]))
    return 0, "reconciled: empty_holding"


def _recover_expired_release_and_quarantine(db, args, now):
    pending = {row["id"]: row for row in db.execute("SELECT * FROM request WHERE outcome IS NULL")}
    require(args.request != args.release_request and pending.keys() == {args.request, args.release_request}
            and _quarantine_rows(db) == [args.request], "pending requests do not match the exact quarantined pair")
    release = pending[args.release_request]
    require(release["action"] == "release" and release["status"] == 500 and release["received"] is not None
            and release["body"] == b"error code: 1101\n", "need the exact captured Worker 1101 release")
    leases = db.execute("SELECT id,gap,expiry FROM lease WHERE closed IS NULL").fetchall()
    require(len(leases) == 1 and (leases[0]["id"], leases[0]["gap"]) == (release["lease"], release["gap"])
            and not _publication_busy(db, release["lease"]), "unexpected holding or publication in progress")
    raw = _private_bytes(args.headers)
    lines = raw.decode("latin-1").splitlines()
    require(bool(lines) and re.fullmatch(r"HTTP/\S+ 200(?: .*)?", lines[0]) is not None,
            "need the HTTP 200 headers from the same no-store capture")
    fields = [(key.lower(), value.strip()) for key, _, value in (line.partition(":") for line in lines[1:])]
    dates = [value for key, value in fields if key == "date"]
    cache = [value.lower() for key, value in fields if key == "cache-control"]
    require(len(dates) == 1 and cache == ["no-store"], "need a dated, noncached board response")
    try:
        date = parsedate_to_datetime(dates[0])
        require(date.tzinfo is not None, "board response date must include a time zone")
        observed = date.timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        raise DeskError("invalid board response date") from None
    last = db.execute("SELECT max(coalesce(received,sent)) FROM request").fetchone()[0]
    require(max(leases[0]["expiry"], last) < observed <= now and now - observed <= 60,
            "board response must be fresh and postdate the recorded expiry and last desk call")
    evidence = _empty_board(args.board, release["received"], observed)
    evidence.update(headers=str(args.headers.resolve()), headers_sha256=sha256(raw).hexdigest(),
                    observed_at=observed)
    close_lease(db, release, "inactive")
    db.execute("INSERT OR IGNORE INTO retired(id) VALUES(?)", (release["lease"],))
    db.execute("UPDATE request SET outcome='empty_holding',evidence=? WHERE id IN (?,?)",
               (json.dumps(evidence), args.request, args.release_request))
    return 0, "reconciled both requests: empty_holding"


def _finish_saved_reply(db, req, a, now, *, work):
    return finish(db, req, Reply(req["status"], None, req["body"]), req["received"], a, now, work=work)


def _resume_saved_replies(db, a, now, work, attempted):
    if _latched_stop(db) or _observed_stop(work):
        return
    # Ordinary non-success replies stay on the operator recovery path.
    # A validated recovery throttle records backpressure, not custody.
    rows = db.execute("""
        SELECT * FROM request r WHERE r.outcome IS NULL
        AND (r.status BETWEEN 200 AND 299 OR (
            r.status=429 AND r.action='next'
            AND EXISTS (SELECT 1 FROM intake_restart_readback k WHERE k.request=r.id)
        )) ORDER BY r.sent,r.id
    """).fetchall()
    for req in rows:
        rid = req["id"]
        if rid in attempted:
            continue
        try:
            require(number(req["received"]) and req["sent"] <= req["received"] <= now
                    and isinstance(req["body"], bytes), "incomplete saved reply")
            require(req["lease"] not in a["retired"], "saved reply targets a retired lease")
            # Do not auto-apply an object with duplicate keys or other ambiguous syntax.
            try:
                research_signal.read_object(req["body"])
            except (ValueError, RecursionError):
                raise DeskError("invalid or ambiguous saved reply") from None
            # Keep the recovery attempt atomic even though rejection is
            # handled here and the scheduler continues using the writer.
            with db, _reply_savepoint(db):
                _, message = _finish_saved_reply(db, req, a, now, work=work)
        except DeskError:
            # A rejected reply stays fenced. SQLITE_BUSY isn't a rejection.
            attempted.add(rid)
            print(f"saved reply for request {rid} still pending; reconcile first", file=sys.stderr, flush=True)
        else:
            print(f"recovered saved reply for request {rid}: {message}", file=sys.stderr, flush=True)


def recover(db, args, a, now, *, work=None):
    req = db.execute("SELECT * FROM request WHERE id=? AND outcome IS NULL", (args.request,)).fetchone()
    require(req is not None, "unknown or already reconciled request")
    if req["status"] is not None:
        try:
            return _finish_saved_reply(db, req, a, now, work=work)
        except DeskError:
            if args.evidence is None and args.board is None:
                raise
    if args.board is not None:
        return _recover_empty_holding(db, req, args.board, now)
    require(args.evidence is not None, "no usable captured reply; need --evidence (see recover --help)")
    data = private_json(args.evidence)
    require(all(k in data and data[k] == req[k] for k in ("action", "gap", "lease"))
            and data.get("handle") == HANDLE and data.get("request") == req["id"]
            and isinstance(data.get("source"), str) and data["source"].strip()
            and number(data.get("observed_at")) and req["sent"] <= data["observed_at"] <= now,
            "evidence does not identify this request, source and observation time")
    evidence = json.dumps(data, ensure_ascii=False)
    disposition = data.get("outcome")
    original = response_object(req["body"]) or {}
    original_lease = original.get("lease")
    original_gap = original.get("gap")
    known_token = original_lease.get("id") if isinstance(original_lease, dict) else None
    known_gap = original_gap.get("id") if isinstance(original_gap, dict) else None
    proof_default = req["action"] == "next" and db.execute(
        "SELECT 1 FROM request_proof_default WHERE request=?", (req["id"],)).fetchone() is not None
    if proof_default:
        known_token, known_gap = _captured_proof_identity(original, known_token, known_gap)

    def match_original(token, gap):
        if req["action"] == "next":
            require((not uuid_ok(known_token) or token == known_token) and
                    (not valid_gap(known_gap) or gap == known_gap), "evidence conflicts with captured grant identity")

    if disposition == "reply":
        require(req["status"] is None or not db.execute("SELECT 1 FROM research_intake WHERE request=?",
                                                       (req["id"],)).fetchone(),
                "cannot replace a captured Research reply; reconcile the exact original effect")
        require(type(data.get("status")) is int and 100 <= data["status"] <= 599
                and "body" in data and (data.get("retry_after") is None or isinstance(data["retry_after"], str)),
                "invalid response evidence")
        if req["action"] == "next" and (uuid_ok(known_token) or valid_gap(known_gap)):
            require(200 <= data["status"] < 300 and isinstance(data["body"], dict),
                    "response evidence conflicts with captured grant")
            gap, token, _ = grant(data["body"])
            match_original(token, gap)
        reply = Reply(data["status"], data.get("retry_after"), json.dumps(data["body"], ensure_ascii=False).encode())
        return finish(db, req, reply, data["observed_at"], a, now, evidence, work=work)
    require(disposition in ("not_applied", "inactive"), "unrecognized evidence disposition")
    named = req["action"] == "next" and req["gap"] is not None
    captured_identity = uuid_ok(known_token) or valid_gap(known_gap)
    require(not ((named or proof_default) and captured_identity and disposition == "not_applied"),
            "captured named or default prove grant requires exact inactivity evidence")
    with db:
        if disposition == "inactive":
            token, gap = data.get("affected_lease"), data.get("affected_gap")
            require(uuid_ok(token) and valid_gap(gap), "missing inactive lease identity")
            match_original(token, gap)
            if req["action"] != "next":
                require((token, gap) == (req["lease"], req["gap"]), "inactive evidence targets another lease")
            elif named and not captured_identity:
                require(gap == req["gap"], "inactive evidence targets another gap")
            row = db.execute("SELECT gap FROM lease WHERE id=?", (token,)).fetchone()
            require(row is None or row[0] == gap, "inactive evidence conflicts with recorded identity")
            require(not (req["action"] == "next" and row is not None and known_token != token),
                    "cannot retire an independently recorded grant from an uncertain next")
            db.execute("UPDATE lease SET closed='inactive' WHERE id=? AND closed IS NULL", (token,))
            db.execute("DELETE FROM release_queue WHERE lease=?", (token,))
            db.execute("INSERT OR IGNORE INTO retired(id) VALUES(?)", (token,))
        elif req["action"] == "release":
            # As before, operator reconciliation is not an automatic retry.
            db.execute("DELETE FROM release_queue WHERE lease=?", (req["lease"],))
        db.execute("UPDATE request SET outcome=?,evidence=? WHERE id=?", (disposition, evidence, req["id"]))
    return 0, "reconciled: " + disposition


def export_receipt(db, work, gap):
    if os.path.lexists(work / "authority.json"):
        require_unfenced_publication(work, gap)
    row = db.execute("SELECT receipt FROM lease WHERE gap=? AND closed IS NULL", (gap,)).fetchone()
    require(row is not None, "gap is not held")
    path = work / "desk" / (gap + ".json")
    fd, name = tempfile.mkstemp(dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(row[0])
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return str(path)


def _native_phase(db, lease):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_dispatch'").fetchone():
        row = db.execute("SELECT phase FROM native_dispatch WHERE lease=?", (lease,)).fetchone()
        return row["phase"] if row else None
    return None


def _ack_dispatch(db, gap, now, *, run=None):
    if _latched_stop(db):
        raise _UpstreamStopped(_STOPPED)
    row = db.execute("SELECT id FROM lease WHERE gap=? AND closed IS NULL AND expiry>?",
                     (gap, now)).fetchone()
    require(row is not None, "gap is not held and unexpired")
    require(not (db.execute("SELECT 1 FROM sqlite_master WHERE name='research_intake'").fetchone()
                 and db.execute("SELECT 1 FROM research_intake WHERE lease=?", (row["id"],)).fetchone()),
            "Research custody is not a dispatch")
    require(not db.execute("SELECT 1 FROM release_queue WHERE lease=? AND reason='wrong_kind'",
                           (row["id"],)).fetchone(), "unsupported custody is not a dispatch")
    binding = (db.execute("SELECT run FROM lead_job WHERE lease=?", (row["id"],)).fetchone()
               if _has_lead_jobs(db) else None)
    expected = binding["run"] if binding is not None else None
    require(run == expected, "acknowledge the exact prepared run with --run; never acknowledge a reoffer")
    require(_native_phase(db, row["id"]) in (None, "dispatched"),
            "this lease has a native dispatch claim; reconcile its exact attempt")
    db.execute("INSERT OR IGNORE INTO dispatched(lease,at) VALUES(?,?)", (row["id"], now))


@dataclass(frozen=True)
class _SchedulePlan:
    action: argparse.Namespace | None = None
    blocker: str | None = None
    reconsider_at: float | None = None
    gap: str | None = None


def _schedule_plan(state, now):
    if state["authority"] != "authorized":
        return _SchedulePlan(blocker="standby")
    if now < (address_retry_at := state["address_retry_at"]):
        return _SchedulePlan(blocker="retry_floor", reconsider_at=address_retry_at)
    pending = set(state.get("pending_on_active", ()))
    retry = None
    for row in state.get("queued_releases", ()):
        if row["gap"] in pending:
            continue
        if row["retry_at"] is None:
            return _SchedulePlan(argparse.Namespace(command="release", **row), "release_queued", gap=row["gap"])
        if retry is None and now >= row["retry_at"]:
            retry = row

    # Yield to due renewals and one ready take after throttling, but don't let
    # continuous fast intake starve this exact retained release decision.
    plan = _regular_schedule_plan(state, now, pending)
    take_served = (retry is not None and plan.action is not None and plan.action.command == "next"
                   and state["last_next_at"] >= retry["retry_at"])
    if retry is not None and now >= state["turn_at"] and (plan.action is None or take_served):
        return _SchedulePlan(argparse.Namespace(command="release", **retry), "release_retry", gap=retry["gap"])
    return plan


def _regular_schedule_plan(state, now, pending):
    if state.get("upstream_stop"):
        return _SchedulePlan(blocker="upstream_stop")

    turn = state["turn_at"]
    active = state["active"]
    expired = None
    renew = None
    for lease in active:
        gap, expiry, beat = lease["gap"], lease["expiry"], lease["beat"]
        if expiry <= now:
            if not lease.get("release_fenced") and not lease.get("beat_fenced"):
                expired = expired or gap
        elif gap not in pending:
            due = expiry - BEAT_INTERVAL if beat is None else beat + BEAT_INTERVAL
            if now >= min(due, expiry - REQUEST_TIMEOUT):
                candidate = (expiry, gap)
                renew = candidate if renew is None else min(renew, candidate)
    if renew is not None and now >= turn:
        return _SchedulePlan(argparse.Namespace(command="beat", gap=renew[1]), "renewal_due", gap=renew[1])
    isolated = {rid for key in ("quarantined_intake", "fenced_releases", "fenced_beats") for rid in state.get(key, ())}
    blocking = [req["id"] for req in state["pending"] if req["id"] not in isolated]
    if blocking:
        if (len(blocking) == 1 and (restart_at := state.get("restart_intake", {}).get(blocking[0])) is not None
                and not state.get("legacy_intake_fence") and state["intake_armed"]
                and not state.get("intake_draining") and (limit := state["capacity"]["effective"]) is not None
                # A non-another take either returns a holding or takes when
                # none is held. Use the original's reserved slot, not another.
                and _slots_used(active, state["pending"]) - 1 < limit):
            due = max(state["not_before"], restart_at)
            if now >= due:
                return _SchedulePlan(argparse.Namespace(command="restart_take", original=blocking[0]),
                                     "restart_intake_recovery")
            return _SchedulePlan(blocker="pending_request", reconsider_at=due)
        return _SchedulePlan(blocker="pending_request")
    if expired:
        return _SchedulePlan(blocker="expired_lease", gap=expired)
    if not state["intake_armed"]:
        return _SchedulePlan(blocker="disarmed")
    if state.get("intake_draining"):
        return _SchedulePlan(blocker="draining")
    limit = state["capacity"]["effective"]
    if limit is None:
        return _SchedulePlan(blocker="worker_capacity_unavailable")
    if _slots_used(active, state["pending"]) >= limit:
        return _SchedulePlan(blocker="at_capacity")
    if now < state["not_before"]:
        return _SchedulePlan(blocker="retry_floor", reconsider_at=state["not_before"])
    return _SchedulePlan(argparse.Namespace(command="next", hard=False, ordinary_only=bool(isolated)))


def _restart_take_lease_observation(body, lease, handle):
    receipt = _strict_desk_object(lease["receipt"]) or {}
    lease_data = receipt.get("lease")
    terms = lease_data.get("terms") if isinstance(lease_data, dict) else None
    return (body is not None and body.get("error") is None
            and body.get("lease") == lease["id"] and body.get("gap") == lease["gap"]
            and body.get("handle") == handle and type(body.get("live")) is bool
            and isinstance(terms, dict) and body.get("terms") == terms)


def _send_restart_take(db, work, a, original, clock, transport, *, reply_sleep=time.sleep):
    # This runs with the same transport lock and fresh scheduler plan as next.
    # Journal each known holding's exact readback before an unqualified take
    # if several generations are held, as required by the upstream protocol.
    now = clock()
    with db:
        db.execute("BEGIN IMMEDIATE")
        if _latched_stop(db) or _observed_stop(work):
            raise _UpstreamStopped(_STOPPED)
        plan = _schedule_plan(status(work, now, _read_ref=False), now).action
        if plan is None or plan.command != "restart_take" or plan.original != original:
            raise _ScheduleChanged
        leases = held(db)
        require(all(lease["id"] not in a["retired"] for lease in leases), "handoff conflicts with locally held lease")
        probe = None
        if len(leases) > 1:
            probe = db.execute("""
                SELECT l.* FROM lease l WHERE l.closed IS NULL AND NOT EXISTS (
                    SELECT 1 FROM intake_restart_readback k JOIN request r ON r.id=k.request
                    WHERE k.original=? AND r.action='lease' AND r.lease=l.id AND r.gap=l.gap
                      AND r.outcome IN ('restart_lease_observed','restart_lease_ended')
                ) ORDER BY l.expiry,l.gap LIMIT 1
            """, (original,)).fetchone()
        rid = secrets.token_hex(12)
        if probe is None:
            action, params = "next", {"handle": a["handle"]}
            db.execute("INSERT INTO request(id,action,sent,floor) VALUES(?,?,?,?)", (rid, action, now, now))
        else:
            action, params = "lease", {"id": probe["id"]}
            db.execute("""
                INSERT INTO request(id,action,gap,lease,sent,floor,outcome) VALUES(?,?,?,?,?,?,'read_only')
            """, (rid, action, probe["gap"], probe["id"], now, now + RESTART_READBACK_INTERVAL))
        db.execute("INSERT INTO intake_restart_readback VALUES (?,?)", (rid, original))
    req = db.execute("SELECT * FROM request WHERE id=?", (rid,)).fetchone()
    try:
        reply = transport(action, params)
    except (OSError, http.client.HTTPException):
        if probe is None:
            raise _UncertainRequest(f"restart take request {rid} uncertain; reconcile first") from None
        return 1, "restart take lease read unavailable"
    received = clock()
    def capture():
        db.execute("UPDATE request SET received=?,status=?,body=? WHERE id=?",
                   (received, reply.status, reply.body, rid))
        if probe is not None:
            body = _strict_desk_object(reply.body)
            if (reply.status == 200 and now <= received
                    and _restart_take_lease_observation(body, probe, a["handle"])):
                outcome = "restart_lease_observed" if body["live"] else "restart_lease_ended"
                floor = received + SPACING
            elif reply.status == 429 and body is not None and not body.keys() & {"lease", "gap", "live"}:
                outcome = "rate_limited"
                floor = max(received + SPACING, _server_retry_at(reply.status, received, body))
            else:
                outcome, floor = "read_only", received + RESTART_READBACK_INTERVAL
            db.execute("UPDATE request SET outcome=?,floor=? WHERE id=?", (outcome, floor, rid))
    _write_after_reply(db, reply_sleep, capture)
    if probe is not None:
        outcome = db.execute("SELECT outcome FROM request WHERE id=?", (rid,)).fetchone()[0]
        return 1, "restart take " + outcome
    try:
        return _write_after_reply(db, reply_sleep, lambda: finish(db, req, reply, received, a, clock(), work=work))
    except DeskError as exc:
        raise _UncertainRequest(f"restart take request {rid} uncertain: {exc}; reconcile first") from None


def _restart_readback_live(readback, lease, handle, at):
    if (readback is None or readback["status"] != 200 or readback["body"] is None
            or readback["received"] is None or not readback["sent"] <= readback["received"] <= at
            or at - readback["received"] > REQUEST_TIMEOUT):
        return None
    try:
        observed = research_signal.read_object(readback["body"])
    except (ValueError, RecursionError):
        return None
    receipt_lease = (response_object(lease["receipt"]) or {}).get("lease")
    terms = receipt_lease.get("terms") if isinstance(receipt_lease, dict) else None
    if (isinstance(terms, dict) and observed.get("lease") == lease["id"] and observed.get("gap") == lease["gap"]
            and observed.get("handle") == handle and type(observed.get("live")) is bool
            and observed.get("terms") == terms):
        return observed["live"]
    return None


def _settle_restart_releases(db, pending, evidence):
    # Ended custody does not establish whether any earlier release executed.
    db.executemany("UPDATE request SET outcome='inactive',evidence=? WHERE id=? AND outcome IS NULL",
                   ((evidence, request["id"]) for request in pending))


def _recover_restart_release(db, work, a, clock, transport, *, intake_ready=False, reply_sleep=None):
    """Repeat only upstream's explicitly safe release, after exact readback."""
    now = clock()
    if now < _turn_at(db, a["not_before"]):
        return False
    rows = db.execute("SELECT * FROM request WHERE outcome IS NULL ORDER BY sent,id").fetchall()
    probe = None
    for original in rows:
        if not _is_restart_release(original) or original["lease"] in a["retired"]:
            continue
        pending = [r for r in rows if r["lease"] == original["lease"]]
        if pending[0]["id"] != original["id"] or any(
            r["action"] != "release" or r["gap"] != original["gap"] or r["reason"] != original["reason"]
            for r in pending
        ):
            continue
        other = [r for r in pending if not _is_restart_release(r)]
        repeat = None
        if other:
            if len(other) != 1 or other[0]["status"] != 410 or other[0]["id"] != pending[-1]["id"]:
                continue
            repeat = pending.pop()
        lease = db.execute("SELECT * FROM lease WHERE id=? AND gap=?",
                           (original["lease"], original["gap"])).fetchone()
        queued = db.execute("SELECT reason,program FROM release_queue WHERE lease=?",
                            (original["lease"],)).fetchone()
        if lease is not None and lease["closed"] is not None:
            confirmed = db.execute(
                "SELECT id FROM request WHERE lease=? AND gap=? AND action='release' AND reason=? "
                "AND sent>=? AND outcome IN ('released','gone') ORDER BY rowid DESC LIMIT 1",
                (original["lease"], original["gap"], original["reason"], original["sent"])).fetchone()
            if confirmed is not None and repeat is None:
                evidence = json.dumps({"confirmed_release": confirmed["id"], "original_outcome": "unknown"})
                with db:
                    _settle_restart_releases(db, pending, evidence)
                return True
            if lease["closed"] != "superseded":
                continue
        if lease is None:
            continue
        if repeat is not None:
            # Older schedulers could commit the HTTP capture separately before
            # applying it. Recover only a repeat tied to its exact live readback.
            evidence = response_object(repeat["evidence"]) or {}
            readback_id = evidence.get("lease_readback")
            if (not isinstance(readback_id, str) or evidence.get("original_outcome") != "unknown"
                    or evidence.get("authority") != _RESTART_AUTHORITY or repeat["received"] is None
                    or not repeat["sent"] <= repeat["received"] <= now):
                continue
            readback = db.execute("""
                SELECT * FROM request WHERE id=? AND action='lease' AND lease=? AND gap=? AND outcome='read_only'
            """, (readback_id, lease["id"], lease["gap"])).fetchone()
            if (readback is None or max(r["received"] for r in pending) > readback["sent"]
                    or _restart_readback_live(readback, lease, a["handle"], repeat["sent"]) is not True):
                continue
            settled = json.dumps({"confirmed_release": repeat["id"], "original_outcome": "unknown"})
            with db:
                db.execute("BEGIN IMMEDIATE")
                finish(db, repeat, Reply(410, None, repeat["body"]), repeat["received"], a, now,
                       repeat["evidence"], work=work)
                _settle_restart_releases(db, pending, settled)
            return True
        if queued is None or queued["reason"] != original["reason"] or _publication_busy(db, original["lease"]):
            continue
        readback = db.execute("""
            SELECT rowid,* FROM request WHERE action='lease' AND lease=? AND gap=? ORDER BY rowid DESC LIMIT 1
        """, (original["lease"], original["gap"])).fetchone()
        live = None
        if readback is not None and db.execute("""
            SELECT 1 FROM request WHERE rowid>? AND action='release' AND lease=? AND gap=? LIMIT 1
        """, (readback["rowid"], original["lease"], original["gap"])).fetchone() is None:
            live = _restart_readback_live(readback, lease, a["handle"], now)
        if live is None:
            # Among outstanding releases, try the least recently probed generation.
            last = readback["sent"] if readback is not None else -math.inf
            if probe is None or last < probe[0]:
                probe = last, original
            continue
        evidence = json.dumps({"lease_readback": readback["id"], "original_outcome": "unknown",
                               "authority": _RESTART_AUTHORITY})
        if live:
            rid = secrets.token_hex(12)
            params = {"lease": original["lease"], "reason": original["reason"]}
            if queued["program"] is not None:
                params["program"] = queued["program"]
            with db:
                db.execute("INSERT INTO request(id,action,gap,lease,reason,sent,floor,evidence) VALUES(?,?,?,?,?,?,?,?)",
                           (rid, "release", original["gap"], original["lease"], original["reason"], now, now, evidence))
            try:
                response = transport("release", params)
            except (OSError, http.client.HTTPException):
                return True
            received = clock()
            _capture_reply(db, rid, response, received, reply_sleep)

            def apply_repeat():
                request = db.execute("SELECT * FROM request WHERE id=?", (rid,)).fetchone()
                finish(db, request, response, received, a, clock(), evidence, work=work)
                if response.status == 410 or 200 <= response.status < 300:
                    _settle_restart_releases(db, pending, evidence)
                    return True
                return False

            try:
                if not _write_after_reply(db, reply_sleep, apply_repeat):
                    return True
            except DeskError:
                return True
        else:
            with db:
                close_lease(db, original, "inactive")
                _settle_restart_releases(db, pending, evidence)
        print(f"reconciled restart release {original['gap']}; original outcome remains unknown", flush=True)
        return True
    if probe is None:
        return False
    # Pace new observations across all targets. The journal also covers an
    # interrupted GET, so restarting does not reset its turn or this interval.
    last = db.execute("""
        SELECT rowid,coalesce(received,sent) FROM request WHERE action='lease' ORDER BY rowid DESC LIMIT 1
    """).fetchone()
    if last is not None:
        if now < last[1] + RESTART_READBACK_INTERVAL:
            return False
        # A long 429 can consume the whole interval. Give ready intake a turn
        # after the previous GET even when the cooldown has already elapsed.
        if intake_ready and db.execute(
            "SELECT 1 FROM request WHERE rowid>? AND action='next' LIMIT 1", (last[0],)
        ).fetchone() is None:
            return False
    original = probe[1]
    rid = secrets.token_hex(12)
    with db:
        db.execute("INSERT INTO request(id,action,gap,lease,sent,floor,outcome) VALUES(?,?,?,?,?,?,?)",
                   (rid, "lease", original["gap"], original["lease"], now, now + SPACING, "read_only"))
    try:
        response = transport("lease", {"id": original["lease"]})
    except (OSError, http.client.HTTPException):
        response = None
    completed = clock()
    status, body = (None, None) if response is None else (response.status, response.body)
    retry_at = _server_retry_at(status, completed, response_object(body)) if status == 429 else 0
    _write_after_reply(db, reply_sleep, db.execute,
                       "UPDATE request SET received=?,status=?,body=?,floor=?,outcome=? WHERE id=?",
                       (completed, status, body, max(completed + SPACING, retry_at),
                        "rate_limited" if status == 429 else "read_only", rid))
    return True


def _schedule(work, clock, transport, sleep, *, with_hard, level, proof_default):
    a = authority(work)
    require(not with_hard or not a.get("legacy_fences", {}).get("another", False),
            "legacy handoff fences require an ordinary-only scheduler")
    with (_desk_lock(work, "intake-wait.lock", "another intake command owns scheduling"),
          ThreadPoolExecutor(max_workers=1) as fetcher):
        while True:
            with _replan_on_busy(sleep), writer(work, blocking=True) as db, db:
                db.execute("DROP INDEX IF EXISTS retry_floor")
                draining = _draining(db)
                armed = bool(db.execute("SELECT armed FROM intake").fetchone()[0])
                break
        mode = "default prove" if proof_default else "ordinary then hard" if with_hard else "ordinary only"
        gate = "new grants draining" if draining else "intake armed" if armed else "intake disarmed"
        print(f"scheduler ready ({gate}; {mode})", flush=True)
        hard_next = False
        reported = {}
        stop_reported = None
        refresh_at = -math.inf
        refreshing = None
        attempted_recovery = set()
        while True:
            with _replan_on_busy(sleep):
                if refreshing is not None and refreshing.done():
                    _observe_stop(work, refreshing.result())
                    refresh_at = time.monotonic() + STOP_REFRESH_INTERVAL
                    refreshing = None
                now = clock()
                state = status(work, now)
                require(state["authority"] == "authorized", state["authority"])
                stopped = state["upstream_stop"]
                if stopped and stopped != stop_reported:
                    stopped = _observe_stop(work) or stopped
                    print(f"upstream STOP {stopped}; intake and renewal paused", file=sys.stderr, flush=True)
                    hard_next = False
                stop_reported = stopped
                if not stopped and any(
                    req["id"] not in attempted_recovery and (
                        type(req["status"]) is int and 200 <= req["status"] < 300
                        or req["id"] in state.get("restart_throttles", ())
                    )
                    for req in state["pending"]
                ):
                    # Take the transport lock, then re-read the journal: a manual
                    # recovery or a live call may have finished since status().
                    with writer(work, blocking=True) as db:
                        _resume_saved_replies(db, authority(work), clock(), work, attempted_recovery)
                    continue
                plan = _schedule_plan(state, now)
                if (now >= state["turn_at"] and (plan.action is None or plan.action.command == "next")
                        and any(req["action"] == "release" and req["status"] == 503 for req in state["pending"])):
                    with writer(work, blocking=True) as db:
                        if _recover_restart_release(
                            db, work, authority(work), clock, transport, intake_ready=plan.action is not None,
                            reply_sleep=sleep,
                        ):
                            continue
                alerts = {}
                for lease in state["active"]:
                    gap, expiry = lease["gap"], lease["expiry"]
                    if expiry <= now:
                        alerts[gap] = "lease expired"
                    elif expiry <= state["turn_at"]:
                        alerts[gap] = "renewal at risk"
                    else:
                        continue
                    if reported.get(gap) != alerts[gap]:
                        print(f"{alerts[gap]} {gap}; inspect expiry and reconcile", file=sys.stderr, flush=True)
                reported = alerts
                if plan.action is None:
                    # State can change on arm/disarm, renewal, recovery or release.
                    # Recheck locally without holding the writer while asleep.
                    delay = 0.25 if state["active"] else 1.0
                    if plan.reconsider_at is not None:
                        delay = min(delay, max(0, plan.reconsider_at - now))
                    sleep(delay)
                    continue
                if plan.action.command != "release":
                    # When idle there may be no preparation or publication to refresh the
                    # accepted ref. Let releases take the transport while Git runs separately.
                    if refreshing is None and time.monotonic() >= refresh_at and upstream.available(work):
                        refreshing = fetcher.submit(upstream.refresh, work)
                    if refreshing is not None:
                        if not refreshing.done():
                            sleep(0.25 if state["active"] else 1.0)
                        continue
                research_offer = None
                if proof_default and plan.action.command == "next" and not plan.action.ordinary_only:
                    a = authority(work)
                    if not a.get("legacy_fences", {}).get("another", False):
                        # Verify only local metadata before taking the transport lock.
                        # Replan below for any release, renewal, STOP or capacity change.
                        research_offer = _ready_research(work, state["active"], a)
                with writer(work, blocking=True) as db:
                    a = authority(work)
                    now = clock()
                    state = status(work, now, _read_ref=plan.action.command != "release")
                    args = _schedule_plan(state, now).action
                    if args is None or (plan.action.command == "release" and args.command != "release"):
                        continue
                    if args.command == "next":
                        args.hard = hard_next and not args.ordinary_only
                        args.level = level
                        args.proof_default = proof_default
                        args.research_offer = research_offer
                    try:
                        if args.command == "restart_take":
                            hard_next = False
                            code, message = _send_restart_take(db, work, a, args.original, clock, transport, reply_sleep=sleep)
                        else:
                            code, message = dispatch(db, args, a, clock, transport, schedule_work=work, reply_sleep=sleep)
                    except _UncertainRequest as exc:
                        hard_next = False
                        print(exc, file=sys.stderr, flush=True)
                        continue  # The pending row fences this request, not unrelated leases.
                    except _UpstreamStopped:
                        hard_next = False
                        continue
                    except _ScheduleChanged:
                        continue
                    if args.command == "next":
                        hard_next = with_hard and not args.hard and not args.ordinary_only
                        if hard_next:
                            limit = _intake_capacity(db, a)["effective"]
                            hard_next = limit is not None and _slots_used(held(db), _pending_takes(db)) < limit
                if args.command == "release":
                    message = f"release {message} {args.gap}"
                elif message in ("gone", "renewal_expired"):
                    message = f"{message} {args.gap}"
                print(message, file=sys.stderr if code or args.command == "beat" else sys.stdout, flush=True)


def main(argv=None, *, work=WORK, clock=time.time, transport=send, sleep=time.sleep):
    parser = argparse.ArgumentParser(description="Coordinator only. Schedule serializes intake, renewal and queued releases.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="read local lease and scheduler eligibility state, even in standby")
    next_mode = sub.add_parser("next", help="request at most one new grant").add_mutually_exclusive_group()
    next_mode.add_argument("--hard", action="store_true")
    next_mode.add_argument("--level", choices=("solid", "warmup"), help="ordinary prove level (default: solid)")
    check_step = sub.add_parser("check-step", help="public preflight: exit 3 on terminal step, 120 on upstream STOP")
    check_step.add_argument("gap")
    schedule = sub.add_parser("schedule", help="supervise renewals and continuously fill armed intake")
    schedule.add_argument("--ordinary-only", action="store_true",
                          help="skip the usual hard request after each eligible ordinary request")
    selection = schedule.add_mutually_exclusive_group()
    selection.add_argument("--level", choices=("solid", "warmup"),
                           help="level for the selected ordinary take (default: solid)")
    selection.add_argument("--proof-default", action="store_true",
                           help="request prove without a level; try ready Research first; no hard fallback")
    sub.add_parser("arm", help="enable scheduled intake; rearm a removed upstream STOP after a fresh check")
    sub.add_parser("disarm", help="pause intake; queued releases and renewals continue")
    sub.add_parser("drain", help="pause only new grants; keep existing work and publication running")
    sub.add_parser("undrain", help="resume new grants after a Main handoff; does not arm")
    for command, help_text in [("beat", "renew a held gap (exit 0 only on confirmed current renewal)"),
                               ("receipt", "export full grant and print only its private file path"),
                               ("dispatched", "locally acknowledge an actual manual dispatch"),
                               ("release", "release one held gap now"),
                               ("queue-release", "record a local release decision for the scheduler")]:
        p = sub.add_parser(command, help=help_text)
        p.add_argument("gap")
        if command == "dispatched":
            p.add_argument("--run", type=Path, help="exact prepared run; required for prepared leases")
        if command in ("release", "queue-release"):
            p.add_argument("reason", choices=REASONS)
            p.add_argument("--program", help="SHA-256 for exhausted")
    p = sub.add_parser("recover", help="reconcile a pending request locally", description=__doc__,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("request", help="request ID from status (not a lease UUID)")
    proof = p.add_mutually_exclusive_group()
    proof.add_argument("--evidence", type=Path, metavar="FILE")
    proof.add_argument("--board", type=Path, metavar="FILE", help="reconcile from a full, fresh public board snapshot")
    pair = sub.add_parser("recover-empty-board", help="reconcile an exact expired release and ordinary quarantine")
    pair.add_argument("request", help="quarantined ordinary request ID")
    pair.add_argument("release_request", help="disputed Worker 1101 release request ID")
    pair.add_argument("--board", required=True, type=Path, help="complete public board JSON")
    pair.add_argument("--headers", required=True, type=Path, help="headers from the same HTTPS no-store response")
    quarantine = sub.add_parser("quarantine-next", help="record a completed unanswered unqualified next")
    quarantine.add_argument("request", help="exact request ID from the scheduler's completed transport failure")
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            now = clock()
            state = status(work, now, _intake_detail=True)
            plan = _schedule_plan(state, now)
            state["intake"] = {"blocker": plan.blocker, "reconsider_at": plan.reconsider_at, "gap": plan.gap}
            state["queued_releases"] = [
                {"gap": row["gap"], "reason": row["reason"]}
                for row in state.get("queued_releases", ())
            ]
            print(json.dumps(state))
            return 0
        if args.command == "check-step":
            require(valid_gap(args.gap), "invalid gap ID")
            if os.path.lexists(work / "authority.json"):
                require_unfenced_publication(work, args.gap)
            try:
                _guard_stop(work, upstream.refresh(work))
                terminal = upstream.terminal_step(args.gap)
                _guard_stop(work)
            except _UpstreamStopped as exc:
                print(exc, file=sys.stderr)
                return 120
            if terminal:
                print(f"desk step {args.gap}: not_open", file=sys.stderr)
                return 3
            return 0
        if args.command == "schedule":
            _schedule(work, clock, transport, sleep, with_hard=not (args.ordinary_only or args.proof_default),
                      level=args.level or "solid", proof_default=args.proof_default)
            return 0
        if args.command == "next":
            authority(work)
            with _desk_lock(work, "intake-wait.lock", "another intake command owns scheduling"):
                _observe_stop(work, upstream.refresh(work))
                with writer(work) as db:
                    code, message = dispatch(db, args, authority(work), clock, transport)
        elif args.command == "arm":
            authority(work)
            _arm(work, upstream.refresh(work))
            code, message = 0, "intake armed"
        elif args.command == "disarm":
            authority(work)
            with writer(work, blocking=True) as db, db:
                db.execute("UPDATE intake SET armed=0")
            code, message = 0, "intake disarmed"
        elif args.command in ("drain", "undrain"):
            authority(work)
            with writer(work, blocking=True) as db, db:
                if args.command == "drain":
                    db.execute("INSERT OR IGNORE INTO intake_drain VALUES (1)")
                else:
                    db.execute("DELETE FROM intake_drain")
            code, message = 0, "new grants draining" if args.command == "drain" else "new grant drain cleared"
        elif args.command in ("dispatched", "queue-release"):
            a = authority(work)
            if args.command == "dispatched":
                require(not _publication_fenced(a, args.gap), "gap has an outstanding legacy publication fence")
                _guard_stop(work)
            with _local_writer(work) as db:
                if args.command == "dispatched":
                    _ack_dispatch(db, args.gap, clock(), run=str(args.run.absolute()) if args.run else None)
                    code, message = 0, f"dispatched {args.gap}"
                else:
                    _queue_release(db, args.gap, args.reason, args.program, clock())
                    code, message = 0, f"queued release {args.gap}"
        else:
            a = None if args.command == "receipt" else authority(work)
            if args.command == "beat":
                _observe_stop(work, upstream.refresh(work))
            with writer(work) as db:
                if args.command == "receipt":
                    print(export_receipt(db, work, args.gap))
                    return 0
                if args.command == "quarantine-next":
                    with db:
                        now = clock()
                        row = db.execute("SELECT sent FROM request WHERE id=?", (args.request,)).fetchone()
                        require(row is not None and now >= row[0] + REQUEST_TIMEOUT
                                and _quarantine_next(db, args.request, now),
                                "need an ended request recorded as unqualified ordinary next with no response")
                    code, message = 0, "isolated unanswered intake; request remains pending"
                elif args.command == "recover":
                    code, message = recover(db, args, a, clock(), work=work)
                elif args.command == "recover-empty-board":
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        code, message = _recover_expired_release_and_quarantine(db, args, clock())
                else:
                    code, message = dispatch(db, args, authority(work) if args.command == "beat" else a, clock, transport)
        print(message)
        return code
    except (DeskError, _UpstreamStopped) as exc:
        print(exc, file=sys.stderr)
    except (ValueError, OSError, sqlite3.Error, RecursionError) as exc:
        print("invalid private file or state I/O failure; inspect status before acting", file=sys.stderr)
        if args.command == "schedule":
            # Log the last coordinator frame, never exception text, arguments,
            # or source lines: those may contain paths, receipts, or tokens.
            root = Path(__file__).absolute().parent
            trace = exc.__traceback__
            location = "unknown"
            while trace is not None:
                code = trace.tb_frame.f_code
                file = Path(code.co_filename).absolute()
                if file.parent == root:
                    location = f"{file.name}:{code.co_name}:{trace.tb_lineno}"
                trace = trace.tb_next
            number = getattr(exc, "sqlite_errorcode", None) if isinstance(exc, sqlite3.Error) else (
                exc.errno if isinstance(exc, OSError) else None)
            print(f"schedule state failure: {type(exc).__name__} at {location}; "
                  f"code={number if type(number) is int else '-'}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
