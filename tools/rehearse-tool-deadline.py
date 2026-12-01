#!/usr/bin/env python3
"""Exercise the production tool deadline on a private, manual synthetic grant."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

RUNTIME = Path(__file__).resolve().parents[1] / 'proof-runtime'
SCOPE = 'deadline_fixture'
PIN = 'a' * 40
REPLY = re.compile(r'Exit (\d+) after (\d+) ms:\n(.*)', re.DOTALL)
DIAGNOSTIC = 'native_tool_diagnostic_v1'


def rehearse(top, bwrap):
    source = top / 'proof'
    source.mkdir()
    sysroot = top / 'sysroot'
    (sysroot / 'lib/lean').mkdir(parents=True)
    (sysroot / 'bin').mkdir()
    for name in ('lean', 'lake'):
        shutil.copy2(shutil.which('true'), sysroot / 'bin' / name)
    profile = top / 'manual.json'
    profile.write_text(json.dumps({
        'pin': PIN, 'source': str(source), 'lean': str(sysroot / 'bin/lean'),
        'lean_path': [], 'tools': [], 'checker': str(top / 'unused-checker'),
    }))
    # Do not inherit service credentials or an override for the built driver.
    env = {'PATH': os.environ['PATH'], 'HOME': str(top), 'TMPDIR': str(top),
           'USER': os.environ.get('USER', ''), 'PNP_BWRAP': str(bwrap)}
    state = top / 'state'
    log = top / 'daemon.log'
    request = top / 'request.json'

    def rpc(command, **fields):
        request.write_text(json.dumps({'command': command, **fields}))
        result = subprocess.run([RUNTIME, 'rpc', state, request], env=env,
                                text=True, capture_output=True, timeout=10)
        assert result.returncode == 0, (command, result.stdout, result.stderr)
        return json.loads(result.stdout)['data']

    with log.open('w') as diagnostics:
        daemon = subprocess.Popen([RUNTIME, 'serve', state, profile], env=env,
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
            agent = rpc('start', grant=SCOPE, prompt='Synthetic deadline rehearsal.', proof_pin=PIN,
                        module='DeadlineFixture', statement='True', file='DeadlineFixture.lean')
            uri = (state / 'runtime.sqlite3').as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True)) as db:
                exercise(db, rpc, agent, daemon, log)
        finally:
            if daemon.poll() is None:
                os.killpg(daemon.pid, signal.SIGTERM)
                try:
                    daemon.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    os.killpg(daemon.pid, signal.SIGKILL)
                    daemon.wait(timeout=8)


def exercise(db, rpc, agent, daemon, log):
    attempt_cursor = 0
    message_cursor, = db.execute('SELECT coalesce(max(id),0) FROM inbox').fetchone()

    def shell(label, script, wait, status, duration, diagnostic=None):
        nonlocal attempt_cursor, message_cursor
        started = time.monotonic()
        rpc('act', target=agent, step={'action': 'shell', 'arg': script})
        attempts = []
        while daemon.poll() is None and time.monotonic() - started < wait:
            # Read replies, attempt phase and events from one committed snapshot.
            with db:
                db.execute('BEGIN')
                attempts = db.execute(
                    'SELECT id,lane,phase,ended FROM attempts WHERE agent=? AND id>? ORDER BY id',
                    (agent, attempt_cursor),
                ).fetchall()
                if attempts and attempts[0][2] != 'running':
                    attempt, lane, phase, ended = attempts[0]
                    assert len(attempts) == 1 and (lane, phase) == ('cheap', 'finished'), attempts
                    replies = db.execute(
                        'SELECT id,sender,body FROM inbox WHERE recipient=? AND id>? ORDER BY id',
                        (agent, message_cursor),
                    ).fetchall()
                    assert len(replies) == 1, (label, replies)
                    message, sender, reply = replies[0]
                    match = REPLY.fullmatch(reply)
                    assert sender == 0 and match, (label, replies)
                    code, reported_ms, body = match.groups()
                    reported_ms = int(reported_ms)
                    wall_ms = int((time.monotonic() - started) * 1000)
                    assert int(code) == status and duration[0] <= reported_ms < duration[1], reply
                    assert reported_ms <= wall_ms + 1, (label, reported_ms, wall_ms)
                    finished = db.execute(
                        "SELECT scope,agent,at,detail,run_ms FROM events WHERE attempt=? AND kind='finished'",
                        (attempt,),
                    ).fetchall()
                    assert len(finished) == 1, (label, finished)
                    scope, actor, at, detail, run_ms = finished[0]
                    assert (scope, actor, detail) == (SCOPE, agent, 'tool reply'), finished
                    assert diagnostic is None or at == ended, finished
                    assert reported_ms <= run_ms <= wall_ms + 1, (reply, finished)
                    events = db.execute(
                        'SELECT scope,agent,at,kind,detail,attempt FROM events WHERE attempt=? AND kind=?',
                        (attempt, DIAGNOSTIC),
                    ).fetchall()
                    expected = [(SCOPE, agent, ended, DIAGNOSTIC, diagnostic, attempt)] if diagnostic else []
                    assert events == expected, (label, events)
                    assert db.execute(
                        'SELECT s.phase,a.phase,a.lane,a.turns FROM scopes s '
                        'JOIN agents a ON a.scope=s.id WHERE s.id=? AND a.id=?', (SCOPE, agent),
                    ).fetchall() == [('open', 'ready', 'model', 0)], label
                    attempt_cursor, message_cursor = attempt, message
                    print(f'{label}: exit {code} after {reported_ms} ms; attempt {attempt} {phase}', flush=True)
                    return attempt, body
            time.sleep(.1)
        raise AssertionError((label, attempts, log.read_text()))

    _, body = shell('12s cheap tool', 'sleep 12; printf twelve-seconds', 25, 0, (12_000, 25_000))
    assert body == 'twelve-seconds', body
    deadline, body = shell('real 120s deadline', 'printf visible-partial; sleep 123; printf forbidden',
                           135, 124, (120_000, 123_000), 'deadline')
    detail, marker, partial = body.partition('Partial output:\n')
    assert 'Sandbox tool deadline reached' in detail and 'this does not end the scope' in detail, body
    assert marker and partial == 'visible-partial' and 'forbidden' not in body, body
    _, body = shell('next tool in same scope', 'printf next-tool-ok', 10, 0, (0, 10_000))
    assert body == 'next-tool-ok', body
    _, body = shell('ordinary exit 124', 'printf ordinary-exit; exit 124', 10, 124, (0, 10_000))
    assert body == 'ordinary-exit', body
    events = db.execute('SELECT scope,agent,kind,detail,attempt FROM events WHERE kind=?',
                        (DIAGNOSTIC,)).fetchall()
    assert events == [(SCOPE, agent, DIAGNOSTIC, 'deadline', deadline)], events
    print(f'PASS: open scope; exactly one durable {DIAGNOSTIC}=deadline for attempt {deadline}')


if __name__ == '__main__':
    if sys.argv[1:] or not __debug__ or socket.if_nameindex() != [(1, 'lo')]:
        raise SystemExit('usage (loopback-only network namespace): python3 -B tools/rehearse-tool-deadline.py')
    bwrap_path = os.environ.get('PNP_BWRAP') or shutil.which('bwrap')
    if not bwrap_path or not Path(bwrap_path).is_absolute() or not os.access(bwrap_path, os.X_OK):
        raise SystemExit('install Bubblewrap or set PNP_BWRAP to its trusted absolute executable')
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='tool-deadline-', dir='/tmp') as directory:
        rehearse(Path(directory), Path(bwrap_path))
