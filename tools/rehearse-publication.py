#!/usr/bin/env python3
"""Exercise the real publisher against loopback TLS and Git's HTTP backend.

Run with Python, Git, OpenSSL and OTP on PATH after compiling the runtime.
The checked proof, three guards, final desk beat and GitHub REST are fixtures;
Git wire transport, immutable commit construction, SQLite and readback are real.
"""
import argparse
import base64
from collections import Counter
import hashlib
import http.server
import json
import os
from pathlib import Path
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
OWNER = "fixture-donor"
TOKEN = "synthetic-publication-fixture-token"
NUM = 17
LEASE = "11111111-2222-3333-4444-555555555555"
GAP = "L-meta-1"
NAME = "L_meta_1.lean"
ASSIGNED = f"lean/PEqualNP/Outside/{NAME}"
UPSTREAM = "/repos/open-goat/pequalnp-proofs"
FORK = f"/repos/{OWNER}/pequalnp-proofs"
SMART = f"/{OWNER}/pequalnp-proofs.git"
PROOF = b"theorem fixture_proof : True := trivial\n"
ASSIGNMENT = {"gaps": [{"id": GAP, "file": ASSIGNED, "module": f"PEqualNP.Outside.{NAME[:-5]}",
                        "statement": "True", "imports": [], "kind": "check"}]}

RUNNER = r'''
Get = fun(Key) -> unicode:characters_to_binary(os:getenv(Key)) end,
{ok, Db} = sqlight:open(Get("FIX_DB")),
{ok, nil} = sqlight:exec(<<"PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;">>, Db),
{ok, nil} = 'proof_runtime@intake_publish':init(Db),
{ok, Raw} = file:read_file(Get("FIX_CONFIG")),
{ok, Conf} = 'proof_runtime@intake_publish':configure(Raw),
true = 'proof_runtime@intake_publish':matches_owner(Conf, Get("FIX_OWNER"), false),
Lease = Get("FIX_LEASE"),
Record = fun(Line) ->
    ok = file:write_file(Get("FIX_EVENTS"), <<Line/binary, "\n">>, [append]), {ok, nil}
end,
Value = case Get("FIX_ACTION") of
    <<"poll">> ->
        Candidate = {candidate, Lease, Get("FIX_GAP"), Get("FIX_PIN"), Get("FIX_PATH"), Get("FIX_DIGEST")},
        'proof_runtime@intake_publish':poll(Db, Conf, Candidate,
            fun() -> Record(<<"final-beat">>) end, fun() -> Record(<<"write-gate">>) end,
            Get("FIX_ASSIGNMENT"));
    <<"preflight">> -> 'proof_runtime@intake_publish':preflight(Conf, Get("FIX_PIN"));
    <<"reconcile">> -> 'proof_runtime@intake_publish':reconcile(Db, Conf, Lease)
end,
case Value of
    {error, Reason} -> io:format("ERROR ~ts~n", [Reason]);
    {ok, nil} -> io:put_chars("READY\n");
    {ok, none} -> io:put_chars("NONE\n");
    {ok, {some, Number}} -> io:format("CONFIRMED ~B~n", [Number]);
    {ok, Number} -> io:format("CONFIRMED ~B~n", [Number])
end,
halt().
'''


def call(args, env, data=None, timeout=20):
    result = subprocess.run(args, env=env, input=data, capture_output=True, timeout=timeout)
    if result.returncode != 0:
        raise AssertionError((args[0], result.returncode, result.stdout, result.stderr))
    return result.stdout


