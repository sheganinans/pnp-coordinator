#!/usr/bin/env python3
"""Exercise the shipped sandbox and scope fences on disposable synthetic grants."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import http.server
import json
import os
from pathlib import Path
import pwd
import re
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

RUNTIME = Path(__file__).resolve().parents[1] / 'proof-runtime'
DEADLINE_SCOPE = 'deadline_fixture'
PIN = 'a' * 40
REPLY = re.compile(r'Exit (\d+) after (\d+) ms:\n(.*)', re.DOTALL)
DIAGNOSTIC = 'native_tool_diagnostic_v1'
CANCEL_REASON = 'fixture scoped cancellation'
EXPIRY_REASON = 'ordinary lease expired locally'
LATE_SLEEP = 32


@contextmanager
def loopback_lease(top):
    """Mock only the desk's one exact readback; do not model a release."""
    ca, ca_key = top / 'ca.pem', top / 'ca.key'
    cert, key, csr = top / 'tls.pem', top / 'tls.key', top / 'tls.csr'
    extensions = top / 'tls.extensions'
    extensions.write_text('basicConstraints=critical,CA:FALSE\nsubjectAltName=IP:127.0.0.1\n')
    for args in (
        ['req', '-x509', '-newkey', 'ed25519', '-nodes', '-days', '1', '-subj', '/CN=Fixture CA',
         '-addext', 'basicConstraints=critical,CA:TRUE', '-out', ca, '-keyout', ca_key],
        ['req', '-new', '-newkey', 'ed25519', '-nodes', '-days', '1', '-subj', '/CN=127.0.0.1', '-out', csr, '-keyout', key],
        ['x509', '-req', '-in', csr, '-CA', ca, '-CAkey', ca_key, '-days', '1',
         '-extfile', extensions, '-out', cert],
    ):
        subprocess.run(['openssl', *args], check=True, capture_output=True, timeout=10)
    # Load the exact fixture CA as the OS does for the native HTTP client.
    calls = []
    observed = {}

    class Desk(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            calls.append(('GET', self.path))
            if not observed or self.path != f'/desk/lease?id={observed["lease"]}':
                self.send_error(404)
                return
            body = json.dumps(observed).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            calls.append(('POST', self.path))
            self.send_error(405)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with http.server.HTTPServer(('127.0.0.1', 0), Desk) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        listener = threading.Thread(target=server.serve_forever)
        listener.start()
        try:
            yield f'https://127.0.0.1:{server.server_port}', ca, observed, calls
        finally:
            server.shutdown()
            listener.join()


@dataclass(frozen=True)
class Attempt:
    scope: str
    agent: int
    id: int
    inbox_after: int
    started: float
    scratch: Path


def rehearse(top, bwrap, origin, ca, observed, calls):
    source = top / 'proof'
    source.mkdir()
    sysroot = top / 'sysroot'
    (sysroot / 'lib/lean').mkdir(parents=True)
    (sysroot / 'bin').mkdir()
    # The profile needs a sysroot shape, but none of these actions calls Lean or Lake.
    inert = shutil.which('true')
    assert inert, 'put coreutils true on PATH'
    for name in ('lean', 'lake'):
        shutil.copy2(inert, sysroot / 'bin' / name)
    profile = top / 'manual.json'
    profile.write_text(json.dumps({
        'pin': PIN, 'source': str(source), 'lean': str(sysroot / 'bin/lean'),
        'lean_path': [], 'tools': [], 'checker': str(top / 'unused-checker'),
    }))
    # Do not inherit service credentials, driver overrides or proxy settings.
    env = {'PATH': os.environ['PATH'], 'HOME': str(top), 'TMPDIR': str(top),
           'USER': pwd.getpwuid(os.geteuid()).pw_name, 'PNP_BWRAP': str(bwrap),
           'ERL_FLAGS': '+S 2:2 +SDio 1 +SDcpu 1',
           'PNP_FIXTURE_CA': str(ca),
           'ERL_AFLAGS': """-eval 'ok=public_key:cacerts_load(os:getenv("PNP_FIXTURE_CA"))'"""}
    state, router, ordinary = (top / name for name in ('state', 'registry', 'ordinary'))
    log = top / 'daemon.log'
    request = top / 'request.json'

    def cli(*args, succeeds=True):
        result = subprocess.run([RUNTIME, *args], env=env,
                                text=True, capture_output=True, timeout=10)
        assert (result.returncode == 0) == succeeds, (args, result.stdout, result.stderr)
        return json.loads(result.stdout)['data'] if succeeds else result.stderr

    def document(command, **fields):
        request.write_text(json.dumps({'command': command, **fields}))
        return request

    def rpc(command, succeeds=True, **fields):
        return cli('rpc', state, document(command, **fields), succeeds=succeeds)

    def admit(scope, name):
        return cli('handoff', router, 'admit',
                   document('start', grant=scope, prompt='Synthetic deadline rehearsal.', proof_pin=PIN,
                            module=f'PEqualNP.Outside.{name}', statement='True', file=f'{name}.lean'))

    def resolve(scope, reason):
        return cli('handoff', router, 'route', scope, document('resolve', grant=scope, reason=reason))

    cli('handoff', router, 'init')

    with log.open('w') as diagnostics:
        daemon = subprocess.Popen([RUNTIME, 'serve-managed', state, 'fixture', router, profile], env=env,
                                  start_new_session=True, stdin=subprocess.DEVNULL,
                                  stdout=diagnostics, stderr=diagnostics)
        try:
            end = time.monotonic() + 10
            while daemon.poll() is None and time.monotonic() < end:
                if (state / 'operator.sock').is_socket():
                    break
                time.sleep(.05)
            else:
                raise AssertionError(log.read_text())
            boot = rpc('loop_status')
            assert boot['abi'] == 16 and boot['paused'] is False, boot
            assert re.fullmatch(r'[0-9a-f]{64}', boot['boot_sha256']), boot
            assert boot['boot_sha256'] == boot['active_sha256'], boot
            cli('handoff', router, 'enroll', 'fixture', state)
            cli('handoff', router, 'cutover', 'fixture')
            cli('ordinary', ordinary, 'init', router, origin, 'tester')
            uri = (state / 'runtime.sqlite3').as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True)) as db:
                db.execute('PRAGMA busy_timeout=3000')
                exercise(top, db, rpc, cli, ordinary, admit, resolve, daemon, log, observed, calls)
        finally:
            if daemon.poll() is None:
                os.killpg(daemon.pid, signal.SIGTERM)
                try:
                    daemon.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    os.killpg(daemon.pid, signal.SIGKILL)
                    daemon.wait(timeout=8)


