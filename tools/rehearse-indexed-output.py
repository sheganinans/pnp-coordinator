#!/usr/bin/env python3
"""Rehearse ABI16 result custody on a disposable, manual standalone dispatcher.

No host scratch-volume mount or live state is used. Real unprivileged
Bubblewrap still creates the command's isolated mount/network namespaces.
"""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SHIPMENT = ROOT / 'build/erlang-shipment'
DRIVER = ROOT / '.workdir/bin/proof-sandbox-driver'
PIN = 'a' * 40
SCOPE = 'lease-' + '1' * 64
OTHER_SCOPE = 'lease-' + '2' * 64
DENIED = "No completed tool output with that ID in this agent's open proof scope."
LINES = 1_000
FILL = 'x' * 80
BOOT = r'''
[State, Scratch, Source, Lean] = lists:map(fun unicode:characters_to_binary/1,
    init:get_plain_arguments()),
{ok, _} = application:ensure_all_started(proof_runtime),
Pin = binary:copy(<<"a">>, 40),
Sandbox = {config, Source, Lean, [], [], <<Source/binary, "/unused-checker">>},
Inputs = {inputs, Pin, Sandbox},
{ok, nil} = 'proof_runtime@proof_inputs':validate(Inputs),
Profile = 'proof_runtime@first_read':prepare(Inputs, []),
Config = {config, State, Pin, Sandbox, none, none, Profile},
{ok, Runtime} = 'proof_runtime@runtime':start(Config, none, {some, Scratch}),
'proof_runtime@os':listen(<<State/binary, "/operator.sock">>, fun(Raw) ->
    case 'proof_runtime@protocol':parse_request(Raw) of
        {ok, Request} -> 'proof_runtime@runtime':request(Runtime, Request);
        {error, Reason} -> 'proof_runtime@protocol':error(Reason)
    end
end).
'''


def output_line(n):
    return f'row-{n:04}:{FILL}\n'


def wait_for(daemon, log, label, observe):
    deadline = time.monotonic() + 15
    while daemon.poll() is None and time.monotonic() < deadline:
        value = observe()
        if value is not None:
            return value
        time.sleep(.05)
    raise AssertionError(f'{label}: status={daemon.poll()}\n{log.read_text(errors="replace")}')


def rpc(sock, command, **fields):
    raw = json.dumps({'command': command, **fields}).encode('utf-8')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(6)
        client.connect(str(sock))
        client.sendall(struct.pack('>I', len(raw)) + raw)
        with client.makefile('rb') as frames:
            header = frames.read(4)
            assert len(header) == 4, (command, header)
            size, = struct.unpack('>I', header)
            assert 0 < size <= 1024 * 1024, (command, size)
            response = frames.read(size)
            assert len(response) == size, (command, len(response), size)
    doc = json.loads(response)
    assert doc['ok'] is True, (command, doc)
    return doc['data']


@contextmanager
def serve(erl, env, state, scratch, source, lean, log):
    sock = state / 'operator.sock'
    # Only the prior process in this context can have bound this private path.
    if sock.is_socket():
        sock.unlink()
    with log.open('wb') as diagnostics:
        daemon = subprocess.Popen(
            [erl, '+S', '2:2', '+SDio', '1', '+SDcpu', '1', '-noshell',
             '-pa', *sorted(SHIPMENT.glob('*/ebin')), '-eval', BOOT, '-extra',
             state, scratch, source, lean],
            env=env, cwd=state.parent, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=diagnostics, stderr=diagnostics,
        )
        try:
            def ready():
                try:
                    return rpc(sock, 'loop_status')
                except (FileNotFoundError, ConnectionRefusedError):
                    return None

            boot = wait_for(daemon, log, 'operator socket did not become ready', ready)
            assert boot['abi'] == 16 and boot['paused'] is False, boot
            assert re.fullmatch(r'[0-9a-f]{64}', boot['boot_sha256']), boot
            assert boot['boot_sha256'] == boot['active_sha256'], boot
            uri = (state / 'runtime.sqlite3').as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True)) as db:
                def call(command, **fields):
                    return rpc(sock, command, **fields)

                def act(agent, step, lane='cheap'):
                    return run_action(db, call, daemon, log, agent, step, lane)

                yield db, call, act, boot
        finally:
            if daemon.poll() is None:
                os.killpg(daemon.pid, signal.SIGTERM)
                try:
                    daemon.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    os.killpg(daemon.pid, signal.SIGKILL)
                    daemon.wait(timeout=8)


