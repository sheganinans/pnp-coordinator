#!/usr/bin/env python3
"""Exercise the shipped desk-owner CLI, SQLite recovery and real managed router.

Run after ./proof-runtime build, with OTP and OpenSSL on PATH. All desk I/O is
loopback TLS. No provider, Lean verification, or publisher is invoked here.
"""

import datetime as dt
import fcntl
import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any


RUNTIME = Path(__file__).resolve().parents[1] / "proof-runtime"
PIN = "a" * 40


def wait_for(check, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if observed := check():
            return observed
        time.sleep(0.15)
    raise AssertionError("timed out: " + str(check))


def stamp(delta):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=delta)).isoformat(timespec="milliseconds")


def lease_id(n):
    return f"00000000-0000-0000-0000-{n:012d}"


def grant(n):
    gap = f"L-meta-{n}"
    stem = gap.replace("-", "_")
    return {
        "gap": {"id": gap, "file": f"lean/PEqualNP/Outside/{stem}.lean",
                "module": f"PEqualNP.Outside.{stem}", "statement": "True", "imports": []},
        "lease": {"id": lease_id(n), "expires_at": stamp(110 if n == 1 else 800),
                  "terms": {"issued_at": stamp(-1), "kind": "prove", "level": "solid",
                            "points": 10, "reductions_open": False}},
    }


