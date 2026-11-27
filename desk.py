"""Sole coordinator's desk client. All network calls are single-shot, including next (GET).

Recovery is LOCAL ONLY. A request ID in status means the original call may have
changed desk state. Never clear the DB, resend the request, or infer loss from
an expired clock. `recover REQUEST` consumes the saved HTTP reply, if complete.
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
from urllib.parse import urlencode
from uuid import UUID

import _upstream_controls as upstream


HANDLE = "sheganinans"
WORK = Path(__file__).resolve().parent / ".workdir"
SPACING = 5
REQUEST_TIMEOUT = 30
INTAKE_TIMEOUT = 15
CAPACITY = 5
BEAT_INTERVAL = 600
POLL_INTERVAL = 15
SLOW_SIGNAL = 600
SLOW_POLL_INTERVAL = 60
NAMED_REVIEW_MAX_AGE = 180  # From nomination after Main's public preflight.
REASONS = ("submitted", "reduced", "exhausted", "hypothesis_too_weak", "missing_lemma",
           "statement_seems_false", "does_not_elaborate", "out_of_time", "other")
GAP = re.compile(r"L-[a-z0-9]+(?:-[a-z0-9]+)+")
STOP_REFRESH_INTERVAL = 60
_STOP_TABLE = "CREATE TABLE IF NOT EXISTS upstream_stop (id INTEGER PRIMARY KEY CHECK(id=1), sha TEXT NOT NULL)"
_NAMED_QUEUED = "request IS NULL AND skipped IS NULL"
_STOPPED = "upstream STOP is latched; inspect status and explicitly arm after removal"


class _UpstreamStopped(Exception):
    """The trusted global stop admitted no new operation."""


class DeskError(Exception):
    """Messages must contain no remote text, URLs, private UUIDs or credentials."""


class _UncertainRequest(DeskError):
    """A send may have changed desk state; the pending row must survive."""


class _QuarantinedRequest(_UncertainRequest):
    """An unqualified intake lost its reply and reserves one possible slot."""


class _ScheduleChanged(Exception):
    """Replan without consuming intake when a named preflight lost its turn."""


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
CREATE TABLE IF NOT EXISTS dispatched (
    lease TEXT PRIMARY KEY REFERENCES lease(id), at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS release_queue (
    lease TEXT PRIMARY KEY REFERENCES lease(id), reason TEXT NOT NULL, program TEXT, queued REAL NOT NULL);
CREATE TABLE IF NOT EXISTS retired (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS request (
    id TEXT PRIMARY KEY, action TEXT NOT NULL, gap TEXT, lease TEXT, reason TEXT,
    sent REAL NOT NULL, floor REAL NOT NULL, received REAL, status INTEGER, body BLOB,
    evidence TEXT, outcome TEXT);
CREATE TABLE IF NOT EXISTS request_intake (
    request TEXT PRIMARY KEY REFERENCES request(id),
    mode TEXT NOT NULL CHECK(mode IN ('ordinary','hard','named')));
CREATE TABLE IF NOT EXISTS independent_next (
    release_request TEXT PRIMARY KEY REFERENCES request(id),
    next_request TEXT NOT NULL UNIQUE REFERENCES request(id));
CREATE TABLE IF NOT EXISTS intake_quarantine (
    request TEXT PRIMARY KEY REFERENCES request(id), recorded REAL NOT NULL);
CREATE INDEX IF NOT EXISTS unresolved ON request(sent) WHERE outcome IS NULL;
CREATE TABLE IF NOT EXISTS intake (armed INTEGER NOT NULL CHECK(armed IN (0,1)));
INSERT INTO intake SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM intake);
CREATE TABLE IF NOT EXISTS intake_drain (id INTEGER PRIMARY KEY CHECK(id=1));
CREATE TABLE IF NOT EXISTS named_intent (
    id INTEGER PRIMARY KEY, gap TEXT NOT NULL, queued_at REAL NOT NULL, review TEXT NOT NULL,
    request TEXT UNIQUE REFERENCES request(id), skipped TEXT,
    granted_lease TEXT UNIQUE REFERENCES lease(id),
    CHECK(request IS NULL OR skipped IS NULL),
    CHECK(granted_lease IS NULL OR request IS NOT NULL));
CREATE INDEX IF NOT EXISTS named_by_gap ON named_intent(gap,id);
CREATE UNIQUE INDEX IF NOT EXISTS one_named_queued ON named_intent((1))
    WHERE request IS NULL AND skipped IS NULL;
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
def _local_writer(work, *, create=False):
    # Local decisions only need a short SQLite transaction. The network lock
    # can be held across transport, after the request transaction has committed.
    with _journal(_desk_directory(work), create=create) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def _has_named(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='named_intent'").fetchone() is not None


def _queued_named(db):
    return db.execute(f"SELECT id,gap,queued_at,review FROM named_intent WHERE {_NAMED_QUEUED}").fetchone()


def _skip_named(db, intent_id, outcome):
    db.execute(f"UPDATE named_intent SET skipped=? WHERE id=? AND {_NAMED_QUEUED}", (outcome, intent_id))


def _fresh_named(intent, now):
    return 0 <= now - intent["queued_at"] < NAMED_REVIEW_MAX_AGE


def target_binding(posted):
    """Stable identity of the proof context, independent of grant price and time."""
    return {"statement_sha256": sha256(posted["statement"].encode()).hexdigest(),
            "imports_sha256": sha256(json.dumps(posted["imports"], separators=(",", ":")).encode()).hexdigest(),
            "mode": posted.get("kind", "check")}


def queue_named(work: Path, gap: str, review: dict, now: float) -> int:
    """Record Main's exact sanitized review, after its Git and official step preflight."""
    require(valid_gap(gap) and number(now), "invalid named intake gap or time")
    core = {"desk_version", "note", "premise", "proof_pin"}
    require(isinstance(review, dict) and review.keys() in (core, core | {"target"}),
            "invalid named intake review fields")
    premise = review["premise"]
    require(isinstance(review["desk_version"], str) and re.fullmatch(r"[0-9a-f]{64}", review["desk_version"])
            and type(review["note"]) is int and 0 < review["note"] < 2**63
            and isinstance(premise, str) and 0 < len(premise) <= 512 and premise.strip() and premise.isprintable()
            and not re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", premise, re.I)
            and isinstance(review["proof_pin"], str) and re.fullmatch(r"[0-9a-f]{40}", review["proof_pin"]),
            "invalid named intake review")
    if "target" in review:
        binding = review["target"]
        require(isinstance(binding, dict) and binding.keys() == {"statement_sha256", "imports_sha256", "mode"}
                and binding["mode"] == "check"
                and all(isinstance(binding[field], str) and re.fullmatch(r"[0-9a-f]{64}", binding[field])
                        for field in ("statement_sha256", "imports_sha256")),
                "invalid named intake target binding")
    authority(work)
    review_json = json.dumps(review, sort_keys=True)
    with _local_writer(work, create=True) as db:
        require(not _latched_stop(db), _STOPPED)
        require(not _quarantine_rows(db), "named intake is blocked by a quarantined ordinary request")
        require(not db.execute("SELECT 1 FROM lease WHERE gap=? AND closed IS NULL", (gap,)).fetchone(),
                "named intake gap is already held")
        require(not db.execute(
            "SELECT 1 FROM named_intent n JOIN request r ON r.id=n.request WHERE r.outcome IS NULL"
        ).fetchone(), "reconcile pending named intake first")
        if intent := _queued_named(db):
            if _fresh_named(intent, now):
                require(intent["gap"] == gap and intent["review"] == review_json,
                        "different named intake already queued")
                return intent["id"]
            _skip_named(db, intent["id"], "review_expired")
        cursor = db.execute("INSERT INTO named_intent(gap,queued_at,review) VALUES(?,?,?)",
                            (gap, now, review_json))
        assert cursor.lastrowid is not None
        return cursor.lastrowid