def run_action(db, call, daemon, log, agent, step, lane):
    attempt_cursor, = db.execute('SELECT coalesce(max(id),0) FROM attempts').fetchone()
    inbox_cursor, = db.execute('SELECT coalesce(max(id),0) FROM inbox').fetchone()
    call('act', target=agent, step=step)

    def finished():
        with db:
            db.execute('BEGIN')
            rows = db.execute(
                'SELECT id,agent,lane,phase,started,ended FROM attempts WHERE id>?',
                (attempt_cursor,),
            ).fetchall()
            if not rows or rows[0][3] == 'running':
                return None
            assert len(rows) == 1, rows
            attempt, owner, actual_lane, phase, started, ended = rows[0]
            assert (owner, actual_lane, phase) == (agent, lane, 'finished'), rows
            assert ended is not None and ended >= started > 0, rows
            replies = db.execute(
                'SELECT sender,body FROM inbox WHERE recipient=? AND id>? ORDER BY id',
                (agent, inbox_cursor),
            ).fetchall()
            assert len(replies) == 1 and replies[0][0] == 0, replies
            body = replies[0][1]
            assert '\x1b' not in body and '\x9b' not in body, repr(body)
            if lane == 'cheap':
                events = db.execute(
                    "SELECT scope,agent,at,detail FROM events WHERE attempt=? AND kind='finished'",
                    (attempt,),
                ).fetchall()
                assert len(events) == 1, events
                scope, actor, at, detail = events[0]
                assert (scope, actor, detail) == (scope_of(db, agent), agent, 'tool reply'), events
                assert at >= ended, events
            return rows[0], body

    return wait_for(daemon, log, f'{step["action"]} on agent {agent}', finished)


def scope_of(db, agent):
    return db.execute('SELECT scope FROM agents WHERE id=?', (agent,)).fetchone()[0]


def assert_open(db, scope, agent, role, parent):
    rows = db.execute(
        'SELECT s.kind,s.phase,p.pin,a.scope,a.role,a.parent,a.phase,a.lane,a.turns '
        'FROM agents a JOIN scopes s ON s.id=a.scope JOIN scope_inputs p ON p.scope=s.id '
        'WHERE a.id=?', (agent,),
    ).fetchall()
    assert rows == [('grant', 'open', PIN, scope, role, parent, 'ready', 'model', 0)], (
        'completed manual agent must remain in its original open scope', rows,
    )


def exit_zero(reply):
    match = re.fullmatch(r'Exit 0 after [0-9]+ ms:\n(.*)', reply, re.DOTALL)
    assert match, reply
    return match[1]


def result_rows(db):
    return db.execute('SELECT id,attempt,scope,agent,pin,bytes,ready FROM tool_output_results').fetchall()


def sealed_file(path):
    info = path.lstat()
    assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o400, info
    assert info.st_uid == os.geteuid() and info.st_nlink == 1 and info.st_size > 0, info
    with path.open('rb') as data:
        return info.st_ino, info.st_size, hashlib.file_digest(data, 'sha256').hexdigest()


