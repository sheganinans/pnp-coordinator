#!/usr/bin/env python3
"""Rehearse Verify frames and the real sandbox/journal path without running Lean."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import time


TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
MODULE = 'PEqualNP.Outside.'
TERM = '∀ n : Nat,\n  n = n'


def check_frames(top, env):
    # Export the private decoder only in this isolated test BEAM.
    subprocess.run(['erlc', '+export_all', '-o', top, ROOT / 'src/proof_sandbox_ffi.erl'],
                   env=env, check=True)
    source = '''
D = fun proof_sandbox_ffi:decode/4,
{0,0,2,9,<<"build">>,<<"check">>,none} =
    D(<<0,0,2,9:64,5:32,"buildcheck">>, 3, 10, true),
{0,1,1,9,<<"build">>,<<>>,{some,{true,false,23,0}}} =
    D(<<128,1,1,9:64,0:32,1,23:64,0:64,"build">>, 3, 5, true),
{0,0,2,9,<<"build">>,<<"check">>,{some,{true,true,23,41}}} =
    D(<<128,0,2,9:64,5:32,3,23:64,41:64,"buildcheck">>, 3, 10, true),
{1,126,0,0,<<"setup">>,<<>>,{some,{false,false,0,0}}} =
    D(<<129,126,0,0:64,0:32,0,0:64,0:64,"setup">>, 3, 5, true),
{4,130,2,9,<<"build">>,<<>>,{some,{true,false,23,0}}} =
    D(<<132,130,2,9:64,5:32,1,23:64,0:64,"build">>, 3, 5, true),
{2,124,1,0,<<>>,<<>>,{some,{false,false,0,0}}} =
    D(<<130,124,1,0:64,0:32,0,0:64,0:64>>, 3, 5, true),
{1,3,0,0,<<"sandbox: oversized driver response\\n">>,<<>>,none} =
    D(<<0,0,2,9:64,5:32,"buildcheck!">>, 3, 10, true),
Invalid = {1,3,0,0,<<"sandbox: invalid native driver response\\n">>,<<>>,none},
Invalid = D(<<128,0,2,9:64,5:32,3,23:64,41:64,"buildcheck">>, 3, 10, false),
Invalid = D(<<128,0,2,9:64,0:32,2,23:64,41:64>>, 3, 10, true),
Invalid = D(<<128,0,2,9:64,0:32,3,23:64>>, 3, 10, true),
halt().
'''
    subprocess.run(['erl', '-noshell', '-pa', top, '-eval', source], env=env, check=True)
    print('PASS: legacy and timed frame boundaries, phase flags and cap', flush=True)


def fixture(top, env):
    console = runpy.run_path(str(TOOLS / 'maintainer-chat.py'))
    request, ConsoleError = console['request'], console['ConsoleError']
    bwrap = os.environ.get('PNP_BWRAP') or shutil.which('bwrap')
    assert bwrap and Path(bwrap).is_absolute(), 'set PNP_BWRAP to trusted absolute Bubblewrap'
    state = top / 'state'
    socket = state / 'operator.sock'
    toolchain = top / 'toolchain'
    (toolchain / 'lib/lean').mkdir(parents=True)
    (toolchain / 'bin').mkdir()
    source = top / 'proof-source'
    source.mkdir()
    bash = shutil.which('bash')
    assert bash, 'fixture requires bash'
    shutil.copyfile(bash, toolchain / 'bin/bash')
    (toolchain / 'bin/bash').chmod(0o700)

    def program(path, script):
        path.write_text('#!/toolchain/bin/bash\nset -euo pipefail\n' + script)
        path.chmod(0o700)

    program(toolchain / 'bin/lean', '''
[[ $# == 6 && $1 == --root=/frozen && $2 == -j && $3 == 2 && $4 == -o ]]
[[ ! -e /proof && ! -e /scratch && ! -e /trusted/checklemma ]]
[[ $(<"$6") == fixture:${6##*/} ]]
if [[ $6 == */BuildFail.lean ]]; then
    printf '%s:1:1: error: fixture compile failure\\n' "$6" >&2
    exit 1
fi
printf '%s' "$(<"$6")" > "$5"
name=${6##*/}
printf 'ACCEPTED (check): PEqualNP.Outside.%s; from build, not replay\\n' "${name%.lean}"
''')
    # lake only has to exist for the sandbox's pinned sysroot check.
    (toolchain / 'bin/lake').touch()
    checker = top / 'checklemma'
    program(checker, '''
[[ $# == 3 && $2 == /trusted/statement.txt && $3 == check ]]
[[ ! -e /proof && ! -e /scratch && ! -e /frozen && ! -e /export ]]
[[ $(<"$2") == $'∀ n : Nat,\\n  n = n' ]]
[[ $1 == PEqualNP.Outside.* ]]
artifact=/candidate/PEqualNP/Outside/${1##*.}.olean
[[ $(<"$artifact") == fixture:${1##*.}.lean ]]
case $1 in
    *.ReplayNoVerdict) exit 0 ;;
    *.ReplayOutputLimit) printf 'ACCEPTED (check): %s; no verdict if capped\\n%0262144d' "$1" 0 ;;
    *.ReplayAccepted) printf 'ACCEPTED (check): %s; from replay\\n' "$1" ;;
    *) exit 126 ;;
esac
''')
    config = top / 'config.json'
    config.write_text(json.dumps(dict(pin='a' * 40, source=str(source), checker=str(checker),
                                     lean=str(toolchain / 'bin/lean'), lean_path=[], tools=[])))
    env = {**env, 'PNP_BWRAP': bwrap}
    with (top / 'daemon.log').open('w+') as log:
        proc = subprocess.Popen([ROOT / 'proof-runtime', 'serve', state, config], env=env,
                                stdout=log, stderr=log)
        try:
            wait_for(lambda: socket.is_socket(), proc, log)
            for name, verdict, phase, replay_ran in (
                ('BuildFail', 'rejected', 'build', False),
                ('ReplayNoVerdict', 'infrastructure_fault', 'replay', True),
                ('ReplayOutputLimit', 'infrastructure_fault', 'replay', True),
                ('ReplayAccepted', 'kernel_checked', 'replay', True),
            ):
                scope, file = 'fixture-' + name, name + '.lean'
                lead = request(socket, 'start', grant=scope, module=MODULE + name,
                               statement=TERM, file=file, prompt='Local fixture, not a proof.')
                scratch = state / 'scratch' / str(lead)
                scratch.mkdir(mode=0o700, parents=True)
                candidate = f'fixture:{file}\n'.encode()
                (scratch / file).write_bytes(candidate)
                request(socket, 'act', target=lead, step={'action': 'submit', 'arg': file})

                def finished():
                    events = request(socket, 'trace', scope=scope)
                    return next((e for e in events if e['verify_phases'] is not None), None)

                done = wait_for(finished, proc, log)
                phases = done['verify_phases']
                if done['detail'] != verdict:
                    raise AssertionError((done, request(socket, 'inbox', target=lead)))
                assert done['kind'] == 'finished'
                assert phases['terminal_phase'] == phase and phases['build_ran'] is True
                assert phases['replay_ran'] is replay_ran
                build_ms, replay_ms = phases['build_wall_ms'], phases['replay_wall_ms']
                assert type(build_ms) is int and 0 <= build_ms <= done['run_ms']
                if replay_ran:
                    assert type(replay_ms) is int and 0 <= replay_ms <= done['run_ms']
                else:
                    assert replay_ms is None

                attempt = request(socket, 'attempt', id=done['attempt'])
                assert attempt['lane'] == 'verify' and attempt['metrics']['verify_phases'] == phases
                assert attempt['candidate']['digest'] == hashlib.sha256(candidate).hexdigest()
                freeze = attempt['candidate']['freeze_attempt']
                assert freeze != done['attempt']
                assert request(socket, 'attempt', id=freeze)['metrics']['verify_phases'] is None
                assert (state / 'candidates' / str(freeze) / file).read_bytes() == candidate
                assert not list((state / 'candidates' / str(freeze)).glob('.verify.*'))
                event = request(socket, 'events', after=done['seq'] - 1, limit=1)['events'][0]
                assert event['attempt'] == done['attempt'] and event['verify_phases'] == phases

                digest = attempt['candidate']['digest']
                try:
                    receipt = request(socket, 'checked_candidate', scope=scope, sha256=digest)
                except ConsoleError as error:
                    assert verdict != 'kernel_checked' and 'kernel-checked candidate' in str(error), error
                else:
                    assert verdict == 'kernel_checked' and receipt['verify_attempt'] == done['attempt']
        finally:
            proc.terminate()
            proc.wait(timeout=10)
    print('PASS: real namespace build failure, replay without verdict, replay cap and exact receipt')


def wait_for(probe, process, log):
    end = time.monotonic() + 12
    while time.monotonic() < end and process.poll() is None:
        value = probe()
        if value:
            return value
        time.sleep(.05)
    log.seek(0)
    raise AssertionError(f'fixture state did not arrive: {log.read()}')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='pnp-verify-phases-') as directory:
        top = Path(directory)
        env = {'PATH': os.environ['PATH'], 'HOME': directory,
               'ERL_FLAGS': '+S 2:2 +SDio 1 +SDcpu 1', 'ERL_CRASH_DUMP_SECONDS': '0'}
        check_frames(top, env)
        fixture(top, env)
