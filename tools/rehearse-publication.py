#!/usr/bin/env python3
"""Exercise the real publisher against loopback TLS and Git's HTTP backend.

Run with Python, Git, OpenSSL and OTP on PATH after compiling the runtime.
The proof guards, desk authority and GitHub REST are fixtures, not kernel checks.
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
import shlex
import shutil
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
REPLACEMENT = b"theorem fixture_proof : True := True.intro\n"
CHECKER_RUN = 42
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
Repair = fun(Action) ->
    R = 'proof_runtime@intake_repair',
    P = 'proof_runtime@intake_publish',
    {ok, nil} = R:init(Db),
    Pr = binary_to_integer(Get("FIX_PR")),
    CheckerRun = binary_to_integer(Get("FIX_CHECKER_RUN")),
    OldHead = Get("FIX_OLD_HEAD"),
    OldBlob = Get("FIX_OLD_BLOB"),
    Source = Get("FIX_REPAIR_SOURCE"),
    Frozen = Get("FIX_REPAIR_FROZEN"),
    Digest = Get("FIX_REPAIR_DIGEST"),
    case Action of
        <<"repair-request">> ->
            case R:request(Db, Conf, Pr, CheckerRun, OldHead, OldBlob, Source, Digest) of
                {ok, Id} -> {queued, Id};
                Error -> Error
            end;
        <<"repair-check">> ->
            {ok, {some, {intent, Id, Pr, CheckerRun, OldHead, OldBlob, _, Lease, Source, Digest}}} =
                R:begin_check(Db),
            R:mark_checked(Db, Id, Frozen);
        <<"repair-send">> ->
            {ok, {some, {{intent, Id, Pr, CheckerRun, OldHead, OldBlob, Gap, Lease, Source, Digest}, Frozen}}} =
                R:checked(Db),
            {ok, Prior = {repair_binding, {candidate, Lease, Gap, Pin, _, _}, Pr, OldHead, OldBlob}} =
                R:binding(Db, Conf, Pr),
            Replacement = {candidate, Lease, Gap, Pin, Frozen, Digest},
            P:replace_repair(Conf, Prior, Replacement, Get("FIX_ASSIGNMENT"),
                fun(Head, Blob) -> R:reserve(Db, Id, Head, Blob) end,
                fun() ->
                    {ok, nil} = Record(<<"repair-authority">>),
                    case Get("FIX_AUTHORITY") of
                        <<"open">> -> {ok, nil};
                        <<"denied">> -> {error, <<"fixture authority denied repair">>}
                    end
                end);
        <<"repair-reserve-again">> ->
            {ok, {some, {pending, {intent, Id, Pr, CheckerRun, OldHead, OldBlob, _, Lease, Source, Digest},
                                       Head, Blob}}} = R:pending(Db),
            R:reserve(Db, Id, Head, Blob);
        <<"repair-readback">> ->
            {ok, Prior} = R:binding(Db, Conf, Pr),
            case R:pending(Db) of
                {ok, none} -> {ok, none};
                {ok, {some, Pending = {pending, {intent, _, Pr, CheckerRun, OldHead, OldBlob, _, Lease, Source, Digest},
                                                  Head, Blob}}} ->
                    {repair_binding, _, Pr, OldHead, OldBlob} = Prior,
                    case P:reconcile_repair(Conf, Prior, Head, Blob) of
                        {ok, true} -> R:confirm(Db, Pending);
                        {ok, false} -> {ok, none};
                        Error -> Error
                    end
            end;
        <<"repair-binding">> ->
            {ok, {repair_binding, {candidate, Lease, _, _, Frozen, Digest}, Pr, Head, Blob}} =
                R:binding(Db, Conf, Pr),
            {json, json:encode([Head, Blob])};
        <<"repair-status">> ->
            {ok, Status} = R:status(Db, Pr),
            {json, 'gleam@json':to_string(Status)}
    end
end,
Value = case Get("FIX_ACTION") of
    <<"poll">> ->
        Candidate = {candidate, Lease, Get("FIX_GAP"), Get("FIX_PIN"), Get("FIX_PATH"), Get("FIX_DIGEST")},
        'proof_runtime@intake_publish':poll(Db, Conf, Candidate,
            fun() -> Record(<<"final-beat">>) end, fun() -> Record(<<"write-gate">>) end,
            Get("FIX_ASSIGNMENT"));
    <<"preflight">> -> 'proof_runtime@intake_publish':preflight(Conf, Get("FIX_PIN"));
    <<"reconcile">> -> 'proof_runtime@intake_publish':reconcile(Db, Conf, Lease);
    <<"repair-", _/binary>> = Action -> Repair(Action)
end,
case Value of
    {error, Reason} -> io:format("ERROR ~ts~n", [Reason]);
    {json, Body} -> io:format("~ts~n", [Body]);
    {queued, Id} -> io:format("QUEUED ~B~n", [Id]);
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


def rehearse(root, paths, checkout_budget):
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
    repair_source = state / "repair-source"
    repaired = state / "candidates" / "2" / NAME
    for directory in (repair_source, repaired.parent):
        directory.mkdir(mode=0o700)
        candidate = directory / NAME
        candidate.write_bytes(REPLACEMENT)
        candidate.chmod(0o400)
    repair_digest = hashlib.sha256(REPLACEMENT).hexdigest()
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
assert Path(candidate).read_bytes() in ({PROOF!r}, {REPLACEMENT!r})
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
    reveal.update(stale_fork_head=None, wrong_diff=False)
    fixture = {"head": None, "blob": None, "pr_created": False, "repair_discovery": 0}
    original = None
    errors = []
    mutex = threading.Lock()

    def row():
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            return conn.execute(
                "SELECT phase,commit_sha,blob_sha,pr_number FROM intake_publication WHERE lease=?",
                (LEASE,),
            ).fetchone()

    def repair_row():
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            return conn.execute(
                "SELECT id,pr,checker_run,lease,gap,phase,old_head,old_blob,new_head,new_blob,digest,frozen "
                "FROM intake_repairs ORDER BY id DESC LIMIT 1"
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
                if original is None:
                    assert row()[0] == "push"
                    assert recorded()[-5:] == ["gap", "imports", "closure", "write-gate", "write-gate"]
                else:
                    assert row() == original
                    _, pr, run, lease, gap, phase, old_head, old_blob, commit, blob, sha, frozen_path = repair_row()
                    assert (pr, run, lease, gap, phase) == (NUM, CHECKER_RUN, LEASE, GAP, "push")
                    assert (old_head, old_blob) == original[1:3]
                    assert (sha, frozen_path) == (repair_digest, str(repaired))
                    assert recorded()[-5:] == ["gap", "imports", "closure", "repair-authority", "repair-authority"]
                    assert git("--git-dir", bare, "rev-parse", ref) == old_head
                    size = int(data[:4], 16)
                    # The real receive-pack command must compare against the old PR head.
                    assert data[4:size].split(b"\0", 1)[0] == f"{old_head} {commit} {ref}".encode()
                counts["push"] += 1
            else:
                assert url.path == SMART + "/info/refs" and url.query == "service=git-receive-pack"
                if original is not None:
                    fixture["repair_discovery"] += 1
            reply = call(["git", "http-backend"], backend, data)
            headers, body = reply.split(b"\r\n\r\n", 1)
            parsed = dict(line.decode().split(": ", 1) for line in headers.split(b"\r\n"))
            assert "Status" not in parsed
            if post:
                if original is None:
                    phase, commit, blob, _ = row()
                    assert phase == "push"
                else:
                    assert row() == original
                assert git("--git-dir", bare, "rev-parse", ref) == commit
                assert git("--git-dir", bare, "rev-list", "--parents", "-n", "1", commit) == f"{commit} {pin}"
                changed = git("--git-dir", bare, "diff-tree", "--raw", "--no-commit-id", "--no-abbrev", "-r", pin, commit)
                assert changed == f":000000 100644 {'0' * 40} {blob} A\t{ASSIGNED}"
                assert call(["git", "--git-dir", bare, "cat-file", "blob", blob], env) == (
                    PROOF if original is None else REPLACEMENT
                )
                fixture.update(head=commit, blob=blob)
                self.drop()  # receive-pack committed, but its acknowledgement is lost
            else:
                self.respond(200, body, parsed["Content-Type"])

        def api_request(self, path, query, post):
            if post:
                assert original is None, "repair must not create a PR"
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
            if path == UPSTREAM + "/contents/" + ASSIGNED:
                assert original is not None and query == {"ref": [pin]}
                return self.reply({}, 404)
            if path == FORK + "/git/ref/heads/" + branch:
                if reveal["fork"] and fixture["head"]:
                    head = reveal["stale_fork_head"] or fixture["head"]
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
            if reveal["wrong_diff"]:
                return self.reply([{"filename": "pinned-marker", "status": "added", "sha": blob}])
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
    if checkout_budget:
        # Fault injection only for checkout-index. The slow positive still
        # executes real Git under the real requested GNU timeout.
        timeout_bin = shlex.quote(shutil.which("timeout"))
        bash_bin = shutil.which("bash")
        assert bash_bin and "\n" not in bash_bin and " " not in bash_bin
        mode = root / "checkout-mode"
        wrapper = root / "timeout"
        wrapper.write_text(f"""#!{bash_bin}
