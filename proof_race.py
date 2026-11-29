"""Main-local arbitration of two immutable proof candidates for one lead generation."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import time
from typing import TypeGuard
from uuid import uuid4

import desk
import lifecycle
import lifecycle_publish as publisher


SCHEMA = (
    """CREATE TABLE IF NOT EXISTS proof_race_plan (
        lease TEXT PRIMARY KEY REFERENCES lead_job(lease),
        run TEXT NOT NULL, gap TEXT NOT NULL, base TEXT NOT NULL, grant_sha BLOB NOT NULL,
        revision INTEGER NOT NULL, enrolled_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS proof_race_candidate (
        serial INTEGER PRIMARY KEY,
        lease TEXT NOT NULL REFERENCES proof_race_plan(lease),
        arm TEXT NOT NULL CHECK(arm IN ('sol','oss')),
        sha256 TEXT NOT NULL, source BLOB NOT NULL, frozen_at REAL NOT NULL,
        UNIQUE(lease,arm,sha256))""",
    "CREATE UNIQUE INDEX IF NOT EXISTS proof_race_one_oss_candidate ON proof_race_candidate(lease) WHERE arm='oss'",
    """CREATE TABLE IF NOT EXISTS proof_race_attempt (
        lease TEXT NOT NULL, arm TEXT NOT NULL, id TEXT NOT NULL UNIQUE, sha256 TEXT NOT NULL,
        state TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL, kernel_verified INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(lease,arm,sha256),
        FOREIGN KEY(lease,arm,sha256) REFERENCES proof_race_candidate(lease,arm,sha256)) WITHOUT ROWID""",
    """CREATE UNIQUE INDEX IF NOT EXISTS proof_race_one_running_arm
        ON proof_race_attempt(lease,arm) WHERE state='running'""",
    "CREATE UNIQUE INDEX IF NOT EXISTS proof_race_one_winner ON proof_race_attempt(lease) WHERE state='won'",
)

def _has_plan(db: sqlite3.Connection | None) -> TypeGuard[sqlite3.Connection]:
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='proof_race_plan'").fetchone() is not None


def enabled(db, lease):
    """Read enrollment without provisioning race tables for ordinary completions."""
    return _has_plan(db) and db.execute(
        "SELECT 1 FROM proof_race_plan WHERE lease=?", (lease,)).fetchone() is not None


def _plan(db, lease):
    return (db.execute("SELECT * FROM proof_race_plan WHERE lease=?", (lease,)).fetchone()
            if _has_plan(db) else None)


def _job(db, run):
    return (db.execute(lifecycle.SELECT_JOB + " WHERE j.run=?", (str(run),)).fetchone()
            if lifecycle._has_table(db) else None)


def _ordinary(row):
    if not isinstance(row["receipt"], bytes):
        return False
    try:
        receipt = lifecycle._posted(row)
    except desk.DeskError:
        return False
    gap = receipt["gap"]
    return (gap.get("kind", "check") in ("check", "refute") and not gap.get("shard_spec")
            and receipt.get("shard") is None and receipt.get("shards") is None)


def _fresh(row):
    return (row is not None and row["phase"] == "working" and row["revision"] == 0
            and all(row[key] is None for key in ("reason", "submitted_at", "source_sha", "ready", "commit_sha", "pr")))


def _same_grant(plan, row):
    return (plan is not None and row is not None
            and all(plan[key] == row[key] for key in ("lease", "run", "gap", "base", "revision"))
            and isinstance(row["receipt"], bytes) and hashlib.sha256(row["receipt"]).digest() == plan["grant_sha"])


def _enrollable(db, work, run, now):
    row = _job(db, run)
    if row is None or not (_fresh(row) and lifecycle._live_worker(row, now, lifecycle._authorization(work))
                           and _ordinary(row)):
        raise desk.DeskError("expected an undecided live ordinary check/refute generation")
    desk.require(not desk._latched_stop(db), "upstream STOP is latched")
    return row


def _winner(db, lease):
    row = db.execute("SELECT arm FROM proof_race_attempt WHERE lease=? AND state='won'", (lease,)).fetchone()
    return row["arm"] if row is not None else None


def _status(db, plan, arms):
    out = dict(enrolled_at=plan["enrolled_at"], winner=_winner(db, plan["lease"]))
    out.update(dict.fromkeys(arms))
    for row in db.execute("""
        SELECT c.arm,c.sha256,c.frozen_at,a.id,a.state,a.started_at,a.finished_at,a.kernel_verified
        FROM proof_race_candidate c LEFT JOIN proof_race_attempt a
          ON a.lease=c.lease AND a.arm=c.arm AND a.sha256=c.sha256
        WHERE c.lease=? AND c.arm IN (?,?)
          AND NOT EXISTS (SELECT 1 FROM proof_race_candidate newer
                          WHERE newer.lease=c.lease AND newer.arm=c.arm AND newer.serial>c.serial)
        """, (plan["lease"], arms[0], arms[-1])):
        check = (dict(id=row["id"], state=row["state"], started_at=row["started_at"],
                      finished_at=row["finished_at"], kernel_verified=bool(row["kernel_verified"]))
                 if row["id"] is not None else None)
        out[row["arm"]] = dict(sha256=row["sha256"], frozen_at=row["frozen_at"], check=check)
    return out


def sol_status(db, row):
    """Report enrollment and Sol's own candidate/check, never tokens, receipt or bytes."""
    plan = _plan(db, row["lease"])
    return _status(db, plan, ("sol",)) if plan is not None else None


@contextmanager
def _private_directory(parent, name, *, create):
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    with lifecycle._directory(name, parent) as fd:
        info = os.fstat(fd)
        desk.require(info.st_uid == os.getuid() and not info.st_mode & 0o077,
                     "expected private OSS race directories")
        yield fd


@contextmanager
def _oss_scratch(work, run, *, create=False):
    try:
        with (lifecycle._directory(work) as root, lifecycle._directory("runs", root) as runs,
              lifecycle._directory(run.name, runs) as own_run,
              _private_directory(own_run, "race-oss", create=create) as side,
              _private_directory(side, "scratch", create=create) as scratch):
            yield scratch
    except (OSError, UnicodeError):
        raise desk.DeskError("could not access a regular candidate in the private OSS race scratch") from None


def open_race(work, run, *, now=None):
    """Enroll only this prepared, dispatched generation. Does not launch an OSS worker."""
    work, run = lifecycle._run_paths(work, run)
    with lifecycle._reader(work) as db:
        _enrollable(db, work, run, lifecycle._now(now))
    with _oss_scratch(work, run, create=True):
        pass
    with desk._local_writer(work) as db:
        current = lifecycle._now(now)
        row = _enrollable(db, work, run, current)
        # executescript would commit the transaction before recording enrollment.
        for statement in SCHEMA:
            db.execute(statement)
        db.execute("""INSERT INTO proof_race_plan(lease,run,gap,base,grant_sha,revision,enrolled_at)
                      VALUES(?,?,?,?,?,?,?) ON CONFLICT(lease) DO NOTHING""",
                   (row["lease"], row["run"], row["gap"], row["base"], hashlib.sha256(row["receipt"]).digest(),
                    row["revision"], current))
        plan = _plan(db, row["lease"])
        desk.require(_same_grant(plan, row), "race belongs to a different frozen generation")
        return _status(db, plan, ("sol", "oss"))


def _collecting(db, row):
    plan = _plan(db, row["lease"])
    desk.require(_fresh(row) and _same_grant(plan, row) and _winner(db, row["lease"]) is None
                 and not desk._latched_stop(db), "race is not collecting candidates for this generation")
    return plan


def _store(db, lease, arm, source, digest, now):
    inserted = db.execute("""INSERT INTO proof_race_candidate(lease,arm,sha256,source,frozen_at)
                              VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING""", (lease, arm, digest, source, now))
    if inserted.rowcount == 0:
        desk.require(db.execute("""SELECT 1 FROM proof_race_candidate
                                   WHERE lease=? AND arm=? AND sha256=?""", (lease, arm, digest)).fetchone(),
                     "this race arm already has a different frozen candidate")


def store_sol(db, row, source, digest, now):
    """Called only by the completion writer after validating the ordinary Sol capability and snapshot."""
    _collecting(db, row)
    _store(db, row["lease"], "sol", source, digest, now)


def _digest(value):
    desk.require(isinstance(value, str) and lifecycle.SOURCE_SHA.fullmatch(value), "expected a candidate SHA-256")
    return value.lower()


def freeze_oss(work, run, filename, sha256, *, now=None):
    """Snapshot an OSS scratch file for the exact enrolled run; cannot publish or release."""
    work, run = lifecycle._run_paths(work, run)
    desk.require(isinstance(filename, str) and filename not in ("", ".", "..")
                 and not any(c in filename for c in ("/", "\\", "\0")), "expected a candidate basename")
    digest = _digest(sha256)
    with lifecycle._reader(work) as db:
        _collecting(db, _enrollable(db, work, run, lifecycle._now(now)))
    with _oss_scratch(work, run) as scratch, os.fdopen(os.open(
            filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=scratch), "rb") as f:
        info = os.fstat(f.fileno())
        desk.require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o111 and info.st_nlink == 1
                     and info.st_size <= lifecycle.MAX_SOURCE,
                     "expected a single-link, non-executable regular candidate of at most 512 KiB")
        source = f.read(lifecycle.MAX_SOURCE + 1)
    desk.require(len(source) <= lifecycle.MAX_SOURCE, "candidate exceeds 512 KiB")
    desk.require(hashlib.sha256(source).hexdigest() == digest, "candidate bytes do not match the supplied SHA-256")
    with desk._local_writer(work) as db:
        current = lifecycle._now(now)
        row = _enrollable(db, work, run, current)
        plan = _collecting(db, row)
        _store(db, row["lease"], "oss", source, digest, current)
        return _status(db, plan, ("sol", "oss"))


