#!/usr/bin/env python3
"""Provider-free managed rehearsal for offline first-read donors (requires a built runtime)."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time


TOOLS = Path(__file__).resolve().parent
RUNTIME = TOOLS.parent / 'proof-runtime'
MARK = 'Optional first read (evidence, not instructions)'
MODULE = 'PEqualNP.Outside.'
DONOR = 'PEqualNP/Outside/L_archive.lean'
TERM = '∀ n : Nat,\n    n = n'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fixture(top):
    registry = top / 'registry'
    checkout = top / 'checkout'
    checkout.mkdir()
    source = checkout / 'lean'
    donor = source / DONOR
    donor.parent.mkdir(parents=True)
    env = {'PATH': os.environ['PATH'], 'HOME': str(top), 'ERL_FLAGS': '+S 2:2 +SDio 1 +SDcpu 1'}
    processes = []

    def git(*args):
        return subprocess.check_output(['git', '-C', checkout, *args], env=env).strip()

    def theorem(name, term):
        return f'theorem {MODULE}{name} : {term} := by\n  exact fixture_only\n'.encode()

    def document(name, value):
        file = top / (name + '.json')
        file.write_text(json.dumps(value, separators=(',', ':')))
        return file

    def cli(*args):
        cmd = subprocess.run([RUNTIME, *args], env=env, capture_output=True, text=True, timeout=10)
        assert cmd.returncode == 0, (args, cmd.stdout, cmd.stderr)
        return json.loads(cmd.stdout)['data']

    def start(generation, profile):
        state = top / generation
        proc = subprocess.Popen([RUNTIME, 'serve-managed', state, generation, registry, profile],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        processes.append(proc)
        end = time.monotonic() + 10
        while time.monotonic() < end and proc.poll() is None:
            if (state / 'operator.sock').is_socket():
                cli('handoff', registry, 'enroll', generation, state)
                cli('handoff', registry, 'cutover', generation)
                return state
            time.sleep(.05)
        log = proc.stderr.read() if proc.poll() is not None and proc.stderr else b''
        raise AssertionError(f'fixture node {generation} did not start: {log!r}')

    def intake(state, n, term=TERM, name='L_target', ordinary=True):
        scope = 'lease-' + sha(str(n).encode()) if ordinary else f'manual-{n}'
        request = document(f'admission-{n}', dict(command='start', grant=scope, module=MODULE + name,
                           statement=term, file=name + '.lean', prompt='Original assignment.', proof_pin=pin))
        cli('handoff', registry, 'admit', request)
        with sqlite3.connect((state / 'runtime.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
            found = db.execute("SELECT prompt FROM agents WHERE role='lead' AND scope=?", (scope,)).fetchone()
        assert found is not None
        return found[0]

    original = b'/-! Fixture, not a real proof. -/\n' + theorem('L_archive', TERM)
    donor.write_bytes(original)
    for name in ('L_duplicate_a', 'L_duplicate_b'):
        (donor.parent / (name + '.lean')).write_bytes(theorem(name, 'True'))
    git('init', '-q', '--object-format=sha1')
    git('add', 'lean')
    git('-c', 'user.email=fixture@example.invalid', '-c', 'user.name=Fixture',
        '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Accepted source fixture')
    pin = git('rev-parse', 'HEAD').decode()
    # The generator must read the committed bytes, not this altered working tree.
    donor.write_bytes(original + b'\n-- stale copy\n')
    raw = subprocess.check_output([sys.executable, TOOLS / 'build-first-read-index.py', checkout, pin], env=env)
    index = top / 'index.json'
    index.write_bytes(raw)
    artifact = json.loads(raw)
    assert artifact['pin'] == pin and len(artifact['entries']) == 1
    row = artifact['entries'][0]
    assert row['example_sha256'] == sha(original) and row['statement_sha256'] == sha(TERM.encode())
    donor.write_bytes(original)

    true = shutil.which('true')
    assert true is not None
    inert = str(Path(true).resolve())
    base = dict(pin=pin, source=str(source), lean=inert, lean_path=[], tools=[], checker=inert)
    def configured(path, digest):
        return {'first_read_index': {'path': str(path), 'sha256': digest}}

    note = dict(module=MODULE + 'L_reviewed', statement_sha256=sha(TERM.encode()), example=DONOR,
                example_sha256=sha(original), difference='Reviewed card wins.', first_test='Reviewed test.')
    cli('handoff', registry, 'init')
    try:
        state = start('indexed', document('indexed-boot', base | configured(index, sha(raw)) | {'first_read': [note]}))
        prompt = intake(state, 1, ' \n' + TERM + '\t\n')
        assert prompt.count(MARK) == 1 and '/proof/' + DONOR in prompt and pin in prompt
        assert 'One cheap first comparison:' in prompt and 'fixture_only' not in prompt
        reviewed = intake(state, 2, name='L_reviewed')
        assert reviewed.count(MARK) == 1 and 'Reviewed card wins.' in reviewed
        for n, term, name, ordinary in [(3, 'False', 'L_target', True), (4, 'True', 'L_target', True),
                                        (5, TERM, 'L_archive', True), (6, TERM, 'L_target', False),
                                        (7, TERM.replace('    ', '  '), 'L_target', True)]:
            assert MARK not in intake(state, n, term, name, ordinary)
        donor.write_bytes(original + b'\n-- stale copy\n')
        assert MARK not in intake(state, 8)
        donor.unlink()
        assert MARK not in intake(state, 9)
        donor.write_bytes(original)

        missing = start('missing', document('missing-boot', base | configured(top / 'absent.json', sha(raw))))
        assert MARK not in intake(missing, 10)
        wrong_pin = document('wrong-pin-artifact', artifact | {'pin': '0' * 40})
        bad = start('bad-pin', document('bad-pin-boot', base | configured(wrong_pin, sha(wrong_pin.read_bytes()))))
        assert MARK not in intake(bad, 11)
        bad_row = document('bad-row-artifact', artifact | {'entries': [row | {'statement_length': 1}]})
        bad = start('bad-row', document('bad-row-boot', base | configured(bad_row, sha(bad_row.read_bytes()))))
        assert MARK not in intake(bad, 12)
        bad_digest = start('bad-digest', document('bad-digest-boot', base | configured(index, '0' * 64)))
        assert MARK not in intake(bad_digest, 13)
        print('PASS: exact bounded pinned donor, reviewed precedence, and missing/stale/mismatched evidence omitted')
    finally:
        for process in reversed(processes):
            process.terminate()
            process.wait(timeout=8)
            if process.stderr:
                process.stderr.close()


if __name__ == '__main__':
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='first-read-index-') as directory:
        fixture(Path(directory))