def _reply_gap(raw):
    gap = (response_object(raw) or {}).get("gap")
    if isinstance(gap, dict) and valid_gap(gap.get("id")):
        return gap["id"]
    return None


def named_history(work: Path, gap: str | None = None, limit: int = 16) -> list[dict]:
    """Return recent sanitized decisions without request IDs or private reconciliation evidence."""
    require(gap is None or valid_gap(gap), "invalid named intake gap")
    require(type(limit) is int and 1 <= limit <= 64, "named intake history limit must be 1..64")
    path = work / "desk" / "state.sqlite3"
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not _has_named(db):
            return []
        result = []
        for row in db.execute(
            "SELECT n.id,n.gap,n.queued_at,n.review,n.request,n.skipped,r.outcome,r.body "
            "FROM named_intent n LEFT JOIN request r ON r.id=n.request "
            + ("WHERE n.gap=? " if gap is not None else "") + "ORDER BY n.id DESC LIMIT ?",
            (gap, limit) if gap is not None else (limit,)
        ):
            observed = _reply_gap(row["body"])
            outcome = row["skipped"] if row["skipped"] is not None else row["outcome"]
            if row["skipped"] is not None:
                state = "skipped"
            elif row["outcome"] is not None:
                state = "resolved"
            elif row["request"] is not None:
                state = "pending"
                if observed is not None and observed != row["gap"]:
                    outcome = "mismatched_grant"
            else:
                state = "queued"
            result.append({"id": row["id"], "gap": row["gap"], "queued_at": row["queued_at"],
                           "review": json.loads(row["review"]), "state": state,
                           "outcome": outcome, "observed_gap": observed})
    return result


