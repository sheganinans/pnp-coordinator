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
from brief import _receipt_fields
from proof_modes import candidate, module_of, search_assignment, value_candidate


MAX_SOURCE = 512 * 1024
MAX_EVIDENCE = 2048
MAX_MESSAGE = 4096
UNRESOLVED = frozenset(desk.REASONS) - {"submitted", "reduced", "exhausted"}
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

ACTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_action (
    lease TEXT NOT NULL REFERENCES lead_job(lease), revision INTEGER NOT NULL,
    cut INTEGER, value INTEGER, PRIMARY KEY(lease,revision)) WITHOUT ROWID
"""

EXHAUSTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS lead_exhaustion (
    lease TEXT PRIMARY KEY REFERENCES lead_job(lease), program BLOB NOT NULL,
    program_sha TEXT NOT NULL) WITHOUT ROWID
"""


def _selectors(db, row):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='lead_action'").fetchone():
        action = db.execute("SELECT cut,value FROM lead_action WHERE lease=? AND revision=?",
                            (row["lease"], row["revision"])).fetchone()
        if action is not None:
            return dict(action)
    return {"cut": None, "value": None}


def _record_selectors(db, lease, revision, cut, value):
    if cut is not None or value is not None:
        db.execute(ACTION_SCHEMA)
        db.execute("INSERT INTO lead_action(lease,revision,cut,value) VALUES(?,?,?,?)",
                   (lease, revision, cut, value))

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


def _finish_row(work, db, cap_hash, reason, evidence, digest, now):
    row = _known(db, cap_hash)
    if row["phase"] == "release":
        desk.require((row["reason"], row["evidence"]) == (reason, evidence),
                     "different release decision already accepted")
        if reason == "exhausted":
            stored = db.execute("SELECT program_sha FROM lead_exhaustion WHERE lease=?",
                                (row["lease"],)).fetchone()
            desk.require(stored is not None and stored[0] == digest, "different search program already accepted")
        return row
    desk.require(_live(row, now, _authorization(work)), "completion lease is not live and dispatched")
    desk.require(row["phase"] in LEAD_PHASES, "completion is not accepting a lead release")
    if reason == "exhausted":
        desk.require(search_assignment(_posted(row)) is not None, "exhausted is only for an assigned search range")
    return row


def finish(work, capability, reason, evidence, now=None, *, filename=None, sha256=None):
    """Queue an unresolved release, or freeze exact assigned search program bytes for exhaustion."""
    cap_hash = _cap_hash(capability)
    desk.require(isinstance(reason, str) and reason in UNRESOLVED | {"exhausted"},
                 "expected an unresolved release reason or assigned search exhaustion")
    desk.require(isinstance(evidence, str) and len(evidence) <= MAX_EVIDENCE and evidence.strip()
                 and "\0" not in evidence and len(evidence.encode("utf-8")) <= MAX_EVIDENCE,
                 "expected short nonempty release evidence")
    digest = program = None
    if reason == "exhausted":
        digest = _scratch_digest(filename, sha256)
        with _reader(work) as db:
            current = _now(now)
            row = _finish_row(work, db, cap_hash, reason, evidence, digest, current)
            if row["phase"] == "release":
                return _status(row, current)
        program = _snapshot(work, row["run"], filename)
        desk.require(hashlib.sha256(program).hexdigest() == digest, "search program bytes do not match the supplied SHA-256")
        desk._guard_stop(work)
    else:
        desk.require(filename is None and sha256 is None, "only exhausted accepts an assigned search program")
    with desk._local_writer(work) as db:
        current = _now(now)
        row = _finish_row(work, db, cap_hash, reason, evidence, digest, current)
        if row["phase"] == "release":
            return _status(row, current)
        if reason == "exhausted":
            desk.require(not desk._latched_stop(db), desk._STOPPED)
            db.execute(EXHAUSTION_SCHEMA)
            db.execute("INSERT INTO lead_exhaustion(lease,program,program_sha) VALUES(?,?,?)",
                       (row["lease"], program, digest))
        # Same write transaction: the gap lookup cannot rebind a later generation.
        desk._queue_release(db, row["gap"], reason, digest, current)
        db.execute("UPDATE lead_job SET phase='release',reason=?,evidence=? WHERE lease=?",
                   (reason, evidence, row["lease"]))
        return _status(_known(db, cap_hash), current)


def choose_value(work, capability, value, now=None):
    """Return only the exact selected value theorem for the live, dispatched grant."""
    cap_hash = _cap_hash(capability)
    desk._guard_stop(work)
    with _reader(work) as db:
        row = _known(db, cap_hash)
        desk.require(_live_worker(row, _now(now), _authorization(work)), "completion lease is not live or has a release decision")
        path, statement = value_candidate(_posted(row)["gap"], value)
        desk.require(row["lease"] not in statement and capability not in statement,
                     "selected statement contains a private identifier")
    return {"value": value, "path": path, "filename": Path(path).name, "module": module_of(path), "statement": statement}


