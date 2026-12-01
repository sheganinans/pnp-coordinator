#!/usr/bin/env python3
"""Rehearse managed first-read and model context inside a loopback-only sandbox."""
import base64
from contextlib import contextmanager
import hashlib
import http.server
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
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
DELEGATION_CASE = 'delegation-fixture'
PREMISE = 'Check only whether width one has a witness in fixtures 0 through 7.'
REPORT = 'No width-one witness in inputs 0 through 7; no claim beyond that bound.'
FINISH = {'action': 'finish', 'arg': 'missing_lemma'}


def envelope(action):
    return json.dumps({'command': action}, separators=(',', ':'))


FINISH_BODY = envelope(FINISH)
# Use a plausible finish wherever possible: accepting a prefix, duplicate key,
# flat legacy body, or terminal before stream EOF could otherwise close a lead.
FAULTS = {
    'duplicate-terminal-fixture': (FINISH_BODY, 'post_terminal_output', 'uncertain'),
    'flat-action-fixture': (json.dumps(FINISH), 'action_structure_rejected', 'waiting'),
    'duplicate-key-fixture': (
        '{"command":{"action":"await","action":"finish","arg":"missing_lemma"}}',
        'malformed_action', 'waiting'),
    'malformed-fixture': (
        FINISH_BODY + ' fixture-private-tail-must-not-be-diagnostic',
        'malformed_action', 'waiting'),
    'truncated-action-fixture': (FINISH_BODY[:-1], 'malformed_action', 'waiting'),
    'structural-fixture': (
        envelope(FINISH | {'arg': 1}), 'action_structure_rejected', 'waiting'),
    'wrong-role-fixture': (
        envelope({'action': 'report', 'arg': 'missing_lemma'}), 'action_role_rejected', 'waiting'),
    'unknown-action-fixture': (
        envelope(FINISH | {'action': 'finish_typo'}), 'action_rejected', 'waiting'),
}


def assert_action_format(request, lead):
    fmt = request['text']['format']
    assert fmt['type'] == 'json_schema' and fmt['strict'] is True
    assert fmt['name'] == ('pnp_proof_lead_v1' if lead else 'pnp_proof_specialist_v1')
    root = fmt['schema']
    assert root['type'] == 'object' and root['additionalProperties'] is False
    assert root['required'] == ['command'] and set(root['properties']) == {'command'}

    core = {name: {'arg'} for name in ('search', 'read', 'shell', 'lean', 'build', 'spawn')}
    core |= {'write': {'arg', 'text'}, 'send': {'target', 'text'}, 'solve': {'argv'}, 'await': set()}
    core |= ({'submit': {'arg'}, 'finish': {'arg'},
              'checkpoint': {'route', 'observation', 'next_check'}}
             if lead else {'report': {'arg'}})
    actual = {}
    for branch in root['properties']['command']['anyOf']:
        assert branch['type'] == 'object' and branch['additionalProperties'] is False
        props = branch['properties']
        assert sorted(branch['required']) == sorted(props)
        assert props['action']['type'] == 'string'
        name, = props['action']['enum']
        assert name not in actual
        actual[name] = set(props) - {'action'}
        for field in actual[name] - {'target', 'argv'}:
            assert props[field]['type'] == 'string', (name, field)
        if name == 'solve':
            assert props['argv']['type'] == 'array' and props['argv']['items']['type'] == 'string'
        elif name == 'send':
            assert {choice['type'] for choice in props['target']['anyOf']} == {'integer', 'string'}
        elif name == 'finish':
            assert set(props['arg']['enum']) == {
                'hypothesis_too_weak', 'missing_lemma', 'statement_seems_false',
                'does_not_elaborate', 'out_of_time', 'other',
            }
    assert actual == core, (actual, core)

    # Complete assistant actions from durable flat history must be rewrapped
    # for the model, not left with a different shape from new outputs.
    history = []
    for item in request['input']:
        if item['role'] == 'assistant':
            for part in item['content']:
                wrapped = json.loads(part['text'])
                assert set(wrapped) == {'command'} and 'action' in wrapped['command'], wrapped
                history.append(wrapped['command'])
    return history


