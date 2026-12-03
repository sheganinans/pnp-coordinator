"""Private lease-generation completion journal. Only Main consumes publication jobs."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import time

import desk
from brief import checker_mode


MAX_SOURCE = 512 * 1024
MAX_EVIDENCE = 2048
MAX_MESSAGE = 4096
UNRESOLVED = frozenset(desk.REASONS) - {"submitted", "reduced", "exhausted"}
PUBLICATION_PHASES = ("ready", "push_pending", "pushed", "pr_wait", "pr_pending")
CHECK_CANCELLING = "check_cancelling"
OPERATIONAL = ("queued", "checking", CHECK_CANCELLING, *PUBLICATION_PHASES)
LEAD_PHASES = ("working", "repair")
_TERMINAL_PHASES = (*LEAD_PHASES, "queued", "checking", "ready", "blocked")
_TERMINAL_EVIDENCE = "Public /desk/step confirmed not_open for this exact assigned gap."
_CHECK_FAULT_EVIDENCE = "Trusted checker resource or infrastructure fault; no candidate verdict."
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

SUPERSEDED_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_superseded_candidate (
    lease TEXT NOT NULL REFERENCES lead_job(lease), revision INTEGER NOT NULL,
    source BLOB NOT NULL, source_sha TEXT NOT NULL, replacement_sha TEXT NOT NULL,
    superseded_at REAL NOT NULL, PRIMARY KEY(lease,revision)) WITHOUT ROWID
"""

CANCELLED_CHECK_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_cancelled_check (
    lease TEXT NOT NULL REFERENCES lead_job(lease), revision INTEGER NOT NULL,
    source BLOB NOT NULL, source_sha TEXT NOT NULL, stopped_at REAL NOT NULL,
    PRIMARY KEY(lease,revision)) WITHOUT ROWID
"""

TIMING_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_timing (
    lease TEXT NOT NULL REFERENCES lead_job(lease), revision INTEGER NOT NULL,
    check_started_at REAL, check_finished_at REAL, pr_confirmed_at REAL,
    PRIMARY KEY(lease,revision)) WITHOUT ROWID
"""


FORK_NOT_SENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_fork_not_sent_recovery (
    lease TEXT NOT NULL REFERENCES lead_job(lease), revision INTEGER NOT NULL,
    recovered_at REAL NOT NULL, PRIMARY KEY(lease,revision)) WITHOUT ROWID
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
        "checker": _elapsed(started, now if finished is None and active and phase in ("checking", CHECK_CANCELLING)
                            else finished),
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


def _research_binding(db, lease):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_intake'").fetchone():
        return None
    return db.execute("""SELECT s.signal,s.header,s.request,r.action,r.gap,r.status,r.received,
                                 r.body,r.outcome,r.evidence
                          FROM research_intake s JOIN request r ON r.id=s.request WHERE s.lease=?""",
                      (lease,)).fetchone()


def _research_receipt(binding, gap, receipt):
    if binding["action"] != "next" or binding["gap"] != gap or binding["outcome"] != "grant " + gap:
        return False
    if binding["status"] == 200:
        return binding["body"] == receipt
    if any(binding[key] is not None for key in ("status", "received", "body")):
        return False
    # Only an unobserved send may acquire its first reply through private recovery.
    evidence = desk.response_object(binding["evidence"])
    posted = desk.response_object(receipt)
    if (evidence is None or posted is None or not isinstance(evidence.get("body"), dict)
            or type(evidence.get("status")) is not int
            or any(evidence.get(key) != value for key, value in (
                ("outcome", "reply"), ("status", 200), ("request", binding["request"]),
                ("action", "next"), ("gap", gap), ("handle", desk.HANDLE)))
            or "lease" not in evidence or evidence["lease"] is not None):
        return False
    return json.dumps(evidence["body"], sort_keys=True) == json.dumps(posted, sort_keys=True)


def _research_marker(lease, header, base, source_sha, receipt):
    # lead_job requires a unique hash even for jobs with no completion capability.
    return hashlib.sha256(b"research-intake\0" + b"\0".join(
        (lease.encode("ascii"), base.encode("ascii"), source_sha.encode("ascii"), header, receipt))).digest()


