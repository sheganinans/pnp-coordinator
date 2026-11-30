"""Private lease-generation completion journal. Only Main consumes publication jobs."""
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import time

import desk
import value_grant
from brief import receipt_mode


MAX_SOURCE = 512 * 1024
MAX_EVIDENCE = 2048
MAX_MESSAGE = 4096
UNRESOLVED = frozenset(desk.REASONS) - {"submitted", "reduced", "exhausted"}
PUBLICATION_PENDING = ("push_pending", "pr_pending")
PARKED_PUBLICATION = "Terminal after confirmed fork write; reconcile exact PR before disposition: "
PUBLICATION_PHASES = ("ready", "push_pending", "pushed", "pr_wait", "pr_pending")
OPERATIONAL = ("queued", "checking", *PUBLICATION_PHASES)
LEAD_PHASES = ("working", "repair")
WORKER_FIELDS = frozenset({"ready", "commit_sha", "pr", "message"})
BASE_SHA = re.compile(r"[a-f0-9]{40}")
SOURCE_SHA = re.compile(r"[a-fA-F0-9]{64}")
CAPABILITY = re.compile(r"[a-zA-Z0-9_-]{43}")
CAPABILITY_IN_MESSAGE = re.compile(rf"(?=({CAPABILITY.pattern}))")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)

SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_job (
    lease TEXT PRIMARY KEY REFERENCES lease(id), cap_hash BLOB NOT NULL UNIQUE,
    run TEXT NOT NULL UNIQUE, base TEXT NOT NULL, phase TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0, reason TEXT, evidence TEXT,
    submitted_at REAL, source BLOB, source_sha TEXT, ready TEXT,
    commit_sha TEXT, pr INTEGER, message TEXT)
"""

VALUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_value (
    lease TEXT PRIMARY KEY REFERENCES lead_job(lease), filename TEXT NOT NULL
) WITHOUT ROWID
"""

REFUTE_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_refute (
    lease TEXT PRIMARY KEY REFERENCES lead_job(lease), mode TEXT NOT NULL CHECK(mode='check'),
    receipt_sha TEXT NOT NULL, row_sha TEXT NOT NULL, source TEXT NOT NULL,
    observed_at REAL NOT NULL, pin TEXT NOT NULL, guard_blob TEXT NOT NULL
) WITHOUT ROWID
"""

STREAM_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_stream (
    lease TEXT PRIMARY KEY REFERENCES lead_job(lease),
    kind TEXT NOT NULL CHECK(kind IN ('search','cut')), receipt_sha TEXT NOT NULL, row_sha TEXT NOT NULL
) WITHOUT ROWID
"""

TIMING_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_timing (
    lease TEXT NOT NULL REFERENCES lead_job(lease), revision INTEGER NOT NULL,
    check_started_at REAL, check_finished_at REAL, pr_confirmed_at REAL,
    PRIMARY KEY(lease,revision)) WITHOUT ROWID
"""


def _mark_timing(db, row, field, now):
    db.execute(TIMING_SCHEMA)
    db.execute(f"""INSERT INTO lead_timing(lease,revision,{field}) VALUES(?,?,?)
                ON CONFLICT(lease,revision) DO UPDATE SET {field}=excluded.{field}
                WHERE lead_timing.{field} IS NULL""", (row["lease"], row["revision"], now))


def _elapsed(start, end):
    return round(end - start, 3) if start is not None and end is not None and end >= start else None


def _timings(row, now, active, tracked):
    phase = row["phase"]
    started, finished, confirmed = (row["check_started_at"], row["check_finished_at"],
                                     row["pr_confirmed_at"]) if tracked else (None, None, None)
    return {
        "queue": _elapsed(row["submitted_at"], now if started is None and active and phase == "queued" else started),
        "checker": _elapsed(started, now if finished is None and active and phase == "checking" else finished),
        "pass_to_pr": _elapsed(finished, now if confirmed is None and active and phase in PUBLICATION_PHASES else confirmed)
        if row["ready"] is not None else None,
    }


JOB_FIELDS = """
j.lease, j.cap_hash, j.run, j.base, j.phase, j.revision, j.reason, j.evidence, j.submitted_at,
j.source_sha, j.ready, j.commit_sha, j.pr, j.message,
l.gap, l.receipt, l.expiry, l.closed, d.at AS dispatched, q.reason AS queued_reason,
EXISTS(SELECT 1 FROM retired t WHERE t.id=j.lease) AS retired,
EXISTS(SELECT 1 FROM request r WHERE r.lease=j.lease AND r.outcome IS NULL AND r.action='release') AS pending_release
"""
JOB_FROM = """
 FROM lead_job j JOIN lease l ON l.id=j.lease
 LEFT JOIN dispatched d ON d.lease=j.lease LEFT JOIN release_queue q ON q.lease=j.lease
