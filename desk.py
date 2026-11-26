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

For beat/release, gap and lease must be the originally addressed pair. Instead
of reply, `not_applied` attests the desk confirmed NO change from this request;
`inactive` attests the desk confirmed a particular lease no longer held, and
requires `affected_gap` and `affected_lease`. Preserve the actual confirmation
in `source`, or reference the retained private record there. The coordinator,
not this offline parser, authenticates that evidence. A guess, a local timeout,
or an unrelated grant is not evidence. Always beat again just before submission.
A usable saved response always wins over external evidence; a recovered grant
is held, not discarded. If an original reply names a lease and gap, a corrected
grant or a confirmation of inactivity must identify that same pair.
"""

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
import fcntl
import http.client
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import tempfile
import time
from urllib.parse import urlencode
from uuid import UUID


HANDLE = "sheganinans"
WORK = Path(__file__).resolve().parent / ".workdir"
SPACING = 5
BACKOFF = 180
CAPACITY = 5
BEAT_INTERVAL = 600
STANDARD_EMPTY_WAIT = 300
FAST_EMPTY_WAIT = 15
FAST_EMPTY = f"empty ({FAST_EMPTY_WAIT}-second retry)"
BACKLOG_EMPTY_WAIT = 600
BACKLOG_RETRY = 60
BACKLOG_EMPTY = f"empty (checker backlog; {BACKLOG_RETRY}-second retry)"
# Observed empty intake backoff plus one request allowance.
INTAKE_BACKOFF_RESERVE = STANDARD_EMPTY_WAIT + 30
REASONS = ("submitted", "reduced", "exhausted", "hypothesis_too_weak", "missing_lemma",
           "statement_seems_false", "does_not_elaborate", "out_of_time", "other")
GAP = re.compile(r"L-[a-z0-9]+(?:-[a-z0-9]+)+")


class DeskError(Exception):
    """Messages must contain no remote text, URLs, private UUIDs or credentials."""


class _UncertainRequest(DeskError):
    """A send may have changed desk state; the pending row must survive."""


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


def number(value):
    return type(value) in (float, int) and 0 <= value <= sys.float_info.max


def private_json(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and not info.st_mode & 0o077, "expected an owner-only regular evidence/authority file")
        data = json.load(f)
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
CREATE INDEX IF NOT EXISTS retry_floor ON request(floor);
CREATE INDEX IF NOT EXISTS unresolved ON request(sent) WHERE outcome IS NULL;
CREATE TABLE IF NOT EXISTS intake (armed INTEGER NOT NULL CHECK(armed IN (0,1)));
INSERT INTO intake SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM intake);
"""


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


def status(work, now):
    try:
        a = authority(work)
        mode, floor = "authorized", a["not_before"]
    except DeskError as exc:
        mode, floor = str(exc), 0
    out = {"authority": mode, "not_before": floor, "active": [], "undispatched": [],
           "pending": [], "intake_armed": False}
    path = work / "desk" / "state.sqlite3"
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            # A first invocation may still be creating the schema.
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='request'").fetchone():
                out["not_before"] = max(floor, db.execute("SELECT coalesce(max(floor),0) FROM request").fetchone()[0])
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
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='release_queue'").fetchone():
                eligible = "q.eligible" if _has_release_deadline(db) else "0"
                out["queued_releases"] = [dict(r) for r in db.execute(
                    f"SELECT l.gap,q.reason,q.program,{eligible} AS eligible FROM release_queue q JOIN lease l ON l.id=q.lease "
                    "WHERE l.closed IS NULL ORDER BY q.queued,l.gap")]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='intake'").fetchone():
                out["intake_armed"] = bool(db.execute("SELECT coalesce(max(armed),0) FROM intake").fetchone()[0])
            if _has_lead_jobs(db):
                out["publication"] = [r[0] for r in db.execute(
                    "SELECT l.gap FROM lease l JOIN lead_job j ON j.lease=l.id "
                    "WHERE l.closed IS NULL AND l.expiry>? AND j.phase='pr_wait' ORDER BY l.gap",
                    (now,))]
                if out["publication"] and not _lifecycle_running(work):
                    out["publication"] = []
    out["wait_seconds"] = math.ceil(max(0, out["not_before"] - now))
    return out