def _bound_research(db, row):
    """Match the exact posted Research grant and frozen revision, even after the hold ends."""
    return (row["dispatched"] is None and row["revision"] == 1
            and (binding := _research_binding(db, row["lease"])) is not None
            and _research_receipt(binding, row["gap"], row["receipt"])
            and isinstance(binding["header"], bytes) and isinstance(row["receipt"], bytes)
            and desk.uuid_ok(row["lease"]) and BASE_SHA.fullmatch(row["base"])
            and isinstance(row["source_sha"], str) and SOURCE_SHA.fullmatch(row["source_sha"])
            and row["cap_hash"] == _research_marker(row["lease"], binding["header"], row["base"],
                                                    row["source_sha"], row["receipt"]))


def _operational_lease(db, row, now, retired):
    if row["dispatched"] is not None:
        return _live_worker(row, now, retired)
    return (row["closed"] is None and row["expiry"] > now
            and not row["retired"] and retired is not None and row["lease"] not in retired
            and row["queued_reason"] is None and not row["pending_release"]
            and _bound_research(db, row))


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
        row = (db.execute("SELECT cap_hash,lease FROM lead_job WHERE run=?", (str(run),)).fetchone()
               if db is not None and _has_table(db) else None)
        if row is None or _research_binding(db, row["lease"]) is not None:
            raise desk.DeskError("no operator completion binding for this run")
        with _completion_files(work) as directory:
            return _read_token(directory, run.name, row["cap_hash"])


def issue(work, gap, lease, run, base, now=None):
    """Bind a prepared, undispatched generation; keep its secret operator-only."""
    desk.require(desk.valid_gap(gap) and desk.uuid_ok(lease), "expected an exact prepared lease identity")
    desk.require(isinstance(base, str) and BASE_SHA.fullmatch(base), "expected a full accepted base SHA")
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
        desk.require(_research_binding(db, lease) is None, "Research leases cannot issue a completion capability")
        _posted(row)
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
                return _read_token(directory, prepared.name, previous["cap_hash"])
            capability = secrets.token_urlsafe(32)
            _write_token(directory, prepared.name, capability)
            db.execute("""
                INSERT INTO lead_job(lease,cap_hash,run,base,phase) VALUES(?,?,?,?,'working')
                ON CONFLICT(lease) DO UPDATE SET cap_hash=excluded.cap_hash,run=excluded.run,base=excluded.base
                """, (lease, _cap_hash(capability), run, base))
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
            result.append({"run": row["run"], **status, "timings_s": _timings(row, now, active, tracked)})
        return result


def finish(work, capability, reason, evidence, now=None, *, acquire_timeout_ms: int | None = None):
    """Record an unresolved disposition and queue it without a network lock."""
    cap_hash = _cap_hash(capability)
    desk.require(isinstance(reason, str) and reason in UNRESOLVED, "expected an unresolved release reason")
    desk.require(isinstance(evidence, str) and len(evidence) <= MAX_EVIDENCE and evidence.strip()
                 and "\0" not in evidence and len(evidence.encode("utf-8")) <= MAX_EVIDENCE,
                 "expected short nonempty release evidence")
    with desk._local_writer(work, acquire_timeout_ms=acquire_timeout_ms) as db:
        row = _known(db, cap_hash)
        now = _now(now)
        if row["phase"] == "release":
            desk.require((row["reason"], row["evidence"]) == (reason, evidence),
                         "different release decision already accepted")
            return _status(row, now)
        desk.require(_live(row, now, _authorization(work)), "completion lease is not live and dispatched")
        desk.require(row["phase"] in LEAD_PHASES, "completion is not accepting a lead release")
        # _queue_release looks up by gap. The exact, live generation was
        # verified above in this same write transaction, so it cannot rebind.
        desk._queue_release(db, row["gap"], reason, None, now)
        db.execute("UPDATE lead_job SET phase='release',reason=?,evidence=? WHERE lease=?",
                   (reason, evidence, row["lease"]))
        return _status(_known(db, cap_hash), now)