"""
SELECT_JOB = "SELECT " + JOB_FIELDS + JOB_FROM


def _now(now):
    return time.time() if now is None else now


def _has_table(db):
    return db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_job'").fetchone() is not None


@contextmanager
def _reader(work):
    if not (work / "desk" / "state.sqlite3").exists():
        yield None
        return
    with desk._journal(desk._desk_directory(work)) as db:
        db.execute("BEGIN")
        yield db


def _cap_hash(capability):
    desk.require(isinstance(capability, str) and CAPABILITY.fullmatch(capability),
                 "unknown completion capability")
    return hashlib.sha256(capability.encode("ascii")).digest()


def _known(db, cap_hash):
    row = (db.execute(SELECT_JOB + " WHERE j.cap_hash=?", (cap_hash,)).fetchone()
           if db is not None and _has_table(db) else None)
    if row is None:
        raise desk.DeskError("unknown completion capability")
    return row


def _authorization(work):
    try:
        return set(desk.authority(work)["retired"])
    except desk.DeskError:
        return None


def _live(row, now, retired):
    return (row["closed"] is None and row["expiry"] > now and not row["retired"]
            and row["dispatched"] is not None and retired is not None and row["lease"] not in retired)


def _live_worker(row, now, retired):
    return _live(row, now, retired) and row["queued_reason"] is None and not row["pending_release"]


def _posted(row):
    receipt = desk.response_object(row["receipt"])
    if receipt is None:
        raise desk.DeskError("invalid prepared lease receipt")
    gap, lease, _ = desk.grant(receipt)
    desk.require(gap == row["gap"] and lease == row["lease"], "prepared lease receipt does not match its grant")
    return receipt


@contextmanager
def _directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _run_paths(work, run):
    work = work.resolve(strict=True)
    run = Path(run).absolute()
    desk.require(run.parent == work / "runs" and run.name not in ("", ".", ".."),
                 "expected a prepared run directly under work/runs")
    return work, run


@contextmanager
def _scratch(work, run):
    # Walk relative to opened directories. Resolving names and then opening
    # by absolute path would let a directory be swapped for a symlink.
    work, run = _run_paths(work, run)
    with (_directory(work) as root, _directory("runs", root) as runs,
          _directory(run.name, runs) as own_run, _directory("scratch", own_run) as scratch):
        yield run, scratch


@contextmanager
def _completion_files(work, *, create=False):
    try:
        with _directory(desk._desk_directory(work)) as private:
            if create:
                try:
                    os.mkdir("completions", 0o700, dir_fd=private)
                except FileExistsError:
                    pass
            with _directory("completions", private) as directory:
                info = os.fstat(directory)
                desk.require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700,
                             "unsafe operator completion directory")
                yield directory
    except OSError:
        raise desk.DeskError("could not access the private operator completion binding") from None


def _read_token(directory, name, expected_hash):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb") as f:
        info = os.fstat(f.fileno())
        desk.require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                     and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size == 43,
                     "unsafe operator completion file")
        try:
            capability = f.read(44).decode("ascii")
        except UnicodeDecodeError:
            raise desk.DeskError("invalid operator completion file") from None
    desk.require(secrets.compare_digest(_cap_hash(capability), expected_hash),
                 "operator completion file does not match its run binding")
    return capability


def _write_token(directory, name, capability):
    # Create exclusively and write before committing the SQLite binding.
    # A crash can leave an orphan file, but mounting cannot see it without
    # a committed matching hash; never overwrite or adopt an orphan.
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(capability.encode("ascii"))
        f.flush()
        os.fsync(f.fileno())
    os.fsync(directory)


def mount_token(work, run):
    """Recover the private capability for an exact issued run (Main only)."""
    _, run = _run_paths(work, run)
    with _reader(work) as db:
        row = (db.execute("SELECT cap_hash FROM lead_job WHERE run=?", (str(run),)).fetchone()
               if db is not None and _has_table(db) else None)
        if row is None:
            raise desk.DeskError("no operator completion binding for this run")
        with _completion_files(work) as directory:
            return _read_token(directory, run.name, row["cap_hash"])


def bound_refute(db, lease, receipt):
    """Read the immutable mode for this generation, never infer it from lease terms."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_refute'").fetchone():
        return None
    saved = db.execute("SELECT mode,receipt_sha,row_sha FROM lead_refute WHERE lease=?", (lease,)).fetchone()
    if saved is None:
        return None
    desk.require(isinstance(receipt, bytes) and saved["receipt_sha"] == hashlib.sha256(receipt).hexdigest(),
                 "authoritative mode binding no longer matches the raw receipt")
    return {"mode": saved["mode"], "row_sha": saved["row_sha"]}