def rehearse(top, erl, bwrap, true):
    state, scratch, source, sysroot = (top / name for name in ('state', 'scratch', 'proof', 'sysroot'))
    for directory in (state, scratch, source, sysroot / 'lib/lean', sysroot / 'bin'):
        directory.mkdir(parents=True)
    lean = sysroot / 'bin/lean'
    for name in ('lean', 'lake'):
        shutil.copy2(true, sysroot / 'bin' / name)
    proof = source / 'Fixture.lean'
    proof.write_bytes(b'example : True := trivial\n')
    env = {
        'PATH': os.environ['PATH'], 'HOME': str(top), 'TMPDIR': str(top), 'TERM': 'dumb',
        'NO_COLOR': '1', 'USER': pwd.getpwuid(os.geteuid()).pw_name,
        'PNP_BWRAP': str(bwrap), 'PNP_SANDBOX_DRIVER': str(DRIVER),
    }
    start = (erl, env, state, scratch, source, lean)
    custody = scratch / '.tool-output-v1'
    fixtures = {proof: proof.read_bytes()}
    observed = LINES * len(output_line(1))
    assert observed > 64 * 1024

    with serve(*start, top / 'first.log') as (db, call, act, boot):
        def admit(scope, name):
            return call('start', grant=scope, prompt='Disposable indexed-output rehearsal.',
                        proof_pin=PIN, module=f'PEqualNP.Outside.{name}', statement='True',
                        file=f'{name}.lean')

        agent = admit(SCOPE, 'Fixture')
        other = admit(OTHER_SCOPE, 'OtherFixture')
        _, reply = act(agent, {'action': 'spawn', 'arg': 'Fixture sibling.'}, lane='control')
        child = re.fullmatch(r'Started specialist ([1-9][0-9]*)', reply)
        assert child, reply
        sibling = int(child[1])
        assert len({agent, other, sibling}) == 3
        actors = ((SCOPE, agent, 'lead', 0), (SCOPE, sibling, 'specialist', agent),
                  (OTHER_SCOPE, other, 'lead', 0))
        for scope, owner, role, parent in actors:
            assert_open(db, scope, owner, role, parent)
            candidate = scratch / 'agents' / str(owner) / 'Candidate.lean'
            candidate.parent.mkdir(parents=True)
            content = f'-- source scratch of fixture agent {owner}\n'.encode('ascii')
            candidate.write_bytes(content)
            fixtures[candidate] = content

        assert result_rows(db) == [] and not list(custody.iterdir())
        assert stat.S_IMODE(custody.stat().st_mode) == 0o700
        hidden = [custody, Path('/scratch/.tool-output-v1'), Path('/.tool-output-v1')]
        for owner in (sibling, other):
            hidden += [scratch / 'agents' / str(owner), Path(f'/scratch/../{owner}')]
        checks = '\n'.join(
            f'[[ ! -e {name} && ! -L {name} ]] || exit 22'
            for name in (shlex.quote(str(path)) for path in hidden)
        )
        own_candidate = scratch / 'agents' / str(agent) / 'Candidate.lean'
        candidate_text = shlex.quote(fixtures[own_candidate].decode().rstrip('\n'))
        script = f'''[[ $PWD == /scratch && -r /proof/Fixture.lean ]] || exit 20
[[ $(<Candidate.lean) == {candidate_text} ]] || exit 21
{checks}
for ((n=1; n<={LINES}; n++)); do printf 'row-%04d:%s\\n' "$n" '{FILL}'; done
'''
        attempt, reply = act(agent, {'action': 'shell', 'arg': script})
        preview = exit_zero(reply)
        assert len(reply.encode('utf-8')) < 50 * 1024, len(reply)
        summary = re.match(r'Tool output ID ([0-9a-f]{64}); observed (\d+) bytes, '
                           r'(\d+) lines; retained (\d+) bytes\.\n', preview)
        assert summary and tuple(map(int, summary.groups()[1:])) == (observed, LINES, observed), preview[:300]
        result_id = summary[1]
        assert output_line(1) in preview and output_line(LINES) in preview, preview
        assert 'Preview skipped original bytes' in preview and output_line(500) not in preview
        artifact = custody / f'{result_id}.capture'
        assert list(custody.iterdir()) == [artifact]
        sealed = sealed_file(artifact)
        charged = ((sealed[1] + 4095) // 4096 + 1) * 4096
        expected = [(result_id, attempt[0], SCOPE, agent, PIN, charged, 1)]
        assert observed <= charged <= 16_842_752 and result_rows(db) == expected, result_rows(db)

        step = {'action': 'tool_output', 'result_id': result_id, 'start_line': 500,
                'line_count': 2, 'tail': False, 'raw_width': False, 'byte_offset': 0}
        width = len(output_line(1))
        page = (f'Output: {LINES} original lines, {observed} original bytes.\n'
                f'Lines 500\u2013501, original bytes [{499 * width},{501 * width}):\n'
                f'{output_line(500)}{output_line(501)}Continue with start_line=502, tail=false.\n')
        assert exit_zero(act(agent, step)[1]) == page
        assert act(sibling, step)[1] == DENIED, 'same-scope sibling was not denied'
        assert act(other, step)[1] == DENIED, 'other-scope lead was not denied'
        assert result_rows(db) == expected
        assert all(file.read_bytes() == content for file, content in fixtures.items())

    with serve(*start, top / 'restart.log') as (db, _, act, restarted):
        assert restarted['started_at'] > boot['started_at'], (boot, restarted)
        assert restarted['active_sha256'] == boot['active_sha256']
        for scope, owner, role, parent in actors:
            assert_open(db, scope, owner, role, parent)
        assert result_rows(db) == expected
        assert db.execute('SELECT id,agent,lane,phase,started,ended FROM attempts WHERE id=?',
                          (attempt[0],)).fetchall() == [attempt]
        assert exit_zero(act(agent, step)[1]) == page
        assert act(sibling, step)[1] == DENIED
        assert act(other, step)[1] == DENIED
        assert result_rows(db) == expected and list(custody.iterdir()) == [artifact]
        assert sealed_file(artifact) == sealed
        assert all(file.read_bytes() == content for file, content in fixtures.items())

        # Fill the originating scope with actual capped output. A new
        # command still finishes at the quota, and a different scope can
        # reserve from the remaining generation budget.
        noisy = {'action': 'shell', 'arg': 'head -c 17825792 /dev/zero; printf "\\nquota-tail\\n"'}
        for _ in range(7):
            _, reply = act(agent, noisy)
            body = exit_zero(reply)
            assert re.match(r'Tool output ID [0-9a-f]{64}; observed 17825804 bytes, 2 lines; ', body)
            assert 'retained 16759808 bytes; raw output incomplete.' in body, body[:300]
        before = result_rows(db)
        assert len(before) == 8 and sum(row[5] for row in before) <= 128 * 1024 * 1024
        denied, reply = act(agent, noisy)
        assert 'storage limit reached; no raw result retained; observed 17825804 bytes, 2 lines; ' in exit_zero(reply)
        assert result_rows(db) == before and len(list(custody.iterdir())) == len(before), denied
        _, reply = act(other, {'action': 'shell', 'arg': 'printf independent-scope'})
        assert 'independent-scope' in exit_zero(reply)
        assert len(result_rows(db)) == len(before) + 1
        assert all(file.read_bytes() == content for file, content in fixtures.items())
        _, reply = act(other, {'action': 'search', 'arg': ': True := trivial'})
        hit = exit_zero(reply)
        assert '/proof/Fixture.lean:1:example : True := trivial' in hit, hit
        _, reply = act(other, {'action': 'search', 'arg': 'not a fixture literal'})
        assert re.match(r'Exit 1 after [0-9]+ ms:\n', reply), reply
        assert not list(db.execute(
            "SELECT 1 FROM events e JOIN attempts a ON a.id=e.attempt "
            "WHERE e.kind='native_tool_diagnostic_v1' AND a.agent=? "
            "AND a.id=(SELECT max(id) FROM attempts WHERE agent=?)", (other, other)))
        print('PASS: original literal search preserves exact hit and ordinary miss status.')
        print('PASS: scope storage exhausted; no-spool command finishes and another scope retains output.')

    print(f'PASS: ABI16 attempt {attempt[0]} retained {observed} bytes as {result_id}; '
          'same-agent paging survived restart, sibling and cross-scope access denied, source scratch unchanged.')


if __name__ == '__main__':
    if sys.argv[1:] or not __debug__ or sys.platform != 'linux' or os.geteuid() == 0:
        raise SystemExit('usage (unprivileged Linux): python3 -B tools/rehearse-indexed-output.py')
    erl, true = shutil.which('erl'), shutil.which('true')
    bwrap_name = os.environ.get('PNP_BWRAP') or shutil.which('bwrap')
    bwrap = Path(bwrap_name) if bwrap_name else None
    if not erl or not true:
        raise SystemExit('put OTP erl and coreutils true on PATH')
    if (bwrap is None or not bwrap.is_absolute() or not bwrap.is_file()
            or not os.access(bwrap, os.X_OK) or bwrap.stat().st_mode & (stat.S_ISUID | stat.S_ISGID)):
        raise SystemExit('set PNP_BWRAP to a trusted absolute non-setuid Bubblewrap executable')
    if (not os.access(DRIVER, os.X_OK)
            or not (SHIPMENT / 'proof_runtime/ebin/proof_runtime@runtime.beam').is_file()):
        raise SystemExit('build the ABI16 shipment and native driver first with bash proof-runtime build')
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='indexed-output-', dir='/tmp') as directory:
        rehearse(Path(directory).resolve(), Path(erl).absolute(), bwrap, true)
