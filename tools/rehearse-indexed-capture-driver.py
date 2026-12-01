#!/usr/bin/env python3
"""Rehearse native capture frames and lifecycle in a disposable offline namespace."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / '.workdir/bin/proof-sandbox-driver'
MIB = 1024 * 1024
HEAD = 3 * MIB
TAIL = 13 * MIB - 17 * 1024
TOTAL = 20 * MIB
ROW = 64
LINES = TOTAL // ROW
DISPLAY = 50 * 1024 + 512
RUN = struct.Struct('>BBQQQQ')  # reason, status, peak KiB, bytes, lines, retained
LEGACY = struct.Struct('>BBBQI')  # reason, status, phase, peak KiB, split


@contextmanager
def port(argv):
    # Keep the control write end open while draining the framed answer. Ordinary
    # subprocess.run(input=...) would close it and request Port cancellation.
    reader, writer = os.pipe()
    with os.fdopen(reader, 'rb') as control_in, os.fdopen(writer, 'wb') as control:
        with subprocess.Popen([DRIVER, *argv], stdin=control_in,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env={'LC_ALL': 'C'}) as process:
            control_in.close()
            try:
                yield process, control
            finally:
                if process.poll() is None:
                    control.close()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


def answer(process):
    data, stderr = process.communicate(timeout=15)
    assert process.returncode == 0 and not stderr, (process.args, process.returncode, stderr)
    return data


def invoke(args):
    with port(args) as (process, _):
        return answer(process)


def frame(data, magic, kind, metadata=0):
    assert data[:6] == magic + bytes([kind]), data[:100]
    end = 6 + metadata
    assert end <= len(data) <= end + DISPLAY, (magic, len(data))
    return data[6:end], data[end:].decode('utf-8', errors='strict')


def captured(data, reason, status, size, lines, retained):
    metadata, preview = frame(data, b'PNPC1', 0, RUN.size)
    actual_reason, actual_status, _, actual_size, actual_lines, actual_retained = RUN.unpack(metadata)
    actual = actual_reason, actual_status, actual_size, actual_lines, actual_retained
    assert actual == (reason, status, size, lines, retained), (actual, preview[:300])
    return preview


def page(path, line, count=1, *, tail=False, raw=False, offset=0, kind=0):
    data = invoke(['read-captured', path, str(line), str(count), str(int(tail)),
                   str(int(raw)), str(offset)])
    return frame(data, b'PNPR1', kind)[1]


def legacy(data, reason, status, phase, split, output):
    assert len(data) >= LEGACY.size, data
    actual_reason, actual_status, actual_phase, _, actual_split = LEGACY.unpack_from(data)
    assert (actual_reason, actual_status, actual_phase, actual_split) == (reason, status, phase, split), data[:100]
    assert data[LEGACY.size:] == output, data[LEGACY.size:LEGACY.size + 100]


def launcher(bwrap):
    base = ['--unshare-all', '--unshare-user', '--disable-userns', '--die-with-parent',
            '--new-session', '--clearenv', '--cap-drop', 'ALL', '--dev', '/dev',
            '--proc', '/proc', '--tmpfs', '/tmp', '--chdir', '/tmp']
    for path in ('/lib', '/lib64', '/usr/lib', '/usr/lib64', '/nix/store'):
        base += ['--ro-bind-try', path, path]
    for name in ('bash', 'cat', 'sleep'):
        executable = shutil.which(name)
        if not executable or not Path(executable).is_absolute():
            raise SystemExit(f'provide a trusted {name} executable on PATH')
        base += ['--ro-bind', executable, f'/fixture-bin/{name}']

    def command(script, *mounts):
        return [*base, *mounts, '--remount-ro', '/', '--', '/fixture-bin/bash',
                '--noprofile', '--norc', '-ec', script]

    def driver(mode, *args, wall=10000, capacity=1024):
        return [bwrap, str(wall), str(capacity), '256', mode, *args]

    return command, driver


def row(line):
    return f'{line:06d} ' + 'x' * 56 + '\n'


def private_artifact(path, retained):
    info = path.stat(follow_symlinks=False)
    assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o400, info
    assert info.st_uid == os.getuid() and info.st_nlink == 1, info
    assert retained < info.st_size <= 16 * MIB, info


def large_capture(top, spool, command, driver):
    mount = []
    for stream, start in (('out', 1), ('err', LINES // 2 + 1)):
        payload = top / stream
        with payload.open('wb') as writable:
            for first in range(start, start + LINES // 2, 1024):
                writable.write(''.join(row(line) for line in range(first, first + 1024)).encode('ascii'))
        assert payload.stat().st_size == TOTAL // 2
        mount += ['--ro-bind', payload, f'/fixture-{stream}']
    artifact = spool / 'large'
    assert stat.S_IMODE(spool.stat().st_mode) == 0o700
    script = '/fixture-bin/cat /fixture-out; /fixture-bin/cat /fixture-err >&2'
    preview = captured(invoke(driver('run-captured', artifact, *command(script, *mount))),
                       0, 0, TOTAL, LINES, HEAD + TAIL)
    private_artifact(artifact, HEAD + TAIL)
    first_tail = (TOTAL - TAIL) // ROW + 1
    last_head = HEAD // ROW
    gap = (f'Capture omitted original bytes [{HEAD},{TOTAL - TAIL}) '
           f'(lines {last_head + 1}–{first_tail - 1}).\n')
    summary = f'Output: {LINES} original lines, {TOTAL} original bytes.\n' + gap
    assert row(1) in preview and row(LINES) in preview and gap in preview, preview[:300]
    assert 'Preview skipped original bytes' in preview, preview[:300]

    def rows(first, last):
        heading = f'Lines {first}–{last}, original bytes [{(first - 1) * ROW},{last * ROW}):\n'
        return heading + ''.join(row(line) for line in range(first, last + 1))

    assert page(artifact, last_head) == summary + rows(last_head, last_head) + f'Continue with start_line={first_tail}, tail=false.\n'
    assert page(artifact, last_head + 1) == (summary +
        f'No retained bytes in requested lines [{last_head + 1},{last_head + 2}).\n'
        f'Continue with start_line={first_tail}, tail=false.\n')
    assert page(artifact, first_tail) == summary + rows(first_tail, first_tail) + f'Continue with start_line={first_tail + 1}, tail=false.\n'
    assert page(artifact, 0, 3, tail=True) == summary + rows(LINES - 2, LINES)
    first_page = page(artifact, 1, 200)
    continuation = re.search(r'Continue with start_line=(\d+), tail=false\.\n\Z', first_page)
    assert continuation, first_page
    next_line = int(continuation[1])
    assert 1 < next_line < 201 and first_page == summary + rows(1, next_line - 1) + continuation[0]
    assert page(artifact, next_line) == summary + rows(next_line, next_line) + f'Continue with start_line={next_line + 1}, tail=false.\n'

    # No artificial output-limit exit and no retained bytes in quota/no-spool mode.
    no_spool = captured(invoke(driver('run-captured', '', *command(script + '; exit 37', *mount))),
                        0, 37, TOTAL, LINES, 0)
    assert row(1) in no_spool and row(LINES) in no_spool and gap not in no_spool, no_spool[:300]
    assert set(spool.iterdir()) == {artifact}

    legacy(invoke(driver('run', *command(script, *mount))), 3, 125, 0, 0,
           ''.join(row(line) for line in range(1, 17)).encode('ascii'))
    assert frame(invoke(driver('run-captured', artifact, *command('exit 93'))), b'PNPC1', 1)[1] == (
        'sandbox: could not create private output artifact; command not started: File exists\n')
    link = spool / 'link'
    link.symlink_to(artifact)
    assert page(link, 1, kind=1) == 'sandbox: cannot open output artifact: Too many levels of symbolic links\n'
    assert page(artifact, 0, 3, tail=True) == summary + rows(LINES - 2, LINES)
    link.unlink()
    artifact.unlink()
    print('PASS: 20 MiB merged output drained; private capped retention, head/tail/gap pages and no-spool exit')


def small_capture(spool, command, driver):
    empty = spool / 'empty'
    assert captured(invoke(driver('run-captured', empty, *command('exit 0'))), 0, 0, 0, 0, 0) == ''
    private_artifact(empty, 0)
    assert page(empty, 1) == ('Output: 0 original lines, 0 original bytes.\n'
                              'No retained bytes in requested lines [1,2).\n')
    empty.unlink()

    # Frame-looking bytes belong to command output, not to either driver's header.
    # One long Unicode line has no physical newline and crosses a raw-page boundary.
    prefix = b'PNPC1\x00PNPR1\x00stdout\n'
    line = ('prefix:' + 'α€🙂' * 150 + 'Ω').encode('utf-8')
    text = line.decode('utf-8')
    script = f"printf 'PNPC1\\000PNPR1\\000stdout\\n'; printf '%s' '{text}' >&2; exit 23"
    utf = spool / 'unicode'
    size = len(prefix) + len(line)
    preview = captured(invoke(driver('run-captured', utf, *command(script))), 0, 23, size, 2, size)
    private_artifact(utf, size)
    assert 'PNPC1?PNPR1?stdout\n' in preview and 'prefix:α€🙂' in preview and preview.endswith('Ω\n'), preview
    assert page(utf, 1) == (f'Output: 2 original lines, {size} original bytes.\n'
                             f'Lines 1–1, original bytes [0,{len(prefix)}):\n'
                             'PNPC1?PNPR1?stdout\nContinue with start_line=2, tail=false.\n')
    offset = 0
    for _ in range(8):
        body = page(utf, 2, raw=True, offset=offset)
        heading = re.fullmatch(r'Line 2, original bytes \[(\d+),(\d+)\), line byte offsets '
                               r'\[(\d+),(\d+)\):\n([^\n]+)\n'
                               r'(?:Continue line 2 with byte_offset=(\d+)\.\n)?', body)
        assert heading, body
        lo, hi, start, end = map(int, heading.groups()[:4])
        assert (lo, hi, start) == (len(prefix) + offset, len(prefix) + end, offset), body
        assert offset < end <= len(line) and heading[5].encode('utf-8') == line[offset:end], body
        if end == len(line):
            assert offset and heading[6] is None, body
            break
        assert heading[6] == str(end), body
        offset = end
    else:
        raise AssertionError('raw pages did not completely reconstruct the original UTF-8 line')
    legacy(invoke(driver('run', *command(script), capacity=4096)), 0, 23, 0, 0, prefix + line)
    utf.unlink()
    print('PASS: empty output, mixed streams, exact UTF-8 raw continuation and ordinary nonzero status')


def descendants(pid):
    try:
        children = Path(f'/proc/{pid}/task/{pid}/children').read_text().split()
    except FileNotFoundError:
        return
    for child in children:
        yield child
        yield from descendants(child)


def has_sleeper(children):
    for pid in children:
        try:
            argv0 = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0', 1)[0]
        except FileNotFoundError:
            continue
        if argv0 == b'/fixture-bin/sleep':
            return True
    return False


def lifecycle(top, spool, command, driver):
    # Only the disposable readiness file is writable inside the namespace.
    # Waiting for it avoids canceling the Port before the child actually starts.
    producer = "printf 'partial stdout\\n'; printf 'partial stderr\\n' >&2; "
    standby = "/fixture-bin/sleep 60 & printf 'ready' > /fixture-status; wait"
    partial = b'partial stdout\npartial stderr\n'
    preview = f'Lines 1–2, original bytes [0,{len(partial)}):\n' + partial.decode()
    for cancel in (False, True):
        artifact = spool / ('cancelled' if cancel else 'deadline')
        ready = top / 'ready'
        ready.write_text('')
        script = standby if cancel else producer + standby
        args = command(script, '--bind', ready, '/fixture-status')
        wall = 10000 if cancel else 3000
        start = time.monotonic()
        with port(driver('run-captured', artifact, *args, wall=wall)) as (process, control):
            while True:
                if ready.read_text() == 'ready':
                    children = list(descendants(process.pid))
                    if has_sleeper(children):
                        break
                assert process.poll() is None and time.monotonic() < start + 2, (
                    'standby command never reached readiness', answer(process) if process.poll() is not None else '')
                time.sleep(0.01)
            assert stat.S_IMODE(artifact.stat().st_mode) == 0o600
            if cancel:
                control.close()
            data = answer(process)
        assert time.monotonic() - start < 10, 'driver did not promptly tear down the 60-second command'
        for pid in children:
            assert not Path(f'/proc/{pid}').exists(), f'namespace descendant {pid} survived teardown'
        if cancel:
            assert captured(data, 4, 130, 0, 0, 0) == ''
            assert not artifact.exists(), 'cancelled capture leaked an artifact'
        else:
            assert time.monotonic() - start >= wall / 1000 - 0.1, 'not a wall deadline'
            assert captured(data, 2, 124, len(partial), 2, len(partial)) == preview
            private_artifact(artifact, len(partial))
            assert page(artifact, 1, 2) == f'Output: 2 original lines, {len(partial)} original bytes.\n' + preview
            artifact.unlink()
    print('PASS: true wall deadline retains readable partial output; Port EOF cancels and removes its spool')


def verify_legacy(top, command, driver):
    scratch = top / 'verify'
    scratch.mkdir()
    source = scratch / 'Probe.lean'
    source.write_text('disposable source\n')
    build_out, check_out = b'build output\n', b'checker output\n'
    # Exercise real freeze, substitutions, namespace/mount handoff and legacy
    # phase/split framing without requiring Lean or touching a trusted checker.
    build = command("[[ $(< /frozen) == 'disposable source' ]]; "
                    "printf 'fixture object' > /result.olean; printf 'build output\\n'",
                    '--ro-bind', '@source', '/frozen', '--bind', '@olean', '/result.olean')
    check = command("[[ $(< /statement) == 'fixture statement' ]]; "
                    "[[ $(< /result.olean) == 'fixture object' ]]; printf 'checker output\\n' >&2",
                    '--ro-bind', '@statement', '/statement', '--ro-bind', '@olean', '/result.olean')
    legacy(invoke(driver('verify', scratch, source.name, 'fixture statement', str(len(build)),
                         *build, '--checker', *check)), 0, 0, 2, len(build_out), build_out + check_out)
    assert set(scratch.iterdir()) == {source} and source.read_text() == 'disposable source\n'
    print('PASS: unchanged legacy capped run and Verify build/check phase and split frame')


def exact_display_threshold(top, command, driver):
    for size in (50 * 1024, 50 * 1024 + 512):
        count = size // 512
        lines = [f'{i:03d}:' + 'a' * 507 + '\n' for i in range(count)]
        source = top / 'threshold-input'
        source.write_bytes(''.join(lines).encode('ascii'))
        preview = captured(invoke(driver('run-captured', '', *command(
            '/fixture-bin/cat /threshold', '--ro-bind', source, '/threshold'))),
            0, 0, size, count, 0)
        if size == 50 * 1024:
            assert preview == f'Lines 1–{count}, original bytes [0,{size}):\n' + ''.join(lines)
        else:
            assert 'Preview skipped original bytes' in preview
            assert lines[49] not in preview and lines[0] in preview and lines[-1] in preview
    print('PASS: 50 KiB displays in full; larger output uses bounded head and tail.')


if __name__ == '__main__':
    if sys.argv[1:] or not __debug__ or socket.if_nameindex() != [(1, 'lo')]:
        raise SystemExit('usage (loopback-only network namespace): python3 -B tools/rehearse-indexed-capture-driver.py')
    bwrap = Path(os.environ.get('PNP_BWRAP', ''))
    if not bwrap.is_absolute() or not os.access(bwrap, os.X_OK) or not bwrap.is_file():
        raise SystemExit('set PNP_BWRAP to the pinned absolute Bubblewrap executable')
    if not os.access(DRIVER, os.X_OK):
        raise SystemExit('build .workdir/bin/proof-sandbox-driver from tools/proof_sandbox_driver.c first')
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='indexed-driver-', dir='/tmp') as directory:
        top = Path(directory).resolve()
        spool = top / 'spool'
        spool.mkdir()
        command, driver = launcher(bwrap)
        large_capture(top, spool, command, driver)
        small_capture(spool, command, driver)
        exact_display_threshold(top, command, driver)
        lifecycle(top, spool, command, driver)
        verify_legacy(top, command, driver)
        assert not list(spool.iterdir())