def stream_binding(kind, receipt, row):
    if isinstance(row, dict):
        row = hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":"),
                                        ensure_ascii=False).encode()).hexdigest()
    desk.require(kind in ("search", "cut") and isinstance(row, str) and SOURCE_SHA.fullmatch(row),
                 "expected an exact authoritative stream row")
    return kind, hashlib.sha256(receipt).hexdigest(), row


def _bound_stream(db, lease, receipt):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_stream'").fetchone():
        return None
    row = db.execute("SELECT kind,receipt_sha,row_sha FROM lead_stream WHERE lease=?", (lease,)).fetchone()
    if row is None:
        return None
    desk.require(row["receipt_sha"] == hashlib.sha256(receipt).hexdigest(),
                 "stream binding no longer matches the exact lease receipt")
    return tuple(row)


def _is_search(receipt):
    gap = receipt["gap"]
    return (gap.get("kind") == "search" or bool(gap.get("shard_spec"))
            or receipt.get("shard") is not None or receipt.get("shards") is not None)


def issue(work, gap, lease, run, base, now=None, *, refute_binding=None, stream=None):
    """Bind a prepared, undispatched generation; keep its secret operator-only."""
    desk.require(desk.valid_gap(gap) and desk.uuid_ok(lease), "expected an exact prepared lease identity")
    desk.require(isinstance(base, str) and BASE_SHA.fullmatch(base), "expected a full accepted base SHA")
    if refute_binding is not None:
        desk.require(isinstance(refute_binding, desk.upstream.RefuteBinding) and refute_binding.mode == "check"
                     and SOURCE_SHA.fullmatch(refute_binding.receipt_sha) and SOURCE_SHA.fullmatch(refute_binding.row_sha)
                     and math.isfinite(refute_binding.observed_at) and refute_binding.observed_at > 0,
                     "expected an exact authoritative as-written binding")
        try:
            guard_blob = desk.upstream._git(work / "proofs", "rev-parse", "--verify",
                                           f"{base}:.github/scripts/outside-guard.mjs").decode("ascii").strip()
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise desk.DeskError("could not identify the accepted guard for the refute binding") from None
        desk.require(BASE_SHA.fullmatch(guard_blob), "expected an exact accepted guard blob")
    try:
        with _scratch(work, run) as (prepared, _):
            run = str(prepared)
    except OSError:
        raise desk.DeskError("expected a safe prepared run and scratch directory") from None
    retired = set(desk.authority(work)["retired"])
    previous_run = None
    with desk._local_writer(work) as db:
        row = db.execute("""
            SELECT l.id AS lease,l.gap,l.receipt FROM lease l
            WHERE l.id=? AND l.gap=? AND l.closed IS NULL AND l.expiry>?
              AND NOT EXISTS(SELECT 1 FROM retired t WHERE t.id=l.id)
              AND NOT EXISTS(SELECT 1 FROM dispatched d WHERE d.lease=l.id)
              AND NOT EXISTS(SELECT 1 FROM release_queue q WHERE q.lease=l.id)
              AND NOT EXISTS(SELECT 1 FROM request r WHERE r.lease=l.id AND r.outcome IS NULL)
            """, (lease, gap, _now(now))).fetchone()
        if row is None or lease in retired:
            raise desk.DeskError("expected a live undispatched prepared lease")
        receipt = _posted(row)
        posted = receipt["gap"]
        selector = desk.grant_selector(db, gap, lease)
        if stream is not None:
            desk.require(not desk._latched_stop(db), desk._STOPPED)
            desk.require(stream == stream_binding(stream[0], row["receipt"], stream[2])
                         and (selector is None or selector == stream[0]),
                         "stream observation is not for this exact grant")
            if stream[0] == "search":
                from brief import _receipt_fields
                assignment, _ = _receipt_fields(receipt)
                desk.require("search_assignment" in assignment, "expected an exact issued shard")
            else:
                import cut_grant
                desk.require(cut_grant.allowed(receipt), "expected an exact cut-authorized lease")
        elif selector is not None or posted.get("kind") in ("cut", "search"):
            raise desk.DeskError("explicit stream grant requires its own authoritative binding")
        desk.require((posted.get("kind") == "refute") == (refute_binding is not None),
                     "a refute-tagged grant requires its exact authoritative mode binding")
        if refute_binding is not None:
            desk.require(not desk._latched_stop(db), desk._STOPPED)
            desk.require(isinstance(row["receipt"], bytes)
                         and hashlib.sha256(row["receipt"]).hexdigest() == refute_binding.receipt_sha,
                         "mode observation is not for this exact lease receipt")
        db.execute(SCHEMA)
        other_run = db.execute("SELECT 1 FROM lead_job WHERE run=? AND lease!=?", (run, lease)).fetchone()
        desk.require(other_run is None, "prepared run belongs to another lease generation")
        previous = db.execute("SELECT * FROM lead_job WHERE lease=?", (lease,)).fetchone()
        if previous is not None:
            desk.require(previous["phase"] == "working" and previous["revision"] == 0 and previous["reason"] is None,
                         "completion generation already has an accepted decision")
            previous_run = Path(previous["run"])
            if str(previous_run) != run:
                desk.require(desk._native_phase(db, lease) is None,
                             "cannot replace a prepared run with a native dispatch claim")
        with _completion_files(work, create=True) as directory:
            if previous is not None and previous["run"] == run:
                desk.require(previous["base"] == base, "cannot change the accepted base of an existing prepared run")
                if refute_binding is not None:
                    desk.require(bound_refute(db, lease, row["receipt"]) ==
                                 {"mode": refute_binding.mode, "row_sha": refute_binding.row_sha},
                                 "reprepare the run for the exact authoritative binding")
                desk.require(_bound_stream(db, lease, row["receipt"]) == stream,
                             "reprepare the run for the exact stream binding")
                return _read_token(directory, prepared.name, previous["cap_hash"])
            capability = secrets.token_urlsafe(32)
            _write_token(directory, prepared.name, capability)
            db.execute("""
                INSERT INTO lead_job(lease,cap_hash,run,base,phase) VALUES(?,?,?,?,'working')
                ON CONFLICT(lease) DO UPDATE SET cap_hash=excluded.cap_hash,run=excluded.run,base=excluded.base
                """, (lease, _cap_hash(capability), run, base))
            if refute_binding is not None:
                db.execute(REFUTE_SCHEMA)
                db.execute("""INSERT OR REPLACE INTO lead_refute
                              (lease,mode,receipt_sha,row_sha,source,observed_at,pin,guard_blob)
                              VALUES(?,?,?,?,?,?,?,?)""",
                           (lease, refute_binding.mode, refute_binding.receipt_sha, refute_binding.row_sha,
                            f"{desk.upstream.REFUTE_ROW_URL}?gap={gap}", refute_binding.observed_at, base, guard_blob))
            if stream is not None:
                db.execute(STREAM_SCHEMA)
                db.execute("INSERT OR REPLACE INTO lead_stream VALUES(?,?,?,?)", (lease, *stream))
    if previous_run is not None:
        # Once the replacement is committed this name has no binding. Old
        # secrets are unusable even if a crash interrupts removal.
        try:
            with _completion_files(work) as directory:
                os.unlink(previous_run.name, dir_fd=directory)
        except desk.DeskError:
            pass
    return capability