@dataclass(frozen=True)
class Reply:
    status: int
    retry_after: str | None
    body: bytes | None


def send(action, params):
    # Fixed origin. Do not follow receipt URLs, redirects, or perform HTTP retries.
    with closing(http.client.HTTPSConnection("pequalnp.com", timeout=30)) as conn:
        conn.request("GET" if action == "next" else "POST", f"/desk/{action}?{urlencode(params)}")
        response = conn.getresponse()
        try:
            body = response.read()
        except (OSError, http.client.HTTPException):
            body = None
        return Reply(response.status, response.getheader("Retry-After"), body)


def retry_floor(header, now, fallback):
    minimum = now + SPACING
    if isinstance(header, str):
        try:
            header = header.strip()
            if re.fullmatch(r"[0-9]+", header):
                return max(minimum, min(now + float(header), sys.float_info.max))
            date = parsedate_to_datetime(header)
            if date.tzinfo is not None:
                return max(minimum, date.timestamp())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return now + fallback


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
    require(gap.get("file") == f"lean/PEqualNP/Outside/{name}.lean" and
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

def _lifecycle_running(work):
    try:
        with os.fdopen(os.open(work / "desk" / "lifecycle.lock", os.O_RDONLY | os.O_NOFOLLOW), "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False



def _has_release_deadline(db):
    return any(row[1] == "eligible" for row in db.execute("PRAGMA table_info(release_queue)"))


def _publication_busy(db, token):
    return _has_lead_jobs(db) and db.execute(
        "SELECT 1 FROM lead_job WHERE lease=? AND phase IN ('push_pending','pr_wait','pr_pending')", (token,)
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


def response_floor(reply, received, fallback):
    floor = retry_floor(reply.retry_after, received, fallback)
    body = response_object(reply.body)
    if body and number(body.get("retry_after_s")):
        floor = max(floor, received + body["retry_after_s"])
    return floor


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


def _empty_retry(reply, *, hard):
    if reply.status != 200 or reply.retry_after is not None:
        return None
    body = response_object(reply.body)
    if not body:
        return None
    wait = body.get("retry_after_s")
    if wait == STANDARD_EMPTY_WAIT and not hard:
        return FAST_EMPTY_WAIT, FAST_EMPTY
    checker = body.get("checker")
    if (wait == BACKLOG_EMPTY_WAIT and isinstance(checker, dict)
            and number(checker.get("queued")) and checker["queued"] > 0):
        return BACKLOG_RETRY, BACKLOG_EMPTY
    return None


def finish(db, req, reply, received, a, now, evidence=None, *, fast_empty=False, hard=False):
    with db:
        outcome, code = apply_reply(db, req, reply, received, a, now)
        floor = response_floor(reply, received, BACKOFF if outcome in ("empty", "rate_limited", "already_held") else SPACING)
        # A recovered reply must never shorten the original persisted retry floor.
        recovering = evidence is not None or req["status"] is not None
        if recovering:
            floor = max(floor, req["floor"])
        retry = _empty_retry(reply, hard=hard) if fast_empty and not recovering and outcome == "empty" else None
        if retry is not None:
            delay, message = retry
            floor = received + delay
        else:
            message = outcome
        db.execute("UPDATE request SET outcome=?, floor=?, evidence=? WHERE id=?",
                   (outcome, floor, evidence, req["id"]))
    return code, message


def dispatch(db, args, a, clock, transport, *, fast_empty=False):
    action, now = args.command, clock()
    active = held(db)
    require(all(r["id"] not in a["retired"] for r in active), "handoff conflicts with locally held lease")
    target = reason = gap = None
    if action == "next":
        require(len(active) < CAPACITY, "five leases already held")
        require(not db.execute("SELECT 1 FROM request WHERE outcome IS NULL").fetchone(), "reconcile pending requests first")
        params = {"handle": HANDLE}
        if active:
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
    floor = max(a["not_before"], db.execute("SELECT coalesce(max(floor),0) FROM request").fetchone()[0])
    require(now >= floor, f"retry floor: wait {math.ceil(max(0, floor - now))} seconds")
    rid = secrets.token_hex(12)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if action == "release":
            require(not _publication_busy(db, target), "target has a publication in progress")
            if _has_release_deadline(db):
                earliest = db.execute("SELECT eligible FROM release_queue WHERE lease=?", (target,)).fetchone()
                require(earliest is None or earliest[0] <= now, "delegated hard/open hold has not elapsed")
            # Validate and consume together; a local decision may have been
            # queued since the network command acquired its lock.
            queued = db.execute("SELECT reason,program FROM release_queue WHERE lease=?", (target,)).fetchone()
            require(queued is None or tuple(queued) == (reason, program),
                    "different release decision already queued for this lease")
        db.execute("INSERT INTO request(id,action,gap,lease,reason,sent,floor) VALUES(?,?,?,?,?,?,?)",
                   (rid, action, gap, target, reason, now, now + BACKOFF))
        # Transfer intent to the pending request atomically; recovery, not the
        # queue, owns it from here, even if the process dies before sending.
        if action == "release":
            db.execute("DELETE FROM release_queue WHERE lease=?", (target,))
    req = db.execute("SELECT * FROM request WHERE id=?", (rid,)).fetchone()
    try:
        reply = transport(action, params)
    except (OSError, http.client.HTTPException):
        with db:
            db.execute("UPDATE request SET floor=max(floor,?) WHERE id=?", (clock() + BACKOFF, rid))
        raise _UncertainRequest(f"request {rid} uncertain; obtain desk evidence before recovery") from None
    received = clock()
    # Commit the original response before interpreting it. On restart recovery can
    # re-apply exactly once. Even an unparseable body cannot erase Retry-After.
    with db:
        db.execute("UPDATE request SET received=?,status=?,body=?,floor=? WHERE id=?",
                   (received, reply.status, reply.body, response_floor(reply, received, BACKOFF), rid))
    try:
        return finish(db, req, reply, received, a, clock(), fast_empty=fast_empty,
                      hard=action == "next" and args.hard)
    except DeskError as exc:
        raise _UncertainRequest(f"request {rid} uncertain: {exc}; reconcile first") from None


def recover(db, args, a, now):
    req = db.execute("SELECT * FROM request WHERE id=? AND outcome IS NULL", (args.request,)).fetchone()
    require(req is not None, "unknown or already reconciled request")
    if req["status"] is not None:
        try:
            return finish(db, req, Reply(req["status"], None, req["body"]), req["received"], a, now)
        except DeskError:
            if args.evidence is None:
                raise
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
        # A correlated failure can carry a longer pause even if it cannot settle
        # ownership. Keep it for other leases across crashes and failed recovery.
        with db:
            db.execute("UPDATE request SET floor=max(floor,?) WHERE id=?",
                       (retry_floor(data.get("retry_after"), data["observed_at"], SPACING), req["id"]))
        if req["action"] == "next" and (uuid_ok(known_token) or valid_gap(known_gap)):
            require(200 <= data["status"] < 300 and isinstance(data["body"], dict),
                    "response evidence conflicts with captured grant")
            gap, token, _ = grant(data["body"])
            match_original(token, gap)
        reply = Reply(data["status"], data.get("retry_after"), json.dumps(data["body"], ensure_ascii=False).encode())
        return finish(db, req, reply, data["observed_at"], a, now, evidence)
    require(disposition in ("not_applied", "inactive"), "unrecognized evidence disposition")
    with db:
        if disposition == "inactive":
            token, gap = data.get("affected_lease"), data.get("affected_gap")
            require(uuid_ok(token) and valid_gap(gap), "missing inactive lease identity")
            match_original(token, gap)
            if req["action"] != "next":
                require((token, gap) == (req["lease"], req["gap"]), "inactive evidence targets another lease")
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


def _ack_dispatch(db, gap, now):
    row = db.execute("SELECT id FROM lease WHERE gap=? AND closed IS NULL AND expiry>?",
                     (gap, now)).fetchone()
    require(row is not None, "gap is not held and unexpired")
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
    floor = state["not_before"]
    pending = {req["gap"] for req in state["pending"]}
    active = state["active"]
    releases = [row for row in state.get("queued_releases", ()) if row.get("eligible", 0) <= now]
    finishing = {row["gap"] for row in releases}
    publication = state.get("publication", ())
    expired = None
    deadlines = []
    for lease in active:
        gap, expiry, beat = lease["gap"], lease["expiry"], lease["beat"]
        if expiry <= now:
            expired = expired or gap
        elif gap not in pending and (not state["intake_armed"] or gap not in finishing):
            due = expiry - BEAT_INTERVAL if beat is None else beat + BEAT_INTERVAL
            deadlines.append((due, expiry, gap))
    next_beat = min(((expiry, due, gap) for due, expiry, gap in deadlines if due <= now), default=None)
    beat = (argparse.Namespace(command="beat", gap=next_beat[2])
            if now >= floor and next_beat else None)
    if state["intake_armed"] and not beat:
        for row in releases:
            gap = row["gap"]
            if gap in pending:
                continue
            if now < floor:
                return _SchedulePlan(blocker="retry_floor", reconsider_at=floor, gap=gap)
            return _SchedulePlan(argparse.Namespace(command="release", gap=gap, reason=row["reason"],
                                                    program=row.get("program")), "release_queued", gap=gap)
    if pending:
        return _SchedulePlan(beat, "pending_request")
    if expired:
        return _SchedulePlan(beat, "expired_lease", gap=expired)
    if not state["intake_armed"]:
        return _SchedulePlan(beat, "disarmed")
    if publication:
        return _SchedulePlan(beat, "publication", floor if now < floor else None, publication[0])
    if len(active) >= CAPACITY:
        return _SchedulePlan(beat, "at_capacity")
    if now < floor:
        return _SchedulePlan(blocker="retry_floor", reconsider_at=floor)
    if beat:
        return _SchedulePlan(beat, "renewal_due", gap=beat.gap)
    deadline = min(((min(due, expiry), expiry <= due, gap)
                    for due, expiry, gap in deadlines), default=None)
    reserve = INTAKE_BACKOFF_RESERVE + SPACING * len(active)
    if deadline and now + reserve >= deadline[0]:
        limiting_at, expires_first, gap = deadline
        if not expires_first:
            # The desk floor has cleared. Renew now rather than idle until
            # the usual beat, then reconsider with the confirmed new expiry.
            return _SchedulePlan(argparse.Namespace(command="beat", gap=gap), "renewal_early", gap=gap)
        return _SchedulePlan(blocker="renewal_reserve", reconsider_at=limiting_at, gap=gap)
    return _SchedulePlan(argparse.Namespace(command="next", hard=False))


def _schedule(work, clock, transport, sleep, *, with_hard):
    authority(work)
    with _desk_lock(work, "intake-wait.lock", "another intake command owns scheduling"):
        with writer(work, blocking=True) as db, db:
            db.execute("UPDATE intake SET armed=0")
        mode = "ordinary then hard" if with_hard else "ordinary only"
        print(f"scheduler ready (intake disarmed; {mode})", flush=True)
        fast_empty = True
        hard_next = False
        reported = {}
        while True:
            now = clock()
            state = status(work, now)
            require(state["authority"] == "authorized", state["authority"])
            alerts = {}
            for lease in state["active"]:
                gap, expiry = lease["gap"], lease["expiry"]
                if expiry <= now:
                    alerts[gap] = "lease expired"
                elif expiry <= state["not_before"]:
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
                delay = 2.0 if plan.reconsider_at is None else min(2.0, plan.reconsider_at - now)
                sleep(delay if delay > 0 else 2.0)
                continue
            with writer(work, blocking=True) as db:
                a = authority(work)
                now = clock()
                state = status(work, now)
                args = _schedule_plan(state, now).action
                if args is None:
                    continue
                if args.command == "next":
                    args.hard = hard_next
                try:
                    code, message = dispatch(
                        db, args, a, clock, transport,
                        fast_empty=fast_empty and args.command == "next")
                except _UncertainRequest as exc:
                    hard_next = False
                    print(exc, file=sys.stderr, flush=True)
                    if fast_empty:
                        fast_empty = False
                        print("intake cadence reverted: uncertain request", file=sys.stderr, flush=True)
                    continue  # The pending row fences this request, not unrelated leases.
                if args.command == "next":
                    filled = message.startswith("grant ") and len(state["active"]) == CAPACITY - 1
                    hard_next = with_hard and not args.hard and not filled
            if fast_empty and message == "rate_limited":
                fast_empty = False
                print("intake cadence reverted: HTTP throttle", file=sys.stderr, flush=True)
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
    schedule = sub.add_parser("schedule", help="supervise renewals and continuously fill armed intake")
    schedule.add_argument("--ordinary-only", action="store_true",
                          help="skip the usual hard request after each eligible ordinary request")
    sub.add_parser("arm", help="enable scheduled intake up to the lease cap")
    sub.add_parser("disarm", help="pause intake and queued releases without pausing renewals")
    for command, help_text in [("beat", "renew a held gap (exit 0 only on confirmed current renewal)"),
                               ("receipt", "export full grant and print only its private file path"),
                               ("dispatched", "locally acknowledge dispatch for a held unexpired gap"),
                               ("release", "release one held gap now"),
                               ("queue-release", "record a local release decision for the armed scheduler")]:
        p = sub.add_parser(command, help=help_text)
        p.add_argument("gap")
        if command in ("release", "queue-release"):
            p.add_argument("reason", choices=REASONS)
            p.add_argument("--program", help="SHA-256 for exhausted")
    p = sub.add_parser("recover", help="reconcile a pending request locally", description=__doc__,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("request", help="request ID from status (not a lease UUID)")
    p.add_argument("--evidence", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "status":
            now = clock()
            state = status(work, now)
            plan = _schedule_plan(state, now)
            state["intake"] = {"blocker": plan.blocker, "reconsider_at": plan.reconsider_at, "gap": plan.gap}
            state["queued_releases"] = [
                {"gap": row["gap"], "reason": row["reason"],
                 **({"eligible_at": row["eligible"]} if row["eligible"] > now else {})}
                for row in state.get("queued_releases", ())
            ]
            print(json.dumps(state))
            return 0
        if args.command == "schedule":
            _schedule(work, clock, transport, sleep, with_hard=not args.ordinary_only)
            return 0
        if args.command == "next":
            a = authority(work)
            with _desk_lock(work, "intake-wait.lock", "another intake command owns scheduling"):
                with writer(work) as db:
                    code, message = dispatch(db, args, a, clock, transport)
        elif args.command in ("arm", "disarm"):
            authority(work)
            with writer(work, blocking=True) as db, db:
                if args.command == "arm":
                    require(not db.execute("SELECT 1 FROM request WHERE outcome IS NULL").fetchone(),
                            "reconcile pending requests first")
                db.execute("UPDATE intake SET armed=?", (args.command == "arm",))
            code, message = 0, "intake armed" if args.command == "arm" else "intake disarmed"
        elif args.command in ("dispatched", "queue-release"):
            authority(work)
            with _local_writer(work) as db:
                if args.command == "dispatched":
                    _ack_dispatch(db, args.gap, clock())
                    code, message = 0, f"dispatched {args.gap}"
                else:
                    _queue_release(db, args.gap, args.reason, args.program, clock())
                    code, message = 0, f"queued release {args.gap}"
        else:
            a = None if args.command == "receipt" else authority(work)
            with writer(work) as db:
                if args.command == "receipt":
                    print(export_receipt(db, work, args.gap))
                    return 0
                if args.command == "recover":
                    code, message = recover(db, args, a, clock())
                else:
                    code, message = dispatch(db, args, a, clock, transport)
        print(message)
        return code
    except DeskError as exc:
        print(exc, file=sys.stderr)
    except (ValueError, OSError, sqlite3.Error, RecursionError):
        print("invalid private file or state I/O failure; inspect status before acting", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