def _candidate_row(work, db, cap_hash, digest, now, replacing):
    row = _known(db, cap_hash)
    desk.require(_live_worker(row, now, _authorization(work)), "completion lease is not live or has a release decision")
    receipt = _posted(row)
    gap = receipt["gap"]
    desk.require(checker_mode(gap.get("kind", "check")) in ("check", "refute") and not gap.get("shard_spec")
                 and receipt.get("shard") is None and receipt.get("shards") is None,
                 "candidate submission is only for ordinary check/refute grants")
    if replacing is not None:
        desk.require(not desk._latched_stop(db), desk._STOPPED)
        desk.require(row["phase"] == "queued" and (row["revision"], row["source_sha"]) == replacing
                     and row["ready"] is None and row["commit_sha"] is None and row["pr"] is None,
                     "only the exact still-queued unchecked revision can be replaced")
        desk.require(digest != row["source_sha"], "expect different corrected candidate bytes")
        return row, False
    accepted = row["source_sha"] == digest and row["phase"] != "release"
    desk.require(accepted or row["phase"] in LEAD_PHASES, "completion is not accepting a new candidate revision")
    return row, accepted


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


def submit(work, capability, filename, sha256, now=None, *, acquire_timeout_ms: int | None = None):
    """Snapshot a scratch candidate, then commit exactly those bytes as a new revision."""
    return _submit(work, capability, filename, sha256, now, replacing=None, acquire_timeout_ms=acquire_timeout_ms)


def replace_queued(work, run, revision, previous_sha256, filename, sha256, now=None):
    """Replace the original lead's known-invalid queued bytes, operator only."""
    desk.require(type(revision) is int and revision > 0, "expected a positive queued revision")
    desk.require(isinstance(previous_sha256, str) and SOURCE_SHA.fullmatch(previous_sha256),
                 "expected the old frozen candidate SHA-256")
    desk._guard_stop(work)
    return _submit(work, mount_token(work, run), filename, sha256, now,
                   replacing=(revision, previous_sha256.lower()))


def _submit(work, capability, filename, sha256, now, replacing, *, acquire_timeout_ms: int | None = None):
    cap_hash = _cap_hash(capability)
    desk.require(isinstance(filename, str) and filename not in ("", ".", "..")
                 and not any(c in filename for c in ("/", "\\", "\0")), "expected a candidate basename")
    desk.require(isinstance(sha256, str) and SOURCE_SHA.fullmatch(sha256), "expected a candidate SHA-256")
    digest = sha256.lower()
    with _reader(work) as db:
        current = _now(now)
        row, accepted = _candidate_row(work, db, cap_hash, digest, current, replacing)
        if accepted:
            return _status(row, current)
    # No write transaction across filesystem reads. Recheck capability,
    # generation, phase and release state when installing the snapshot.
    source = _snapshot(work, row["run"], filename)
    desk.require(hashlib.sha256(source).hexdigest() == digest, "candidate bytes do not match the supplied SHA-256")
    if replacing is not None:
        desk._guard_stop(work)
    with desk._local_writer(work, acquire_timeout_ms=acquire_timeout_ms) as db:
        current = _now(now)
        row, accepted = _candidate_row(work, db, cap_hash, digest, current, replacing)
        if not accepted:
            if replacing is not None:
                db.execute(SUPERSEDED_SCHEMA)
                # Journal the original immutable bytes in the same transaction.
                db.execute("""
                    INSERT INTO lead_superseded_candidate
                    SELECT lease,revision,source,source_sha,?,? FROM lead_job WHERE lease=?
                    """, (digest, current, row["lease"]))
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
        # A pre-push compatibility block can discard old readiness only by
        # starting a new isolated check. Never discard a remote reservation.
        desk.require(row["commit_sha"] is None and row["pr"] is None,
                     "publication state exists; reconcile it without retrying the checker")
        if pin is None:
            desk.require(row["ready"] is None, "publication state exists; recheck on an accepted pin")
        else:
            desk.require(row["base"] == previous and row["ready"] is not None and not desk._latched_stop(db),
                         "expected a locally checked, pre-push block without STOP")
        desk.require(not db.execute("SELECT 1 FROM request WHERE lease=? AND outcome IS NULL",
                                   (row["lease"],)).fetchone(), "reconcile the same-generation desk request first")
        source = db.execute("SELECT source FROM lead_job WHERE lease=?", (row["lease"],)).fetchone()[0]
        desk.require(isinstance(source, bytes) and hashlib.sha256(source).hexdigest() == row["source_sha"],
                     "frozen candidate bytes are missing or do not match their digest")
        db.execute("""UPDATE lead_job SET phase='queued',revision=revision+1,submitted_at=?,message=NULL,
                      base=?,ready=NULL,evidence=CASE WHEN evidence=? THEN NULL ELSE evidence END WHERE lease=?""",
                   (now, pin or row["base"], _CHECK_FAULT_EVIDENCE, row["lease"]))
        return _status(db.execute(SELECT_JOB + " WHERE j.lease=?", (row["lease"],)).fetchone(), now)