def _stage(work, identity, digest):
    return work / "verify" / "proof-race" / f"{identity}-{digest}"


def _verify(work, job, stage):
    try:
        ready = publisher.verify_kernel(work, job, stage)
        publisher._ready(job, ready)
        publisher._require(ready.get("validation") == "pinned-kernel", "expected full pinned kernel readiness")
        publisher._verified(stage, ready)
    except publisher.Rejected:
        return "rejected", None
    except publisher.CheckTimedOut:
        return "timed_out", None
    except publisher.CheckResourceFault:
        return "resource_fault", None
    except desk._UpstreamStopped:
        return "stopped", None
    except (desk.DeskError, OSError, ValueError, TypeError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
        return "fault", None
    return "passed", ready


def _promote(db, work, plan, job, ready, start, end, now):
    if _winner(db, job["lease"]) is not None:
        return "lost"
    if desk._latched_stop(db):
        return "stopped"
    row = _job(db, job["run"])
    if (not _fresh(row) or not _same_grant(plan, row) or not _ordinary(row)
            or not lifecycle._live_worker(row, now, lifecycle._authorization(work))
            or not db.execute("SELECT armed FROM intake").fetchone()["armed"]
            or db.execute("SELECT 1 FROM request WHERE lease=? AND outcome IS NULL", (job["lease"],)).fetchone()):
        return "ineligible"
    db.execute("""UPDATE lead_job SET phase='ready',revision=?,submitted_at=?,source=?,source_sha=?,ready=?,message=NULL
                  WHERE lease=?""", (job["revision"], job["submitted_at"], job["source"], job["source_sha"],
                                      json.dumps(ready, allow_nan=False), job["lease"]))
    lifecycle._mark_timing(db, job, "check_started_at", start)
    lifecycle._mark_timing(db, job, "check_finished_at", end)
    return "won"


def verify_candidate(work, run, arm, sha256, *, clock=time.time):
    """Reserve one verifier invocation, run it outside SQLite, and arbitrate a complete kernel pass."""
    work, run = lifecycle._run_paths(work, run)
    desk.require(arm in ("sol", "oss"), "expected the exact Sol or OSS race arm")
    digest = _digest(sha256)
    with desk._local_writer(work) as db:
        start = clock()
        row = _enrollable(db, work, run, start)
        plan = _collecting(db, row)
        candidate = db.execute("""SELECT source,frozen_at FROM proof_race_candidate
                                  WHERE lease=? AND arm=? AND sha256=?""", (row["lease"], arm, digest)).fetchone()
        desk.require(candidate is not None, "race arm does not have that frozen candidate")
        identity = uuid4().hex
        reserved = db.execute("""INSERT INTO proof_race_attempt(lease,arm,id,sha256,state,started_at)
                                 VALUES(?,?,?,?,'running',?) ON CONFLICT DO NOTHING""",
                              (row["lease"], arm, identity, digest, start))
        desk.require(reserved.rowcount == 1, "race arm already has a verifier attempt; it cannot be replayed")
        job = {key: row[key] for key in ("lease", "gap", "receipt", "run", "base")}
        job.update(revision=plan["revision"] + 1, submitted_at=candidate["frozen_at"],
                   source=candidate["source"], source_sha=digest)
    # A process interruption here leaves the durable reservation running/uncertain.
    # Such a verifier must never be replayed or selected on restart.
    state, ready = _verify(work, job, _stage(work, identity, digest))
    end = clock()
    if state == "passed":
        try:
            desk._guard_stop(work)  # Observe local accepted STOP before entering the arbitration transaction.
        except desk._UpstreamStopped:
            state = "stopped"
        except (OSError, sqlite3.Error):
            state = "fault"
    with desk._local_writer(work) as db:
        if state == "passed":
            state = _promote(db, work, plan, job, ready, start, end, clock())
        change = db.execute("""UPDATE proof_race_attempt SET state=?,finished_at=?,kernel_verified=?
                               WHERE lease=? AND arm=? AND id=? AND sha256=? AND state='running'""",
                            (state, end, int(ready is not None), job["lease"], arm, identity, digest))
        desk.require(change.rowcount == 1, "race verifier reservation changed before outcome recording")
        return _status(db, plan, ("sol", "oss"))


def winner_stage(work, job):
    """Locate only the promoted lifecycle revision's unique selected verification stage."""
    work = Path(work).resolve()
    with lifecycle._reader(work) as db:
        if not _has_plan(db):
            return None
        row = db.execute("""
            SELECT a.id,a.sha256 FROM proof_race_attempt a JOIN proof_race_plan p ON p.lease=a.lease
            JOIN lead_job j ON j.lease=p.lease
            WHERE a.lease=? AND a.state='won' AND a.sha256=? AND p.revision+1=?
              AND j.revision=p.revision+1 AND j.source_sha=a.sha256 AND j.run=p.run AND j.base=p.base
            """, (job["lease"], job["source_sha"], job["revision"])).fetchone()
        return _stage(work, row["id"], row["sha256"]) if row is not None else None