def write_private(file, content):
    with os.fdopen(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        out.write(content)
    return str(file)


def run(root, legacy=False, cadence=False, closeout=False):
    ca, ca_key = root / "ca.pem", root / "ca.key"
    cert, key, request = root / "tls.pem", root / "tls.key", root / "tls.csr"
    extensions = root / "tls.extensions"
    extensions.write_text("basicConstraints=critical,CA:FALSE\nsubjectAltName=DNS:localhost\n")
    for args in (
        ["req", "-x509", "-newkey", "ed25519", "-nodes", "-days", "1", "-subj", "/CN=Fixture CA",
         "-addext", "basicConstraints=critical,CA:TRUE", "-out", ca, "-keyout", ca_key],
        ["req", "-new", "-newkey", "ed25519", "-nodes", "-subj", "/CN=localhost", "-out", request, "-keyout", key],
        ["x509", "-req", "-in", request, "-CA", ca, "-CAkey", ca_key, "-days", "1",
         "-extfile", extensions, "-out", cert],
    ):
        subprocess.run(["openssl", *args], check=True, capture_output=True)
    settings = root / "fixture.config"
    settings.write_text(f'[{{public_key, [{{cacerts_path, "{ca}"}}]}}].\n')
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "LC_ALL": "C.UTF-8",
           "ERL_FLAGS": f"+S 2:2 +SDio 1 +SDcpu 1 -config {settings}"}
    calls = []
    lock = threading.Lock()

    class Desk(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            with lock:
                n = 1 + sum(method == "take" for method, _, _ in calls)
                calls.append(("take", self.path, time.monotonic()))
            if cadence:
                if n == 1:
                    self.reply(200, {"gap": None, "retry_after_s": 300})
                elif n == 2:
                    self.reply(200, {"gap": None, "paused": True, "retry_after_s": 1800})
                else:
                    self.reply(429, {"gap": None, "retry_after_s": 1800})
                return
            relative = n - int(legacy)
            if legacy and n == 1:
                self.reply(200, grant(80))
            elif relative <= 5:
                self.reply(200, grant(relative))
            elif legacy:
                self.reply(200, grant(99))
            else:
                # The desk received a request, but the response never arrived.
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()

        def do_POST(self):
            if self.path.startswith("/desk/release?"):
                with lock:
                    calls.append(("release", self.path, time.monotonic()))
                self.reply(200, {"released": "L-meta-80", "reason": "other"})
                return
            with lock:
                calls.append(("beat", self.path, time.monotonic()))
            self.reply(410, {"lease": lease_id(1), "gap": "L-meta-1", "withdrawn": True})

        def reply(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Desk)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"https://localhost:{server.server_port}"
    processes = []
    router, node, owner, trusted = (root / name for name in ("registry", "node", "owner", "accepted"))
    trusted.mkdir(mode=0o700)
    true_bin = shutil.which("true")
    assert true_bin is not None
    inert = str(Path(true_bin).resolve())
    token = write_private(root / "fixture-token", "fixture-token-not-a-credential")
    managed = write_private(root / "managed.json", json.dumps({
        "pin": PIN, "source": str(trusted), "lean": inert, "lean_path": [],
        "tools": [], "checker": inert,
    }))
    publish = json.dumps({"owner": "tester", "key_file": token, "source": str(trusted),
                          "guard": inert, "loopback": origin, "ca_file": str(ca)})
    publisher = write_private(root / "publisher.json", publish)

    def cli(*args, succeeds=True) -> Any:
        reply = subprocess.run([RUNTIME, *args], env=env, capture_output=True, text=True, timeout=10)
        assert (reply.returncode == 0) == succeeds, (args, reply.stdout, reply.stderr)
        if succeeds:
            return json.loads(reply.stdout)["data"]
        return reply.stderr

    def daemon(name, *args):
        with (root / f"{name}.log").open("ab") as log:
            proc = subprocess.Popen([RUNTIME, *args], env=env, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=log, start_new_session=True)
        processes.append(proc)
        return proc

    def stop(proc):
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)

    def status():
        return cli("desk-owner", owner, "status")

    def phases():
        with sqlite3.connect(f"file:{node / 'runtime.sqlite3'}?mode=ro", uri=True) as db:
            return dict(db.execute("SELECT id,phase FROM scopes WHERE kind='grant'"))

    def scope(n):
        return "lease-" + hashlib.sha256(lease_id(n).encode()).hexdigest()

    try:
        cli("handoff", router, "init")
        daemon("node", "serve-managed", node, "fixture", router, managed)
        wait_for((node / "operator.sock").exists)
        cli("handoff", router, "enroll", "fixture", node)
        cli("handoff", router, "cutover", "fixture")
        unrelated = write_private(root / "unrelated.json", json.dumps({
            "command": "start", "grant": "unrelated", "module": "PEqualNP.Outside.Unrelated",
            "statement": "True", "file": "Unrelated.lean", "prompt": "Fixture.", "proof_pin": PIN,
        }))
        cli("handoff", router, "admit", unrelated)
        ordinary = root / "ordinary"
        ordinary_origin = f"https://127.0.0.1:{server.server_port}"
        cli("ordinary", ordinary, "init", router, ordinary_origin, "tester")
        active = router / ".ordinary-slot-owner"
        archived = router / ".ordinary-slot-retired"
        binding = active.read_bytes()
        assert cli("ordinary", ordinary, "status") == {"current": None, "needs_close": None}
        with (ordinary / "ordinary.lock").open("rb") as locked:
            fcntl.flock(locked, fcntl.LOCK_EX)
            assert "owns the ordinary slot" in cli("ordinary", ordinary, "retire", router, succeeds=False)
        journal = ordinary / "ordinary.sqlite3"
        with sqlite3.connect(journal) as db:
            db.execute(
                """INSERT INTO ordinary_leases
                   (lease,gap,scope,handle,receipt_sha256,expires_at,router_nonce,admission_raw)
                   VALUES ('fixture-lease','fixture-gap','fixture-scope','tester','fixture',0,'fixture','{}')"""
            )
            db.commit()
            for transition in (
                "UPDATE ordinary_leases SET ended=1",
                """UPDATE ordinary_leases SET close_confirmed=1""",
            ):
                assert "retirement requires no held lease" in cli(
                    "ordinary", ordinary, "retire", router, succeeds=False
                )
                assert active.read_bytes() == binding and not archived.exists()
                db.execute(transition)
                db.commit()
            db.execute(
                """INSERT INTO ordinary_intents (lease,kind,a,b,reserved_at)
                   VALUES ('fixture-lease','publish','fixture','fixture',0)"""
            )
            db.commit()
            assert "unresolved operation" in cli("ordinary", ordinary, "retire", router, succeeds=False)
            assert active.read_bytes() == binding and not archived.exists()
            db.execute("UPDATE ordinary_intents SET result='fixture-settled'")
            db.commit()
        db.close()
        before = journal.read_bytes()
        wrong_router = root / "wrong-registry"
        cli("handoff", wrong_router, "init")
        assert "exact bound handoff root" in cli("ordinary", ordinary, "retire", wrong_router, succeeds=False)
        cli("ordinary", ordinary, "retire", router)
        assert not active.exists() and archived.read_bytes() == binding and journal.read_bytes() == before
        # Recreate the namespace at the crash boundary: archive durable, old
        # active name not yet removed. Normal operations must already refuse.
        active.hardlink_to(archived)
        assert "is retired" in cli("ordinary", ordinary, "status", succeeds=False)
        cli("ordinary", ordinary, "retire", router)
        assert not active.exists() and archived.read_bytes() == binding
        assert "fresh private root" in cli(
            "ordinary", ordinary, "init", router, ordinary_origin, "tester", succeeds=False
        )
        assert "is retired" in cli(
            "ordinary", root / "ordinary-reinit", "init", router, ordinary_origin, "tester", succeeds=False
        )
        assert not calls
        floor_ms = time.time_ns() // 1_000_000 + 9_000
        floor_mono = time.monotonic() + 9
        intake = write_private(root / "config.json", json.dumps({
            "router": str(router), "origin": origin, "handle": "tester", "model": "gpt-6.2-sol",
            "proof_pin": PIN, "stop_source": str(trusted), "initial_floor_ms": floor_ms,
            "authority": "fixture", "publisher_config": publisher,
            "publisher_sha256": hashlib.sha256(publish.encode()).hexdigest(),
            **({"legacy_fences": {
                "another": True, "leases": [lease_id(99)], "publication_gaps": ["L-meta-80"],
            }} if legacy else {}),
        }))
        initial = cli("desk-owner", owner, "init", intake)
        assert not initial["armed"] and initial["turn_at"] == floor_ms
        successor = active.read_bytes()
        cli("ordinary", ordinary, "retire", router)
        assert active.read_bytes() == successor and archived.read_bytes() == binding and journal.read_bytes() == before
        desk = daemon("desk", "desk-owner", owner, "serve")
        wait_for(lambda: "owner ready" in (root / "desk.log").read_text())
        assert "holds this journal" in cli("desk-owner", owner, "serve", succeeds=False)
        time.sleep(1.2)
        assert not calls
        assert cli("desk-owner", owner, "arm")["armed"]
        if closeout:
            wait_for(lambda: phases().get(scope(1)) == "open")
            cli("desk-owner", owner, "pause")
            stop(desk)  # Read the exact worker disposition before it can be released.
            address = cli("handoff", router, "status")["generations"][0]
            with sqlite3.connect(node / "runtime.sqlite3") as db:
                lead, = db.execute("SELECT id FROM agents WHERE scope=? AND role='lead'", (scope(1),)).fetchone()
                unrelated_lead, = db.execute("SELECT id FROM agents WHERE scope='unrelated' AND role='lead'").fetchone()
            with sqlite3.connect(router / "handoff.sqlite3") as db:
                fingerprint, = db.execute(
                    "SELECT admission_sha256 FROM handoff_grants WHERE grant=?", (scope(1),)).fetchone()
            progress = write_private(root / "progress.json", json.dumps({
                "command": "intake_progress", "scope": scope(1), "admission_sha256": fingerprint,
                "generation": address["generation"], "identity": address["identity"],
            }))

            def act(label, agent, step, succeeds=True):
                path = write_private(root / f"{label}.json",
                                     json.dumps({"command": "act", "target": agent, "step": step}))
                return cli("rpc", node, path, succeeds=succeeds)

            cli("persistent", node, "fixture_evidence", "Retain the fixture evidence.")
            evidence = "First premise failed on the checked width bound."
            act("evidence", lead, {"action": "send", "target": "persistent:fixture_evidence", "text": evidence})
            wait_for(lambda: any(row["sender"] == lead and row["body"] == evidence
                                 for row in cli("inbox", node, "persistent:fixture_evidence")))
            refusal = act("free-text", lead, {"action": "finish", "arg": f"missing_lemma: {evidence}"}, succeeds=False)
            assert "must be exactly one allowed desk reason" in refusal
            assert cli("rpc", node, progress) == {"state": "working"}
            act("literal-reason", lead, {"action": "finish", "arg": "missing_lemma"})
            assert wait_for(lambda: value if (value := cli("rpc", node, progress))["state"] == "finished" else None) == {
                "state": "finished", "reason": "missing_lemma",
            }
            act("manual-closure", unrelated_lead, {"action": "finish", "arg": "manual free-text closeout"})
            wait_for(lambda: any(row["body"] == "Resolution requested: manual free-text closeout"
                                 for row in cli("inbox", node, str(unrelated_lead))))
            assert [method for method, _, _ in calls] == ["take"]
            print("PASS: separately retained evidence, malformed ordinary finish refused, exact finished/reason, manual closeout unchanged; no release or provider")
            return
        if cadence:
            wait_for(lambda: len(calls) >= 3, 55)
            wait_for(lambda: status()["intake_at"] > time.time_ns() // 1_000_000 + 1_700_000)
            assert len(calls) == 3 and all(b[2] - a[2] >= 14.95 for a, b in zip(calls, calls[1:]))
            assert status()["charged"] == 0 and status()["pending"] == 0
            print("PASS: 15-second ordinary refills during a body-only pause; HTTP 429 wait retained")
            return
        wait_for(lambda: all(phases().get(scope(n)) == "open" for n in range(1, 6)), 95)
        assert status()["charged"] == 5
        time.sleep(5.3)
        assert len(calls) == (7 if legacy else 5)
        assert scope(80) not in phases()
        stop(desk)
        desk = daemon("desk", "desk-owner", owner, "serve")
        assert status()["armed"]
        wait_for(lambda: phases().get(scope(1)) == "resolved", 25)
        assert all(phases().get(scope(n)) == "open" for n in range(2, 6))
        total_calls = 9 if legacy else 7
        wait_for(lambda: len(calls) == total_calls, 15)
        fence = wait_for(lambda: status()["pending_takes"])
        assert fence == 1 and status()["charged"] == 5
        stop(desk)
        daemon("desk", "desk-owner", owner, "serve")
        time.sleep(5.3)
        assert len(calls) == total_calls and status()["pending_takes"] == 1
        assert scope(99) not in phases()
        write_private(trusted / "STOP", "fixture accepted STOP\n")
        wait_for(lambda: all(phases().get(scope(n)) == "resolved" for n in range(1, 6)))
        assert phases()["unrelated"] == "open"
        assert status()["stopped"] and status()["pending_takes"] == 1
        assert calls[0][2] >= floor_mono - 0.05
        extras = ["&another=1"] * 7 if legacy else ["", *["&another=1"] * 5]
        expect_queries = [f"/desk/next?handle=tester&model=gpt-6.2-sol&kind=prove{extra}" for extra in extras]
        assert [path for method, path, _ in calls if method == "take"] == expect_queries
        release = [path for method, path, _ in calls if method == "release"]
        assert release == ([f"/desk/release?lease={lease_id(80)}&reason=other"] if legacy else [])
        assert [path for method, path, _ in calls if method == "beat"] == [f"/desk/beat?lease={lease_id(1)}"]
        assert all(b[2] - a[2] >= 4.95 for a, b in zip(calls, calls[1:]) if b[0] != "release")
        detail = "; old generation rejected and fresh conflicting gap released" if legacy else "; dropped refill retained"
        print("PASS: disarmed start; exclusive lock; five admitted scopes; exact 410; restart; scoped STOP" + detail)
    except Exception:
        for log in sorted(root.glob("*.log")):
            print(f"{log.name}:\n{log.read_text()}")
        print("Fixture wire calls:", calls)
        raise
    finally:
        for proc in reversed(processes):
            stop(proc)
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="gleam-intake-") as tmp:
        run(Path(tmp), legacy=sys.argv[1:] == ["--legacy-fences"],
            cadence=sys.argv[1:] == ["--poll-cadence"], closeout=sys.argv[1:] == ["--closeout"])
