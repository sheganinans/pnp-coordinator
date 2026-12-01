#!/usr/bin/env python3
"""Exercise the shipped desk-owner CLI, SQLite recovery and real managed router.

Run after ./proof-runtime build, with OTP and OpenSSL on PATH. All desk I/O is
loopback TLS. No provider, Lean verification, or publisher is invoked here.

--combined-owner uses a private generated pre-selector journal, not an old
shipment, and a synthetic terminal handoff, not evidence from a real desk.
The current owner admits the retained scopes locally with intake disarmed.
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


def take_level(n):
    return "solid" if n % 2 else "warmup"


def grant(n, level):
    gap = f"L-meta-{n}"
    stem = gap.replace("-", "_")
    return {
        "gap": {"id": gap, "file": f"lean/PEqualNP/Outside/{stem}.lean",
                "module": f"PEqualNP.Outside.{stem}", "statement": "True", "imports": [],
                "kind": "prove", "level": level},
        "lease": {"id": lease_id(n), "expires_at": stamp(110 if n == 1 else 800),
                  "terms": {"issued_at": stamp(-1), "kind": "prove", "level": level,
                            "points": 10, "reductions_open": False}},
    }


def write_private(file, content):
    with os.fdopen(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        out.write(content)
    return str(file)


def run(root, legacy=False, cadence=False, closeout=False, explicit_failure=False,
        combined_owner=False):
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
    # Documented desk envelope (maintainer comment 20051780), with fixture
    # values. Neither the prose nor the nearest entry is a new take request.
    unavailable = {"gap": None, "note": "No exact offer for &level=solid&kind=prove.",
                   "retry_after_s": 300}
    nearest = {**unavailable, "nearest": {
        "id": "L-meta-22", "title": "Fixture nearby problem", "level": "warmup",
        "kind": "prove", "points": 10,
    }}
    declined = {"gap": None, "paused": True, "retry_after_s": 1800}
    throttled = {"gap": None, "retry_after_s": 180}
    rejected = {"gap": None, "error": "fixture selector rejected"}

    def take_paths(extras):
        return [f"/desk/next?handle=tester&model=gpt-6.2-sol&kind=prove&level={take_level(n)}{extra}"
                for n, extra in enumerate(extras, 1)]

    class Desk(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if combined_owner and not self.path.startswith("/desk/next?"):
                with lock:
                    calls.append(("unexpected-read", self.path, time.monotonic()))
                self.reply(404, {})
                return
            with lock:
                n = 1 + sum(method == "take" for method, _, _ in calls)
                calls.append(("take", self.path, time.monotonic()))
            if combined_owner:
                if n == 1 and self.path == take_paths(["&another=1"])[0]:
                    self.reply(200, grant(5, "solid"))
                else:
                    self.reply(400, rejected)
                return
            if explicit_failure:
                if n == 1:
                    self.reply(200, nearest)
                else:
                    self.reply(400, rejected, retry_after=120)
                return
            if cadence:
                if n == 1:
                    self.reply(200, unavailable)
                elif n == 2:
                    self.reply(200, declined)
                else:
                    self.reply(429, throttled, retry_after=1800)
                return
            relative = n - int(legacy)
            if legacy and n == 1:
                self.reply(200, grant(80, take_level(n)))
            elif relative <= 5:
                self.reply(200, grant(relative, take_level(n)))
            elif legacy:
                self.reply(200, grant(99, take_level(n)))
            else:
                # The desk received a request, but the response never arrived.
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()

        def do_POST(self):
            if combined_owner:
                expected = {
                    f"/desk/beat?lease={lease_id(1)}":
                        ("beat", {"lease": {"id": lease_id(1), "expires_at": stamp(800)}}),
                    f"/desk/release?lease={lease_id(2)}&reason=missing_lemma":
                        ("release", {"released": "L-meta-2", "reason": "missing_lemma"}),
                }
                method, body = expected.get(self.path, ("unexpected-post", {}))
                with lock:
                    calls.append((method, self.path, time.monotonic()))
                self.reply(400 if method == "unexpected-post" else 200, body)
                return
            if self.path.startswith("/desk/release?"):
                with lock:
                    calls.append(("release", self.path, time.monotonic()))
                self.reply(200, {"released": "L-meta-80", "reason": "other"})
                return
            with lock:
                calls.append(("beat", self.path, time.monotonic()))
            self.reply(410, {"lease": lease_id(1), "gap": "L-meta-1", "withdrawn": True})

        def reply(self, status, data, retry_after=None):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            if retry_after is not None:
                self.send_header("Retry-After", str(retry_after))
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

    def combined_cutover():
        journal = owner / "intake.sqlite3"
        hard, attempt = 80, 5
        base = time.time_ns() // 1_000_000
        intake_at = base + 15_000

        def iso(ms):
            return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat(timespec="milliseconds")

        def digest(raw):
            return hashlib.sha256(raw.encode()).hexdigest()

        def sql(statement, params=()):
            with sqlite3.connect(f"file:{journal}?mode=ro", uri=True) as db:
                return db.execute(statement, params).fetchall()

        def history():
            return sql("SELECT * FROM intake_attempts WHERE id<=? ORDER BY id", (attempt,))

        def lease_rows():
            return sql("SELECT * FROM intake_leases ORDER BY take_attempt")

        def table_present():
            return bool(sql("SELECT 1 FROM sqlite_schema WHERE name='intake_take_levels'"))

        def serve(name):
            proc = daemon(name, "desk-owner", owner, "serve")
            wait_for(lambda: "owner ready" in (root / f"{name}.log").read_text())
            return proc

        open_scopes = {"unrelated": "open", **{scope(n): "open" for n in range(1, 5)}}
        captured_raw = ""
        with sqlite3.connect(journal) as db:
            # Generate immutable legacy captures in the exact version-1 schema.
            # No old requests were sent and no old selectors are inferred.
            for i, n in enumerate((1, 2, 3, 4, hard), 1):
                issued = base - (150 - 18 * i) * 1000
                expires = base + {1: 58_000, hard: -10_000}.get(n, 800_000)
                reply = grant(n, "hard" if n == hard else take_level(n))
                del reply["gap"]["kind"], reply["gap"]["level"]
                reply["lease"]["expires_at"] = iso(expires)
                terms = reply["lease"]["terms"]
                terms["issued_at"] = iso(issued)
                raw = " " + json.dumps(reply)
                gap = reply["gap"]["id"]
                received = issued + 200
                outcome = None if n == hard else json.dumps(["taken", lease_id(n), gap, issued, expires])
                db.execute(
                    """INSERT INTO intake_attempts
                       (id,kind,another,sent,reply_status,reply_body,received,retry_ms,outcome)
                       VALUES (?,'take',?,?,200,?,?,?,?)""",
                    (i, int(i > 1), issued + 100, raw, received,
                     intake_at - received if n == hard else None, outcome),
                )
                if n != hard:
                    db.execute(
                        """INSERT INTO intake_leases (lease,gap,take_attempt,issued_at,expires_at)
                           VALUES (?,?,?,?,?)""",
                        (lease_id(n), gap, i, issued, expires),
                    )
                else:
                    captured_raw = raw
                    terminal = " " + json.dumps({
                        "lease": lease_id(hard), "gap": gap, "handle": "tester",
                        "issued_at": terms["issued_at"], "terms": terms, "live": False,
                    })
            db.execute("UPDATE intake_control SET intake_at=? WHERE singleton=1", (intake_at,))
        db.close()

        # Real managed admissions with intake disarmed and the hard receipt
        # still fenced. Drop only the empty additive table after setup to
        # reproduce an upgrade from a journal with no selector schema.
        setup = serve("desk-legacy-setup")
        wait_for(lambda: phases() == open_scopes and
                 sql("SELECT count(*) FROM intake_leases WHERE admitted=1") == [(4,)], 20)
        stop(setup)
        with sqlite3.connect(journal) as db:
            assert db.execute("SELECT * FROM intake_take_levels").fetchall() == []
            db.execute("DROP TABLE intake_take_levels")
        db.close()

        observed = time.time_ns() // 1_000_000
        owner_digest = hashlib.sha256((owner / "intake-owner.json").read_bytes()).hexdigest()
        captured_digest = digest(captured_raw)
        evidence = json.dumps({
            "owner_config_sha256": owner_digest, "attempt": attempt, "captured_sha256": captured_digest,
            "method": "GET", "path": f"/desk/lease?id={lease_id(hard)}", "status": 200,
            "received_ms": observed, "body": terminal,
        })
        evidence_file = write_private(root / "synthetic-terminal-evidence.json", evidence)
        settle = ("desk-owner", owner, "settle-ended-take", evidence_file)
        before_status = status()
        before_history, before_leases = history(), lease_rows()
        assert len(before_leases) == 4 and all(row[0] != lease_id(hard) for row in before_leases)
        assert before_status == {
            "armed": False, "stopped": False, "capacity": 5, "charged": 5, "pending": 1,
            "pending_takes": 1, "turn_at": floor_ms, "intake_at": intake_at,
        }

        def unchanged(expected_status, expected_history):
            assert status() == expected_status
            assert history() == expected_history and lease_rows() == before_leases
            assert phases() == open_scopes and not calls

        with (owner / "intake.lock").open("rb") as locked:
            fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert "holds this journal" in cli(*settle, digest(evidence), succeeds=False)
        unchanged(before_status, before_history)
        assert "trusted digest" in cli(*settle, "0" * 64, succeeds=False)
        unchanged(before_status, before_history)
        assert not table_present()

        expected_status = {**before_status, "charged": 4, "pending": 0, "pending_takes": 0}
        assert cli(*settle, digest(evidence)) == expected_status
        after_history = history()
        assert after_history[:-1] == before_history[:-1]
        assert after_history[-1][:10] == before_history[-1][:10]
        assert after_history[-1][11:] == before_history[-1][11:]
        assert json.loads(after_history[-1][10]) == [
            "ended-grant-never-admitted", lease_id(hard), captured_digest, owner_digest,
            digest(evidence), 200, observed, digest(terminal), terminal,
        ]
        unchanged(expected_status, after_history)
        assert not table_present()

        restart = serve("desk-settled-restart")
        assert sql("SELECT * FROM intake_take_levels") == []
        assert "holds this journal" in cli(*settle, digest(evidence), succeeds=False)
        unchanged(expected_status, after_history)
        stop(restart)
        assert cli(*settle, digest(evidence)) == expected_status
        unchanged(expected_status, after_history)

        desk = serve("desk-selected")
        assert cli("desk-owner", owner, "arm")["armed"]
        selected_scopes = {**open_scopes, scope(5): "open"}
        wait_for(lambda: phases() == selected_scopes, 25)
        assert status()["charged"] == 5
        expected_take = ("take", take_paths(["&another=1"])[0])
        assert [(method, path) for method, path, _ in calls if method == "take"] == [expected_take]
        level_rows = [(attempt + 1, "solid")]
        assert sql("SELECT * FROM intake_take_levels") == level_rows
        [(sent, another)] = sql("SELECT sent,another FROM intake_attempts WHERE id=?", (attempt + 1,))
        assert sent >= intake_at and another == 1 and history() == after_history

        # Roll back only future intake; keep the selector-aware service for
        # old leases. Prove it can act with capacity and pacing gates clear.
        assert not cli("desk-owner", owner, "pause")["armed"]
        stop(desk)
        assert sql("SELECT last_beat FROM intake_leases WHERE lease=?", (lease_id(1),)) == [(None,)]
        serve("desk-paused")
        with sqlite3.connect(f"file:{node / 'runtime.sqlite3'}?mode=ro", uri=True) as db:
            lead, = db.execute("SELECT id FROM agents WHERE scope=? AND role='lead'", (scope(2),)).fetchone()
        db.close()
        finish = write_private(root / "paused-legacy-finish.json", json.dumps({
            "command": "act", "target": lead, "step": {"action": "finish", "arg": "missing_lemma"},
        }))
        cli("rpc", node, finish)
        wait_for(lambda: phases()[scope(2)] == "resolved" and status()["charged"] == 4, 20)
        wait_for(lambda: sql("SELECT last_beat FROM intake_leases WHERE lease=?", (lease_id(1),))[0][0], 30)

        def gates_due():
            current = status()
            return time.time_ns() // 1_000_000 >= max(current["turn_at"], current["intake_at"])

        wait_for(gates_due, 20)
        time.sleep(1.2)  # Several paused service ticks with spare capacity.
        assert not status()["armed"] and not status()["stopped"] and status()["pending"] == 0
        assert phases() == {**selected_scopes, scope(2): "resolved"}
        [(renewed_expiry, last_beat)] = sql(
            "SELECT expires_at,last_beat FROM intake_leases WHERE lease=?", (lease_id(1),)
        )
        assert renewed_expiry > base + 58_000 and last_beat >= sent
        assert sql("SELECT terminal,halted,closed FROM intake_leases WHERE lease=?",
                   (lease_id(2),)) == [(1, 1, 1)]

        write_private(trusted / "STOP", "fixture accepted STOP\n")
        wait_for(lambda: phases() == {key: "open" if key == "unrelated" else "resolved"
                                     for key in selected_scopes})
        assert status()["stopped"] and history() == after_history
        assert sql("SELECT * FROM intake_take_levels") == level_rows
        assert sql("SELECT count(*) FROM intake_leases WHERE lease=? OR take_attempt=?",
                   (lease_id(hard), attempt)) == [(0,)]
        assert sorted((method, path) for method, path, _ in calls) == [
            ("beat", f"/desk/beat?lease={lease_id(1)}"),
            ("release", f"/desk/release?lease={lease_id(2)}&reason=missing_lemma"),
            expected_take,
        ]
        print("PASS: synthetic old journal; exact terminal settlement/restart; first Solid take; "
              "paused renewal/release; scoped STOP")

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
        if combined_owner:
            combined_cutover()
            return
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
        if explicit_failure:
            wait_for(lambda: status()["pending_takes"] == 1 and
                     status()["intake_at"] > time.time_ns() // 1_000_000 + 110_000, 50)
            assert [path for method, path, _ in calls if method == "take"] == take_paths(["", ""])
            assert calls[1][2] - calls[0][2] >= 14.95
            assert status()["charged"] == 1 and phases() == {"unrelated": "open"}
            with sqlite3.connect(f"file:{owner / 'intake.sqlite3'}?mode=ro", uri=True) as db:
                captures = db.execute(
                    "SELECT level,reply_status,reply_body,retry_ms,outcome FROM intake_attempts "
                    "JOIN intake_take_levels ON attempt_id=id ORDER BY id"
                ).fetchall()
            assert captures[0][:4] == ("solid", 200, json.dumps(nearest), 15_000)
            assert json.loads(captures[0][4])[0] == "empty"
            assert captures[1] == ("warmup", 400, json.dumps(rejected), 120_000, None)
            stop(desk)
            daemon("desk-restart", "desk-owner", owner, "serve")
            wait_for(lambda: "owner ready" in (root / "desk-restart.log").read_text())
            time.sleep(5.3)
            assert len(calls) == 2 and status()["pending_takes"] == 1
            assert phases() == {"unrelated": "open"}
            print("PASS: selected null-gap advisory settles; HTTP 400 remains fenced after restart")
            return
        if cadence:
            wait_for(lambda: len(calls) >= 3, 55)
            wait_for(lambda: status()["intake_at"] > time.time_ns() // 1_000_000 + 1_700_000)
            assert len(calls) == 3 and all(b[2] - a[2] >= 14.95 for a, b in zip(calls, calls[1:]))
            assert [path for method, path, _ in calls if method == "take"] == take_paths([""] * 3)
            assert status()["charged"] == 0 and status()["pending"] == 0
            assert phases() == {"unrelated": "open"}
            with sqlite3.connect(f"file:{owner / 'intake.sqlite3'}?mode=ro", uri=True) as db:
                captures = db.execute(
                    "SELECT reply_status,reply_body,retry_ms,outcome FROM intake_attempts ORDER BY id"
                ).fetchall()
            assert [row[:3] for row in captures] == [
                (200, json.dumps(unavailable), 15_000), (200, json.dumps(declined), 15_000),
                (429, json.dumps(throttled), 1_800_000),
            ], captures
            assert [json.loads(row[3])[0] for row in captures] == ["empty", "empty", "throttled"]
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
        assert [path for method, path, _ in calls if method == "take"] == take_paths(extras)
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
            cadence=sys.argv[1:] == ["--poll-cadence"], closeout=sys.argv[1:] == ["--closeout"],
            explicit_failure=sys.argv[1:] == ["--explicit-failure"],
            combined_owner=sys.argv[1:] == ["--combined-owner"])
