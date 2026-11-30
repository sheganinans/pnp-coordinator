"""Sole coordinator's desk client. All network calls are single-shot, including next (GET).

Recovery is local except for exact readback of a candidate Gleam handoff.
A request ID in status means the original call may have
changed desk state. Never clear the DB, resend the request, or infer loss from
an expired clock. `recover REQUEST` consumes the saved HTTP reply, if complete.
For a lost/invalid reply, obtain an original correlated response or an explicit
desk-side confirmation. Supply it via `recover REQUEST --evidence PRIVATE.json`:

  {"request":"<status request ID>","handle":"sheganinans","action":"next",
   "gap":null,"lease":null,"source":"<where the desk evidence was obtained>",
   "observed_at":<Unix seconds>,"outcome":"reply","status":200,
   "body":<full original reply>,"retry_after":null}

For a Gleam-bound recovery from external reply evidence, also include
`body_raw` as the exact original UTF-8 response string, matching `body`.
Without original bytes the reply can settle but cannot be transferred.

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
from contextlib import closing, contextmanager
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
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from urllib.parse import urlencode
from uuid import UUID

import _upstream_controls as upstream
import desk_heartbeat as heartbeat
import value_grant


HANDLE = "sheganinans"
WORK = Path(__file__).resolve().parent / ".workdir"
SPACING = 5
REQUEST_TIMEOUT = 30
INTAKE_TIMEOUT = 15
CAPACITY = 5
BEAT_INTERVAL = 300
LEGACY_FIRST_BEAT_LEAD = 600
POLL_INTERVAL = 15
SLOW_SIGNAL = 600
SLOW_POLL_INTERVAL = 60
REASONS = ("submitted", "reduced", "exhausted", "hypothesis_too_weak", "missing_lemma",
           "statement_seems_false", "does_not_elaborate", "out_of_time", "other")
GAP = re.compile(r"L-[a-z0-9]+(?:-[a-z0-9]+)+")
_GLEAM_ID = re.compile(r"[0-9a-f]{32}")
_GLEAM_HEADROOM = 120
_INTAKE_LIMIT = 2 * 1024 * 1024
_DESK_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
_LEAN_IMPORT = re.compile(r"(?:PEqualNP|Mathlib)(?:\.[A-Za-z0-9_]+)*")
_LEAN_BRACKETS = dict(zip("([{⟨⦃⟦‹", ")]}⟩⦄⟧›"))
_LEAN_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_'!?]*")
_LEAN_FORBIDDEN = frozenset("""
    by by_elab run_tac run_cmd run_elab run_meta native_decide native unsafe implemented_by extern
    initialize builtin_initialize macro macro_rules syntax elab elab_rules notation notation3 infix
    infixl infixr prefix postfix def theorem lemma example abbrev instance axiom opaque structure
    class inductive attribute set_option open import namespace section end mutual deriving simproc
    dsimproc termination_by decreasing_by Lean IO EIO BaseIO System reduceBool reduceNat ofReduceBool
    ofReduceNat evalExpr unsafeIO unsafeBaseIO unsafeEIO unsafeCast