def _checked_publication_ready(row, publisher):
    try:
        ready = json.loads(row["ready"] or "null")
        publisher._ready(row, ready)
    except (ValueError, RecursionError, publisher.PublishError) as exc:
        raise desk.DeskError("readiness does not match the frozen publication revision") from exc
    desk.require(ready.get("validation") == "pinned-build", "expected pinned-build readiness")


def resume_publication(work, run, revision, sha256, now=None):
    """Main only: resume one checked revision without replaying a remote write or check."""
    # Keep the publication adapter out of the mounted completion tools' import path.
    import lifecycle_publish as publisher

    work, run = _run_paths(work, run)
    desk.require(type(revision) is int and revision > 0, "expected the exact positive blocked revision")
    desk.require(isinstance(sha256, str) and SOURCE_SHA.fullmatch(sha256), "expected the frozen candidate SHA-256")
    desk._guard_stop(work)
    with desk._local_writer(work) as db:
        now = _now(now)
        row = (db.execute("SELECT j.source," + JOB_FIELDS + JOB_FROM
                          + " WHERE j.run=? AND j.revision=? AND j.source_sha=? AND j.phase='blocked'",
                          (str(run), revision, sha256.lower())).fetchone() if _has_table(db) else None)
        desk.require(row is not None, "expected the exact blocked run, revision and candidate SHA-256")
        authority = desk.require_unfenced_publication(work, row["gap"])
        desk.require(_live_worker(row, now, authority["retired"]) and row["reason"] is None,
                     "expected a live dispatched run without a release decision")
        if desk._latched_stop(db):
            raise desk._UpstreamStopped(desk._STOPPED)
        desk.require(row["commit_sha"] is None and row["pr"] is None,
                     "publication reservation exists; reconcile it without resuming")
        desk.require(not _pending_job_request(db, row), "reconcile the same-generation desk request first")
        desk.require(row["ready"] is not None, "expected locally checked readiness")
        _checked_publication_ready(row, publisher)
        # Leave all readiness and effect fields untouched. The normal runner
        # revalidates the selected checkout and upstream before reserving a write.
        db.execute("UPDATE lead_job SET phase='ready',message=NULL WHERE lease=?", (row["lease"],))
        return _status(db.execute(SELECT_JOB + " WHERE j.lease=?", (row["lease"],)).fetchone(), now)


def reconcile_blocked_push(work, run, revision, sha256, commit, now=None):
    """Main only: recover one historical read failure by confirming its exact fork ref."""
    import lifecycle_publish as publisher

    work, run = _run_paths(work, run)
    desk.require(type(revision) is int and revision > 0, "expected the exact positive blocked revision")
    desk.require(isinstance(sha256, str) and SOURCE_SHA.fullmatch(sha256), "expected the frozen candidate SHA-256")
    desk.require(isinstance(commit, str) and BASE_SHA.fullmatch(commit), "expected the recorded publication commit")

    def eligible(db, at):
        row = (db.execute("SELECT j.source," + JOB_FIELDS + JOB_FROM
                          + " WHERE j.run=? AND j.revision=? AND j.source_sha=? AND j.commit_sha=?"
                            " AND j.phase='blocked' AND j.pr IS NULL",
                          (str(run), revision, sha256.lower(), commit)).fetchone() if _has_table(db) else None)
        desk.require(row is not None and row["message"] in publisher.HISTORICAL_READ_BLOCKS,
                     "expected an exact blocked publication read without a PR reservation")
        authority = desk.require_unfenced_publication(work, row["gap"])
        desk.require(_operational_lease(db, row, at, authority["retired"]) and row["reason"] is None,
                     "expected a live publication job without a release decision")
        if desk._latched_stop(db):
            raise desk._UpstreamStopped(desk._STOPPED)
        desk.require(not _pending_job_request(db, row), "reconcile the same-generation desk request first")
        return row

    desk._guard_stop(work)
    with _reader(work) as db:
        observed = eligible(db, _now(now))
    _checked_publication_ready(observed, publisher)
    desk.require(publisher.find_push(work, observed, commit), "exact fork ref absent; keep the push fenced")
    # This records an observed effect only. A fresh fetch, final beat and all
    # other write gates belong to the normal downstream publication path.
    desk._guard_stop(work)
    with desk._local_writer(work) as db:
        at = _now(now)
        current = eligible(db, at)
        desk.require(all(current[key] == observed[key] for key in
                         ("lease", "gap", "receipt", "base", "source", "submitted_at", "ready",
                          "cap_hash", "dispatched", "message")),
                     "exact blocked generation changed during fork readback")
        db.execute("UPDATE lead_job SET phase='pushed',message=NULL WHERE lease=?", (current["lease"],))
        return _status(db.execute(SELECT_JOB + " WHERE j.lease=?", (current["lease"],)).fetchone(), at)