def _diagnostic(row, message):
    if not message:
        return message
    # Diagnostics are not transcripts. Strip any exact private values before
    # storage or projection, without reopening the operator's token file.
    receipt = row["receipt"].decode("utf-8", errors="replace")
    message = UUID.sub("[redacted]", message.replace(receipt, "[redacted]"))
    message = re.sub(row["cap_hash"].hex(), "[redacted]", message, flags=re.IGNORECASE)
    for match in CAPABILITY_IN_MESSAGE.finditer(message[:MAX_MESSAGE + 42]):
        if _cap_hash(match[1]) == row["cap_hash"]:
            message = message.replace(match[1], "[redacted]")
    return message[:MAX_MESSAGE]


def _status(row, now):
    closed = row["closed"]
    matching_confirmation = closed in desk.REASONS and (row["reason"] is None or row["reason"] == closed)
    if matching_confirmation:
        release = "confirmed"
    elif row["pending_release"]:
        release = "pending"
    elif row["queued_reason"] is not None:
        release = "queued"
    elif row["reason"] is not None:
        release = "not_queued"
    else:
        release = None
    return {"gap": row["gap"], "phase": row["phase"], "revision": row["revision"],
            "reason": row["reason"], "release": release,
            "message": _diagnostic(row, row["message"]), "pr": row["pr"],
            "stale": not matching_confirmation and (closed is not None or bool(row["retired"])
                                                      or row["expiry"] <= now)}


def inspect(work, capability, now=None):
    """Read a safe projection of this exact generation, including closed rows."""
    cap_hash = _cap_hash(capability)
    with _reader(work) as db:
        return _status(_known(db, cap_hash), _now(now))


def publication_parked(phase, message):
    return phase == "pr_wait" and isinstance(message, str) and message.startswith(PARKED_PUBLICATION)


def _publication_status(row, active, confirmed_pr):
    phase = row["phase"]
    if confirmed_pr is not None:
        return "pr_confirmed"
    if phase in PUBLICATION_PENDING:
        return "remote_effect_unconfirmed"
    if publication_parked(phase, row["message"]):
        return "parked"
    if row["ready"] is None:
        return None
    if not active:
        return "inactive_without_confirmed_pr"
    if phase == "blocked":
        return "blocked"
    if phase in PUBLICATION_PHASES:
        return "in_progress"
    return None


