#!/usr/bin/env python3
"""Provider-free proof that reviewed first-read notes never reroute a reservation."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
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


def fixture(top):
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
        start(old, 'old', old_boot)
        cli('handoff', registry, 'cutover', 'old')
        old_scope, old_request = intake(1)
        old_id = cli('handoff', registry, 'admit', old_request)
        before = prompts(old)
        assert MARK not in before[old_scope]
        start(new, 'new', new_boot)
        assert cli('status', new)['loop']['abi'] == 12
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
    finally:
        for process in reversed(processes):
            process.terminate()
            process.wait(timeout=8)
            process.stderr.close()


if __name__ == '__main__':
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='gleam-first-read-') as tmp:
        fixture(Path(tmp))