def recover_unsent_push(work, run, revision, sha256, commit, now=None):
    """Main only: clear one exact fork reservation proven never to have started."""
    import lifecycle_publish as publisher

    work, run = _run_paths(work, run)
    desk.require(type(revision) is int and revision > 0, "expected the exact positive publication revision")
    desk.require(isinstance(sha256, str) and SOURCE_SHA.fullmatch(sha256), "expected the frozen candidate SHA-256")
    desk.require(isinstance(commit, str) and BASE_SHA.fullmatch(commit), "expected the recorded publication commit")

    def eligible(db, at):
        row = (db.execute("SELECT j.source," + JOB_FIELDS + JOB_FROM
                          + " WHERE j.run=? AND j.revision=? AND j.source_sha=? AND j.commit_sha=?"
                            " AND j.phase='push_pending' AND j.pr IS NULL",
                          (str(run), revision, sha256.lower(), commit)).fetchone() if _has_table(db) else None)
        desk.require(row is not None, "expected the exact pending fork reservation")
        authority = desk.require_unfenced_publication(work, row["gap"])
        desk.require(_operational_lease(db, row, at, authority["retired"]) and row["reason"] is None,
                     "expected a live publication job without a release decision")
        if desk._latched_stop(db):
            raise desk._UpstreamStopped(desk._STOPPED)
        desk.require(not _pending_job_request(db, row), "reconcile the same-generation desk request first")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_fork_not_sent_recovery'").fetchone():
            desk.require(not db.execute("SELECT 1 FROM lead_fork_not_sent_recovery WHERE lease=? AND revision=?",
                                        (row["lease"], revision)).fetchone(),
                         "unsent fork recovery already used for this revision; keep the push fenced")
        return row

    desk._guard_stop(work)
    with _reader(work) as db:
        observed = eligible(db, _now(now))
    _checked_publication_ready(observed, publisher)
    trace = publisher.fork_not_sent_trace(work, observed)
    desk.require(publisher.find_push(work, observed, commit) is False,
                 "exact fork ref is present; reconcile the confirmed push instead")

    desk._guard_stop(work)
    with desk._local_writer(work) as db:
        at = _now(now)
        current = eligible(db, at)
        desk.require(all(current[key] == observed[key] for key in
                         ("lease", "gap", "receipt", "base", "source", "submitted_at", "ready",
                          "cap_hash", "dispatched")),
                     "exact pending generation changed during fork readback")
        desk.require(publisher.fork_not_sent_trace(work, current, archive=True) == trace,
                     "fork push trace changed during readback")
        # A crash after the next reservation can leave the old trace on disk.
        # Consume this recovery in the same transaction as the reset.
        db.execute(FORK_NOT_SENT_SCHEMA)
        db.execute("INSERT INTO lead_fork_not_sent_recovery VALUES(?,?,?)", (current["lease"], revision, at))
        db.execute("UPDATE lead_job SET phase='ready',commit_sha=NULL,message=NULL WHERE lease=?", (current["lease"],))
        return _status(db.execute(SELECT_JOB + " WHERE j.lease=?", (current["lease"],)).fetchone(), at)