def named_review_for_lease(work: Path, token: str) -> dict | None:
    """Return the reviewed source only for the exact current named grant generation."""
    require(uuid_ok(token), "invalid lease identity")
    path = work / "desk" / "state.sqlite3"
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if not _has_named(db):
            return None
        row = db.execute(
            "SELECT n.review FROM named_intent n JOIN lease l ON l.id=n.granted_lease "
            "WHERE l.id=? AND l.closed IS NULL", (token,)
        ).fetchone()
        return json.loads(row[0]) if row is not None else None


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
    if _has_named(db):
        db.execute(f"UPDATE named_intent SET skipped='upstream_stop' WHERE {_NAMED_QUEUED}")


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
                                        "WHERE r.outcome IS NULL")]


def _blocking_pending(db, quarantine=()):
    return any(row[0] not in quarantine for row in db.execute("SELECT id FROM request WHERE outcome IS NULL"))


def _quarantine_next(db, rid, now):
    """Reserve one possible grant; leave the original request pending for recovery."""
    pending = db.execute(
        "SELECT r.id,r.action,r.gap,r.lease,r.status,r.received,i.mode "
        "FROM request r LEFT JOIN request_intake i ON i.request=r.id WHERE r.outcome IS NULL"
    ).fetchall()
    if len(pending) != 1 or tuple(pending[0]) != (rid, "next", None, None, None, None, "ordinary"):
        return False
    db.execute("INSERT OR IGNORE INTO intake_quarantine VALUES (?,?)", (rid, now))
    return True


def _ended_worker_release(db, release_id, active):
    req = db.execute(
        "SELECT gap,lease,received,status,body FROM request "
        "WHERE id=? AND action='release' AND outcome IS NULL", (release_id,)
    ).fetchone()
    return (req is not None and req["received"] is not None and req["status"] == 500
            and req["body"] == b"error code: 1101\n"
            and any((r["id"], r["gap"]) == (req["lease"], req["gap"]) for r in active))


def _independent_attempted(db, release_id):
    return db.execute("SELECT 1 FROM independent_next WHERE release_request=?", (release_id,)).fetchone() is not None


def _independent_release(db, release_id, active):
    """One new ordinary request after a recorded release failure, not release recovery."""
    require(_ended_worker_release(db, release_id, active),
            "need an exact unresolved Worker 1101 release for a recorded holding")
    require(not _independent_attempted(db, release_id), "independent next already attempted for this release")


