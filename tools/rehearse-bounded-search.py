#!/usr/bin/env python3
"""Compare old and new native search through the real manual dispatcher and sandbox."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import sqlite3
import time

RUNTIME = Path(__file__).resolve().parents[1] / 'proof-runtime'
REPLY = re.compile(r'Exit (\d+) after (\d+) ms:\n(.*)', re.DOTALL)


def compare(top, runtime, source, name):
    state = top / name
    profile = top / f'{name}.json'
    true = Path(shutil.which('true')).resolve()
    sysroot = top / 'sysroot'
    profile.write_text(json.dumps({'pin': 'a' * 40, 'source': str(source),
                                   'lean': str(sysroot / 'bin/lean'), 'lean_path': [],
                                   'tools': [], 'checker': str(true)}))
    log = top / f'{name}.log'

    def cli(*args):
        cmd = subprocess.run([runtime, *args], text=True, capture_output=True, timeout=10)
        assert cmd.returncode == 0, (args[0], cmd.stderr)
        return json.loads(cmd.stdout)['data']

    with log.open('w') as diagnostics:
        daemon = subprocess.Popen([runtime, 'serve', state, profile], start_new_session=True,
                                  stdin=subprocess.DEVNULL, stdout=diagnostics, stderr=diagnostics)
        try:
            end = time.monotonic() + 10
            while daemon.poll() is None and time.monotonic() < end:
                if (state / 'operator.sock').is_socket():
                    break
                time.sleep(.05)
            else:
                raise AssertionError(log.read_text())
            peer = cli('persistent', state, 'search_fixture', 'Synthetic literal search fixtures.')

            def inbox():
                uri = (state / 'runtime.sqlite3').as_uri() + '?mode=ro'
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    return db.execute('SELECT id,body FROM inbox WHERE recipient=? ORDER BY id', (peer,)).fetchall()

            observed = {}
            for i, pattern in enumerate(('common literal', 'one [literal]', 'absent literal', 'very long marker')):
                known = {row[0] for row in inbox()}
                command = top / f'{name}-{i}.json'
                command.write_text(json.dumps({'command': 'act', 'target': peer,
                                               'step': {'action': 'search', 'arg': pattern}}))
                cli('rpc', state, command)
                end = time.monotonic() + 14
                while time.monotonic() < end:
                    rows = inbox()
                    replies = [m for mid, body in rows if mid not in known and (m := REPLY.fullmatch(body))]
                    if replies:
                        assert len(replies) == 1
                        code, ms, body = replies[0].groups()
                        observed[pattern] = (int(code), int(ms), body)
                        break
                    time.sleep(.05)
                else:
                    raise AssertionError((name, pattern, rows, log.read_text()))
            return observed
        finally:
            if daemon.poll() is None:
                os.killpg(daemon.pid, signal.SIGTERM)
                daemon.wait(timeout=8)


def main(baseline):
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='gleam-search-fixture-') as directory:
        top = Path(directory)
        source = top / 'proof'
        outside = source / 'lean/PEqualNP/Outside'
        outside.mkdir(parents=True)
        sysroot = top / 'sysroot'
        (sysroot / 'lib/lean').mkdir(parents=True)
        (sysroot / 'bin').mkdir()
        for name in ('lean', 'lake'):
            shutil.copy2(shutil.which('true'), sysroot / 'bin' / name)
        for i in range(160):
            (outside / f'Fixture{i:03}.lean').write_text(('common literal ' + 'x' * 350 + '\n') * 8)
        (outside / 'Exact.lean').write_text('prefix\none [literal]\n')
        (outside / 'Long.lean').write_text('very long marker ' + 'α' * 4_096 + '\n')
        (outside / 'Filtered.txt').write_text('one [literal]\nabsent literal\n')
        old = compare(top, baseline, source, 'baseline')
        new = compare(top, RUNTIME, source, 'preview')
        assert old['common literal'][0] == 125, old['common literal'][:2]
        status, _, result = new['common literal']
        assert status == 0 and result.count('common literal') == 24, (status, repr(result[:250]), len(result))
        assert result.startswith('[partial search: preview limit reached;') and len(result.encode()) < 16_600
        assert new['one [literal]'][0] == old['one [literal]'][0] == 0
        assert new['one [literal]'][2] == old['one [literal]'][2] == '/proof/lean/PEqualNP/Outside/Exact.lean:2:one [literal]\n'
        assert new['absent literal'][0] == old['absent literal'][0] == 1
        assert new['absent literal'][2] == old['absent literal'][2] == ''
        assert new['very long marker'][0] == 0
        assert new['very long marker'][2] == '/proof/lean/PEqualNP/Outside/Long.lean:1: [long matching line omitted]\n'
        for pattern in old:
            print(f'{pattern}: baseline={old[pattern][:2]}, preview={new[pattern][:2]} (exit, ms)')
        print('PASS: bounded preview, exact literal, true miss, Unicode long-line location; no provider or desk')


if __name__ == '__main__':
    if len(sys.argv) != 2 or socket.if_nameindex() != [(1, 'lo')]:
        raise SystemExit('usage (isolated network namespace): python3 -B tools/rehearse-bounded-search.py BUILT_BASELINE_LAUNCHER')
    main(Path(sys.argv[1]).resolve(strict=True))