def exercise(top, db, rpc, cli, ordinary, admit, resolve, daemon, log, observed, calls):
    def wait_for(label, end, check):
        while daemon.poll() is None and time.monotonic() < end:
            value = check()
            if value is not None:
                return value
            time.sleep(.1)
        raise AssertionError((label, daemon.poll(), log.read_text()))

    def shell(scope, agent, script):
        attempt_after, = db.execute('SELECT coalesce(max(id),0) FROM attempts').fetchone()
        inbox_after, = db.execute('SELECT coalesce(max(id),0) FROM inbox').fetchone()
        started = time.monotonic()
        rpc('act', target=agent, step={'action': 'shell', 'arg': script})

        def claimed():
            return db.execute('SELECT id,lane FROM attempts WHERE agent=? AND id>?',
                              (agent, attempt_after)).fetchone()

        attempt, lane = wait_for(f'claim {scope}', started + 10, claimed)
        assert lane == 'cheap', (scope, attempt, lane)
        return Attempt(scope, agent, attempt, inbox_after, started, top / 'state' / 'scratch' / str(agent))

    def replies(run):
        return db.execute('SELECT sender,body FROM inbox WHERE recipient=? AND id>? ORDER BY id',
                          (run.agent, run.inbox_after)).fetchall()

    def phase(run):
        return db.execute('SELECT phase,ended FROM attempts WHERE id=?', (run.id,)).fetchone()

    def scope_state(run):
        return db.execute(
            'SELECT s.phase,a.phase,a.lane,a.turns FROM scopes s '
            'JOIN agents a ON a.scope=s.id WHERE s.id=? AND a.id=?', (run.scope, run.agent),
        ).fetchone()

    def complete(label, run, wait, status, duration, diagnostic=None):
        def finished():
            # Read replies, attempt phase and events from one committed snapshot.
            with db:
                db.execute('BEGIN')
                attempt_phase, ended = phase(run)
                if attempt_phase == 'running':
                    return None
                assert attempt_phase == 'finished', (label, attempt_phase)
                messages = replies(run)
                assert len(messages) == 1, (label, messages)
                sender, reply = messages[0]
                match = REPLY.fullmatch(reply)
                assert sender == 0 and match, (label, messages)
                code, reported_ms, body = match.groups()
                reported_ms = int(reported_ms)
                wall_ms = int((time.monotonic() - run.started) * 1000)
                assert int(code) == status and duration[0] <= reported_ms < duration[1], reply
                rows = db.execute(
                    "SELECT scope,agent,at,detail,run_ms FROM events WHERE attempt=? AND kind='finished'",
                    (run.id,),
                ).fetchall()
                assert len(rows) == 1, (label, rows)
                scope, actor, at, detail, run_ms = rows[0]
                assert (scope, actor, detail) == (run.scope, run.agent, 'tool reply'), rows
                assert reported_ms <= run_ms <= wall_ms + 1, (reply, rows)
                events = db.execute(
                    'SELECT at,scope,agent,detail FROM events WHERE attempt=? AND kind=?',
                    (run.id, DIAGNOSTIC),
                ).fetchall()
                expected = [(ended, run.scope, run.agent, diagnostic)] if diagnostic else []
                assert events == expected and (not diagnostic or at == ended), (label, rows, events)
                assert scope_state(run) == ('open', 'ready', 'model', 0), label
                print(f'{label}: exit {code} after {reported_ms} ms; attempt {run.id} finished', flush=True)
                return body

        return wait_for(label, run.started + wait, finished)

    def started_in_sandbox(run):
        wait_for(f'shell entered {run.scope}', run.started + 10,
                 lambda: True if (run.scratch / 'started').is_file() else None)
        assert phase(run) == ('running', None), run

    def fenced(run, reason):
        attempt_phase, ended = phase(run)
        assert attempt_phase == 'cancelled' and ended is not None, run
        scope, agent_phase, _, turns = scope_state(run)
        assert (scope, agent_phase, turns) == ('resolved', 'cancelled', 0), run
        assert not replies(run), run
        assert db.execute(
            "SELECT detail FROM events WHERE scope=? AND kind='grant_resolved'", (run.scope,),
        ).fetchall() == [(reason,)], run
        assert not db.execute(
            "SELECT kind,detail FROM events WHERE attempt=? AND kind IN ('finished',?)",
            (run.id, DIAGNOSTIC),
        ).fetchall(), run
        assert not (run.scratch / 'late').exists(), run

    def worker_exited(run, fence_started):
        row, = wait_for(f'worker exit {run.scope}', fence_started + 5, lambda: db.execute(
            "SELECT detail FROM events WHERE scope=? AND agent=? AND kind='attempt_worker_exited'",
            (run.scope, run.agent),
        ).fetchone())
        elapsed = re.fullmatch(r'(\d+) ms after cancel', row)
        assert elapsed and int(elapsed[1]) < 5_000, row

    lead = admit(DEADLINE_SCOPE, 'DeadlineFixture')
    healthy_scope, cancel_scope = 'healthy_fixture', 'cancel_fixture'
    healthy_lead = admit(healthy_scope, 'HealthyFixture')
    cancel_lead = admit(cancel_scope, 'CancelFixture')
    deadline = shell(DEADLINE_SCOPE, lead,
                     'printf before-deadline > proof-progress; printf visible-partial; sleep 315; printf forbidden')
    healthy = shell(healthy_scope, healthy_lead, 'printf started > started; sleep 125; printf healthy')
    late_script = f'printf started > started; sleep {LATE_SLEEP}; printf forbidden > late; printf forbidden'
    cancel = shell(cancel_scope, cancel_lead, late_script)
    started_in_sandbox(healthy)
    started_in_sandbox(cancel)
    cancel_at = time.monotonic()
    resolve(cancel.scope, CANCEL_REASON)
    worker_exited(cancel, cancel_at)
    fenced(cancel, CANCEL_REASON)

    lease = '00000000-0000-0000-0000-000000000017'
    gap = 'L-meta-17'
    expiry_scope = 'lease-' + hashlib.sha256(lease.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=18)
    expires_at = expires.isoformat(timespec='milliseconds')
    issued_at = (now - timedelta(seconds=1)).isoformat(timespec='milliseconds')
    terms = dict(issued_at=issued_at, kind='prove', level='solid', points=10, reductions_open=False)
    observed.update(lease=lease, gap=gap, handle='tester', live=True, terms=terms,
                    issued_at=issued_at, expires_at=expires_at)
    receipt = top / 'lease.json'
    receipt.write_text(json.dumps({
        'gap': dict(id=gap, file='lean/PEqualNP/Outside/L_meta_17.lean',
                    module='PEqualNP.Outside.L_meta_17', statement='True', imports=[]),
        'lease': dict(id=lease, expires_at=expires_at, terms=terms),
    }))
    try:
        adopted = cli('ordinary', ordinary, 'adopt', receipt, PIN)
    except AssertionError as exc:
        raise AssertionError(f'{exc}; loopback calls: {calls!r}') from exc
    assert adopted['scope'] == expiry_scope, adopted
    held = cli('ordinary', ordinary, 'status')
    assert held['current']['expires_at'] == round(datetime.fromisoformat(expires_at).timestamp() * 1000), held
    expiry = shell(expiry_scope, adopted['lead'], late_script)
    started_in_sandbox(expiry)
    refusal = cli('ordinary', ordinary, 'halt', expiry.scope, 'expiry', succeeds=False)
    assert 'confirmed STOP or elapsed expiry' in refusal, refusal
    wait_for('elapsed fixture lease', time.monotonic() + 22,
             lambda: True if datetime.now(timezone.utc) >= expires else None)
    assert phase(expiry) == ('running', None), expiry
    expiry_at = time.monotonic()
    assert cli('ordinary', ordinary, 'halt', expiry.scope, 'expiry') == {
        'scope': expiry.scope, 'outcome': 'work_halted',
    }
    worker_exited(expiry, expiry_at)
    fenced(expiry, EXPIRY_REASON)
    assert cli('ordinary', ordinary, 'status') == held, 'local expiry changed the held lease'
    assert calls == [('GET', f'/desk/lease?id={lease}')], calls
    assert phase(deadline) == phase(healthy) == ('running', None), (deadline, healthy)
    print('scoped resolve and elapsed ordinary expiry halted running workers; unrelated tools still running',
          flush=True)

    # This finishes after both stopped shells would have written their late markers.
    assert complete('healthy tool beyond the old cap', healthy, 145, 0, (125_000, 140_000)) == 'healthy'
    assert time.monotonic() >= max(cancel.started, expiry.started) + LATE_SLEEP + 1
    for run, reason in ((cancel, CANCEL_REASON), (expiry, EXPIRY_REASON)):
        refusal = rpc('act', target=run.agent, step={'action': 'shell', 'arg': 'printf rejected'},
                      succeeds=False)
        assert 'agent is not ready for an operator turn' in refusal, refusal
        fenced(run, reason)
        assert db.execute('SELECT id FROM attempts WHERE agent=? ORDER BY id',
                          (run.agent,)).fetchall() == [(run.id,)], run

    body = complete('real 300s deadline', deadline, 312, 124, (300_000, 306_000), 'deadline')
    detail, marker, partial = body.partition('Partial output:\n')
    assert 'Sandbox tool deadline reached' in detail and 'this does not end the scope' in detail, body
    assert marker and partial == 'visible-partial' and 'forbidden' not in body, body
    next_tool = shell(DEADLINE_SCOPE, lead, 'cat proof-progress; printf :next-tool-ok')
    assert complete('next tool in same scope', next_tool, 10, 0, (0, 10_000)) == 'before-deadline:next-tool-ok'
    plain_124 = shell(DEADLINE_SCOPE, lead, 'printf ordinary-exit; exit 124')
    assert complete('ordinary exit 124', plain_124, 10, 124, (0, 10_000)) == 'ordinary-exit'
    events = db.execute('SELECT scope,agent,kind,detail,attempt FROM events WHERE kind=?',
                        (DIAGNOSTIC,)).fetchall()
    assert events == [(DEADLINE_SCOPE, lead, DIAGNOSTIC, 'deadline', deadline.id)], events
    for run, reason in ((cancel, CANCEL_REASON), (expiry, EXPIRY_REASON)):
        fenced(run, reason)
    assert calls == [('GET', f'/desk/lease?id={lease}')], calls
    print(f'PASS: open deadline scope; exactly one durable {DIAGNOSTIC}=deadline for attempt {deadline.id}; '
          'no late reply or scratch marker from either fenced scope')


if __name__ == '__main__':
    if sys.argv[1:] or not __debug__ or os.geteuid() == 0 or socket.if_nameindex() != [(1, 'lo')]:
        raise SystemExit('usage (non-root, loopback-only network namespace): '
                         'python3 -B tools/rehearse-tool-deadline.py')
    bwrap_path = os.environ.get('PNP_BWRAP') or shutil.which('bwrap')
    bwrap = Path(bwrap_path) if bwrap_path else None
    if (bwrap is None or not bwrap.is_absolute() or not bwrap.is_file()
            or not os.access(bwrap, os.X_OK) or bwrap.stat().st_mode & 0o6000):
        raise SystemExit('set PNP_BWRAP to a trusted absolute non-setuid Bubblewrap executable')
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='tool-deadline-', dir='/tmp') as directory:
        top = Path(directory).resolve()
        with loopback_lease(top) as fixture:
            rehearse(top, bwrap, *fixture)