""".split())
STOP_REFRESH_INTERVAL = 60
_STOP_TABLE = "CREATE TABLE IF NOT EXISTS upstream_stop (id INTEGER PRIMARY KEY CHECK(id=1), sha TEXT NOT NULL)"
_STOPPED = "upstream STOP is latched; inspect status and explicitly arm after removal"
_WORKER_1101 = b"error code: 1101\n"
_ISOLATED_PENDING = ("quarantined_intake", "fenced_intake", "fenced_releases", "fenced_beats")


class _UpstreamStopped(Exception):
    """The trusted global stop admitted no new operation."""


class DeskError(Exception):
    """Messages must contain no remote text, URLs, private UUIDs or credentials."""


class _UncertainRequest(DeskError):
    """A send may have changed desk state; the pending row must survive."""


class _GleamReadUnconfirmed(DeskError):
    """Do not settle a transferable recovery without exact live readback."""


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
    return a


SCHEMA = """
CREATE TABLE IF NOT EXISTS lease (
    id TEXT PRIMARY KEY, gap TEXT NOT NULL, receipt BLOB NOT NULL,
    expiry REAL NOT NULL, beat REAL, closed TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS held ON lease(gap) WHERE closed IS NULL;
CREATE TABLE IF NOT EXISTS lease_grant (
    lease TEXT PRIMARY KEY REFERENCES lease(id), received REAL NOT NULL);
CREATE TABLE IF NOT EXISTS dispatched (
    lease TEXT PRIMARY KEY REFERENCES lease(id), at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS release_queue (
    lease TEXT PRIMARY KEY REFERENCES lease(id), reason TEXT NOT NULL, program TEXT, queued REAL NOT NULL);
CREATE TABLE IF NOT EXISTS retired (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS request (
    id TEXT PRIMARY KEY, action TEXT NOT NULL, gap TEXT, lease TEXT, reason TEXT,
    sent REAL NOT NULL, floor REAL NOT NULL, received REAL, status INTEGER, body BLOB,
    evidence TEXT, outcome TEXT);
-- Keep the request mode so an ordinary failure can be isolated without treating a named or hard call the same.
CREATE TABLE IF NOT EXISTS request_intake (
    request TEXT PRIMARY KEY REFERENCES request(id),
    mode TEXT NOT NULL CHECK(mode IN ('ordinary','hard','named')));
CREATE TABLE IF NOT EXISTS intake_quarantine (
    request TEXT PRIMARY KEY REFERENCES request(id), recorded REAL NOT NULL);
CREATE INDEX IF NOT EXISTS unresolved ON request(sent) WHERE outcome IS NULL;
CREATE TABLE IF NOT EXISTS intake (armed INTEGER NOT NULL CHECK(armed IN (0,1)));
INSERT INTO intake SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM intake);
CREATE TABLE IF NOT EXISTS intake_drain (id INTEGER PRIMARY KEY CHECK(id=1));
CREATE TABLE IF NOT EXISTS intake_target (id INTEGER PRIMARY KEY CHECK(id=1), gap TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS intake_proof_target (
    id INTEGER PRIMARY KEY CHECK(id=1), gap TEXT NOT NULL, stage TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS intake_proof_request (
    request TEXT PRIMARY KEY REFERENCES request(id), stage TEXT NOT NULL);
-- One row for the life of the installation. Ending the lease only frees capacity.
CREATE TABLE IF NOT EXISTS gleam_handoff (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    transfer_id TEXT NOT NULL UNIQUE, registry_id TEXT NOT NULL,
    first_request TEXT REFERENCES request(id), request TEXT REFERENCES request(id), lease TEXT REFERENCES lease(id),
    suspended INTEGER NOT NULL DEFAULT 0 CHECK(suspended IN (0,1)),
    ended REAL, CHECK(lease IS NULL OR request IS NOT NULL),
    CHECK(request IS NULL OR first_request IS NOT NULL),
    CHECK(ended IS NULL OR lease IS NOT NULL));
-- The Gleam adapter writes only pacing timestamps, never Omp request outcomes.
CREATE TABLE IF NOT EXISTS gleam_desk_turn (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    serial INTEGER NOT NULL CHECK(serial>0),
    at_ms INTEGER NOT NULL CHECK(at_ms>0),
    completed INTEGER NOT NULL CHECK(completed IN (0,1)));
""" + _STOP_TABLE + ";" + heartbeat.SCHEMA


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
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        if create:
            db.executescript(SCHEMA)
        yield db


@contextmanager
def writer(work, *, blocking=False):
    with _desk_lock(work, "lock", "another desk command is in progress", blocking=blocking) as directory:
        with _journal(directory, create=True) as db:
            yield db


@contextmanager
def _local_writer(work):
    # Local decisions only need a short SQLite transaction. The network lock
    # can be held across transport, after the request transaction has committed.
    with _journal(_desk_directory(work)) as db, db:
        db.execute("BEGIN IMMEDIATE")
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


def _identity_free_failure(row):
    """A completed HTTP error is not a no-effect verdict."""
    status, body = row["status"], row["body"]
    if row["received"] is None or status is None or not 500 <= status < 600 or body is None:
        return False

    def fields(pairs):
        if any(key in ("gap", "lease", "grant") and value is not None for key, value in pairs):
            raise DeskError("possible grant identity")
        return dict(pairs)

    try:
        return isinstance(json.loads(body, object_pairs_hook=fields), dict)
    except DeskError:
        return False
    except (ValueError, RecursionError):
        # A damaged or fragmentary JSON reply may be grant evidence.
        return not any(marker in body for marker in (b"{", b"[", b'"'))


def _pending_admission(db):
    """Classify incidents by scope and evidence, never by presumed effect."""
    has_modes = db.execute("SELECT 1 FROM sqlite_master WHERE name='request_intake'").fetchone()
    mode = "i.mode" if has_modes else "NULL"
    modes = "LEFT JOIN request_intake i ON i.request=r.id" if has_modes else ""
    quarantine = set(_quarantine_rows(db))
    state, leases = {"pending": []}, {}
    rows = db.execute(f"""
        SELECT r.id,r.action,r.gap,r.lease,r.sent,r.status,r.body,r.received,
               l.expiry,l.closed,{mode} AS mode
        FROM request r LEFT JOIN lease l ON l.id=r.lease AND l.gap=r.gap {modes}
        WHERE r.outcome IS NULL ORDER BY r.sent,r.id
    """)
    for row in rows:
        rid, action = row["id"], row["action"]
        state["pending"].append({k: row[k] for k in ("id", "action", "gap", "sent", "status")})
        if rid in quarantine:
            state.setdefault("quarantined_intake", []).append(rid)
        elif action == "next":
            if (row["mode"] == "ordinary" and row["gap"] is None and row["lease"] is None
                    and _identity_free_failure(row)):
                state.setdefault("fenced_intake", []).append(rid)
        elif (action in ("beat", "release") and row["expiry"] is not None
              and (row["closed"] in (None, "superseded")
                   or action == "beat" and heartbeat.has_table(db) and db.execute(
                       "SELECT 1 FROM beat_recovery WHERE original=? AND fresh IS NOT NULL", (rid,)).fetchone())
              and (_identity_free_failure(row)
                   or row["status"] is None and row["received"] is None and row["body"] is None)):
            # A mutation already names its generation. The transport lock prevents
            # a new send before this call has ended, including no-reply mutations.
            leases[row["lease"]] = row
            state.setdefault(f"fenced_{action}s", []).append(rid)
    return state, leases


def _isolated_ids(state):
    return {rid for key in _ISOLATED_PENDING for rid in state.get(key, ())}


def _blocking_pending(state, isolated=()):
    return any(row["id"] not in isolated for row in state["pending"])


def _ordinary_continuity(state):
    return bool(state.get("quarantined_intake") or state.get("fenced_intake"))


def _uses_slot(expiry, fence_action, now):
    return fence_action is None or (fence_action == "beat" and expiry > now)


def _gleam_handoff(db):
    # Read-only status also supports a ledger predating the migration.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='gleam_handoff'").fetchone():
        return db.execute("SELECT * FROM gleam_handoff WHERE singleton=1").fetchone()
    return None


def _gleam_slot(handoff):
    return handoff is not None and handoff["lease"] is not None and handoff["ended"] is None


def _gleam_status(handoff):
    reserved = _gleam_slot(handoff)
    if handoff is None:
        state = "unarmed"
    elif handoff["ended"] is not None:
        state = "ended"
    elif reserved:
        state = "reserved"
    elif handoff["request"] is None and handoff["suspended"]:
        state = "suspended"
    else:
        state = "pending" if handoff["request"] is not None else "armed"
    return {"state": state, "capacity_reserved": reserved}


def _settle_gleam_request(db, request):
    db.execute("UPDATE gleam_handoff SET request=NULL WHERE request=? AND lease IS NULL", (request,))


def _arm_gleam_handoff(db, registry_id):
    require(_GLEAM_ID.fullmatch(registry_id), "expected a 32-digit lowercase hexadecimal registry ID")
    require(_gleam_handoff(db) is None, "Gleam handoff is already armed or consumed")
    db.execute("INSERT INTO gleam_handoff(singleton,transfer_id,registry_id) VALUES(1,?,?)",
               (secrets.token_hex(16), registry_id))


def _cancel_gleam_handoff(db):
    removed = db.execute("DELETE FROM gleam_handoff WHERE singleton=1 AND first_request IS NULL").rowcount
    require(removed == 1, "Gleam handoff is not armed and unsent; preserve its request or reservation")


def _suspend_gleam_handoff(db):
    changed = db.execute("UPDATE gleam_handoff SET suspended=1 WHERE singleton=1 AND ended IS NULL").rowcount
    require(changed == 1, "no ongoing Gleam handoff to suspend")


def _require_unreserved_gap(db, handoff, gap):
    if gap is not None and _gleam_slot(handoff):
        reserved_gap = db.execute("SELECT gap FROM lease WHERE id=?", (handoff["lease"],)).fetchone()
        require(reserved_gap is not None and _proof_path(reserved_gap["gap"]) != _proof_path(gap),
                "gap conflicts with the reserved Gleam slot")


def _occupied(state, now):
    return sum(_uses_slot(lease["expiry"],
                          "release" if lease.get("release_fenced") else "beat" if lease.get("beat_fenced") else None,
                          now) for lease in state["active"]) + state["gleam_handoff"]["capacity_reserved"]


def _charged(lease, fences, now):
    fence = fences.get(lease["id"])
    return _uses_slot(lease["expiry"], fence["action"] if fence is not None else None, now)


def _used_slots(active, fences, now, handoff):
    return sum(_charged(lease, fences, now) for lease in active) + _gleam_slot(handoff)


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
            incidents, _ = _pending_admission(db)
            require(not _blocking_pending(incidents, _isolated_ids(incidents)), "reconcile pending requests first")
            db.execute("DELETE FROM upstream_stop")
            db.execute("UPDATE intake SET armed=1")
    if stopped:
        raise _UpstreamStopped(_STOPPED)


def _turn_at(db, authority_floor):
    row = db.execute("SELECT coalesce(received,sent) FROM request ORDER BY rowid DESC LIMIT 1").fetchone()
    floor = max(authority_floor, row[0] + SPACING) if row is not None else authority_floor
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='gleam_desk_turn'").fetchone():
        gleam = db.execute("SELECT at_ms FROM gleam_desk_turn WHERE singleton=1").fetchone()
        if gleam is not None:
            floor = max(floor, (gleam[0] + SPACING * 1000) / 1000)
    return floor


def _reserve_gleam_desk_turn(db, action, authority_floor, now):
    """Reference adapter: caller holds the common desk flock through the wire call."""
    require(action in ("beat", "release"), "Gleam desk pacing permits only beat and release")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if action == "beat":
            floor = _turn_at(db, authority_floor)
            require(now >= floor, f"retry floor: wait {math.ceil(floor - now)} seconds")
        return db.execute("""INSERT INTO gleam_desk_turn VALUES(1,1,?,0)
            ON CONFLICT(singleton) DO UPDATE SET serial=serial+1,at_ms=max(at_ms,excluded.at_ms),completed=0
            RETURNING serial""", (math.ceil(now * 1000),)).fetchone()[0]


def _complete_gleam_desk_turn(db, serial, now):
    """Advance pacing after the host has observed its exact child exit, not a desk outcome."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("""UPDATE gleam_desk_turn SET at_ms=max(at_ms,?),completed=1
            WHERE singleton=1 AND serial=? AND completed=0""", (math.ceil(now * 1000), serial)).rowcount
        require(changed == 1, "Gleam desk pacing completion does not match its reservation")


def _poll_delay(body, *, named_empty=False):
    hint = body.get("retry_after_s") if body is not None else None
    if hint == SLOW_SIGNAL:
        return SLOW_POLL_INTERVAL
    if named_empty and body is not None and hint is None:
        return SPACING
    return POLL_INTERVAL


def _latest_next(db):
    return db.execute("SELECT id,gap,sent,received,status,body,evidence,outcome,floor FROM request "
                      "WHERE action='next' ORDER BY rowid DESC LIMIT 1").fetchone()


def _next_observation(row):
    if row is None:
        return 0, None
    evidence = response_object(row["evidence"])
    if evidence and evidence.get("outcome") == "reply":
        body = evidence["body"]
        return evidence["observed_at"], body if isinstance(body, dict) else None
    received = row["received"] if row["received"] is not None else row["sent"]
    return received, response_object(row["body"])


def _next_delay(db, row, outcome, body, *, ordinary, fast_ordinary=True):
    hint = body.get("retry_after_s") if body is not None else None
    # The fast floor applies only to another ordinary request, not a hard companion.
    refill = (fast_ordinary and ordinary and hint is None
              and (outcome in ("empty", "gleam_handoff") or (outcome or "").startswith("grant ")))
    fixed_empty = outcome == "empty" and hint == SLOW_SIGNAL
    if (row["gap"] is None and body is not None and (refill or fixed_empty)
            and db.execute("SELECT 1 FROM sqlite_master WHERE name='request_intake'").fetchone()
            and db.execute("SELECT 1 FROM request_intake WHERE request=? AND mode='ordinary'",
                           (row["id"],)).fetchone()):
        return SPACING if refill else POLL_INTERVAL
    return _poll_delay(body, named_empty=ordinary and row["gap"] is not None and outcome == "empty")


def _next_floor(db, row, observed, body, *, ordinary):
    delay = _next_delay(db, row, row["outcome"], body, ordinary=ordinary)
    floor = observed + delay
    # A scheduler replacement must not shorten a floor already journaled.
    return max(floor, row["floor"]) if delay == SPACING else floor


def _poll_at(db, *, ordinary):
    row = _latest_next(db)
    if row is None:
        return 0
    observed, body = _next_observation(row)
    return _next_floor(db, row, observed, body, ordinary=ordinary)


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
    result = {"outcome": outcome, "gap": gap, "sent_at": row["sent"], "http_status": row["status"]}
    if row["gap"] is not None:
        result["requested_gap"] = row["gap"]
    hint = body.get("retry_after_s") if body is not None else None
    if row["outcome"] == "empty" and type(hint) in (int, float) and 1 <= hint <= 3600:
        result["retry_after_s"] = hint
    return result


def status(work, now, *, _read_ref=True, _intake_detail=False, _hard_next=False):
    try:
        a = authority(work)
        mode, floor = "authorized", a["not_before"]
    except DeskError as exc:
        mode, floor = str(exc), 0
    out = {"authority": mode, "turn_at": floor, "not_before": floor, "active": [], "undispatched": [],
           "pending": [], "intake_armed": False, "intake_draining": False, "upstream_stop": None,
           "intake_target": None, "gleam_handoff": _gleam_status(None)}
    if _intake_detail:
        out["last_intake"] = None
    path = work / "desk" / "state.sqlite3"
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            out["gleam_handoff"] = _gleam_status(_gleam_handoff(db))
            proof_tables = db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='intake_proof_target'").fetchone() is not None
            latest = None
            # A first invocation may still be creating the schema.
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='request'").fetchone():
                out["turn_at"] = _turn_at(db, floor)
                latest = _latest_next(db)
                observed, body = _next_observation(latest)
                if _intake_detail:
                    out["last_intake"] = _intake_summary(latest, body)
                    if latest is not None and proof_tables and db.execute(
                            "SELECT 1 FROM intake_proof_request WHERE request=?", (latest["id"],)).fetchone():
                        out["last_intake"]["proof_of"] = True
                incidents, fences = _pending_admission(db)
                out.update(incidents)
                out["active"] = []
                has_grant_times = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='lease_grant'").fetchone()
                leases = ("SELECT l.id,l.gap,l.expiry,l.beat,g.received AS granted_at FROM lease l "
                          "LEFT JOIN lease_grant g ON g.lease=l.id WHERE l.closed IS NULL ORDER BY l.gap"
                          if has_grant_times else
                          "SELECT id,gap,expiry,beat,NULL AS granted_at FROM lease WHERE closed IS NULL ORDER BY gap")
                for row in db.execute(leases):
                    lease = {key: row[key] for key in ("gap", "expiry", "beat")}
                    if row["granted_at"] is not None:
                        lease["granted_at"] = row["granted_at"]
                    if fence := fences.get(row["id"]):
                        lease[f"{fence['action']}_fenced"] = fence["id"]
                        if fence["action"] == "beat" and heartbeat.restored(db, row["id"]):
                            lease["heartbeat_restored"] = True
                    out["active"].append(lease)
                recoveries = heartbeat.candidates(db, now, REQUEST_TIMEOUT)
                if recoveries:
                    out["beat_recovery"] = [{k: row[k] for k in ("gap", "original")} for row in recoveries]
                out["pending_on_active"] = [r[0] for r in db.execute("""
                    SELECT l.gap FROM lease l WHERE l.closed IS NULL
                    AND EXISTS (SELECT 1 FROM request r WHERE r.lease=l.id AND r.outcome IS NULL)
                """)]
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='dispatched'").fetchone():
                    out["undispatched"] = [r[0] for r in db.execute(
                        "SELECT l.gap FROM lease l LEFT JOIN dispatched d ON d.lease=l.id "
                        "WHERE l.closed IS NULL AND d.lease IS NULL ORDER BY l.gap")]
                else:
                    out["undispatched"] = [r["gap"] for r in out["active"]]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='release_queue'").fetchone():
                out["queued_releases"] = [dict(r) for r in db.execute(
                    "SELECT l.gap,q.reason,q.program FROM release_queue q JOIN lease l ON l.id=q.lease "
                    "WHERE l.closed IS NULL ORDER BY q.queued,l.gap")]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='intake'").fetchone():
                out["intake_armed"] = bool(db.execute("SELECT coalesce(max(armed),0) FROM intake").fetchone()[0])
            out["intake_draining"] = _draining(db)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='intake_target'").fetchone():
                row = db.execute("SELECT gap FROM intake_target WHERE id=1").fetchone()
                if row is not None:
                    out["intake_target"] = row["gap"]
            if proof_tables:
                row = db.execute("SELECT gap FROM intake_proof_target WHERE id=1").fetchone()
                if row is not None:
                    out["intake_target"] = row["gap"]
                    out["intake_proof_of"] = True
            out["not_before"] = out["turn_at"]
            if latest is not None:
                isolated = any(out.get(key) for key in _ISOLATED_PENDING)
                ordinary = (_ordinary_continuity(out)
                            or out["intake_target"] is None and (not _hard_next or isolated))
                out["not_before"] = max(out["turn_at"], _next_floor(db, latest, observed, body, ordinary=ordinary))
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
    date: str | None = None
    cache_control: str | None = None
    age: str | None = None


def send(action, params):
    # Fixed origin. Do not follow receipt URLs, redirects, or perform HTTP retries.
    if action == "next":
        url = "https://pequalnp.com/desk/next?" + urlencode({"model": "gpt-6.2-sol", **params})
        try:
            payload = subprocess.check_output(
                ["curl", "-q", "--proto", "=https", "--silent", "--noproxy", "*",
                 "--max-time", str(INTAKE_TIMEOUT), "--max-filesize", str(_INTAKE_LIMIT),
                 "--write-out", "\n%{response_code}", url],
                timeout=INTAKE_TIMEOUT + 1, stderr=subprocess.DEVNULL,
                env={"PATH": os.environ.get("PATH", "")})
        except subprocess.SubprocessError:
            raise OSError("intake response unavailable") from None
        body, _, status = payload.rpartition(b"\n")
        if not re.fullmatch(rb"[1-5][0-9]{2}", status):
            raise OSError("intake response unavailable")
        return Reply(int(status), None, body)
    if action in ("lease", "step"):
        with closing(http.client.HTTPSConnection("pequalnp.com", timeout=heartbeat.READ_TIMEOUT)) as conn:
            conn.request("GET", f"/desk/{action}?{urlencode(params)}", headers={"Cache-Control": "no-store"})
            response = conn.getresponse()
            body = response.read(heartbeat.READ_LIMIT + 1)
            return Reply(response.status, response.getheader("Retry-After"),
                         body if len(body) <= heartbeat.READ_LIMIT else None,
                         response.getheader("Date"), response.getheader("Cache-Control"), response.getheader("Age"))
    with closing(http.client.HTTPSConnection("pequalnp.com", timeout=REQUEST_TIMEOUT)) as conn:
        conn.request("POST", f"/desk/{action}?{urlencode(params)}")
        response = conn.getresponse()
        try:
            body = response.read()
        except (OSError, http.client.HTTPException):
            body = None
        return Reply(response.status, response.getheader("Retry-After"), body)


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
    if gap.get("kind") == "value":
        try:
            value_grant.validate(gap)
        except ValueError:
            raise DeskError("invalid pathless value grant") from None
        require(all(data.get(k) is None for k in ("shard", "shards"))
                and gap.get("shard_spec") is None, "value grant carries a shard assignment")
        token, expiry = lease_info(data)
        return gap["id"], token, expiry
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
    return db.execute("SELECT id,gap,expiry FROM lease WHERE closed IS NULL").fetchall()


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


def _strict_object(raw, limit):
    if not isinstance(raw, bytes) or len(raw) > limit:
        return None

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate field")
        return obj

    def invalid_constant(_):
        raise ValueError("non-JSON constant")

    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_constant)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _desk_timestamp(value):
    if isinstance(value, str) and _DESK_TIMESTAMP.fullmatch(value):
        try:
            timestamp = datetime.fromisoformat(value).timestamp()
            return timestamp if timestamp >= .001 else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _gleam_statement(statement):
    # Preflight the receiving ordinary term shape. The receiver still owns
    # its term guard and the actual proof check.
    if (len(statement) > 20_000 or any(s in statement for s in ('#', '"', '`', '$', '«', '»', '--', '/-', '-/', '@['))
            or any(m.group() in _LEAN_FORBIDDEN for m in _LEAN_WORD.finditer(statement))):
        return False
    stack = []
    for i, char in enumerate(statement):
        if char != "\n" and unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp", "Co", "Cs"):
            return False
        if char in ("'", "%"):
            previous = i > 0 and (statement[i - 1].isalnum() or statement[i - 1] in "_'!?")
            if previous == (char == "%"):
                return False
        if char in _LEAN_BRACKETS:
            stack.append(_LEAN_BRACKETS[char])
        elif char in _LEAN_BRACKETS.values() and (not stack or char != stack.pop()):
            return False
    return not stack


def _gleam_terms(body, expiry):
    gap, lease = body["gap"], body["lease"]  # grant() already validated the binding
    terms = lease.get("terms")
    if (not isinstance(terms, dict) or terms.get("kind") != "prove"
            or terms.get("level") not in ("warmup", "solid")
            or type(terms.get("points")) is not int or terms["points"] < 0
            or type(terms.get("reductions_open")) is not bool
            or gap.get("kind", "prove") != "prove" or gap.get("level") in ("hard", "open")
            or gap.get("shard_spec") or any(d.get(k) is not None for d in (body, lease) for k in ("shard", "shards"))
            or any(d.get("handle", HANDLE) != HANDLE or d.get("live", True) is not True for d in (body, lease))
            or not _gleam_statement(gap["statement"])
            or not all(_LEAN_IMPORT.fullmatch(i) for i in gap["imports"])):
        return None
    issued = _desk_timestamp(terms.get("issued_at"))
    return terms if (issued is not None and _desk_timestamp(lease["expires_at"]) is not None
                     and math.floor(expiry * 1000) > math.floor(issued * 1000)) else None


def _read_gleam_lease(clock, transport, token, gap, terms):
    sent = clock()
    try:
        reply = transport("lease", {"id": token})
    except (OSError, http.client.HTTPException):
        raise _GleamReadUnconfirmed("Gleam lease readback unavailable; no change applied") from None
    issued = _desk_timestamp(terms["issued_at"])
    body = (_strict_object(reply.body, heartbeat.READ_LIMIT)
            if heartbeat._fresh_read(reply, sent, clock()) is not None else None)
    if (body is None or body.get("lease") != token or body.get("gap") != gap or body.get("handle") != HANDLE
            or type(body.get("live")) is not bool or _desk_timestamp(body.get("issued_at")) != issued
            or json.dumps(body.get("terms"), sort_keys=True) != json.dumps(terms, sort_keys=True)):
        raise _GleamReadUnconfirmed("Gleam lease readback does not confirm the exact binding")
    expiry = _desk_timestamp(body.get("expires_at"))
    if ((body.get("expires_at") is not None or body["live"])
            and (expiry is None or expiry <= issued)):
        raise _GleamReadUnconfirmed("Gleam lease readback has no valid expiry")
    return body["live"], expiry


def _gleam_receipt(body, raw, identity, now, handoff, confirm):
    gap, token, expiry = identity
    if expiry < now + _GLEAM_HEADROOM:
        return None
    # A pathless value grant is valid Omp work but not a Gleam receipt.
    terms = _gleam_terms(body, expiry)
    if terms is None or len(_gleam_envelope(handoff, raw)) > _INTAKE_LIMIT:
        return None
    return "gleam_handoff" if confirm is None else confirm(gap, token, expiry, terms)


def apply_reply(db, req, reply, received, a, now, *, confirm_gleam=None):
    """Apply one correlated response in the caller's transaction. Return result and CLI code."""
    action = req["action"]
    handoff = _gleam_handoff(db) if action == "next" else None
    bound = (handoff is not None and handoff["lease"] is None and handoff["request"] is not None
             and "id" in req.keys() and req["id"] == handoff["request"])
    body = _strict_object(reply.body, _INTAKE_LIMIT) if bound else response_object(reply.body)
    if action == "beat" and body is not None and body.get("withdrawn") is True:
        lease = body.get("lease")
        require(lease is None or isinstance(lease, dict) and lease.get("id") == req["lease"],
                "withdrawal names a different lease")
        require(body.get("gap") in (None, req["gap"]), "withdrawal names a different gap")
        close_lease(db, req, "withdrawn")
        return "withdrawn", 1
    if reply.status == 429:
        require(not bound or body is not None or not reply.body or reply.body.strip() == b"null",
                "invalid Gleam-bound throttle response")
        require(not bound or body is None or all(body.get(key) is None for key in ("grant", "lease", "gap")),
                "Gleam-bound throttle response carries possible grant")
        require(not body or not (body.get("lease") or body.get("gap")), "throttle response carries possible grant")
        return "rate_limited", 1
    if reply.status == 410 and action in ("beat", "release"):
        close_lease(db, req, "gone")
        return "gone", 1
    require(200 <= reply.status < 300, "inconclusive HTTP status")
    require(isinstance(body, dict), "missing or invalid reply body")
    if action == "next":
        if "gap" in body and body["gap"] is None and body.get("lease") is None:
            require(not bound or body.get("grant") is None, "Gleam-bound empty reply carries possible grant")
            return "empty", 1
        gap, token, expiry = grant(body)
        requested = req["gap"] if "gap" in req.keys() else None
        require(requested is None or body["gap"].get("kind") != "value",
                "named next received a pathless value grant")
        require(requested is None or gap == requested, "named next granted a different gap")
        existing = db.execute("SELECT receipt FROM lease WHERE id=? AND gap=? AND closed IS NULL",
                              (token, gap)).fetchone()
        if existing:
            old = json.loads(existing[0])
            assigned = ("file", "module", "statement", "imports", "kind", "shard_spec")
            if body["gap"].get("kind") == "value":
                assigned += ("template", "file_form", "value_holes", "value_max")
            if (all(old["gap"].get(k) == body["gap"].get(k) for k in assigned)
                    and all(old.get(k) == body.get(k) for k in ("shard", "shards"))):
                return "already_held", 1
        require(token not in a["retired"] and not db.execute(
            "SELECT id FROM lease WHERE id=? UNION ALL SELECT id FROM retired WHERE id=?", (token, token)).fetchone(),
            "duplicate or retired lease identity")
        _require_unreserved_gap(db, handoff, gap)
        _, fences = _pending_admission(db)
        active = held(db)
        closed = _gleam_receipt(body, reply.body, (gap, token, expiry), now, handoff, confirm_gleam) if bound else None
        if closed == "inactive":
            db.execute("INSERT INTO lease(id,gap,expiry,receipt,closed) VALUES(?,?,?,?,'inactive')",
                       (token, gap, expiry, reply.body))
            return "inactive", 1
        require(_used_slots(active, fences, now, handoff) < CAPACITY,
                "confirmed lease capacity exceeded")
        for old in active:
            if old["gap"].replace("-", "_") != gap.replace("-", "_"):
                continue
            fence = fences.get(old["id"])
            # A fresh generation can replace the old local binding without
            # resolving its old request or claiming the remote release landed.
            require(old["gap"] == gap and fence is not None and not _charged(old, fences, now) and expiry > now
                    and requested is None and "sent" in req.keys() and req["sent"] > fence["sent"], "duplicate gap")
            db.execute("UPDATE lease SET closed='superseded' WHERE id=? AND closed IS NULL", (old["id"],))
        db.execute("INSERT INTO lease(id,gap,expiry,receipt,closed) VALUES(?,?,?,?,?)",
                   (token, gap, expiry, reply.body, closed))
        db.execute("INSERT INTO lease_grant(lease,received) VALUES(?,?)", (token, received))
        db.execute("DELETE FROM intake_target WHERE gap=?", (gap,))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='intake_proof_target'").fetchone():
            db.execute("DELETE FROM intake_proof_target WHERE gap=?", (gap,))
        if requested is not None and db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='named_intent'"
        ).fetchone():
            # Preserve the old review binding when recovering a historical attempt.
            db.execute("UPDATE named_intent SET granted_lease=? WHERE request=?", (token, req["id"]))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='opportunity_intent'").fetchone():
            if requested is not None:
                db.execute("UPDATE opportunity_intent SET granted_lease=? WHERE request=?", (token, req["id"]))
            else:
                # Ordinary intake may already be in flight when the local intent is queued.
                db.execute("UPDATE opportunity_intent SET state='superseded' "
                           "WHERE gap=? AND state='queued'", (gap,))
        if closed == "gleam_handoff":
            changed = db.execute("UPDATE gleam_handoff SET lease=? WHERE request=? AND lease IS NULL",
                                 (token, req["id"])).rowcount
            require(changed == 1, "Gleam request lost its reservation")
            return "gleam_handoff", 0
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


def finish(db, req, reply, received, a, now, evidence=None, *, scheduled=False, confirm_gleam=None):
    with db:
        fresh = req["action"] == "beat" and heartbeat.has_table(db) and db.execute(
            "SELECT 1 FROM beat_recovery WHERE fresh=?", (req["id"],)).fetchone()
        if fresh:
            body = response_object(reply.body)
            require(body is None or body.get("gap") in (None, req["gap"]),
                    "fresh heartbeat names a different gap")
        outcome, code = apply_reply(db, req, reply, received, a, now, confirm_gleam=confirm_gleam)
        if fresh and code == 0:
            db.execute("UPDATE beat_recovery SET renewed=1 WHERE fresh=?", (req["id"],))
        delay = SPACING
        if req["action"] == "next":
            _settle_gleam_request(db, req["id"])
            delay = _next_delay(db, req, outcome, response_object(reply.body), ordinary=True, fast_ordinary=scheduled)
        floor = received + delay
        timing = "ordinary refill" if req["action"] == "next" and delay == SPACING else "poll"
        message = f"empty ({delay}-second {timing})" if outcome == "empty" else outcome
        db.execute("UPDATE request SET outcome=?, floor=?, evidence=? WHERE id=?",
                   (outcome, floor, evidence, req["id"]))
    return code, message


def dispatch(db, args, a, clock, transport, *, schedule_work=None):
    action, now = args.command, clock()
    scheduled = schedule_work is not None
    active = held(db)
    require(all(r["id"] not in a["retired"] for r in active), "handoff conflicts with locally held lease")
    target = reason = gap = None
    isolated = set()
    if action == "next":
        gap = getattr(args, "unit", None) if scheduled else None
        proof_of = bool(gap and getattr(args, "proof_of", False))
        incidents, fences = _pending_admission(db)
        isolated = _isolated_ids(incidents) if scheduled else set()
        handoff = _gleam_handoff(db)
        require(_used_slots(active, fences if scheduled else {}, now, handoff) < CAPACITY,
                "five confirmed leases already held")
        require(not _blocking_pending(incidents, isolated), "reconcile other pending requests first")
        if (isolated and args.hard) or (gap is not None and _ordinary_continuity(incidents)):
            raise _ScheduleChanged
        params = {"handle": HANDLE}
        if gap is None:
            params["value"] = "1"
        if active or isolated or _gleam_slot(handoff):
            params["another"] = "1"
        if gap is not None:
            _require_unreserved_gap(db, handoff, gap)
            params["gap"] = gap
        if proof_of:
            params["have"] = "proof"
        if args.hard:
            params["hard"] = "1"
    else:
        gap = args.gap
        target = next((r["id"] for r in active if r["gap"] == gap), None)
        require(target is not None, "gap is not held")
        pending = db.execute("SELECT 1 FROM request WHERE outcome IS NULL AND lease=?", (target,)).fetchone()
        if pending and not (action == "beat" and scheduled and heartbeat.restored(db, target)):
            if action == "beat" and scheduled:
                raise _ScheduleChanged
            raise DeskError("target has an unresolved request")
        params = {"lease": target}
        if action == "release":
            reason = args.reason
            params["reason"] = reason
            program = _release_program(reason, args.program)
            if program is not None:
                params["program"] = program
    if action != "release":
        floor = _turn_at(db, a["not_before"])
        if action == "next":
            floor = max(floor, _poll_at(db, ordinary=gap is None and not args.hard))
        require(now >= floor, f"retry floor: wait {math.ceil(max(0, floor - now))} seconds")
    rid = secrets.token_hex(12)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if action == "release":
            require(not _publication_busy(db, target), "target has a publication in progress")
            # Validate and consume together; a local decision may have been
            # queued since the network command acquired its lock.
            queued = db.execute("SELECT reason,program FROM release_queue WHERE lease=?", (target,)).fetchone()
            require(queued is None or tuple(queued) == (reason, program),
                    "different release decision already queued for this lease")
        elif _latched_stop(db):
            raise _UpstreamStopped(_STOPPED)
        if action == "beat" and scheduled and pending:
            if not heartbeat.restored(db, target) or not db.execute(
                    "SELECT 1 FROM lease WHERE id=? AND closed IS NULL AND expiry>?", (target, clock())).fetchone():
                raise _ScheduleChanged
        if action == "next" and _draining(db):
            if scheduled:
                raise _ScheduleChanged
            raise DeskError("new grants paused for drain")
        if scheduled and action == "next":
            now = clock()
            plan = _schedule_plan(status(schedule_work, now, _read_ref=False, _hard_next=args.hard), now)
            if (plan.action is None or plan.action.command != "next" or plan.action.unit != gap
                    or plan.action.proof_of != proof_of or (args.hard and plan.action.ordinary_only)):
                raise _ScheduleChanged
        db.execute("INSERT INTO request(id,action,gap,lease,reason,sent,floor) VALUES(?,?,?,?,?,?,?)",
                   (rid, action, gap, target, reason, now, now))
        if action == "next":
            intake_mode = "named" if gap is not None else "hard" if args.hard else "ordinary"
            db.execute("INSERT INTO request_intake VALUES (?,?)", (rid, intake_mode))
            if scheduled and intake_mode == "ordinary":
                db.execute("UPDATE gleam_handoff SET first_request=coalesce(first_request,?),request=? "
                           "WHERE request IS NULL AND lease IS NULL AND suspended=0", (rid, rid))
            if gap is not None:
                db.execute("DELETE FROM intake_target WHERE gap=?", (gap,))
                if proof_of:
                    db.execute("INSERT INTO intake_proof_request SELECT ?,stage FROM intake_proof_target WHERE gap=?",
                               (rid, gap))
                    db.execute("DELETE FROM intake_proof_target WHERE gap=?", (gap,))
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='opportunity_intent'").fetchone():
                    db.execute("UPDATE opportunity_intent SET state='requested', request=? "
                               "WHERE gap=? AND state='queued'", (rid, gap))
        # Transfer release intent to the pending request atomically.
        if action == "release":
            db.execute("DELETE FROM release_queue WHERE lease=?", (target,))
    req = db.execute("SELECT * FROM request WHERE id=?", (rid,)).fetchone()
    return _send_reserved(db, req, params, a, clock, transport, scheduled=scheduled)


def _send_reserved(db, req, params, a, clock, transport, *, scheduled=False):
    rid, action = req["id"], req["action"]
    try:
        reply = transport(action, params)
    except (OSError, http.client.HTTPException):
        if scheduled and action == "next" and req["gap"] is None and "hard" not in params:
            with db:
                _quarantine_next(db, rid, clock())
        raise _UncertainRequest(f"request {rid} uncertain; obtain desk evidence before recovery") from None
    received = clock()
    # Retain the original response before interpreting it. Recovery can
    # apply the exact correlated reply once even if this process stops here.
    with db:
        db.execute("UPDATE request SET received=?,status=?,body=? WHERE id=?",
                   (received, reply.status, reply.body, rid))
        if scheduled and action == "beat":
            heartbeat.enroll(db, req, reply, received)
    try:
        return finish(db, req, reply, received, a, clock(), scheduled=scheduled)
    except DeskError as exc:
        raise _UncertainRequest(f"request {rid} uncertain: {exc}; reconcile first") from None


def _recover_beat(db, original, work, clock, transport):
    """A live read is evidence for a distinct successor, never for the original write."""
    def candidate(now, a):
        if _latched_stop(db):
            raise _UpstreamStopped(_STOPPED)
        if now < _turn_at(db, a["not_before"]):
            raise _ScheduleChanged
        row = next((r for r in heartbeat.candidates(db, now, REQUEST_TIMEOUT)
                    if r["original"] == original), None)
        if row is None or row["lease"] in a["retired"]:
            raise _ScheduleChanged
        return row

    if _observe_stop(work):
        raise _UpstreamStopped(_STOPPED)
    a = authority(work)
    with db:
        db.execute("BEGIN IMMEDIATE")
        now = clock()
        row = candidate(now, a)
        reading = row["read_sent"] is None
        if reading:
            db.execute("UPDATE beat_recovery SET read_sent=?,local_expiry=? WHERE original=?",
                       (now, row["expiry"], original))
    gap, token = row["gap"], row["lease"]
    if reading:
        try:
            reply = transport("lease", {"id": token})
        except (OSError, http.client.HTTPException):
            return 1, f"heartbeat recovery read unavailable {gap}; original stays fenced"
        live = heartbeat.record_read(db, row, reply, HANDLE, now, clock(), SPACING, REQUEST_TIMEOUT)
        return (0 if live else 1), (f"heartbeat recovery read {'confirmed' if live else 'not authoritative'} "
                                   f"{gap}; original stays fenced")

    # Recheck terminal state immediately before reservation, without a SQLite write lock.
    try:
        step = transport("step", {"gap": gap})
    except (OSError, http.client.HTTPException):
        step = None
    if step is None or not heartbeat.open_step(step, gap, now, clock()):
        with db:
            db.execute("UPDATE beat_recovery SET live_expiry=NULL WHERE original=?", (original,))
        return 1, f"heartbeat recovery step not confirmed open {gap}; original stays fenced"
    if _observe_stop(work):
        raise _UpstreamStopped(_STOPPED)
    a = authority(work)
    with db:
        db.execute("BEGIN IMMEDIATE")
        now = clock()
        row = candidate(now, a)
        planned = _schedule_plan(status(work, now, _read_ref=False), now).action
        if planned is None or planned.command != "recover-beat" or planned.original != original:
            raise _ScheduleChanged
        rid = secrets.token_hex(12)
        db.execute("INSERT INTO request(id,action,gap,lease,sent,floor) VALUES(?,'beat',?,?,?,?)",
                   (rid, gap, token, now, now))
        db.execute("UPDATE beat_recovery SET fresh=? WHERE original=?", (rid, original))
    req = db.execute("SELECT * FROM request WHERE id=?", (rid,)).fetchone()
    return _send_reserved(db, req, {"lease": token}, a, clock, transport)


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
            and req["body"] == _WORKER_1101, "board recovery requires a captured Worker 1101 next reply")
    require(not _gleam_slot(_gleam_handoff(db)) and not held(db) and not db.execute(
        "SELECT 1 FROM request WHERE outcome IS NULL AND id!=?", (req["id"],)
    ).fetchone(), "board recovery requires no open leases or other pending requests")
    evidence = _empty_board(path, req["received"], now)
    with db:
        db.execute("UPDATE request SET outcome='empty_holding',evidence=? WHERE id=?",
                   (json.dumps(evidence), req["id"]))
        _settle_gleam_request(db, req["id"])
    return 0, "reconciled: empty_holding"


def _recover_expired_release_and_quarantine(db, args, now):
    pending = {row["id"]: row for row in db.execute("SELECT * FROM request WHERE outcome IS NULL")}
    require(args.request != args.release_request and pending.keys() == {args.request, args.release_request}
            and _quarantine_rows(db) == [args.request], "pending requests do not match the exact quarantined pair")
    release = pending[args.release_request]
    require(release["action"] == "release" and release["status"] == 500 and release["received"] is not None
            and release["body"] == _WORKER_1101, "need the exact captured Worker 1101 release")
    leases = db.execute("SELECT id,gap,expiry FROM lease WHERE closed IS NULL").fetchall()
    require(not _gleam_slot(_gleam_handoff(db))
            and len(leases) == 1 and (leases[0]["id"], leases[0]["gap"]) == (release["lease"], release["gap"])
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
    _settle_gleam_request(db, args.request)
    return 0, "reconciled both requests: empty_holding"


def _recover_reply(db, req, reply, observed, a, clock, transport, evidence=None, *, exact=True):
    def confirm(gap, token, expiry, terms):
        if not exact:
            return None  # Reconstructed JSON is not an exportable original.
        live, observed_expiry = _read_gleam_lease(clock, transport, token, gap, terms)
        if not live:
            return "inactive"
        if observed_expiry < expiry or observed_expiry <= clock():
            raise _GleamReadUnconfirmed("Gleam lease readback does not confirm the captured live expiry")
        return "gleam_handoff" if expiry >= clock() + _GLEAM_HEADROOM else None

    return finish(db, req, reply, observed, a, clock(), evidence, confirm_gleam=confirm)


def recover(db, args, a, clock, transport):
    now = clock()
    req = db.execute("SELECT * FROM request WHERE id=? AND outcome IS NULL", (args.request,)).fetchone()
    require(req is not None, "unknown or already reconciled request")
    if req["status"] is not None:
        try:
            return _recover_reply(db, req, Reply(req["status"], None, req["body"]), req["received"],
                                  a, clock, transport)
        except _GleamReadUnconfirmed:
            raise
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

    def match_original(token, gap):
        if req["action"] == "next":
            require((not uuid_ok(known_token) or token == known_token) and
                    (not valid_gap(known_gap) or gap == known_gap), "evidence conflicts with captured grant identity")

    if disposition == "reply":
        require(type(data.get("status")) is int and 100 <= data["status"] <= 599
                and "body" in data and (data.get("retry_after") is None or isinstance(data["retry_after"], str)),
                "invalid response evidence")
        if req["action"] == "next" and (uuid_ok(known_token) or valid_gap(known_gap)):
            require(200 <= data["status"] < 300 and isinstance(data["body"], dict),
                    "response evidence conflicts with captured grant")
            gap, token, _ = grant(data["body"])
            match_original(token, gap)
        exact = "body_raw" in data
        if exact:
            require(isinstance(data["body_raw"], str), "invalid exact response evidence")
            raw = data["body_raw"].encode("utf-8")
            decoded = _strict_object(raw, _INTAKE_LIMIT)
            require(decoded is not None and json.dumps(decoded, sort_keys=True) == json.dumps(data["body"], sort_keys=True),
                    "exact response bytes do not match the evidence body")
        else:
            raw = json.dumps(data["body"], ensure_ascii=False).encode("utf-8")
        return _recover_reply(db, req, Reply(data["status"], data.get("retry_after"), raw),
                              data["observed_at"], a, clock, transport, evidence, exact=exact)
    require(disposition in ("not_applied", "inactive"), "unrecognized evidence disposition")
    named = req["action"] == "next" and req["gap"] is not None
    captured_identity = uuid_ok(known_token) or valid_gap(known_gap)
    require(not (named and captured_identity and disposition == "not_applied"),
            "captured named grant requires exact inactivity evidence")
    handoff = _gleam_handoff(db)
    handoff_bound = handoff is not None and handoff["request"] == req["id"]
    require(not (handoff_bound and captured_identity and disposition == "not_applied"),
            "captured Gleam-bound grant requires exact inactivity evidence")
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
        db.execute("UPDATE request SET outcome=?,evidence=? WHERE id=?", (disposition, evidence, req["id"]))
        _settle_gleam_request(db, req["id"])
    return 0, "reconciled: " + disposition


def export_receipt(db, work, gap):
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


@contextmanager
def _private_export_dir(path):
    parts = path.absolute().parts
    require(len(parts) >= 2 and ".." not in parts, "expected a private export path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open("/", flags)
    try:
        for part in parts[1:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        info = os.fstat(directory)
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077,
                "Gleam export requires an owner-private parent directory")
        yield directory
    finally:
        os.close(directory)


def _check_export_replay(directory, name, content):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb") as f:
        info = os.fstat(f.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600, "expected an owner-only mode 0600 Gleam export")
        require(f.read(len(content) + 1) == content, "Gleam export already exists with different bytes")


def _publish_gleam_export(path, content):
    with _private_export_dir(path) as directory:
        try:
            _check_export_replay(directory, path.name, content)
        except FileNotFoundError:
            name = ".gleam-handoff-" + secrets.token_hex(16)
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(content)
                    f.flush()
                    os.fsync(f.fileno())
                try:
                    os.link(name, path.name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                except FileExistsError:
                    _check_export_replay(directory, path.name, content)
            finally:
                os.unlink(name, dir_fd=directory)
        os.fsync(directory)


def _recorded_gleam_receipt(db):
    handoff = _gleam_handoff(db)
    require(handoff is not None and handoff["lease"] is not None, "no recorded Gleam handoff")
    lease = db.execute("SELECT gap,receipt,expiry FROM lease WHERE id=? AND closed='gleam_handoff'",
                       (handoff["lease"],)).fetchone()
    require(lease is not None, "Gleam handoff is missing its fenced receipt")
    return handoff, lease


def _gleam_envelope(handoff, raw):
    envelope = {"version": 1, "transfer_id": handoff["transfer_id"], "registry_id": handoff["registry_id"],
                "handle": HANDLE, "receipt": raw.decode("utf-8"), "receipt_sha256": sha256(raw).hexdigest()}
    return (json.dumps(envelope, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _export_gleam_handoff(db, path):
    handoff, lease = _recorded_gleam_receipt(db)
    _publish_gleam_export(path, _gleam_envelope(handoff, lease["receipt"]))


def _close_gleam_handoff(db, clock, transport):
    handoff, lease = _recorded_gleam_receipt(db)
    if handoff["ended"] is not None:
        return
    body = _strict_object(lease["receipt"], _INTAKE_LIMIT)
    require(body is not None, "Gleam handoff is missing its fenced receipt")
    gap, token, expiry = grant(body)
    require((token, gap, expiry) == (handoff["lease"], lease["gap"], lease["expiry"]),
            "Gleam handoff receipt does not match the fenced lease")
    terms = _gleam_terms(body, expiry)
    require(terms is not None, "Gleam handoff is missing its receipt terms")
    live, _ = _read_gleam_lease(clock, transport, token, gap, terms)
    require(not live, "Gleam lease is still live; capacity stays reserved")
    with db:
        db.execute("UPDATE gleam_handoff SET ended=? WHERE singleton=1", (clock(),))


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
    pending = set(state.get("pending_on_active", ()))
    for row in state.get("queued_releases", ()):
        if row["gap"] not in pending:
            return _SchedulePlan(argparse.Namespace(command="release", **row), "release_queued", gap=row["gap"])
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
        elif gap not in pending or lease.get("heartbeat_restored"):
            anchor = beat if beat is not None else lease.get("granted_at")
            due = expiry - LEGACY_FIRST_BEAT_LEAD if anchor is None else anchor + BEAT_INTERVAL
            latest = expiry - REQUEST_TIMEOUT
            # One last-window beat is enough when the desk confirms a fixed expiry.
            if beat is None or beat < latest:
                due = min(due, latest)
            if now >= due:
                candidate = (expiry, gap)
                renew = candidate if renew is None else min(renew, candidate)
    if renew is not None and now >= turn:
        return _SchedulePlan(argparse.Namespace(command="beat", gap=renew[1]), "renewal_due", gap=renew[1])
    if now >= turn and state.get("beat_recovery"):
        row = state["beat_recovery"][0]
        return _SchedulePlan(argparse.Namespace(command="recover-beat", **row),
                             "heartbeat_recovery", gap=row["gap"])
    isolated = _isolated_ids(state)
    if _blocking_pending(state, isolated):
        return _SchedulePlan(blocker="pending_request")
    if expired:
        return _SchedulePlan(blocker="expired_lease", gap=expired)
    if not state["intake_armed"]:
        return _SchedulePlan(blocker="disarmed")
    if state.get("intake_draining"):
        return _SchedulePlan(blocker="draining")
    if _occupied(state, now) >= CAPACITY:
        return _SchedulePlan(blocker="at_capacity")
    if now < state["not_before"]:
        return _SchedulePlan(blocker="retry_floor", reconsider_at=state["not_before"])
    target = state.get("intake_target")
    if (_ordinary_continuity(state)
            or target is not None and (any(req.get("gap") == target for req in state["pending"])
                                       or any(lease["gap"] == target for lease in active))):
        target = None
    return _SchedulePlan(argparse.Namespace(command="next", hard=False, ordinary_only=bool(isolated), unit=target,
                                             proof_of=bool(target and state.get("intake_proof_of"))))


def _schedule(work, clock, transport, sleep, *, with_hard):
    import checked_pool

    authority(work)
    with (_desk_lock(work, "intake-wait.lock", "another intake command owns scheduling"),
          ThreadPoolExecutor(max_workers=1) as fetcher):
        with writer(work, blocking=True) as db, db:
            db.execute("DROP INDEX IF EXISTS retry_floor")
            draining = _draining(db)
            armed = bool(db.execute("SELECT armed FROM intake").fetchone()[0])
        mode = "ordinary then hard" if with_hard else "ordinary only"
        gate = "new grants draining" if draining else "intake armed" if armed else "intake disarmed"
        print(f"scheduler ready ({gate}; {mode})", flush=True)
        hard_next = False
        reported = {}
        stop_reported = None
        gleam_reported = None
        refresh_at = -math.inf
        refreshing = None
        while True:
            if refreshing is not None and refreshing.done():
                _observe_stop(work, refreshing.result())
                refresh_at = time.monotonic() + STOP_REFRESH_INTERVAL
                refreshing = None
            now = clock()
            state = status(work, now, _hard_next=hard_next)
            require(state["authority"] == "authorized", state["authority"])
            stopped = state["upstream_stop"]
            if stopped and stopped != stop_reported:
                stopped = _observe_stop(work) or stopped
                print(f"upstream STOP {stopped}; intake and renewal paused", file=sys.stderr, flush=True)
                hard_next = False
            stop_reported = stopped
            gleam_state = state["gleam_handoff"]["state"]
            if gleam_state != gleam_reported:
                if gleam_state == "pending":
                    print("gleam handoff unresolved; preserve exact request, do not replay", flush=True)
                elif gleam_state == "reserved":
                    print("gleam handoff reserved; supervise private export and native readback", flush=True)
                gleam_reported = gleam_state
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
            plan = _schedule_plan(state, now)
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
            with writer(work, blocking=True) as db:
                a = authority(work)
                now = clock()
                state = status(work, now, _read_ref=plan.action.command != "release", _hard_next=hard_next)
                args = _schedule_plan(state, now).action
                if args is None or (plan.action.command == "release" and args.command != "release"):
                    continue
                try:
                    if args.command == "next":
                        if args.unit is None and not _ordinary_continuity(state) and checked_pool.select(work, db, now):
                            # A pool candidate uses this existing intake turn,
                            # not another scheduler or a side request.
                            now = clock()
                            state = status(work, now, _hard_next=hard_next)
                            args = _schedule_plan(state, now).action
                            if args is None or args.command != "next":
                                continue
                        elif args.proof_of and not checked_pool.validate_queued(work, db, now, args.unit):
                            continue  # A stale, positively unsent selection was retired.
                        args.hard = hard_next and not args.ordinary_only and args.unit is None
                    if args.command == "recover-beat":
                        code, message = _recover_beat(db, args.original, work, clock, transport)
                    else:
                        code, message = dispatch(db, args, a, clock, transport, schedule_work=work)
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
                    granted = message.startswith("grant ") or message == "gleam_handoff"
                    filled = granted and _occupied(state, now) == CAPACITY - 1
                    hard_next = with_hard and not args.hard and not filled and not args.ordinary_only and args.unit is None
            if args.command == "release":
                message = f"release {message} {args.gap}"
            elif message in ("gone", "withdrawn", "renewal_expired"):
                message = f"{message} {args.gap}"
            elif args.command == "next" and args.unit is not None and not message.startswith("grant "):
                message = f"named next {args.unit}: {message}"
            print(message, file=sys.stderr if code or args.command == "beat" else sys.stdout, flush=True)


def _checked_intake_stage(work, gap, stage, *, include_source=False):
    """Accept a retained publisher build of the exact previously assigned statement."""
    import lifecycle_publish as publish

    try:
        stage = publish._stage(work, stage.absolute())
        ready = json.loads(_private_bytes(stage / "publisher-ready.json"))["ready"]
        require(ready.get("validation") == "pinned-build" and ready.get("gap") == gap,
                "expected an exact pinned build record for this gap")
        tree, attempt = publish._verified(stage, ready)
        path = tree / _proof_path(gap)
        require(path.resolve(strict=True) == path, "checked proof path moved")
        source = _private_bytes(path)
        metadata = json.loads(_private_bytes(attempt / "checker-receipt.json"))["gap"]
        job = {"gap": gap, "source": source, "source_sha": sha256(source).hexdigest(),
               "base": ready["base"], "receipt": json.dumps({"gap": metadata})}
        publish._ready(job, ready)
        accepted = upstream.accepted(work)
        require(accepted is not None and not accepted.stopped, "could not establish current accepted proof state")
        base = upstream._base(work)
        upstream._git(base, "merge-base", "--is-ancestor", ready["base"], accepted.sha)
        require(not upstream._git(base, "ls-tree", "-z", accepted.sha, "--", _proof_path(gap)),
                "proof path is already on accepted main")
    except (KeyError, TypeError, AttributeError, ValueError, OSError, subprocess.SubprocessError,
            publish.PublishError) as exc:
        raise DeskError("could not verify the retained checked proof stage") from exc
    return (stage, metadata, source) if include_source else (stage, metadata)


def _guard_checked_admission(db, gap, metadata):
    previous = db.execute(
        "SELECT receipt,closed FROM lease WHERE gap=? ORDER BY expiry DESC LIMIT 1", (gap,)
    ).fetchone()
    require(previous is not None and previous["closed"] in REASONS
            and previous["closed"] not in ("submitted", "reduced"),
            "expected an exact previously released assignment")
    original = json.loads(previous["receipt"])
    posted = original["gap"]
    keys = ("id", "file", "module", "statement", "imports")
    require(not any(original.get(k) is not None for k in ("shard", "shards"))
            and not posted.get("shard_spec") and all(posted.get(k) == metadata.get(k) for k in keys)
            and posted.get("kind", "check") == metadata.get("kind", "check") == "check",
            "checked stage did not match the previously assigned ordinary proof")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_job'").fetchone():
        require(not db.execute(
            "SELECT 1 FROM lead_job j JOIN lease l ON l.id=j.lease WHERE l.gap=? "
            "AND (j.commit_sha IS NOT NULL OR j.pr IS NOT NULL)", (gap,)
        ).fetchone(), "an exact publication is already recorded")


def main(argv=None, *, work=WORK, clock=time.time, transport=send, sleep=time.sleep):
    parser = argparse.ArgumentParser(description="Coordinator only. Schedule serializes intake, renewal and queued releases.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="read local lease and scheduler eligibility state, even in standby")
    next_cmd = sub.add_parser("next", help="request at most one new grant")
    option = next_cmd.add_mutually_exclusive_group()
    option.add_argument("--hard", action="store_true")
    option.add_argument("--proof-of", metavar="GAP", help="queue an exact request for an already checked proof")
    next_cmd.add_argument("--checked-stage", type=Path, help="retained isolated pinned build for --proof-of")
    sub.add_parser("queue-unit", help="ask the scheduler to request one exact unit once").add_argument("gap")
    sub.add_parser("cancel-unit", help="cancel an unsent exact-unit request").add_argument("gap")
    check_step = sub.add_parser("check-step", help="public preflight: exit 3 on terminal step, 120 on upstream STOP")
    check_step.add_argument("gap")
    schedule = sub.add_parser("schedule", help="supervise renewals and continuously fill armed intake")
    schedule.add_argument("--ordinary-only", action="store_true",
                          help="skip the usual hard request after each eligible ordinary request")
    sub.add_parser("arm", help="enable scheduled intake; rearm a removed upstream STOP after a fresh check")
    sub.add_parser("arm-gleam-handoff", help="reserve one future ordinary scheduled proof for Gleam").add_argument(
        "registry_id", metavar="REGISTRY_ID")
    sub.add_parser("cancel-gleam-handoff", help="cancel only before any scheduled request has bound the permit")
    sub.add_parser("suspend-gleam-handoff", help="stop future bindings but retain any exact request and reserved slot")
    sub.add_parser("export-gleam-handoff", help="write or identically replay the private Gleam receipt").add_argument(
        "path", type=Path, metavar="PRIVATE_PATH")
    sub.add_parser("close-gleam-handoff", help="free only the Gleam slot after exact desk-confirmed end")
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
    p = sub.add_parser("recover", help="reconcile a pending request without resending it", description=__doc__,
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
            _schedule(work, clock, transport, sleep, with_hard=not args.ordinary_only)
            return 0
        if args.command == "next":
            require(bool(args.proof_of) == bool(args.checked_stage), "use --proof-of and --checked-stage together")
            if args.proof_of:
                args.command, args.gap = "queue-proof-of", args.proof_of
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
        elif args.command in ("queue-unit", "queue-proof-of", "cancel-unit"):
            require(valid_gap(args.gap) and re.fullmatch(r"L-[a-z]+-[0-9]+", args.gap), "invalid exact-unit gap ID")
            authority(work)
            stage = None
            if args.command == "queue-proof-of":
                _guard_stop(work)
                stage, metadata = _checked_intake_stage(work, args.gap, args.checked_stage)
            with _local_writer(work) as db:
                authority(work)
                current = db.execute("SELECT gap,0 AS proof_of,NULL AS stage FROM intake_target "
                                     "UNION ALL SELECT gap,1,stage FROM intake_proof_target").fetchone()
                if args.command != "cancel-unit":
                    proof = stage is not None
                    require(current is None or tuple(current) == (args.gap, int(proof), str(stage) if proof else None),
                            "another exact request is already queued; cancel it first")
                    _require_unreserved_gap(db, _gleam_handoff(db), args.gap)
                    require(not db.execute("SELECT 1 FROM lease WHERE gap=? AND closed IS NULL", (args.gap,)).fetchone(),
                            "gap already has an unclosed local lease")
                    require(not db.execute("SELECT 1 FROM request WHERE action='next' AND gap=? AND outcome IS NULL",
                                           (args.gap,)).fetchone(), "exact unit has an unresolved request")
                    if proof:
                        _guard_checked_admission(db, args.gap, metadata)
                        db.execute("INSERT OR IGNORE INTO intake_proof_target VALUES(1,?,?)", (args.gap, str(stage)))
                    else:
                        db.execute("INSERT OR IGNORE INTO intake_target VALUES (1,?)", (args.gap,))
                    label = "proof-of" if proof else "exact unit"
                    code, message = 0, f"queued {label} {args.gap}"
                else:
                    require(current is not None and current["gap"] == args.gap,
                            "no matching unsent exact unit; inspect status")
                    table = "intake_proof_target" if current["proof_of"] else "intake_target"
                    db.execute(f"DELETE FROM {table} WHERE id=1")
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='opportunity_intent'").fetchone():
                        db.execute("UPDATE opportunity_intent SET state='cancelled' WHERE gap=? AND state='queued'",
                                   (args.gap,))
                    code, message = 0, f"cancelled exact unit {args.gap}"
        elif args.command in ("dispatched", "queue-release"):
            authority(work)
            if args.command == "dispatched":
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
                if args.command == "arm-gleam-handoff":
                    authority(work)
                    with db:
                        _arm_gleam_handoff(db, args.registry_id)
                    code, message = 0, "Gleam handoff armed"
                elif args.command == "cancel-gleam-handoff":
                    authority(work)
                    with db:
                        _cancel_gleam_handoff(db)
                    code, message = 0, "unsent Gleam handoff canceled"
                elif args.command == "suspend-gleam-handoff":
                    authority(work)
                    with db:
                        _suspend_gleam_handoff(db)
                    code, message = 0, "Gleam future bindings suspended; existing fences unchanged"
                elif args.command == "export-gleam-handoff":
                    authority(work)
                    _export_gleam_handoff(db, args.path)
                    code, message = 0, "Gleam handoff exported"
                elif args.command == "close-gleam-handoff":
                    authority(work)
                    _close_gleam_handoff(db, clock, transport)
                    code, message = 0, "Gleam handoff ended"
                elif args.command == "quarantine-next":
                    with db:
                        now = clock()
                        row = db.execute("SELECT sent FROM request WHERE id=?", (args.request,)).fetchone()
                        require(row is not None and now >= row[0] + REQUEST_TIMEOUT
                                and _quarantine_next(db, args.request, now),
                                "need an ended request recorded as unqualified ordinary next with no response")
                    code, message = 0, "isolated unanswered intake; request remains pending"
                elif args.command == "recover":
                    code, message = recover(db, args, authority(work), clock, transport)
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
        detail = ""
        if isinstance(exc, sqlite3.Error):
            name = getattr(exc, "sqlite_errorname", "")
            if isinstance(name, str) and re.fullmatch(r"SQLITE_[A-Z0-9_]{1,48}", name):
                detail = f"{name}; "
        elif isinstance(exc, OSError) and type(exc.errno) is int:
            detail = f"errno={exc.errno}; "
        print(f"invalid private file or state I/O failure; {detail}inspect status before acting", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