def fixture_jwt():
    claims = {'https://api.openai.com/auth': {'chatgpt_account_id': 'fixture-account'}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b'=').decode()
    return 'e30.' + payload + '.fixture'


@contextmanager
def native_provider(top):
    token = top / 'broker-token'
    token.write_text('fixture-broker\n')
    inetrc = top / 'inetrc'
    inetrc.write_text('{lookup,[file]}.\n{host,{127,0,0,1},["chatgpt.com"]}.\n')
    ca, ca_key, certificate, key, csr = [top / name for name in (
        'ca.pem', 'ca-key.pem', 'server.pem', 'server-key.pem', 'server.csr')]

    def openssl(*args):
        subprocess.run(['openssl', *args], check=True, capture_output=True, timeout=10)

    openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2',
            '-subj', '/CN=First-read fixture only', '-addext', 'basicConstraints=critical,CA:true',
            '-addext', 'keyUsage=critical,keyCertSign,cRLSign', '-out', ca, '-keyout', ca_key)
    openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=chatgpt.com',
            '-addext', 'subjectAltName=DNS:chatgpt.com', '-out', csr, '-keyout', key)
    openssl('x509', '-req', '-in', csr, '-CA', ca, '-CAkey', ca_key, '-CAcreateserial',
            '-copy_extensions', 'copy', '-days', '2', '-out', certificate)

    jwt = fixture_jwt()
    captures = {'priority': [], 'ultrafast': []}
    injected = set()

    class Base(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_):
            pass

        def reply(self, media, data):
            self.send_response(200)
            self.send_header('Content-Type', media)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            self.wfile.write(data)

        def reply_json(self, data):
            self.reply('application/json', json.dumps(data).encode())

    class Broker(Base):
        def do_POST(self):
            assert self.headers['Authorization'] == 'Bearer fixture-broker'
            assert self.path == '/v1/usage/stale?provider=openai-codex'
            self.reply_json({'ok': True})

        def do_GET(self):
            assert self.headers['Authorization'] == 'Bearer fixture-broker'
            now = int(time.time() * 1000)
            if self.path == '/v1/snapshot':
                self.reply_json({'serverNowMs': now, 'credentials': [{
                    'id': 1, 'provider': 'openai-codex', 'credential': {
                        'type': 'oauth', 'access': jwt, 'refresh': '__remote__',
                        'expires': now + 3600000, 'accountId': 'fixture-account'}}]})
            else:
                assert self.path == '/v1/usage?provider=openai-codex'
                self.reply_json({'generatedAt': now, 'reports': [{
                    'provider': 'openai-codex', 'fetchedAt': now, 'metadata': {'credentialId': 1},
                    'limits': [{'id': 'openai-codex:primary', 'scope': {'provider': 'openai-codex'},
                                'amount': {'unit': 'percent', 'remaining': 90}}]}]})

    class Responses(Base):
        def do_POST(self):
            assert self.path == '/backend-api/codex/responses'
            assert self.headers['Authorization'] == 'Bearer ' + jwt
            assert self.headers['ChatGPT-Account-Id'] == 'fixture-account'
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            tier = request['service_tier']
            assert self.headers['X-Codex-Routing-Hint'] == 'model=gpt-6.2-sol;tier=' + tier
            developer, brief, *_ = request['input']
            assert developer['role'] == 'developer' and brief['role'] == 'user'
            instruction = '\n'.join(part['text'] for part in developer['content'])
            assignment = '\n'.join(part['text'] for part in brief['content'])
            lead = 'You own this exact grant' in instruction and 'FixtureManual' not in assignment
            specialist = 'Answer only the delegated premise' in instruction
            assert not (lead and specialist), instruction
            if lead or specialist:
                history = assert_action_format(request, lead)
            else:
                assert 'text' not in request, request.get('text')
                history = []
            bodies = [part['text'] for item in request['input'] for part in item['content']]
            first = not captures[tier]
            captures[tier].append(bodies)
            fault = next((tag for tag in FAULTS if tag in assignment and tag not in injected), None)
            if fault:
                injected.add(fault)
                text = FAULTS[fault][0]
            elif not (lead or specialist):
                text = '{"action":"await"}'
            elif any('fixture-spawn-budget' in item for item in bodies):
                if 'fixture-spawn-budget' not in injected:
                    injected.add('fixture-spawn-budget')
                    text = envelope({'action': 'spawn', 'arg': PREMISE})
                else:
                    text = envelope({'action': 'await'})
            elif specialist:
                assert PREMISE in assignment
                if 'fixture-spawn-budget' in injected:
                    text = envelope({'action': 'await'})
                else:
                    text = envelope({'action': 'report', 'arg': REPORT})
            elif DELEGATION_CASE in assignment:
                if any(REPORT in body for body in bodies):
                    assert {'action': 'spawn', 'arg': PREMISE} in history
                    text = FINISH_BODY
                elif DELEGATION_CASE not in injected:
                    injected.add(DELEGATION_CASE)
                    text = envelope({'action': 'spawn', 'arg': PREMISE})
                else:
                    text = envelope({'action': 'await'})
            elif first and tier == 'priority':
                text = envelope({'action': 'checkpoint', 'route': 'Bounded fixture replay',
                                 'observation': OBSERVATION,
                                 'next_check': 'Test the changed premise exactly once.'})
            elif any('close fixture run' in item for item in bodies):
                text = FINISH_BODY
            else:
                text = envelope({'action': 'await'})
            events = [
                {'type': 'response.output_item.done', 'item': {
                    'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                    'content': [{'type': 'output_text', 'text': text}]}},
                {'type': 'response.completed', 'response': {
                    'status': 'completed', 'model': 'gpt-6.2-sol', 'service_tier': 'default'}},
            ]
            if fault == 'duplicate-terminal-fixture':
                events.append(events[-1])
            self.reply('text/event-stream',
                       ''.join(f'data: {json.dumps(event)}\n\n' for event in events).encode())

    with http.server.ThreadingHTTPServer(('127.0.0.1', 14625), Broker) as broker, \
            http.server.ThreadingHTTPServer(('127.0.0.1', 443), Responses) as responses:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        responses.socket = context.wrap_socket(responses.socket, server_side=True)
        servers = (broker, responses)
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
        for thread in threads:
            thread.start()
        try:
            yield token, inetrc, ca, captures
        finally:
            for server in servers:
                server.shutdown()
            for thread in threads:
                thread.join()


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



def agent_phase(state, agent):
    with sqlite3.connect((state / 'runtime.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
        return db.execute('SELECT phase FROM agents WHERE id=?', (agent,)).fetchone()[0]


def turn_budget_fixture(top, base, start, intake, cli, document, registry, token, captures):
    call = runpy.run_path(str(Path(__file__).with_name('maintainer-chat.py')))['request']
    state = top / 'budget'
    boot = document('budget.json', base | {'provider': {
        'kind': 'codex', 'broker_token_file': str(token), 'accounts': [1], 'service_tier': 'priority',
    }})
    start(state, 'budget', boot)
    cli('handoff', registry, 'cutover', 'budget')
    scope, request = intake(30)
    lead = cli('handoff', registry, 'admit', request)
    endpoint = state / 'operator.sock'
    wait_for(lambda: agent_phase(state, lead) == 'waiting')
    call(endpoint, 'send', target=lead, text='fixture-spawn-budget')
    database = state / 'runtime.sqlite3'

    def child():
        with sqlite3.connect(database.as_uri() + '?mode=ro', uri=True) as db:
            row = db.execute("SELECT id FROM agents WHERE scope=? AND parent=? AND role='specialist'",
                             (scope, lead)).fetchone()
            return row and row[0]

    specialist = wait_for(child)
    _, request = intake(31, module='PEqualNP.FixtureManual', native=False)
    manual = cli('handoff', registry, 'admit', request)
    peer = cli('persistent', state, 'budget-peer', 'Synthetic threshold peer.')

    def research_peer(scope):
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
        # Child completion can wake the parent. Count only this agent's
        # requests, identified by the role brief already on the fixture wire.
        label = f'\n\nAgent ID {agent}, parent ID '

        def posts():
            return sum(label in bodies[1] for bodies in captures['priority'])

        before = posts()
        with sqlite3.connect(database) as db:
            assert db.execute("UPDATE agents SET turns=?,phase='ready' WHERE id=? AND phase='waiting'",
                              (turns, agent)).rowcount == 1
        expected = 'waiting' if allowed else 'failed'
        wait_for(lambda: agent_phase(state, agent) == expected)
        assert posts() == before + int(allowed), (agent, turns, expected)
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
    print('PASS: ABI15 persistent and ordinary research uncapped; proof, manual and temporary agents cap at 3000')


def memory_fixture(top, base, start, intake, cli, document, registry, token, captures):
    console = runpy.run_path(str(Path(__file__).with_name('maintainer-chat.py')))
    call = console['request']
    old, new = top / 'm1', top / 'm2'
    old_turns, new_turns = captures['priority'], captures['ultrafast']

    def boot(name, tier):
        return document(name, base | {'provider': {
            'kind': 'codex', 'broker_token_file': str(token),
            'service_tier': tier, 'accounts': [1]}})

    start(old, 'memory-old', boot('m1.json', 'priority'))
    cli('handoff', registry, 'cutover', 'memory-old')
    scope, original = intake(10)
    agent = cli('handoff', registry, 'admit', original)
    wait_for(lambda: agent_phase(old, agent) == 'waiting')
    old_socket = old / 'operator.sock'
    assert OBSERVATION in '\n'.join(old_turns[-1])
    # Feed settled turns, not an uncontrolled queue. Old mail must leave
    # the actual model request while the sole structured checkpoint stays.
    for step in range(35):
        tag = f'unique-fixture-mail-{step:02d}!'
        call(old_socket, 'send', target=agent, text=tag)
        wait_for(lambda: tag in '\n'.join(old_turns[-1])
                 and agent_phase(old, agent) == 'waiting')
    final = '\n'.join(old_turns[-1])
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
    start(new, 'memory-new', boot('m2.json', 'ultrafast'))
    cli('handoff', registry, 'cutover', 'memory-new')
    reoffer, exact = intake(11)
    new_agent = cli('handoff', registry, 'admit', exact)
    wait_for(lambda: agent_phase(new, new_agent) == 'waiting')
    reoffer_prompt = '\n'.join(new_turns[0])
    assert reoffer_prompt.count(OBSERVATION) == 1
    assert '"lead_finish_recorded":true' in reoffer_prompt
    assert 'unique-fixture-mail-34!' not in reoffer_prompt

    for number, term, drift in [(12, 'False', False), (13, 'True', True)]:
        _, near = intake(number, term)
        if drift:
            near = document('changed-imports.json', json.loads(near.read_text()) | {
                'prompt': 'Original assignment. Different allowed imports.'})
        before = len(new_turns)
        different = cli('handoff', registry, 'admit', near)
        wait_for(lambda: agent_phase(new, different) == 'waiting')
        assert OBSERVATION not in '\n'.join(new_turns[before])
    assert call(new / 'operator.sock', 'grant_status', scope=reoffer) == 'open'
    print('PASS: checkpoint survived real prompt compaction; exact settled reoffer carried one note across generations, drift omitted')

    socket_path = new / 'operator.sock'
    cursor = call(socket_path, 'status')['cursor']
    before = len(new_turns)
    scope, original = intake(19)
    sent = document(f'{DELEGATION_CASE}.json',
                    json.loads(original.read_text()) | {'prompt': DELEGATION_CASE})
    agent = cli('handoff', registry, 'admit', sent)
    wait_for(lambda: agent_phase(new, agent) == 'done')
    with sqlite3.connect((new / 'runtime.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
        [(specialist, child_phase)] = db.execute(
            "SELECT id,phase FROM agents WHERE scope=? AND parent=? AND role='specialist'",
            (scope, agent)).fetchall()
        assert child_phase == 'done'
        actions = [json.loads(body) for (body,) in db.execute(
            'SELECT body FROM prompt_items WHERE agent=? AND inbox_id IS NULL', (agent,))]
        assert {'action': 'spawn', 'arg': PREMISE} in actions and FINISH in actions
    done = call(socket_path, 'events', after=cursor, kind='agent_done', limit=100)['events']
    assert [event['agent'] for event in done if event['scope'] == scope] == [specialist, agent], done
    assert any(f'From {specialist}: {REPORT}' in turn for turn in new_turns[before:])
    close = document('delegation-resolve.json',
                     {'command': 'resolve', 'grant': scope, 'reason': FINISH['arg']})
    cli('handoff', registry, 'route', scope, close)
    assert call(socket_path, 'grant_status', scope=scope) == 'resolved'
    print('PASS: strict lead spawned a specialist; its report reached the lead, which finished and settled')

    fault_start = len(new_turns)
    for number, (tag, (_, code, phase)) in enumerate(FAULTS.items(), start=20):
        scope, original = intake(number)
        sent = document(f'{tag}.json', json.loads(original.read_text()) | {'prompt': tag})
        cursor = call(socket_path, 'status')['cursor']
        agent = cli('handoff', registry, 'admit', sent)

        def diagnose():
            events = call(socket_path, 'events', after=cursor,
                          kind='native_provider_diagnostic_v1', limit=100)['events']
            return next((event for event in events if event['scope'] == scope), None)

        event = wait_for(diagnose)
        assert event['detail'] == code, event
        assert event['agent'] == agent, event
        attempt = call(socket_path, 'attempt', id=event['attempt'])
        assert attempt['provider_diagnostic'] == {'version': 1, 'code': code}, attempt
        assert 'fixture-private-tail' not in json.dumps(attempt)
        wait_for(lambda: agent_phase(new, agent) == phase)
        finished = call(socket_path, 'events', after=cursor, kind='finished', limit=100)['events']
        detail = 'uncertain' if phase == 'uncertain' else 'tool reply'
        assert any(row['attempt'] == event['attempt'] and row['detail'] == detail
                   for row in finished), finished
        assert call(socket_path, 'grant_status', scope=scope) == 'open'
    for tag, (_, _, phase) in FAULTS.items():
        # Bad producer output followed a clean terminal: it gets a fresh tool
        # reply turn and then awaits. Uncertain transport must not issue a
        # second POST, even while unrelated grants continue.
        count = sum(any(tag in body for body in turn) for turn in new_turns[fault_start:])
        assert count == (1 if phase == 'uncertain' else 2), (tag, count)
    print('PASS: rejected malformed, wrong-role and unknown actions without finish; duplicate terminal did not replay')



def fixture(top, token, inetrc, ca, captures, turn_budget=False):
    env = {
        'PATH': os.environ['PATH'], 'HOME': str(top), 'ERL_FLAGS': '+S 2:2 +SDio 1 +SDcpu 1',
        'ERL_INETRC': str(inetrc), 'PNP_FIXTURE_CA': str(ca),
        'ERL_AFLAGS': """-eval 'ok=public_key:cacerts_load(os:getenv("PNP_FIXTURE_CA"))'""",
    }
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
                   'file': module.rsplit('.', 1)[1] + '.lean', 'proof_pin': PIN,
                   'prompt': f'Synthetic {module}.' if n == 31 else 'Original assignment.'}
        return scope, document(f'{n}.json', request)

    def prompts(state):
        with sqlite3.connect((state / 'runtime.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
            return dict(db.execute("SELECT scope,prompt FROM agents WHERE role='lead'"))

    try:
        cli('handoff', registry, 'init')
        if turn_budget:
            turn_budget_fixture(top, base, start, intake, cli, document, registry, token, captures)
            return
        start(old, 'old', old_boot)
        cli('handoff', registry, 'cutover', 'old')
        old_scope, old_request = intake(1)
        old_id = cli('handoff', registry, 'admit', old_request)
        before = prompts(old)
        assert MARK not in before[old_scope]
        start(new, 'new', new_boot)
        assert cli('status', new)['loop']['abi'] == 15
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
        memory_fixture(top, base, start, intake, cli, document, registry, token, captures)
    finally:
        for process in reversed(processes):
            process.terminate()
            process.wait(timeout=8)
            process.stderr.close()


if __name__ == '__main__':
    if sys.argv[1:] not in ([], ['--turn-budget']) or socket.if_nameindex() != [(1, 'lo')] or os.geteuid() != 0:
        raise SystemExit('run in an isolated root-mapped sandbox with only loopback networking')
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir='/tmp', prefix='gleam-first-read-') as tmp:
        top = Path(tmp)
        with native_provider(top) as (token, inetrc, ca, captures):
            fixture(top, token, inetrc, ca, captures, turn_budget=sys.argv[1:] == ['--turn-budget'])
