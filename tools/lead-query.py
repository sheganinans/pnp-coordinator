#!/usr/bin/env python3
"""Project Lead's read-only view of the running Gleam system (Linux/EC2)."""

import json
import os
from pathlib import Path
import pwd
import re
import socket
import sqlite3
import stat
import struct
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timezone

ENDPOINT = "/run/pnp-gleam-query.sock"
MAX_FRAME = 4_194_304
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,256}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
IDENTITY = re.compile(r"[0-9a-f]{32}\Z")


class Unavailable(Exception):
    pass


def require(condition):
    if not condition:
        raise Unavailable()


def owned_path(path, file_type, mode):
    require(path.is_absolute() and path == path.resolve(strict=True))
    st = path.stat(follow_symlinks=False)
    require(st.st_uid == os.geteuid() and stat.S_IFMT(st.st_mode) == file_type
            and stat.S_IMODE(st.st_mode) == mode)


@contextmanager
def reader(path):
    owned_path(path.parent, stat.S_IFDIR, 0o700)
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid()
            and stat.S_IMODE(st.st_mode) & 0o022 == 0)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        yield db


def registry(root):
    with reader(root / "handoff.sqlite3") as db:
        require(db.execute("PRAGMA application_id").fetchone() == (0x504E5048,)
                and db.execute("PRAGMA user_version").fetchone() == (1,))
        rows = db.execute("""SELECT g.generation, g.state, g.identity, r.identity
            FROM handoff_current c JOIN handoff_generations g USING (generation)
            JOIN handoff_registry r ON r.singleton=1 WHERE c.singleton=1""").fetchall()
    require(len(rows) == 1)
    name, state, identity, router_identity = rows[0]
    require(IDENTIFIER.fullmatch(name) and IDENTITY.fullmatch(identity)
            and IDENTITY.fullmatch(router_identity))
    return name, Path(state), identity, router_identity


def desk_status(path):
    # Read-only subset of intake_journal.state; never select lease IDs or replies.
    with reader(path) as db:
        row = db.execute("""SELECT armed, stopped, charges + takes, takes, pending
            FROM intake_control
            CROSS JOIN (SELECT count(*) AS charges FROM intake_leases WHERE closed=0)
            CROSS JOIN (SELECT count(*) AS pending,
              count(CASE WHEN kind='take' THEN 1 END) AS takes
              FROM intake_attempts WHERE outcome IS NULL)
            WHERE singleton=1 AND version=1""").fetchone()
    require(row is not None and row[0] in (0, 1) and row[1] in (0, 1))
    armed, stopped, charged, takes, pending = row
    return {"armed": bool(armed), "stopped": bool(stopped), "charged": charged,
            "pending_takes": takes, "pending": pending}


def read_exact(stream, size):
    value = stream.read(size)
    require(len(value) == size)
    return value


def native(sock, command):
    # The client connected to ENDPOINT provides no commands or paths.
    require(command in ("generation_status", "loop_status", "status"))
    with socket.socket(socket.AF_UNIX) as peer, peer.makefile("rb") as stream:
        peer.settimeout(1.25)
        peer.connect(str(sock))
        body = json.dumps({"version": 1, "command": command}).encode()
        peer.sendall(struct.pack("!I", len(body)) + body)
        size, = struct.unpack("!I", read_exact(stream, 4))
        require(0 < size <= MAX_FRAME)
        reply = json.loads(read_exact(stream, size))
    require(isinstance(reply, dict) and reply.get("ok") is True
            and isinstance(reply.get("data"), dict))
    return reply["data"]


def natural(value):
    require(type(value) is int and value >= 0)
    return value


def digest(value):
    require(isinstance(value, str) and DIGEST.fullmatch(value))
    return value


def runtime_status(root, active):
    name, state, identity, router_identity = active
    owned_path(state, stat.S_IFDIR, 0o700)
    sock = state / "operator.sock"
    owned_path(sock, stat.S_IFSOCK, 0o600)
    provenance = native(sock, "generation_status")
    require(all(provenance.get(key) == expected for key, expected in (
        ("generation", name), ("router", str(root)), ("identity", identity),
        ("router_identity", router_identity))))
    loop = native(sock, "loop_status")
    view = {"abi": natural(loop["abi"]), "paused": loop["paused"],
            "started_at": natural(loop["started_at"]),
            "active_sha256": digest(loop["active_sha256"])}
    require(type(view["paused"]) is bool)
    # A paused loop may reject its policy-level status; the host status above
    # remains useful. Do not report zero work as if it were measured.
    if view["paused"]:
        return view
    work = native(sock, "status")
    scopes, agents = work["scopes"], work["agents"]
    require(isinstance(scopes, list) and isinstance(agents, list))
    view["open_scopes"] = len(scopes)
    # Native status caps the returned agent rows; call this a sample, not a count.
    view["agent_sample_size"] = len(agents)
    return view


def status(root, desk):
    active = registry(root)
    intake = desk_status(desk)
    worker = runtime_status(root, active)
    # Re-resolve after the reads so a concurrent cutover cannot be hidden.
    require(registry(root) == active)
    return {"ok": True, "observed_at": datetime.now(timezone.utc).isoformat(),
            "active_generation": active[0], "desk": intake, "worker": worker}


def serve(root, desk):
    # systemd passes the accepted Unix connection as stdin/stdout. The peer gets
    # one status response on connect; there is deliberately no input protocol.
    with socket.socket(fileno=os.dup(0)) as peer:
        peer.settimeout(0.5)
        _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != pwd.getpwnam("pnp-lead").pw_uid:
            return
        try:
            reply = status(root, desk)
        except (Unavailable, OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
            # No native errors, paths, DB rows, or credentials cross this boundary.
            reply = {"ok": False, "error": "live Gleam status unavailable"}
        peer.sendall(json.dumps(reply, separators=(",", ":")).encode() + b"\n")


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "serve":
        serve(Path(sys.argv[2]), Path(sys.argv[3]))
        return 0
    if len(sys.argv) != 1:
        print("usage: lead-query.py", file=sys.stderr)
        return 2
    try:
        with socket.socket(socket.AF_UNIX) as peer, peer.makefile("rb") as stream:
            peer.settimeout(6)
            peer.connect(ENDPOINT)
            line = stream.readline(4096)
            require(line.endswith(b"\n"))
        reply = json.loads(line)
        print(json.dumps(reply, indent=2))
        return 0 if reply.get("ok") is True else 1
    except (OSError, ValueError, Unavailable):
        print("live Gleam status unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