def inventory(work, now=None):
    """List recent redacted runs and the lifecycle timings recorded by Main."""
    with _reader(work) as db:
        if db is None or not _has_table(db):
            return []
        now = _now(now)
        tracked = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lead_timing'").fetchone() is not None
        timings = ",t.check_started_at,t.check_finished_at,t.pr_confirmed_at" if tracked else ""
        join = " LEFT JOIN lead_timing t ON t.lease=j.lease AND t.revision=j.revision" if tracked else ""
        rows = db.execute("SELECT " + JOB_FIELDS + timings + JOB_FROM + join + """
            ORDER BY (l.closed IS NULL AND l.expiry>?) DESC, coalesce(j.submitted_at,d.at,l.expiry) DESC,l.gap
            LIMIT 30
            """, (now,))
        result = []
        for row in rows:
            status = _status(row, now)
            active = not status["stale"] and status["release"] is None
            confirmed_pr = row["pr"] if row["phase"] == "submitted" else None
            result.append({
                "run": row["run"], **status, "timings_s": _timings(row, now, active, tracked),
                "local_check_pass_recorded": row["ready"] is not None,
                "confirmed_pr": confirmed_pr,
                "publication": _publication_status(row, active, confirmed_pr),
            })
        return result


def _resource_blocked(row):
    # Historical rows have the trusted runner's typed resource diagnostic,
    # not a separate phase. Never reopen or release a publication reservation.
    return (row["phase"] == "blocked" and row["ready"] is None and row["commit_sha"] is None and row["pr"] is None
            and row["message"] == "isolated checker exhausted its memory budget; no verdict, see check.log")


def finish(work, capability, reason, evidence, now=None):
    """Record an unresolved disposition and queue it without a network lock."""
    cap_hash = _cap_hash(capability)
    desk.require(isinstance(reason, str) and reason in UNRESOLVED, "expected an unresolved release reason")
    desk.require(isinstance(evidence, str) and len(evidence) <= MAX_EVIDENCE and evidence.strip()
                 and "\0" not in evidence and len(evidence.encode("utf-8")) <= MAX_EVIDENCE,
                 "expected short nonempty release evidence")
    with desk._local_writer(work) as db:
        row = _known(db, cap_hash)
        now = _now(now)
        if row["phase"] == "release":
            desk.require((row["reason"], row["evidence"]) == (reason, evidence),
                         "different release decision already accepted")
            return _status(row, now)
        desk.require(_live(row, now, _authorization(work)), "completion lease is not live and dispatched")
        desk.require(row["phase"] in LEAD_PHASES or _resource_blocked(row),
                     "completion is not accepting a lead release")
        # _queue_release looks up by gap. The exact, live generation was
        # verified above in this same write transaction, so it cannot rebind.
        desk._queue_release(db, row["gap"], reason, None, now)
        db.execute("UPDATE lead_job SET phase='release',reason=?,evidence=? WHERE lease=?",
                   (reason, evidence, row["lease"]))
        return _status(_known(db, cap_hash), now)


def _value_candidate(db, lease):
    return db.execute("SELECT filename FROM lead_value WHERE lease=?", (lease,)).fetchone()


def _candidate_row(work, db, cap_hash, filename, digest, now):
    row = _known(db, cap_hash)
    desk.require(_live_worker(row, now, _authorization(work)), "completion lease is not live or has a release decision")
    receipt = _posted(row)
    gap = receipt["gap"]
    kind = receipt_mode(gap)
    stream = _bound_stream(db, row["lease"], row["receipt"])
    if _is_search(receipt):
        desk.require(not desk._latched_stop(db), desk._STOPPED)
        desk.require(stream is not None and stream[0] == "search",
                     "search witness requires its exact prepared shard binding")
        desk.require(filename == gap["file"].rsplit("/", 1)[-1],
                     "search witness must use its exact canonical Lean basename")
        kind = "check"
    elif stream is not None:
        raise desk.DeskError("cut candidates use the full manual reduction handoff, not ordinary submit")
    if kind == "refute":
        binding = bound_refute(db, row["lease"], row["receipt"])
        desk.require(binding is not None, "refute-tagged receipt has no authoritative mode binding")
        kind = binding["mode"]
    desk.require(kind in ("check", "value"), "candidate submission requires a supported proof mode")
    value = kind == "value"
    if value:
        value_grant.instantiate(gap, filename)
    accepted = row["source_sha"] == digest and row["phase"] != "release"
    if accepted and value:
        saved = _value_candidate(db, row["lease"])
        accepted = saved is not None and saved["filename"] == filename
    desk.require(accepted or row["phase"] in LEAD_PHASES, "completion is not accepting a new candidate revision")
    return row, accepted, value