def jobs(work, now=None, *, include_publication_read_blocks=False):
    """List live operational jobs; Main's publication owner can also select historical read blocks."""
    with _reader(work) as db:
        if db is None or not _has_table(db):
            return []
        retired = _authorization(work)
        if retired is None:
            return []
        now = _now(now)
        phases = ",".join("?" for _ in OPERATIONAL)
        selector, args = f"j.phase IN ({phases})", OPERATIONAL
        if include_publication_read_blocks:
            from lifecycle_publish import HISTORICAL_READ_BLOCKS
            messages = ",".join("?" for _ in HISTORICAL_READ_BLOCKS)
            selector += (f" OR (j.phase='blocked' AND j.message IN ({messages}) AND j.commit_sha IS NOT NULL"
                         " AND j.pr IS NULL AND j.reason IS NULL AND j.ready IS NOT NULL)")
            args += HISTORICAL_READ_BLOCKS
        rows = db.execute("SELECT j.source," + JOB_FIELDS + JOB_FROM
                          + f" WHERE ({selector}) AND l.closed IS NULL AND l.expiry>?"
                            " AND q.lease IS NULL ORDER BY j.submitted_at,l.gap", (*args, now))
        result = []
        for row in rows:
            if _operational_lease(db, row, now, retired):
                job = {key: row[key] for key in ("lease", "gap", "receipt", "run", "base", "phase", "revision",
                                                 "reason", "evidence", "submitted_at", "source", "source_sha",
                                                 "commit_sha", "pr", "message")}
                if row["dispatched"] is None:
                    job["provenance"] = "research"
                job["ready"] = json.loads(row["ready"]) if row["ready"] is not None else None
                result.append(job)
        return result


def _current_job(db, work, job, now):
    if job["phase"] not in OPERATIONAL or not _has_table(db):
        return None
    row = db.execute(SELECT_JOB + " WHERE j.lease=? AND j.phase=? AND j.revision=?",
                     (job["lease"], job["phase"], job["revision"])).fetchone()
    if row is None or not _operational_lease(db, row, now, _authorization(work)):
        return None
    if row["dispatched"] is None and any(row[key] != job[key] for key in ("run", "base", "source_sha", "receipt")):
        return None
    return row


def _pending_job_request(db, row):
    return db.execute("SELECT 1 FROM request WHERE outcome IS NULL"
                      " AND (lease=? OR (lease IS NULL AND gap=?))",
                      (row["lease"], row["gap"])).fetchone() is not None


def _terminal_eligible(db, row, authority, now):
    return (_operational_lease(db, row, now, authority["retired"])
            and row["commit_sha"] is None and row["pr"] is None
            and not (row["phase"] == "blocked" and row["evidence"] == _CHECK_FAULT_EVIDENCE)
            and not desk._publication_fenced(authority, row["gap"])
            and not _pending_job_request(db, row))


def terminal_targets(work, now=None):
    """Snapshot exact held job generations before the public read, never their receipts."""
    now = _now(now)
    with _reader(work) as db:
        if db is None or not _has_table(db) or desk._latched_stop(db):
            return []
        a = desk.authority(work)
        phases = ",".join("?" for _ in _TERMINAL_PHASES)
        rows = db.execute(SELECT_JOB + f" WHERE j.phase IN ({phases}) AND l.closed IS NULL AND l.expiry>?"
                          " ORDER BY l.expiry,l.gap", (*_TERMINAL_PHASES, now))
        return [{k: row[k] for k in ("gap", "lease", "run", "revision", "source_sha")}
                for row in rows if _terminal_eligible(db, row, a, now)]


def apply_terminal(work, target, *, owned_check, now=None):
    """After an exact positive desk read, fence only the observed generation and revision."""
    try:
        desk._guard_stop(work)
    except desk._UpstreamStopped:
        return False
    with desk._local_writer(work) as db:
        if desk._latched_stop(db):
            return False
        now = _now(now)
        row = db.execute(SELECT_JOB + " WHERE j.lease=? AND l.gap=? AND j.run=? AND j.revision=?",
                         (target["lease"], target["gap"], target["run"], target["revision"])).fetchone()
        if (row is None or row["phase"] not in _TERMINAL_PHASES or row["source_sha"] != target["source_sha"]
                or not _terminal_eligible(db, row, desk.authority(work), now)):
            return False
        if row["phase"] == "checking":
            if owned_check:
                db.execute("UPDATE lead_job SET phase=?,reason='other',evidence=?,message=? WHERE lease=?",
                           (CHECK_CANCELLING, _TERMINAL_EVIDENCE, _TERMINAL_EVIDENCE, row["lease"]))
            return False
        _queue_terminal(db, row, now)
        return True


