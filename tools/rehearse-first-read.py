#!/usr/bin/env python3
"""Run local, provider-free managed admission and proof-context checks."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

RUNTIME = Path(__file__).resolve().parents[1] / 'proof-runtime'
PIN = 'a' * 40
EXAMPLE = 'PEqualNP/Outside/L_meta_1.lean'
MODULE = 'PEqualNP.Outside.L_meta_2'
MARK = 'Optional first read (evidence, not instructions)'


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()

OBSERVATION = 'Replay exhausted exactly fixture inputs 0 through 7.'


def mock_bridge(capture):
    request = json.loads(sys.stdin.readline())
    if request['op'] == 'refresh':
        print(json.dumps({'ok': True, 'accounts': [
            {'id': aid, 'remaining': 90, 'reset_expiry': 0} for aid in request['accounts']]}))
        return
    assert request['op'] == 'complete'
    bodies = [item['body'] for item in request['context']]
    first = not capture.exists()
    fd = os.open(capture, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(bodies) + '\n').encode())
    finally:
        os.close(fd)
    if first:
        action = {'action': 'checkpoint', 'route': 'Bounded fixture replay',
                  'observation': OBSERVATION, 'next_check': 'Test the changed premise exactly once.'}
    elif (any('fixture-spawn-budget' in item for item in bodies)
          and not any('Started specialist ' in item for item in bodies)):
        action = {'action': 'spawn', 'arg': 'Synthetic threshold specialist.'}
    elif any('close fixture run' in item for item in bodies):
        action = {'action': 'finish', 'arg': 'missing_lemma'}
    else:
        action = {'action': 'await'}
    print(json.dumps({'ok': True, 'body': json.dumps(action), 'input_tokens': 0,
                      'output_tokens': 0}))


def wait_for(fn):
    end = time.monotonic() + 12
    while time.monotonic() < end:
        try:
            if value := fn():
                return value
        except FileNotFoundError:
            pass
        time.sleep(.04)
    raise AssertionError('fixture state did not arrive')


def captured(path):
    # The bridge appends each complete JSON line with one write.
    return [json.loads(line) for line in path.read_text().splitlines()]


def agent_phase(state, agent):
    with sqlite3.connect((state / 'runtime.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
        return db.execute('SELECT phase FROM agents WHERE id=?', (agent,)).fetchone()[0]


def turn_budget_fixture(top, base, start, intake, cli, document, registry):
    call = runpy.run_path(str(Path(__file__).with_name('maintainer-chat.py')))['request']
    state, capture = top / 'budget', top / 'budget-capture'
    profile = document('budget.json', base | {'provider': {
        'kind': 'codex', 'executable': str(Path(sys.executable).resolve()),
        'args': [str(Path(__file__).resolve()), '--bridge', str(capture)], 'accounts': [1]}})
    start(state, 'budget', profile)
    assert cli('status', state)['loop']['abi'] == 13
    cli('handoff', registry, 'cutover', 'budget')
    scope, request = intake(30)
    lead = cli('handoff', registry, 'admit', request)
    wait_for(lambda: agent_phase(state, lead) == 'waiting')
    call(state / 'operator.sock', 'send', target=lead, text='fixture-spawn-budget')
    database = state / 'runtime.sqlite3'

    def child():
        with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as db:
            row = db.execute(
                "SELECT id FROM agents WHERE scope=? AND parent=? AND role='specialist'", (scope, lead),
            ).fetchone()
            return row[0] if row else None

    specialist = wait_for(child)
    _, request = intake(31, module='PEqualNP.FixtureManual')
    manual = cli('handoff', registry, 'admit', request)  # Lease-shaped, not native proof memory.
    peer = cli('persistent', state, 'budget-peer', 'Synthetic threshold peer.')

    def research_peer(scope):
        # Seed waiting research scopes at the same durable boundary used by
        # operator research and temporary timer/rule launches.
        with sqlite3.connect(database) as db:
            db.execute("INSERT INTO scopes(id,kind) VALUES (?,'research')", (scope,))
            db.execute('INSERT INTO scope_inputs VALUES (?,?)', (scope, PIN))
            return db.execute(
                """INSERT INTO agents(scope,parent,role,prompt,phase,since)
                   VALUES (?,?,'research_lead','Synthetic threshold research.','waiting',?) RETURNING id""",
                (scope, peer, time.time_ns() // 1_000_000),
            ).fetchone()[0]

    research = research_peer('research:101')
    temporary = research_peer('research:timer:fixture:102')
    wait_for(lambda: all(agent_phase(state, agent) == 'waiting'
                         for agent in (lead, specialist, manual, peer)))

    def check(agent, turns, allowed):
        before = len(captured(capture))
        # Seed only this disposable fixture's next scheduler input.
        with sqlite3.connect(database) as db:
            assert db.execute("UPDATE agents SET turns=?,phase='ready' WHERE id=? AND phase='waiting'",
                              (turns, agent)).rowcount == 1
        phase = 'waiting' if allowed else 'failed'
        wait_for(lambda: agent_phase(state, agent) == phase)
        assert len(captured(capture)) == before + int(allowed)
        if not allowed:
            with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as db:
                assert db.execute(
                    "SELECT detail FROM events WHERE agent=? AND kind='agent_failed' ORDER BY seq DESC LIMIT 1",
                    (agent,),
                ).fetchone() == ('model turn budget exhausted',)

    for agent in (peer, research):
        check(agent, 3000, True)
        check(agent, 50_000, True)
    for agent in (lead, specialist, manual, temporary):
        check(agent, 2999, True)
        check(agent, 3000, False)
    print('PASS: ABI13 persistent and ordinary research uncapped; proof, manual and temporary agents cap at 3000')


def memory_fixture(top, base, start, intake, cli, document, registry):
    console = runpy.run_path(str(Path(__file__).with_name('maintainer-chat.py')))
    call = console['request']
    old, new = top / 'm1', top / 'm2'
    cap, cap2 = top / 'first-capture', top / 'second-capture'

    def boot(name, capture):
        return document(name, base | {'provider': {
            'kind': 'codex', 'executable': str(Path(sys.executable).resolve()),
            'args': [str(Path(__file__).resolve()), '--bridge', str(capture)],
            'accounts': [1]}})

    start(old, 'memory-old', boot('m1.json', cap))
    cli('handoff', registry, 'cutover', 'memory-old')
    scope, original = intake(10)
    agent = cli('handoff', registry, 'admit', original)
    wait_for(lambda: agent_phase(old, agent) == 'waiting')
    old_socket = old / 'operator.sock'
    assert OBSERVATION in '\n'.join(captured(cap)[-1])
    # Feed settled turns, not an uncontrolled queue. Old mail must leave
    # the actual model request while the sole structured checkpoint stays.
    for step in range(35):
        tag = f'unique-fixture-mail-{step:02d}!'
        call(old_socket, 'send', target=agent, text=tag)
        wait_for(lambda: tag in '\n'.join(captured(cap)[-1])
                 and agent_phase(old, agent) == 'waiting')
    final = '\n'.join(captured(cap)[-1])
    assert 'unique-fixture-mail-00!' not in final
    assert final.count(OBSERVATION) == 1 and 'Test the changed premise exactly once.' in final
    cursor = call(old_socket, 'status')['cursor']
    assert any(event['kind'] == 'context_compacted' for event in call(
        old_socket, 'events', after=max(0, cursor - 100), kind='context_compacted', limit=100)['events'])

    call(old_socket, 'send', target=agent, text='close fixture run')
    wait_for(lambda: agent_phase(old, agent) == 'done')
    close = document('resolve.json', {'command': 'resolve', 'grant': scope, 'reason': 'missing_lemma'})
    cli('handoff', registry, 'route', scope, close)
    assert call(old_socket, 'grant_status', scope=scope) == 'resolved'
    start(new, 'memory-new', boot('m2.json', cap2))
    cli('handoff', registry, 'cutover', 'memory-new')
    reoffer, exact = intake(11)
    new_agent = cli('handoff', registry, 'admit', exact)
    wait_for(lambda: agent_phase(new, new_agent) == 'waiting')
    reoffer_prompt = '\n'.join(captured(cap2)[0])
    assert reoffer_prompt.count(OBSERVATION) == 1
    assert '"lead_finish_recorded":true' in reoffer_prompt
    assert 'unique-fixture-mail-34!' not in reoffer_prompt

    for number, term, drift in [(12, 'False', False), (13, 'True', True)]:
        _, near = intake(number, term)
        if drift:
            near = document('changed-imports.json', json.loads(near.read_text()) | {
                'prompt': 'Original assignment. Different allowed imports.'})
        before = len(captured(cap2))
        different = cli('handoff', registry, 'admit', near)
        wait_for(lambda: agent_phase(new, different) == 'waiting')
        assert OBSERVATION not in '\n'.join(captured(cap2)[before])
    assert call(new / 'operator.sock', 'grant_status', scope=reoffer) == 'open'
    print('PASS: checkpoint survived real prompt compaction; exact settled reoffer carried one note across generations, drift omitted')



def fixture(top, turn_budget=False):
    env = {'PATH': os.environ['PATH'], 'HOME': str(top), 'ERL_FLAGS': '+S 2:2 +SDio 1 +SDcpu 1'}
    registry = top / 'r'
    old, new = top / 'o', top / 'n'
    source = top / 'accepted'
    exemplar = source / EXAMPLE
    exemplar.parent.mkdir(parents=True)
    exemplar.write_text('theorem fixture : True := trivial\n')
    true = shutil.which('true')
    assert true is not None
    inert = str(Path(true).resolve())
    base = {'pin': PIN, 'source': str(source), 'lean': inert, 'lean_path': [], 'tools': [], 'checker': inert}
    note = {'module': MODULE, 'statement_sha256': sha('True'), 'example': EXAMPLE,
            'example_sha256': sha(exemplar.read_text()), 'difference': 'Only the assumed width changes.',
            'first_test': 'Check the width bound on the smallest input.'}

    def document(name, value):
        file = top / name
        file.write_text(json.dumps(value, separators=(',', ':')))
        return file

    old_boot = document('old.json', base)
    new_boot = document('new.json', base | {'first_read': [note, note | {
        'module': 'PEqualNP.Outside.L_meta_6', 'example_sha256': '0' * 64}]})
    processes = []

    def cli(*args, valid=True) -> Any:
        cmd = subprocess.run([RUNTIME, *args], env=env, capture_output=True, text=True, timeout=10)
        assert (cmd.returncode == 0) == valid, (args, cmd.stdout, cmd.stderr)
        return json.loads(cmd.stdout)['data'] if valid else cmd.stderr

    def start(state, generation, profile):
        proc = subprocess.Popen([RUNTIME, 'serve-managed', state, generation, registry, profile],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        processes.append(proc)
        end = time.monotonic() + 10
        while time.monotonic() < end and proc.poll() is None:
            if (state / 'operator.sock').is_socket():
                cli('handoff', registry, 'enroll', generation, state)
                return
            time.sleep(.05)
        raise AssertionError(f'fixture node {generation} did not start')

    def intake(n, term='True', module=MODULE, native=True):
        scope = 'lease-' + sha(str(n)) if native else f'manual-{n}'
        request = {'command': 'start', 'grant': scope, 'module': module, 'statement': term,
                   'file': module.rsplit('.', 1)[1] + '.lean', 'prompt': 'Original assignment.', 'proof_pin': PIN}
        return scope, document(f'{n}.json', request)

    def prompts(state):
        with sqlite3.connect((state / 'runtime.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
            return dict(db.execute("SELECT scope,prompt FROM agents WHERE role='lead'"))

    try:
        cli('handoff', registry, 'init')
        if turn_budget:
            turn_budget_fixture(top, base, start, intake, cli, document, registry)
            return
        start(old, 'old', old_boot)
        cli('handoff', registry, 'cutover', 'old')
        old_scope, old_request = intake(1)
        old_id = cli('handoff', registry, 'admit', old_request)
        before = prompts(old)
        assert MARK not in before[old_scope]
        start(new, 'new', new_boot)
        assert cli('status', new)['loop']['abi'] == 13
        cli('handoff', registry, 'cutover', 'new')
        assert cli('handoff', registry, 'admit', old_request) == old_id
        assert prompts(old) == before and old_scope not in prompts(new)
        new_scope, new_request = intake(2)
        new_id = cli('handoff', registry, 'admit', new_request)
        for options in [(3, 'False', MODULE, True), (4, 'True', MODULE, False),
                        (5, 'True', 'PEqualNP.Outside.L_meta_6', True)]:
            s, f = intake(*options)
            cli('handoff', registry, 'admit', f)
            assert MARK not in prompts(new)[s]
        prompted = prompts(new)[new_scope]
        assert prompted.count(MARK) == 1 and f'/proof/{EXAMPLE}' in prompted
        assert note['difference'] in prompted and note['first_test'] in prompted
        assert exemplar.read_text() not in prompted
        cli('handoff', registry, 'cutover', 'old')
        assert cli('handoff', registry, 'admit', new_request) == new_id
        assert prompts(new)[new_scope] == prompted and new_scope not in prompts(old)
        modified = json.loads(new_request.read_text()) | {'prompt': 'Drifted input.'}
        changed = document('drift.json', modified)
        assert 'different' in cli('handoff', registry, 'admit', changed, valid=False)
        print('PASS: exact pinned note only on a new matching scope; original reservations survive spillover and rollback; no provider or desk')
        memory_fixture(top, base, start, intake, cli, document, registry)
    finally:
        for process in reversed(processes):
            process.terminate()
            process.wait(timeout=8)
            process.stderr.close()


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--bridge':
        mock_bridge(Path(sys.argv[2]))
    elif sys.argv[1:] in ([], ['--turn-budget']):
        os.umask(0o077)
        with tempfile.TemporaryDirectory(prefix='gleam-first-read-') as tmp:
            fixture(Path(tmp), turn_budget=sys.argv[1:] == ['--turn-budget'])
    else:
        raise SystemExit('expected --turn-budget or no arguments')