def _snapshot(work, run, filename):
    try:
        with _scratch(work, run) as (_, scratch), os.fdopen(os.open(
                filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=scratch), "rb") as f:
            info = os.fstat(f.fileno())
            desk.require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o111 and info.st_size <= MAX_SOURCE,
                         "expected a non-executable regular candidate of at most 512 KiB")
            source = f.read(MAX_SOURCE + 1)
    except (OSError, UnicodeError):
        raise desk.DeskError("could not open a regular candidate in the assigned scratch directory") from None
    desk.require(len(source) <= MAX_SOURCE, "candidate exceeds 512 KiB")
    return source


def submit(work, capability, filename, sha256, now=None):
    """Snapshot a scratch candidate, then commit exactly those bytes as a new revision."""
    cap_hash = _cap_hash(capability)
    desk.require(isinstance(filename, str) and filename not in ("", ".", "..")
                 and not any(c in filename for c in ("/", "\\", "\0")), "expected a candidate basename")
    desk.require(isinstance(sha256, str) and SOURCE_SHA.fullmatch(sha256), "expected a candidate SHA-256")
    digest = sha256.lower()
    with _reader(work) as db:
        current = _now(now)
        row, accepted, _ = _candidate_row(work, db, cap_hash, filename, digest, current)
        if accepted:
            return _status(row, current)
    # No write transaction across filesystem reads. Recheck capability,
    # generation, phase and release state when installing the snapshot.
    source = _snapshot(work, row["run"], filename)
    desk.require(hashlib.sha256(source).hexdigest() == digest, "candidate bytes do not match the supplied SHA-256")
    with desk._local_writer(work) as db:
        current = _now(now)
        row, accepted, value = _candidate_row(work, db, cap_hash, filename, digest, current)
        if not accepted:
            if value:
                db.execute(VALUE_SCHEMA)
                db.execute("""
                    INSERT INTO lead_value(lease,filename) VALUES(?,?)
                    ON CONFLICT(lease) DO UPDATE SET filename=excluded.filename
                    """, (row["lease"], filename))
            db.execute("""
                UPDATE lead_job SET phase='queued',revision=revision+1,submitted_at=?,source=?,source_sha=?,
                    ready=NULL,commit_sha=NULL,pr=NULL,message=NULL WHERE lease=?
                """, (current, source, digest, row["lease"]))
            row = _known(db, cap_hash)
        return _status(row, current)


def retry_check(work, run, revision, now=None, *, pin=None):
    """Main may requeue the frozen bytes before any publication reservation."""
    work, run = _run_paths(work, run)
    desk.require(type(revision) is int and revision > 0, "expected the exact positive blocked revision")
    previous = None
    if pin is not None:
        accepted = desk.upstream.accepted(work)
        desk.require(accepted is not None and not accepted.stopped and pin == accepted.sha,
                     "expected the exact current accepted pin without STOP")
        with _reader(work) as db:
            prior = (db.execute("SELECT base FROM lead_job WHERE run=? AND revision=?",
                                (str(run), revision)).fetchone() if _has_table(db) else None)
        if prior is None or prior[0] == pin:
            raise desk.DeskError("expected a different frozen base")
        previous = prior[0]
        try:
            desk.upstream._git(desk.upstream._base(work), "merge-base", "--is-ancestor", previous, pin)
        except (OSError, subprocess.SubprocessError):
            raise desk.DeskError("new pin must descend from the frozen base") from None
    with desk._local_writer(work) as db:
        now = _now(now)
        row = (db.execute(SELECT_JOB + " WHERE j.run=?", (str(run),)).fetchone()
               if _has_table(db) else None)
        desk.require(row is not None and _live_worker(row, now, _authorization(work)),
                     "expected a live dispatched run without a release decision")
        desk.require(row["phase"] == "blocked" and row["revision"] == revision,
                     "expected the exact blocked revision")
        # A forward retry always runs a fresh isolated check, before or after
        # old readiness. Never discard a remote reservation.
        desk.require(row["commit_sha"] is None and row["pr"] is None,
                     "publication state exists; reconcile it without retrying the checker")
        if pin is None:
            desk.require(row["ready"] is None, "publication state exists; recheck on an accepted pin")
        else:
            desk.require(row["base"] == previous and not desk._latched_stop(db),
                         "expected the unchanged pre-push block without STOP")
        desk.require(not db.execute("SELECT 1 FROM request WHERE lease=? AND outcome IS NULL",
                                   (row["lease"],)).fetchone(), "reconcile the same-generation desk request first")
        source = db.execute("SELECT source FROM lead_job WHERE lease=?", (row["lease"],)).fetchone()[0]
        desk.require(isinstance(source, bytes) and hashlib.sha256(source).hexdigest() == row["source_sha"],
                     "frozen candidate bytes are missing or do not match their digest")
        db.execute("""UPDATE lead_job SET phase='queued',revision=revision+1,submitted_at=?,message=NULL,
                      base=?,ready=NULL WHERE lease=?""", (now, pin or row["base"], row["lease"]))
        return _status(db.execute(SELECT_JOB + " WHERE j.lease=?", (row["lease"],)).fetchone(), now)