def _queue_terminal(db, row, now):
    desk._queue_release(db, row["gap"], "other", None, now)
    db.execute("UPDATE lead_job SET phase='release',reason='other',evidence=?,message=? WHERE lease=?",
               (_TERMINAL_EVIDENCE, _TERMINAL_EVIDENCE, row["lease"]))


def ended_dispatches(work, now=None):
    """Read terminal states for held and recently dispatched original generations."""
    now = _now(now)
    with _reader(work) as db:
        if db is None or not _has_table(db):
            return []
        rows = db.execute("""
            WITH recent AS (SELECT lease FROM dispatched ORDER BY rowid DESC LIMIT 32),
            watched AS (
                SELECT lease FROM recent
                UNION SELECT l.id FROM lease l JOIN dispatched d ON d.lease=l.id WHERE l.closed IS NULL
            )
            SELECT l.id AS lease,l.gap,j.run,j.revision,j.source_sha AS source_sha,l.closed,l.expiry
            FROM watched w JOIN lease l ON l.id=w.lease JOIN lead_job j ON j.lease=l.id
            WHERE l.closed IS NOT NULL OR l.expiry<=?
            """, (now,))
        events = []
        for row in rows:
            if end := _grant_end(row, now):
                events.append((row, *end))
        return events


def _grant_end(row, now):
    closed = row["closed"]
    if closed in desk.REASONS:
        return "released", "desk release acknowledgment: " + closed
    if closed == "gone":
        return "lost", "correlated desk HTTP 410 for original lease"
    if closed in ("inactive", "superseded"):
        return closed, "desk journal: " + closed
    if closed is None and row["expiry"] <= now:
        return "expired", "last confirmed lease expiry elapsed; not a release acknowledgment"
    return None


def _ended_research_check(db, row, now):
    if (row["phase"] in ("checking", CHECK_CANCELLING)
            and row["ready"] is None and row["commit_sha"] is None and row["pr"] is None
            and (end := _grant_end(row, now)) is not None and _bound_research(db, row)):
        return end
    return None


def ended_research_checks(work, now=None):
    """Read proven ends for exact Research checks, not release intents or unknown results."""
    now = _now(now)
    with _reader(work) as db:
        if db is None or not _has_table(db):
            return []
        rows = db.execute(SELECT_JOB + " WHERE d.lease IS NULL AND j.phase IN (?,?)"
                          " AND (l.closed IS NOT NULL OR l.expiry<=?)", ("checking", CHECK_CANCELLING, now))
        return [(row, *end) for row in rows if (end := _ended_research_check(db, row, now)) is not None]


def finish_ended_research_check(work, job, now=None):
    """Record a reaped exact Research check without creating or confirming a release."""
    with desk._local_writer(work) as db:
        now = _now(now)
        row = db.execute(SELECT_JOB + " WHERE j.lease=? AND l.gap=? AND j.run=? AND j.revision=? AND j.source_sha=?",
                         (job["lease"], job["gap"], job["run"], job["revision"], job["source_sha"])).fetchone()
        if row is None or (end := _ended_research_check(db, row, now)) is None:
            return False
        _archive_cancelled_check(db, row, now)
        message = _diagnostic(row, f"Research check stopped with no checker verdict: {end[1]}.")
        db.execute("UPDATE lead_job SET phase='blocked',message=? WHERE lease=?", (message, row["lease"]))
        return True


def _check_cancellable(db, work, row, now):
    return (row is not None and _operational_lease(db, row, now, _authorization(work))
            and row["ready"] is None and row["commit_sha"] is None and row["pr"] is None
            and not desk._latched_stop(db)
            and not db.execute("SELECT 1 FROM request WHERE lease=? AND outcome IS NULL",
                               (row["lease"],)).fetchone())