set -eu
if [[ "${{@: -2}}" == "checkout-index -a" ]]; then
    [[ "$1 $2" == "--kill-after=2s 60s" ]] || exit 79
    case "$(cat {shlex.quote(str(mode))})" in
        slow) exec {timeout_bin} "$1" "$2" {shlex.quote(bash_bin)} -c 'sleep 19; exec "$@"' bash "${{@:3}}" ;;
        deadline) exec {timeout_bin} "$1" 0.1s sleep 2 ;;
        fail) echo private-stderr-sentinel >&2; exit 78 ;;
    esac
fi
exec {timeout_bin} "$@"
""")
        wrapper.chmod(0o700)
        runner_env["PATH"] = f"{root}:{runner_env['PATH']}"

    def run(action="poll", sha=digest, exact_pin=pin, **repair_env):
        observed = call(["erl", "+S", "2:2", "+SDio", "1", "+SDcpu", "1", "-noshell",
                         "-public_key", "cacerts_path", f'"{cert}"',
                         "-pa", *paths, "-eval", RUNNER],
                        runner_env | {"FIX_ACTION": action, "FIX_DIGEST": sha, "FIX_PIN": exact_pin}
                        | repair_env,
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
        if checkout_budget:
            mode.write_text("fail")
            assert run() == "ERROR pinned guard tree checkout-index -a: command failed (exit 78)"
            mode.write_text("deadline")
            assert run() == "ERROR pinned guard tree checkout-index -a: deadline exceeded"
            assert recorded() == [] and row() is None and not counts
            mode.write_text("slow")
            expect("fork write is unresolved")
            assert recorded() == ["gap", "imports", "closure", "write-gate", "write-gate"], recorded()
            assert row()[0] == "push" and counts == {"push": 1}
            print("PASS: >18s pinned full-tree checkout, exact guards and single push; "
                  "deadline and nonzero have distinct redacted no-effect results")
            return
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

        original = row()
        _, old_head, old_blob, _ = original
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE intake_leases(lease TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO intake_leases VALUES (?)", (LEASE,))
        repair_env = {"FIX_PR": str(NUM), "FIX_CHECKER_RUN": str(CHECKER_RUN),
                      "FIX_OLD_HEAD": old_head, "FIX_OLD_BLOB": old_blob,
                      "FIX_REPAIR_SOURCE": str(repair_source), "FIX_REPAIR_FROZEN": str(repaired),
                      "FIX_REPAIR_DIGEST": repair_digest, "FIX_AUTHORITY": "open"}

        def repair(action, **overrides):
            # Each operation opens the on-disk journal in a fresh Erlang process.
            return run("repair-" + action, **(repair_env | overrides))

        assert repair("request", FIX_OLD_HEAD="4" * 40).startswith("ERROR ")
        assert repair("request", FIX_OLD_BLOB="5" * 40).startswith("ERROR ")
        assert repair("request", FIX_REPAIR_DIGEST=digest).startswith("ERROR ")
        assert recorded() == snapshot and repair_row() is None and counts == {"push": 1, "pr": 1}
        request = repair("request")
        assert request.startswith("QUEUED "), request
        repair_id = int(request.split()[1])
        assert repair("check") == "READY"
        checked = repair_row()
        assert checked == (repair_id, NUM, CHECKER_RUN, LEASE, GAP, "checked", old_head, old_blob,
                           None, None, repair_digest, str(repaired))

        refusals = [
            ({"stale_fork_head": "6" * 40}, "open", "exact old repair head"),
            ({"wrong_diff": True}, "open", "exact ordinary PR head and file"),
            ({}, "denied", "fixture authority denied repair"),
        ]
        for overrides, authority, expected in refusals:
            prior_values = {key: reveal[key] for key in overrides}
            reveal.update(overrides)
            events_before = recorded()
            result = repair("send", FIX_AUTHORITY=authority)
            reveal.update(prior_values)
            assert result.startswith("ERROR ") and expected in result, result
            assert repair_row() == checked and counts == {"push": 1, "pr": 1}
            assert fixture["repair_discovery"] == 0
            assert recorded() == events_before + ["gap", "imports", "closure"] + (
                ["repair-authority"] if authority == "denied" else []
            )
            assert git("--git-dir", bare, "rev-parse", ref) == old_head

        result = repair("send")
        assert result.startswith("ERROR ") and "push acknowledgement" in result, result
        assert counts == {"push": 2, "pr": 1}
        discoveries = fixture["repair_discovery"]
        assert discoveries > 0
        new_head, new_blob = fixture["head"], fixture["blob"]
        assert new_head != old_head and new_blob != old_blob
        pending = checked[:5] + ("push", old_head, old_blob, new_head, new_blob) + checked[10:]
        assert repair_row() == pending
        after_send = recorded()
        assert after_send.count("final-beat") == snapshot.count("final-beat")
        assert repair("reserve-again").startswith("ERROR ")
        assert repair_row() == pending

        reveal["stale_fork_head"] = old_head
        assert repair("readback") == "NONE"
        reveal["stale_fork_head"] = None
        reveal["right_blob"] = False
        assert repair("readback").startswith("ERROR ")
        assert repair_row() == pending
        reveal["right_blob"] = True
        assert repair("readback") == "READY"
        assert repair("readback") == "NONE"
        assert json.loads(repair("binding")) == [new_head, new_blob]
        assert repair("request").startswith("ERROR ")  # the original head is no longer current
        assert json.loads(repair("status")) == [{
            "id": repair_id, "run": CHECKER_RUN, "phase": "confirmed", "prior_head": old_head,
            "head": new_head, "blob": new_blob, "digest": repair_digest, "failure": None,
        }]
        assert row() == original and repair_row() == pending[:5] + ("confirmed",) + pending[6:]
        assert counts == {"push": 2, "pr": 1} and recorded() == after_send
        assert fixture["repair_discovery"] == discoveries
        print("PASS: same open PR repaired by one real CAS push; dropped acknowledgement settled "
              "by exact readback after restart, without another reservation, push, PR, or final beat")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--beam-root", type=Path, default=ROOT / "build/dev/erlang")
    parser.add_argument("--checkout-budget", action="store_true")
    args = parser.parse_args()
    paths = sorted(path.resolve() for path in args.beam_root.rglob("ebin") if path.is_dir())
    if not any((path / "proof_runtime@intake_publish.beam").exists() for path in paths):
        parser.error("compile the publisher first or specify --beam-root pointing to the compiled shipment")
    os.umask(0o077)
    scratch = ROOT / ".workdir"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch, prefix="publication-fixture-") as fixture:
        rehearse(Path(fixture), paths, args.checkout_budget)


if __name__ == "__main__":
    main()