def reopen_resource_fault(work, run, revision, filename, digest, now=None):
    """Let the live lead submit changed bytes after the exact pre-publication OOM."""
    work, run = _run_paths(work, run)
    desk.require(type(revision) is int and revision > 0, "expected the exact positive blocked revision")
    desk.require(isinstance(filename, str) and filename not in ("", ".", "..")
                 and not any(c in filename for c in ("/", "\\", "\0")), "expected a candidate basename")
    desk.require(isinstance(digest, str) and SOURCE_SHA.fullmatch(digest), "expected a candidate SHA-256")
    digest = digest.lower()
    desk._guard_stop(work)
    source = _snapshot(work, run, filename)
    desk.require(hashlib.sha256(source).hexdigest() == digest, "replacement bytes do not match their digest")
    with desk._local_writer(work) as db:
        now = _now(now)
        row = (db.execute(SELECT_JOB + " WHERE j.run=?", (str(run),)).fetchone()
               if _has_table(db) else None)
        desk.require(row is not None and _live_worker(row, now, _authorization(work)),
                     "expected a live dispatched run without a release decision")
        desk.require(not desk._latched_stop(db), desk._STOPPED)
        desk.require(row["phase"] == "blocked" and row["revision"] == revision,
                     "expected the exact blocked revision")
        desk.require(_resource_blocked(row), "expected a pre-publication trusted checker memory fault")
        desk.require(row["source_sha"] is not None and row["source_sha"] != digest,
                     "expected changed candidate bytes; do not replay the blocked revision")
        desk.require(not db.execute("SELECT 1 FROM request WHERE lease=? AND outcome IS NULL",
                                   (row["lease"],)).fetchone(), "reconcile the same-generation desk request first")
        db.execute("UPDATE lead_job SET phase='repair' WHERE lease=?", (row["lease"],))
        return _status(db.execute(SELECT_JOB + " WHERE j.lease=?", (row["lease"],)).fetchone(), now)


def jobs(work, now=None):
    """List live operational jobs in candidate acceptance order (Main only)."""
    with _reader(work) as db:
        if db is None or not _has_table(db):
            return []
        retired = _authorization(work)
        if retired is None:
            return []
        now = _now(now)
        phases = ",".join("?" for _ in OPERATIONAL)
        rows = db.execute("SELECT j.source," + JOB_FIELDS + JOB_FROM
                          + f" WHERE j.phase IN ({phases}) AND l.closed IS NULL AND l.expiry>?"
                            " AND q.lease IS NULL ORDER BY j.submitted_at,l.gap", (*OPERATIONAL, now))
        result = []
        has_values = db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_value'").fetchone() is not None
        has_refutes = db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_refute'").fetchone() is not None
        for row in rows:
            if _live_worker(row, now, retired):
                job = {key: row[key] for key in ("lease", "gap", "receipt", "run", "base", "phase", "revision",
                                                 "reason", "evidence", "submitted_at", "source", "source_sha",
                                                 "commit_sha", "pr", "message")}
                job["ready"] = json.loads(row["ready"]) if row["ready"] is not None else None
                if has_values:
                    saved = _value_candidate(db, row["lease"])
                    if saved is not None:
                        job["value_filename"] = saved["filename"]
                if has_refutes and (binding := bound_refute(db, row["lease"], row["receipt"])) is not None:
                    job["refute_binding"] = binding
                if (binding := _bound_stream(db, row["lease"], row["receipt"])) is not None:
                    job["stream"] = binding
                result.append(job)
        return result


def prior_publications(work, job):
    """Find closed generations with confirmed publication of this exact candidate."""
    with _reader(work) as db:
        if not _has_table(db):
            return []
        rows = db.execute("""
            SELECT l.id AS lease,l.gap,l.receipt,j.base,j.submitted_at,j.ready,j.commit_sha,j.pr
            FROM lease l JOIN lead_job j ON j.lease=l.id
            WHERE l.gap=? AND l.id!=? AND l.closed IS NOT NULL
              AND j.phase='submitted' AND j.commit_sha IS NOT NULL AND j.pr IS NOT NULL
              AND j.source_sha=? AND j.source=?""", (job["gap"], job["lease"], job["source_sha"], job["source"]))
        result = []
        for row in rows:
            ready = json.loads(row["ready"])
            if (ready["path"], ready["git_blob"]) != (job["ready"]["path"], job["ready"]["git_blob"]):
                continue
            old = {**dict(row), "ready": ready, "source": job["source"], "source_sha": job["source_sha"]}
            if job.get("value_filename") is not None:
                saved = _value_candidate(db, row["lease"])
                desk.require(saved is not None, "missing historical value publication binding")
                old["value_filename"] = saved["filename"]
            if (binding := bound_refute(db, row["lease"], row["receipt"])) is not None:
                old["refute_binding"] = binding
            if (binding := _bound_stream(db, row["lease"], row["receipt"])) is not None:
                old["stream"] = binding
            result.append(old)
        return result