def rehearse(root, paths):
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

    def git(*args):
        return call(["git", *args], env).strip().decode()

    src = root / "source"
    git("init", "--quiet", src)
    marker = src / "pinned-marker"
    marker.write_text("immutable fixture base\n")
    git("-C", src, "add", "pinned-marker")
    git("-C", src, "-c", "user.name=Fixture", "-c", "user.email=fixture@invalid",
        "commit", "--quiet", "-m", "fixture base")
    pin = git("-C", src, "rev-parse", "HEAD")
    branch = f"{GAP}-{pin[:16]}"
    ref = f"refs/heads/{branch}"
    git_root = root / "git-root"
    bare = git_root / SMART.lstrip("/")
    bare.parent.mkdir(parents=True)
    git("clone", "--quiet", "--bare", src, bare)
    git("--git-dir", bare, "config", "http.receivepack", "true")
    marker.write_text("dirty donor checkout must not reach guard\n")

    state = root / "managed"
    frozen = state / "candidates" / "1" / NAME
    frozen.parent.mkdir(parents=True)
    for directory in (state, frozen.parent.parent, frozen.parent):
        directory.chmod(0o700)
    frozen.write_bytes(PROOF)
    frozen.chmod(0o400)
    digest = hashlib.sha256(PROOF).hexdigest()
    db = root / "publication.sqlite3"
    token = root / "fixture-token"
    token.write_text(TOKEN)
    token.chmod(0o600)
    cert, ca_key = root / "fixture-ca.pem", root / "fixture-ca.key"
    leaf, key, csr = root / "localhost.pem", root / "localhost.key", root / "localhost.csr"
    extensions = root / "localhost.ext"
    extensions.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n"
                          "extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost\n")
    call(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
          "-subj", "/CN=Isolated publication fixture CA", "-addext", "basicConstraints=critical,CA:TRUE",
          "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-out", cert, "-keyout", ca_key], env)
    call(["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
          "-out", csr, "-keyout", key], env)
    call(["openssl", "x509", "-req", "-in", csr, "-CA", cert, "-CAkey", ca_key, "-CAcreateserial",
          "-days", "1", "-extfile", extensions, "-out", leaf], env)
    events = root / "events"
    reject = root / "reject-imports"
    guard = root / "fixture-guard"
    guard.write_text(f'''#!{sys.executable}
import json
import stat
from pathlib import Path
import subprocess
import sys
mode, tree, pin, gap, candidate, terms, output = sys.argv[1:]
assert mode in ("gap", "imports", "closure")
assert Path.cwd() == Path(tree)
assert subprocess.check_output(["git", "rev-parse", "HEAD"]).decode().strip() == pin == {pin!r}
assert gap == {GAP!r}
assert Path(candidate) == Path(tree) / {ASSIGNED!r}
assert Path(candidate).read_bytes() == {PROOF!r}
assert Path("pinned-marker").read_text() == "immutable fixture base\\n"
assert not Path(terms).is_relative_to(tree)
assert stat.S_IMODE(Path(terms).stat().st_mode) == 0o400
assert json.loads(Path(terms).read_bytes()) == {ASSIGNMENT!r}
assert stat.S_IMODE(Path(output).stat().st_mode) == 0o700
assert {{p.name for p in Path(output).iterdir()}} == {{
    "gap": set(), "imports": {{"gap"}}, "closure": {{"gap", "imports"}}
}}[mode]
(Path(output) / mode).touch()
with Path({str(events)!r}).open("a") as out:
    out.write(mode + "\\n")
if mode == "imports" and Path({str(reject)!r}).exists():
    raise SystemExit(1)
''')
    guard.chmod(0o700)

    counts = Counter()
    reveal = {"fork": False, "pr": False, "right_blob": False, "drift_after_final_beat": False}
    fixture = {"head": None, "blob": None, "pr_created": False}
    errors = []
    mutex = threading.Lock()

    def row():
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            return conn.execute(
                "SELECT phase,commit_sha,blob_sha,pr_number FROM intake_publication WHERE lease=?",
                (LEASE,),
            ).fetchone()

    def recorded():
        return events.read_text().splitlines() if events.exists() else []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self.dispatch(False)

        def do_POST(self):
            self.dispatch(True)

        def dispatch(self, post):
            try:
                url = urlsplit(self.path)
                path = url.path
                if path.startswith(SMART + "/"):
                    want = "Basic " + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
                    assert self.headers.get("Authorization") == want, "unexpected git authorization"
                    self.git_request(url, post)
                else:
                    assert self.headers.get("Authorization") == f"Bearer {TOKEN}", "unexpected API authorization"
                    self.api_request(path, parse_qs(url.query), post)
            except Exception as error:
                with mutex:
                    errors.append(error)
                self.drop()

        def read_body(self):
            size = int(self.headers.get("Content-Length", "0"))
            assert 0 < size <= 128 * 1024
            return self.rfile.read(size)

        def git_request(self, url, post):
            data = self.read_body() if post else b""
            backend = env | {"GIT_PROJECT_ROOT": str(git_root), "GIT_HTTP_EXPORT_ALL": "1",
                             "PATH_INFO": url.path, "QUERY_STRING": url.query,
                             "REQUEST_METHOD": self.command, "REMOTE_USER": OWNER,
                             "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                             "CONTENT_LENGTH": str(len(data)), "REMOTE_ADDR": "127.0.0.1"}
            if post:
                assert url.path == SMART + "/git-receive-pack"
                assert row()[0] == "push"
                assert recorded()[-5:] == ["gap", "imports", "closure", "write-gate", "write-gate"]
                counts["push"] += 1
            else:
                assert url.path == SMART + "/info/refs" and url.query == "service=git-receive-pack"
            reply = call(["git", "http-backend"], backend, data)
            headers, body = reply.split(b"\r\n\r\n", 1)
            parsed = dict(line.decode().split(": ", 1) for line in headers.split(b"\r\n"))
            assert "Status" not in parsed
            if post:
                phase, commit, blob, _ = row()
                assert phase == "push"
                assert git("--git-dir", bare, "rev-parse", ref) == commit
                assert git("--git-dir", bare, "rev-list", "--parents", "-n", "1", commit) == f"{commit} {pin}"
                changed = git("--git-dir", bare, "diff-tree", "--raw", "--no-commit-id", "--no-abbrev", "-r", pin, commit)
                assert changed == f":000000 100644 {'0' * 40} {blob} A\t{ASSIGNED}"
                assert call(["git", "--git-dir", bare, "cat-file", "blob", blob], env) == PROOF
                fixture.update(head=commit, blob=blob)
                self.drop()  # receive-pack committed, but its acknowledgement is lost
            else:
                self.respond(200, body, parsed["Content-Type"])

        def api_request(self, path, query, post):
            if post:
                assert path == UPSTREAM + "/pulls"
                assert row()[0] == "pull"
                assert recorded()[-3:] == ["write-gate", "final-beat", "write-gate"]
                data = json.loads(self.read_body())
                assert data == {"title": f"Prove {GAP}", "head": f"{OWNER}:{branch}",
                                "base": "main", "body": f"Lease: {LEASE}"}
                counts["pr"] += 1
                fixture["pr_created"] = True
                self.drop()  # creation is durable at the fixture, but no HTTP 201 arrives
                return
            if path == "/user":
                return self.reply({"login": OWNER})
            if path == FORK:
                return self.reply({"full_name": f"{OWNER}/pequalnp-proofs", "fork": True,
                                   "parent": {"full_name": "open-goat/pequalnp-proofs"}, "permissions": {"push": True}})
            if path == UPSTREAM + "/git/ref/heads/main":
                return self.reply({"ref": "refs/heads/main", "object": {"type": "commit", "sha": pin}})
            if path == FORK + "/git/ref/heads/" + branch:
                if reveal["fork"] and fixture["head"]:
                    head = fixture["head"]
                    if reveal["drift_after_final_beat"] and recorded()[-1:] == ["final-beat"]:
                        head = "2" * 40
                    return self.reply({"ref": ref, "object": {"type": "commit", "sha": head}})
                return self.reply({}, 404)
            if path == UPSTREAM + "/pulls":
                assert query == {"state": ["all"], "base": ["main"], "head": [f"{OWNER}:{branch}"], "per_page": ["2"]}
                return self.reply([{"number": NUM}] if fixture["pr_created"] and reveal["pr"] else [])
            assert reveal["pr"] and fixture["pr_created"]
            if path == f"{UPSTREAM}/pulls/{NUM}":
                return self.reply({
                    "number": NUM, "html_url": f"https://github.com/open-goat/pequalnp-proofs/pull/{NUM}",
                    "user": {"login": OWNER}, "body": f"Lease: {LEASE}", "changed_files": 1,
                    "base": {"ref": "main", "repo": {"full_name": "open-goat/pequalnp-proofs"}, "sha": pin},
                    "head": {"ref": branch, "repo": {"full_name": f"{OWNER}/pequalnp-proofs"}, "sha": fixture["head"]},
                    "state": "open", "merged": False,
                })
            assert path == f"{UPSTREAM}/pulls/{NUM}/files" and query == {"per_page": ["2"]}
            blob = fixture["blob"] if reveal["right_blob"] else "1" * 40
            return self.reply([{"filename": ASSIGNED, "status": "added", "sha": blob}])

        def reply(self, data, status=200):
            self.respond(status, json.dumps(data).encode(), "application/json")

        def respond(self, status, body, kind):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def drop(self):
            self.close_connection = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.connection.close()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(leaf, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = root / "publisher.json"
    config.write_text(json.dumps({"owner": OWNER, "key_file": str(token), "source": str(src),
                                  "guard": str(guard), "loopback": f"https://localhost:{server.server_port}",
                                  "ca_file": str(cert)}))
    config.chmod(0o600)
    runner_env = env | {"FIX_DB": str(db), "FIX_CONFIG": str(config), "FIX_OWNER": OWNER,
                        "FIX_LEASE": LEASE, "FIX_GAP": GAP, "FIX_PATH": str(frozen),
                        "FIX_EVENTS": str(events), "ERL_CRASH_DUMP": str(root / "erl-crash.dump"),
                        "FIX_ASSIGNMENT": json.dumps(ASSIGNMENT | {"not-guard-input": "redact me"})}

    def run(action="poll", sha=digest, exact_pin=pin):
        observed = call(["erl", "+S", "2:2", "+SDio", "1", "+SDcpu", "1", "-noshell",
                         "-public_key", "cacerts_path", f'"{cert}"',
                         "-pa", *paths, "-eval", RUNNER],
                        runner_env | {"FIX_ACTION": action, "FIX_DIGEST": sha, "FIX_PIN": exact_pin},
                        timeout=90).decode().strip()
        assert not errors, errors
        return observed

    def expect(text, *args, **kwargs):
        observed = run(*args, **kwargs)
        assert text in observed, observed

    try:
        expect("READY", "preflight")
        expect("pinned proof repository", "preflight", exact_pin="3" * 40)
        expect("checked SHA-256", sha="0" * 64)
        assert recorded() == [] and row() is None and not counts
        reject.touch()
        expect("imports guard")
        assert recorded() == ["gap", "imports"] and row() is None and not counts
        reject.unlink()

        expect("fork write is unresolved")
        assert row()[0] == "push" and counts == {"push": 1}
        snapshot = recorded()
        expect("fork write is unresolved")
        assert row()[0] == "push" and counts == {"push": 1} and recorded() == snapshot
        reveal["fork"] = True
        assert run("reconcile") == "NONE"
        assert row()[0] == "fork" and counts == {"push": 1} and recorded() == snapshot

        reveal["drift_after_final_beat"] = True
        expect("fork write is unresolved")
        assert row()[0] == "fork" and counts == {"push": 1} and recorded()[-1:] == ["final-beat"]
        reveal["drift_after_final_beat"] = False

        expect("PR write is unresolved")
        assert row()[0] == "pull" and counts == {"push": 1, "pr": 1}
        snapshot = recorded()
        expect("PR write is unresolved")
        assert row()[0] == "pull" and counts == {"push": 1, "pr": 1} and recorded() == snapshot
        reveal["pr"] = True
        expect("PR write is unresolved", "reconcile")  # correct PR, wrong file blob
        assert row()[0] == "pull" and recorded() == snapshot
        reveal["right_blob"] = True
        assert run("reconcile") == f"CONFIRMED {NUM}"
        assert row() == ("confirmed", fixture["head"], fixture["blob"], NUM)
        assert run() == f"CONFIRMED {NUM}"
        assert counts == {"push": 1, "pr": 1} and recorded() == snapshot
        print("PASS: guard refusal and post-beat head drift blocked writes; one real Git push and "
              "one fixture PR; both acknowledgements lost, exact readback without replay; wrong blob refused")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--beam-root", type=Path, default=ROOT / "build/dev/erlang")
    args = parser.parse_args()
    paths = sorted(path.resolve() for path in args.beam_root.rglob("ebin") if path.is_dir())
    if not any((path / "proof_runtime@intake_publish.beam").exists() for path in paths):
        parser.error("compile the publisher first or specify --beam-root pointing to the compiled shipment")
    os.umask(0o077)
    scratch = ROOT / ".workdir"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch, prefix="publication-fixture-") as fixture:
        rehearse(Path(fixture), paths)


if __name__ == "__main__":
    main()