def _candidate_row(work, db, cap_hash, digest, now, *, cut, value):
    row = _known(db, cap_hash)
    desk.require(_live_worker(row, now, _authorization(work)), "completion lease is not live or has a release decision")
    receipt = _posted(row)
    _receipt_fields(receipt)
    try:
        candidate(receipt, cut=cut, value=value)
    except ValueError as exc:
        raise desk.DeskError(str(exc)) from None
    accepted = (row["source_sha"] == digest and row["phase"] != "release"
                and _selectors(db, row) == {"cut": cut, "value": value})
    desk.require(accepted or row["phase"] in LEAD_PHASES, "completion is not accepting a new candidate revision")
    return row, accepted


def _snapshot(work, run, filename):
    try:
        with _scratch(work, run) as (_, scratch), os.fdopen(os.open(
                filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=scratch), "rb") as f:
            info = os.fstat(f.fileno())
            desk.require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o111 and info.st_size <= MAX_SOURCE,
                         "expected a non-executable regular file of at most 512 KiB")
            source = f.read(MAX_SOURCE + 1)
    except (OSError, UnicodeError):
        raise desk.DeskError("could not open a regular file in the assigned scratch directory") from None
    desk.require(0 < len(source) <= MAX_SOURCE, "candidate or program must contain 1 to 524288 bytes")
    return source


def _scratch_digest(filename, sha256):
    desk.require(isinstance(filename, str) and filename not in ("", ".", "..")
                 and not any(c in filename for c in ("/", "\\", "\0")), "expected a scratch file basename")
    desk.require(isinstance(sha256, str) and SOURCE_SHA.fullmatch(sha256), "expected a scratch file SHA-256")
    return sha256.lower()


def submit(work, capability, filename, sha256, now=None, *, cut=None, value=None):
    """Freeze one scratch proof with optional exact cut/value selectors as a new revision."""
    cap_hash = _cap_hash(capability)
    digest = _scratch_digest(filename, sha256)
    with _reader(work) as db:
        current = _now(now)
        row, accepted = _candidate_row(work, db, cap_hash, digest, current, cut=cut, value=value)
        if accepted:
            return _status(row, current)
    # No write transaction across filesystem reads. Recheck capability,
    # generation, phase and release state when installing the snapshot.
    source = _snapshot(work, row["run"], filename)
    desk.require(hashlib.sha256(source).hexdigest() == digest, "candidate bytes do not match the supplied SHA-256")
    desk._guard_stop(work)
    with desk._local_writer(work) as db:
        current = _now(now)
        row, accepted = _candidate_row(work, db, cap_hash, digest, current, cut=cut, value=value)
        if not accepted:
            desk.require(not desk._latched_stop(db), desk._STOPPED)
            _record_selectors(db, row["lease"], row["revision"] + 1, cut, value)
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
        _record_selectors(db, row["lease"], revision + 1, **_selectors(db, row))
        db.execute("""UPDATE lead_job SET phase='queued',revision=revision+1,submitted_at=?,message=NULL,
                      base=?,ready=NULL WHERE lease=?""", (now, pin or row["base"], row["lease"]))
        return _status(db.execute(SELECT_JOB + " WHERE j.lease=?", (row["lease"],)).fetchone(), now)


def _job(db, row):
    job = {key: row[key] for key in ("lease", "gap", "receipt", "run", "base", "phase", "revision",
                                      "reason", "evidence", "submitted_at", "source", "source_sha",
                                      "commit_sha", "pr", "message")}
    job["ready"] = json.loads(row["ready"]) if row["ready"] is not None else None
    return {**job, **_selectors(db, row)}


def frozen_job(work, run, revision):
    """Read exactly the current frozen revision (even after lease loss), without granting authority."""
    work, run = _run_paths(work, run)
    desk.require(type(revision) is int and revision > 0, "expected an exact positive revision")
    with _reader(work) as db:
        row = (db.execute("SELECT j.source," + JOB_FIELDS + JOB_FROM + " WHERE j.run=? AND j.revision=?",
                          (str(run), revision)).fetchone() if _has_table(db) else None)
        desk.require(row is not None and isinstance(row["source"], bytes)
                     and hashlib.sha256(row["source"]).hexdigest() == row["source_sha"],
                     "expected exact frozen candidate bytes for this run and revision")
        return {**_job(db, row), **{key: row[key] for key in
                ("expiry", "closed", "dispatched", "retired", "queued_reason", "pending_release")}}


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
        for row in rows:
            if _live_worker(row, now, retired):
                result.append(_job(db, row))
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
    """After exact PR validation, queue this proved, refuted, or reduced lease disposition."""
    desk.require(type(number) is int and number > 0, "expected a positive PR number")
    if job["phase"] != "pr_pending":
        return False
    with desk._local_writer(work) as db:
        now = _now(now)
        row = _current_job(db, work, job, now)
        if row is None or row["pr"] not in (None, number):
            return False
        reason = "reduced" if _selectors(db, row)["cut"] is not None else "submitted"
        db.execute("UPDATE lead_job SET phase='submitted',pr=?,reason=?,message=NULL WHERE lease=?",
                   (number, reason, row["lease"]))
        desk._queue_release(db, row["gap"], reason, None, now)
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