def _current_job(db, work, job, now):
    if job["phase"] not in OPERATIONAL or not _has_table(db):
        return None
    row = db.execute(SELECT_JOB + " WHERE j.lease=? AND j.phase=? AND j.revision=?",
                     (job["lease"], job["phase"], job["revision"])).fetchone()
    return row if row is not None and _live_worker(row, now, _authorization(work)) else None


def transition(work, job, next_phase, *, now=None, **fields):
    """Compare-and-swap a live worker phase/revision; terminal release has its own API."""
    desk.require(next_phase in OPERATIONAL + ("repair", "blocked"), "invalid publication phase transition")
    desk.require(fields.keys() <= WORKER_FIELDS, "invalid publication job field")
    if "ready" in fields and fields["ready"] is not None:
        desk.require(isinstance(fields["ready"], dict), "expected an object readiness record")
        fields["ready"] = json.dumps(fields["ready"], allow_nan=False)
    if "pr" in fields and fields["pr"] is not None:
        desk.require(type(fields["pr"]) is int and fields["pr"] > 0, "expected a positive PR number")
    if "commit_sha" in fields and fields["commit_sha"] is not None:
        desk.require(isinstance(fields["commit_sha"], str) and BASE_SHA.fullmatch(fields["commit_sha"]),
                     "expected a full publication commit SHA")
    if "message" in fields:
        desk.require(fields["message"] is None or isinstance(fields["message"], str), "expected a diagnostic message")
    with desk._local_writer(work) as db:
        now = _now(now)
        row = _current_job(db, work, job, now)
        if row is None:
            return False
        if fields.get("message"):
            fields["message"] = _diagnostic(row, fields["message"])
        assignments = ",".join(["phase=?", *(f"{key}=?" for key in fields)])
        db.execute(f"UPDATE lead_job SET {assignments} WHERE lease=?", (next_phase, *fields.values(), row["lease"]))
        if row["phase"] == "queued" and next_phase == "checking":
            _mark_timing(db, row, "check_started_at", now)
        elif row["phase"] == "checking" and next_phase in ("ready", "repair", "blocked"):
            _mark_timing(db, row, "check_finished_at", now)
        return True


def submitted(work, job, number, now=None):
    """After Main validates the PR bytes, queue submitted for this exact lease."""
    desk.require(type(number) is int and number > 0, "expected a positive PR number")
    if job["phase"] != "pr_pending":
        return False
    with desk._local_writer(work) as db:
        now = _now(now)
        row = _current_job(db, work, job, now)
        if row is None or row["pr"] not in (None, number):
            return False
        db.execute("UPDATE lead_job SET phase='submitted',pr=?,reason='submitted',message=NULL WHERE lease=?",
                   (number, row["lease"]))
        desk._queue_release(db, row["gap"], "submitted", None, now)
        _mark_timing(db, row, "pr_confirmed_at", now)
        return True


def settled_before_push(work, job, evidence, now=None):
    """Return an untouched publication after an exact accepted path or confirmed desk not_open."""
    if job["phase"] not in ("checking", "ready"):
        return False
    return _release_before_push(work, job, "other", evidence, now)


def duplicate_before_push(work, job, evidence, now=None):
    """Return an untouched reoffer; an earlier PR never submits this generation."""
    if job["phase"] != "ready":
        return False
    return _release_before_push(work, job, "other", evidence, now)


def check_timed_out(work, job, evidence, now=None):
    """Release only the exact frozen check revision that exhausted its verifier budget."""
    if job["phase"] != "checking" or desk._observe_stop(work):
        return False
    return _release_before_push(work, job, "out_of_time", evidence, now)


def _release_before_push(work, job, reason, evidence, now):
    with desk._local_writer(work) as db:
        now = _now(now)
        row = _current_job(db, work, job, now)
        if row is None or row["commit_sha"] is not None or row["pr"] is not None or desk._latched_stop(db):
            return False
        desk._queue_release(db, row["gap"], reason, None, now)
        db.execute("UPDATE lead_job SET phase='release',reason=?,message=? WHERE lease=?",
                   (reason, _diagnostic(row, evidence), row["lease"]))
        if job["phase"] == "checking":
            _mark_timing(db, row, "check_finished_at", now)
        return True