def _automatic_independent_release(db, pending, quarantine):
    if len(pending) != 2 or len(quarantine) != 1:
        return None
    release, = (r for r in pending if r["id"] != quarantine[0])
    if (release["action"] == "release" and release["status"] == 500
            and db.execute("SELECT 1 FROM sqlite_master WHERE name='independent_next'").fetchone()
            and _ended_worker_release(db, release["id"], held(db))
            and not _independent_attempted(db, release["id"])):
        return release["id"]
    return None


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
            require(not _blocking_pending(db, _quarantine_rows(db)), "reconcile pending requests first")
            db.execute("DELETE FROM upstream_stop")
            db.execute("UPDATE intake SET armed=1")
    if stopped:
        raise _UpstreamStopped(_STOPPED)


def _turn_at(db, authority_floor):
    row = db.execute("SELECT coalesce(received,sent) FROM request ORDER BY rowid DESC LIMIT 1").fetchone()
    return max(authority_floor, row[0] + SPACING) if row is not None else authority_floor


def _poll_delay(body):
    return SLOW_POLL_INTERVAL if body and body.get("retry_after_s") == SLOW_SIGNAL else POLL_INTERVAL


def _latest_next(db):
    return db.execute("SELECT sent,received,status,body,evidence,outcome FROM request "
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


def status(work, now, *, _read_ref=True, _intake_detail=False):
    try:
        a = authority(work)
        mode, floor = "authorized", a["not_before"]
    except DeskError as exc:
        mode, floor = str(exc), 0
    out = {"authority": mode, "turn_at": floor, "not_before": floor, "active": [], "undispatched": [],
           "pending": [], "intake_armed": False, "intake_draining": False, "upstream_stop": None}
    if _intake_detail:
        out["last_intake"] = None
    path = work / "desk" / "state.sqlite3"
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            # A first invocation may still be creating the schema.
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='request'").fetchone():
                out["turn_at"] = _turn_at(db, floor)
                latest = _latest_next(db)
                observed, body = _next_observation(latest)
                if latest is not None:
                    out["not_before"] = max(out["turn_at"], observed + _poll_delay(body))
                else:
                    out["not_before"] = out["turn_at"]
                if _intake_detail:
                    out["last_intake"] = _intake_summary(latest, body)
                out["active"] = [dict(r) for r in db.execute(
                    "SELECT gap,expiry,beat FROM lease WHERE closed IS NULL ORDER BY gap")]
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='dispatched'").fetchone():
                    out["undispatched"] = [r[0] for r in db.execute(
                        "SELECT l.gap FROM lease l LEFT JOIN dispatched d ON d.lease=l.id "
                        "WHERE l.closed IS NULL AND d.lease IS NULL ORDER BY l.gap")]
                else:
                    out["undispatched"] = [r["gap"] for r in out["active"]]
                out["pending"] = [dict(r) for r in db.execute(
                    "SELECT id,action,gap,sent,status FROM request WHERE outcome IS NULL ORDER BY sent")]
                if quarantine := _quarantine_rows(db):
                    out["quarantined_intake"] = quarantine
                    if release := _automatic_independent_release(db, out["pending"], quarantine):
                        out["independent_release"] = release
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='release_queue'").fetchone():
                out["queued_releases"] = [dict(r) for r in db.execute(
                    "SELECT l.gap,q.reason,q.program FROM release_queue q JOIN lease l ON l.id=q.lease "
                    "WHERE l.closed IS NULL ORDER BY q.queued,l.gap")]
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
    changes = db.execute("UPDATE lease SET closed=? WHERE id=? AND gap=? AND closed IS NULL",
                         (why, req["lease"], req["gap"])).rowcount
    require(changes == 1, "target no longer held; cannot apply reply")
    db.execute("DELETE FROM release_queue WHERE lease=?", (req["lease"],))


def response_object(raw):
    try:
        obj = json.loads(raw) if raw is not None else None
    except (ValueError, RecursionError):
        obj = None
    return obj if isinstance(obj, dict) else None


def apply_reply(db, req, reply, received, a, now):
    """Apply one correlated response in the caller's transaction. Return result and CLI code."""
    action = req["action"]
    if reply.status == 429:
        body = response_object(reply.body)
        require(not body or not (body.get("lease") or body.get("gap")), "throttle response carries possible grant")
        return "rate_limited", 1
    if reply.status == 410 and action in ("beat", "release"):
        close_lease(db, req, "gone")
        return "gone", 1
    require(200 <= reply.status < 300, "inconclusive HTTP status")
    body = response_object(reply.body)
    require(isinstance(body, dict), "missing or invalid reply body")
    if action == "next":
        if "gap" in body and body["gap"] is None and body.get("lease") is None:
            return "empty", 1
        gap, token, expiry = grant(body)
        requested = req["gap"] if "gap" in req.keys() else None
        require(requested is None or gap == requested, "named next granted a different gap")
        existing = db.execute("SELECT receipt FROM lease WHERE id=? AND gap=? AND closed IS NULL",
                              (token, gap)).fetchone()
        if existing:
            old = json.loads(existing[0])
            assigned = ("file", "module", "statement", "imports", "kind", "shard_spec")
            if (all(old["gap"].get(k) == body["gap"].get(k) for k in assigned)
                    and all(old.get(k) == body.get(k) for k in ("shard", "shards"))):
                return "already_held", 1
        require(token not in a["retired"] and not db.execute(
            "SELECT id FROM lease WHERE id=? UNION ALL SELECT id FROM retired WHERE id=?", (token, token)).fetchone(),
            "duplicate or retired lease identity")
        active = held(db)
        require(len(active) < CAPACITY and all(r["gap"].replace("-", "_") != gap.replace("-", "_") for r in active),
                "duplicate gap or capacity exceeded")
        db.execute("INSERT INTO lease(id,gap,expiry,receipt) VALUES(?,?,?,?)", (token, gap, expiry, reply.body))
        if requested is not None:
            changed = db.execute("UPDATE named_intent SET granted_lease=? WHERE request=?",
                                 (token, req["id"])).rowcount
            require(changed == 1, "named request has no linked review")
        return "grant " + gap, 0 if expiry > now else 1
    if action == "beat":
        token, expiry = lease_info(body)
        require(token == req["lease"], "beat acknowledged a different lease")
        changes = db.execute("UPDATE lease SET expiry=?,beat=? WHERE id=? AND gap=? AND closed IS NULL",
                             (expiry, received, token, req["gap"])).rowcount
        require(changes == 1, "target no longer held; cannot apply beat")
        return (f"renewed {req['gap']} until {expiry:.0f}", 0) if expiry > now else ("renewal_expired", 1)
    require(body.get("released") == req["gap"] and body.get("reason") == req["reason"],
            "release acknowledgment does not match request")
    close_lease(db, req, req["reason"])
    return "released", 0


def finish(db, req, reply, received, a, now, evidence=None):
    with db:
        outcome, code = apply_reply(db, req, reply, received, a, now)
        delay = _poll_delay(response_object(reply.body)) if req["action"] == "next" else SPACING
        floor = received + delay
        message = f"empty ({delay}-second poll)" if outcome == "empty" else outcome
        db.execute("UPDATE request SET outcome=?, floor=?, evidence=? WHERE id=?",
                   (outcome, floor, evidence, req["id"]))
    return code, message


def _named_proof_status(work, gap):
    """Use local Git only; a moved/unknown ref cannot authorize the named request."""
    accepted = upstream.accepted(work)
    if accepted is None:
        return "git_unavailable", None
    if accepted.stopped:
        return "upstream_stop", accepted.sha
    path = _proof_path(gap)
    try:
        skipped = "accepted_proof" if path in upstream.pinned_proof_blobs(work, accepted.sha, (path,)) else None
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        skipped = "git_unavailable"
    current = upstream.accepted(work)
    if current is None:
        return "git_unavailable", None
    if current.stopped:
        return "upstream_stop", current.sha
    if current != accepted:
        return "accepted_ref_changed", None
    return skipped, None


def dispatch(db, args, a, clock, transport, *, named_work=None, scheduled=False):
    action, now = args.command, clock()
    active = held(db)
    require(all(r["id"] not in a["retired"] for r in active), "handoff conflicts with locally held lease")
    target = reason = gap = None
    independent = getattr(args, "independent_release", None)
    if action == "next":
        quarantine = _quarantine_rows(db) if scheduled else []
        if independent is not None:
            require(scheduled and not args.hard, "independent intake is ordinary only")
            _independent_release(db, independent, active)
        require(len(active) + len(quarantine) < CAPACITY, "five leases or reserved slots already held")
        permitted = quarantine if independent is None else (*quarantine, independent)
        require(not _blocking_pending(db, permitted), "reconcile other pending requests first")
        require(not quarantine or not args.hard, "only unqualified ordinary intake while a slot is reserved")
        params = {"handle": HANDLE}
        if active or quarantine:
            params["another"] = "1"
        if args.hard:
            params["hard"] = "1"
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
    if action != "release":
        floor = _turn_at(db, a["not_before"])
        if action == "next":
            floor = max(floor, _poll_at(db))
        require(now >= floor, f"retry floor: wait {math.ceil(max(0, floor - now))} seconds")
    intent = skipped = None
    if action == "next" and independent is None and not args.hard and named_work is not None and not quarantine:
        intent = _queued_named(db)
        if intent is not None:
            if not _fresh_named(intent, now):
                skipped = "review_expired"
            elif any(row["gap"] == intent["gap"] for row in active):
                skipped = "already_held"
            else:
                skipped, stopped = _named_proof_status(named_work, intent["gap"])
                if stopped is not None:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        _latch_stop(db, stopped)
                    raise _UpstreamStopped(_STOPPED)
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
        if action == "next" and _draining(db):
            if scheduled and independent is None:
                raise _ScheduleChanged
            raise DeskError("new grants paused for drain")
        if independent is not None:
            now = clock()
            state = status(named_work or args.work, now, _read_ref=False)
            if named_work is None:
                plan = _schedule_plan(state, now, permitted_pending=(independent,))
                require(plan.action is not None and plan.action.command == "next",
                        f"independent intake blocked: {plan.blocker}")
            else:
                plan = _schedule_plan(state, now, allow_independent=True)
                if getattr(plan.action, "independent_release", None) != independent:
                    raise _ScheduleChanged
        if intent is not None:
            # Local releases, authority and beat deadlines may have changed
            # during the Git probe. Recheck before reserving the transport.
            state = status(named_work, clock(), _read_ref=False)
            now = clock()
            plan = _schedule_plan(state, now)
            queued = _queued_named(db)
            if (plan.action is None or plan.action.command != "next"
                    or authority(named_work) != a or queued is None or queued["id"] != intent["id"]):
                raise _ScheduleChanged
            if not _fresh_named(intent, now):
                skipped = "review_expired"
            if skipped is not None:
                _skip_named(db, intent["id"], skipped)
            else:
                gap = params["gap"] = intent["gap"]
        db.execute("INSERT INTO request(id,action,gap,lease,reason,sent,floor) VALUES(?,?,?,?,?,?,?)",
                   (rid, action, gap, target, reason, now, now))
        if action == "next":
            intake_mode = "named" if gap is not None else "hard" if args.hard else "ordinary"
            db.execute("INSERT INTO request_intake VALUES (?,?)", (rid, intake_mode))
            if independent is not None:
                db.execute("INSERT INTO independent_next VALUES (?,?)", (independent, rid))
        # Transfer intent to the pending request atomically; recovery, not the
        # queue, owns it from here, even if the process dies before sending.
        if action == "release":
            db.execute("DELETE FROM release_queue WHERE lease=?", (target,))
        elif intent is not None and skipped is None:
            db.execute("UPDATE named_intent SET request=? WHERE id=?", (rid, intent["id"]))
    req = db.execute("SELECT * FROM request WHERE id=?", (rid,)).fetchone()
    try:
        reply = transport(action, params)
    except (OSError, http.client.HTTPException):
        if scheduled and action == "next" and intake_mode == "ordinary":
            with db:
                quarantined = _quarantine_next(db, rid, clock())
            if quarantined:
                raise _QuarantinedRequest(rid) from None
        raise _UncertainRequest(f"request {rid} uncertain; obtain desk evidence before recovery") from None
    received = clock()
    # Retain the original response before interpreting it. Recovery can
    # apply the exact correlated reply once even if this process stops here.
    with db:
        db.execute("UPDATE request SET received=?,status=?,body=? WHERE id=?",
                   (received, reply.status, reply.body, rid))
    try:
        return finish(db, req, reply, received, a, clock())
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


def recover(db, args, a, now):
    req = db.execute("SELECT * FROM request WHERE id=? AND outcome IS NULL", (args.request,)).fetchone()
    require(req is not None, "unknown or already reconciled request")
    if req["status"] is not None:
        try:
            return finish(db, req, Reply(req["status"], None, req["body"]), req["received"], a, now)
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
        reply = Reply(data["status"], data.get("retry_after"), json.dumps(data["body"], ensure_ascii=False).encode())
        return finish(db, req, reply, data["observed_at"], a, now, evidence)
    require(disposition in ("not_applied", "inactive"), "unrecognized evidence disposition")
    named = req["action"] == "next" and req["gap"] is not None
    captured_identity = uuid_ok(known_token) or valid_gap(known_gap)
    require(not (named and captured_identity and disposition == "not_applied"),
            "captured named grant requires exact inactivity evidence")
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


def _schedule_plan(state, now, *, permitted_pending=(), allow_independent=False):
    if state["authority"] != "authorized":
        return _SchedulePlan(blocker="standby")
    independent = state.get("independent_release") if allow_independent else None
    if independent is not None:
        permitted_pending = (independent,)
    pending = {req["gap"] for req in state["pending"]}
    permitted_expired = {req["gap"] for req in state["pending"] if req["id"] in permitted_pending}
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
            if gap not in permitted_expired:
                expired = expired or gap
        elif gap not in pending:
            due = expiry - BEAT_INTERVAL if beat is None else beat + BEAT_INTERVAL
            if now >= min(due, expiry - REQUEST_TIMEOUT):
                candidate = (expiry, gap)
                renew = candidate if renew is None else min(renew, candidate)
    if renew is not None and now >= turn:
        return _SchedulePlan(argparse.Namespace(command="beat", gap=renew[1]), "renewal_due", gap=renew[1])
    quarantine = state.get("quarantined_intake", ())
    if any(req["id"] not in quarantine and req["id"] not in permitted_pending for req in state["pending"]):
        return _SchedulePlan(blocker="pending_request")
    if expired:
        return _SchedulePlan(blocker="expired_lease", gap=expired)
    if not state["intake_armed"]:
        return _SchedulePlan(blocker="disarmed")
    if state.get("intake_draining"):
        return _SchedulePlan(blocker="draining")
    if len(active) + len(quarantine) >= CAPACITY:
        return _SchedulePlan(blocker="at_capacity")
    if now < state["not_before"]:
        return _SchedulePlan(blocker="retry_floor", reconsider_at=state["not_before"])
    return _SchedulePlan(argparse.Namespace(command="next", hard=False, independent_release=independent))


def _schedule(work, clock, transport, sleep, *, with_hard):
    authority(work)
    with (_desk_lock(work, "intake-wait.lock", "another intake command owns scheduling"),
          ThreadPoolExecutor(max_workers=1) as fetcher):
        with writer(work, blocking=True) as db, db:
            db.execute("DROP INDEX IF EXISTS retry_floor")
            draining = _draining(db)
            if not draining:
                db.execute("UPDATE intake SET armed=0")
        mode = "ordinary then hard" if with_hard else "ordinary only"
        gate = "new grants draining" if draining else "intake disarmed"
        print(f"scheduler ready ({gate}; {mode})", flush=True)
        hard_next = False
        reported = {}
        stop_reported = None
        refresh_at = -math.inf
        refreshing = None
        while True:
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
            plan = _schedule_plan(state, now, allow_independent=True)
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
                state = status(work, now, _read_ref=plan.action.command != "release")
                args = _schedule_plan(state, now, allow_independent=True).action
                if args is None or (plan.action.command == "release" and args.command != "release"):
                    continue
                if args.command == "next":
                    args.hard = hard_next and not state.get("quarantined_intake") and args.independent_release is None
                try:
                    code, message = dispatch(db, args, a, clock, transport, named_work=work, scheduled=True)
                except _QuarantinedRequest as exc:
                    hard_next = False
                    print(f"request {exc} uncertain; one intake slot reserved; obtain exact desk evidence",
                          file=sys.stderr, flush=True)
                    continue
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
                    filled = message.startswith("grant ") and len(state["active"]) == CAPACITY - 1
                    hard_next = with_hard and not args.hard and not filled and not state.get("quarantined_intake")
            if args.command == "release":
                message = f"release {message} {args.gap}"
            elif message in ("gone", "renewal_expired"):
                message = f"{message} {args.gap}"
            print(message, file=sys.stderr if code or args.command == "beat" else sys.stdout, flush=True)


def main(argv=None, *, work=WORK, clock=time.time, transport=send, sleep=time.sleep):
    parser = argparse.ArgumentParser(description="Coordinator only. Schedule serializes intake, renewal and queued releases.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="read local lease and scheduler eligibility state, even in standby")
    sub.add_parser("next", help="request at most one new grant").add_argument("--hard", action="store_true")
    p = sub.add_parser("next-independent", help="operator-authorized one-shot ordinary intake after exact release failure")
    p.add_argument("release_request", help="unresolved Worker 1101 release request ID (not a lease UUID)")
    check_step = sub.add_parser("check-step", help="public preflight: exit 3 on terminal step, 120 on upstream STOP")
    check_step.add_argument("gap")
    schedule = sub.add_parser("schedule", help="supervise renewals and continuously fill armed intake")
    schedule.add_argument("--ordinary-only", action="store_true",
                          help="skip the usual hard request after each eligible ordinary request")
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
    quarantine = sub.add_parser("quarantine-next", help="reserve one slot for a known completed unanswered unqualified next")
    quarantine.add_argument("request", help="exact request ID from the scheduler's completed transport failure")
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            now = clock()
            state = status(work, now, _intake_detail=True)
            plan = _schedule_plan(state, now, allow_independent=True)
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
            authority(work)
            with _desk_lock(work, "intake-wait.lock", "another intake command owns scheduling"):
                _observe_stop(work, upstream.refresh(work))
                with writer(work) as db:
                    code, message = dispatch(db, args, authority(work), clock, transport)
        elif args.command == "next-independent":
            authority(work)
            refreshed = upstream.refresh(work)
            require(refreshed is not None, "need fresh accepted upstream before independent intake")
            _guard_stop(work, refreshed)
            # Use the sole transport lock, even while the scheduler waits on
            # the old release. This command does not start a scheduler or loop.
            with writer(work) as db:
                request = argparse.Namespace(command="next", hard=False, work=work,
                                             independent_release=args.release_request)
                code, message = dispatch(db, request, authority(work), clock, transport, scheduled=True)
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
                if args.command == "quarantine-next":
                    with db:
                        now = clock()
                        row = db.execute("SELECT sent FROM request WHERE id=?", (args.request,)).fetchone()
                        require(row is not None and now >= row[0] + REQUEST_TIMEOUT
                                and _quarantine_next(db, args.request, now),
                                "need a single ended request recorded as unqualified ordinary next with no response")
                    code, message = 0, "reserved one intake slot; request remains pending"
                elif args.command == "recover":
                    code, message = recover(db, args, a, clock())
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
    except (ValueError, OSError, sqlite3.Error, RecursionError):
        print("invalid private file or state I/O failure; inspect status before acting", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