def request_check_cancel(work, run, revision, sha256, evidence, now=None):
    """Fence one checked-in-progress revision without claiming the child has stopped."""
    desk.require(type(revision) is int and revision > 0, "expected a positive checking revision")
    desk.require(isinstance(sha256, str) and SOURCE_SHA.fullmatch(sha256), "expected the frozen candidate SHA-256")
    desk.require(isinstance(evidence, str) and evidence.strip() and len(evidence.encode()) <= MAX_EVIDENCE,
                 "provide short evidence for invalidating this check")
    _, run = _run_paths(work, run)
    desk._guard_stop(work)
    with desk._local_writer(work) as db:
        now = _now(now)
        row = (db.execute(SELECT_JOB + " WHERE j.run=? AND j.revision=? AND j.source_sha=? AND j.phase IN (?,?)",
                          (str(run), revision, sha256.lower(), "checking", CHECK_CANCELLING)).fetchone()
               if _has_table(db) else None)
        desk.require(_check_cancellable(db, work, row, now), "only the exact live active check without effects can be cancelled")
        if row["phase"] == "checking":
            message = _diagnostic(row, f"Operator invalidated this check: {evidence.strip()}")
            db.execute("UPDATE lead_job SET phase=?,message=? WHERE lease=?",
                       (CHECK_CANCELLING, message, row["lease"]))
            row = db.execute(SELECT_JOB + " WHERE j.lease=?", (row["lease"],)).fetchone()
        return _status(row, now)


def finish_check_cancel(work, job, now=None):
    """Finish repair or terminal release only after the verifier owner confirms no child remains."""
    if job["phase"] != CHECK_CANCELLING or desk._observe_stop(work):
        return False
    with desk._local_writer(work) as db:
        now = _now(now)
        row = _current_job(db, work, job, now)
        if not _check_cancellable(db, work, row, now) or row["source_sha"] != job["source_sha"]:
            return False
        terminal = row["reason"] == "other" and row["evidence"] == _TERMINAL_EVIDENCE
        if terminal and not _terminal_eligible(db, row, desk.authority(work), now):
            return False
        message = _diagnostic(row, f"Operator stopped this check; no checker verdict. {row['message']}")
        _archive_cancelled_check(db, row, now)
        if terminal:
            _queue_terminal(db, row, now)
        else:
            phase = "blocked" if row["dispatched"] is None else "repair"
            db.execute("UPDATE lead_job SET phase=?,message=? WHERE lease=?", (phase, message, row["lease"]))
        return True


def _archive_cancelled_check(db, row, now):
    db.execute(CANCELLED_CHECK_SCHEMA)
    db.execute("""INSERT INTO lead_cancelled_check
        SELECT lease,revision,source,source_sha,? FROM lead_job WHERE lease=?""", (now, row["lease"]))
    _mark_timing(db, row, "check_finished_at", now)


def block_check_fault(work, job, message, now=None):
    """Fence an exact frozen resource fault even if cancellation already claimed its phase."""
    with desk._local_writer(work) as db:
        now = _now(now)
        row = (db.execute(SELECT_JOB + " WHERE j.lease=? AND l.gap=? AND j.run=? AND j.revision=?"
                          " AND j.source_sha=? AND j.phase IN (?,?)",
                          (job["lease"], job["gap"], job["run"], job["revision"], job["source_sha"],
                           "checking", CHECK_CANCELLING)).fetchone() if _has_table(db) else None)
        if (row is None or not _operational_lease(db, row, now, _authorization(work))
                or any(row[field] is not None for field in ("ready", "commit_sha", "pr"))):
            return False
        db.execute("UPDATE lead_job SET phase='blocked',reason=NULL,evidence=?,message=? WHERE lease=?",
                   (_CHECK_FAULT_EVIDENCE, _diagnostic(row, message), row["lease"]))
        _mark_timing(db, row, "check_finished_at", now)
        return True


def transition(work, job, next_phase, *, now=None, **fields):
    """Compare-and-swap a live worker phase/revision; terminal release has its own API."""
    desk.require(job["phase"] != CHECK_CANCELLING and next_phase != CHECK_CANCELLING
                 and next_phase in OPERATIONAL + ("repair", "blocked"),
                 "invalid publication phase transition")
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
