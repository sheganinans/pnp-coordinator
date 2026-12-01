#!/usr/bin/env python3
"""Read explicit EC2 mailbox wakeups without acknowledging delivery."""
from contextlib import contextmanager
import ctypes
import errno
import fcntl
import json
from itertools import chain
import os
from pathlib import Path
import re
import runpy
import select
import signal
import stat
import struct
import subprocess
import sys
import time

VALID_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z')
ALERT_PREFIX = 'laptop-alert-'
ROLLOUT_PREFIX = 'ops-rollout-wakeup-'
ROLES = ('lead', 'ops')
UNSPECIFIED_KIND = object()
MAX_FRAME = 32768
MAX_SEEN_LINE = 128
IN_CREATE, IN_MOVED_TO = 0x100, 0x80
IN_DELETE_SELF, IN_MOVE_SELF = 0x400, 0x800
IN_UNMOUNT, IN_Q_OVERFLOW, IN_IGNORED = 0x2000, 0x4000, 0x8000
INOTIFY_EVENT = struct.Struct('iIII')


def eligible(role, ident, kind=UNSPECIFIED_KIND):
    if role not in ROLES or not isinstance(ident, str) or not VALID_ID.fullmatch(ident):
        return False
    if ident.startswith(ALERT_PREFIX) and len(ident) > len(ALERT_PREFIX):
        return True
    return (role == 'ops' and ident.startswith(ROLLOUT_PREFIX)
            and len(ident) > len(ROLLOUT_PREFIX) and (kind is UNSPECIFIED_KIND or kind == 'handoff'))


def remote(metadata_only=False):
    mailbox = runpy.run_path('/usr/local/lib/pnp-coordination/coord_mail.py')
    paths = {role: mailbox['ROOT'] / role for role in ROLES}
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), 'inotify_init1')
    try:
        # Watch before scanning so an atomic publish between scan and wait is not lost.
        for base in paths.values():
            mask = IN_CREATE | IN_MOVED_TO | IN_DELETE_SELF | IN_MOVE_SELF
            if libc.inotify_add_watch(fd, os.fsencode(base), mask) < 0:
                raise OSError(ctypes.get_errno(), f'inotify_add_watch {base}')
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        # The source arrived through stdin, which is already at EOF. Watch the
        # SSH output pipe instead so an idle scanner exits on channel teardown.
        output = sys.stdout.fileno()
        poller.register(output, 0)
        print('{"event":"ready"}', flush=True)
        delivered = set()
        while True:
            for role, base in paths.items():
                explicit = base.glob(ALERT_PREFIX + '*.json')
                rollout = base.glob(ROLLOUT_PREFIX + '*.json') if role == 'ops' else ()
                for path in sorted(chain(explicit, rollout)):
                    key = role, path.stem
                    if key in delivered or not eligible(*key):
                        continue
                    row = mailbox['load'](path)
                    if row is None:
                        continue
                    if row.get('id') != path.stem or row.get('sender') != role:
                        raise ValueError(f'mismatched mailbox identity for {path.name}')
                    if not eligible(*key, row.get('kind', '')):
                        continue
                    if metadata_only:
                        frame = dict(event='alert', sender=role, id=path.stem,
                                     kind='handoff' if row.get('kind') == 'handoff' else '')
                    else:
                        frame = {'event': 'alert', **row}
                    print(json.dumps(frame, ensure_ascii=True), flush=True)
                    delivered.add(key)
            if any(ready_fd == output for ready_fd, _ in poller.poll()):
                return
            events = os.read(fd, 16384)
            if not events:
                raise RuntimeError('mailbox watch stopped')
            offset = 0
            while offset < len(events):
                _, mask, _, name_length = INOTIFY_EVENT.unpack_from(events, offset)
                if mask & (IN_DELETE_SELF | IN_MOVE_SELF | IN_UNMOUNT | IN_Q_OVERFLOW | IN_IGNORED):
                    raise RuntimeError('mailbox watch invalidated')
                offset += INOTIFY_EVENT.size + name_length
    finally:
        os.close(fd)


def state_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise SystemExit(f'Expected an owner-private regular file: {path}')
        return os.fdopen(fd, 'a+b')
    except BaseException:
        os.close(fd)
        raise


def read_seen(journal, seen):
    while True:
        line = journal.readline(MAX_SEEN_LINE + 1)
        if not line:
            return False
        if len(line) > MAX_SEEN_LINE:
            raise SystemExit('Invalid line in the laptop mailbox acknowledgment journal.')
        if not line.endswith(b'\n'):
            # A killed writer can leave a trailing fragment. It is not an ack.
            journal.seek(-len(line), os.SEEK_END)
            return True
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            raise SystemExit('Invalid line in the laptop mailbox acknowledgment journal.') from None
        if not isinstance(row, dict) or not eligible(row.get('sender'), row.get('id')):
            raise SystemExit('Invalid line in the laptop mailbox acknowledgment journal.')
        seen.add((row['sender'], row['id']))


def refresh_seen(lock, journal, seen):
    fcntl.flock(lock, fcntl.LOCK_SH)
    try:
        read_seen(journal, seen)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def acknowledge(work, lock, journal, key):
    fcntl.flock(lock, fcntl.LOCK_EX)
    journal.seek(0)
    seen = set()
    if read_seen(journal, seen):
        journal.truncate(journal.tell())
    if key not in seen:
        journal.write((json.dumps(dict(sender=key[0], id=key[1])) + '\n').encode('ascii'))
    journal.flush()
    os.fsync(journal.fileno())
    sync_directory(work)
    sync_directory(work.parent)
    fcntl.flock(lock, fcntl.LOCK_UN)
    print(json.dumps(dict(handled=key[1], sender=key[0])), flush=True)


def read_frame(pipe):
    line = pipe.readline(MAX_FRAME + 1)
    if not line:
        return None
    if len(line) > MAX_FRAME or not line.endswith(b'\n'):
        raise ValueError('unterminated or oversized alert frame')
    row = json.loads(line.decode('utf-8'))
    if row == {'event': 'ready'}:
        return row
    if (not isinstance(row, dict) or row.get('event') != 'alert'
            or not eligible(row.get('sender'), row.get('id'), row.get('kind', ''))):
        raise ValueError('invalid alert frame')
    return row


def terminate(*_):
    raise SystemExit(128 + signal.SIGTERM)


def stop_with_parent():
    if sys.platform != 'linux':
        return
    parent = os.getppid()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), 'PR_SET_PDEATHSIG')
    # Omp spawns Python directly and owns the read end. This also detects
    # adoption before the first getppid(), even under a Linux subreaper.
    poller = select.poll()
    poller.register(sys.stdout.fileno(), 0)
    if os.getppid() != parent or poller.poll(0):
        terminate()


def stop_session(session):
    if session.poll() is None:
        session.terminate()
        try:
            session.wait(timeout=5)
        except subprocess.TimeoutExpired:
            session.kill()
            session.wait()


@contextmanager
def ssh_session(command, source):
    pending = False

    def defer(*_):
        nonlocal pending
        pending = True

    # A SIGTERM during Popen must not abandon a child before we can reap it.
    signal.signal(signal.SIGTERM, defer)
    try:
        with subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE) as session:
            try:
                signal.signal(signal.SIGTERM, terminate)
                if pending:
                    terminate()
                yield session
            finally:
                signal.signal(signal.SIGTERM, defer)
                stop_session(session)
    finally:
        signal.signal(signal.SIGTERM, terminate)
    if pending:
        terminate()


def watch(work, lock, journal, streaming):
    me = Path(__file__).resolve()
    config = (work.parent / 'ec2/ssh_config').resolve(strict=True)
    remote_command = 'exec "$HOME/.local/state/pnp/runtime/python/bin/python3" -u -B - --remote'
    if streaming:
        remote_command += ' --stream'
    command = ['ssh', '-F', str(config), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
               '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=3', 'pnp-ec2',
               remote_command]
    journal.seek(0)
    seen = set()
    delivered = set()
    delay = 2
    print('LAPTOP_WAITER_ARMED', file=sys.stderr, flush=True)
    while True:
        refresh_seen(lock, journal, seen)
        connected_at = None
        with me.open('rb') as source, ssh_session(command, source) as session:
            while True:
                try:
                    row = read_frame(session.stdout)
                except (OSError, ValueError, RecursionError):
                    print('LAPTOP_WAITER_INVALID_STREAM', file=sys.stderr, flush=True)
                    break
                if row is None:
                    break
                if row['event'] == 'ready':
                    connected_at = time.monotonic()
                    print('LAPTOP_WAITER_CONNECTED', file=sys.stderr, flush=True)
                    continue
                key = row['sender'], row['id']
                if key in delivered or key in seen:
                    continue
                refresh_seen(lock, journal, seen)
                if key in seen:
                    continue
                if streaming:
                    print(json.dumps(dict(sender=key[0], id=key[1]), separators=(',', ':')), flush=True)
                    delivered.add(key)
                else:
                    print('LAPTOP_ALERT ' + json.dumps(row, ensure_ascii=True, separators=(',', ':')), flush=True)
                    return
        if connected_at is not None and time.monotonic() - connected_at >= 30:
            delay = 2
        print(f'LAPTOP_WAITER_RECONNECTING in {delay}s', file=sys.stderr, flush=True)
        time.sleep(delay)
        delay = min(delay * 2, 30)


def local(ack=None, streaming=False):
    if ack is not None and not eligible(*ack):
        raise SystemExit('expected an alert sender and exact wakeup ID')
    os.umask(0o077)
    work = Path.cwd() / '.workdir/laptop-alerts'
    work.mkdir(mode=0o700, exist_ok=True)
    info = work.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise SystemExit(f'Expected an owner-private 0700 directory: {work}')

    if ack is not None:
        with state_file(work / 'seen.lock') as lock, state_file(work / 'seen.jsonl') as journal:
            acknowledge(work, lock, journal, ack)
        return

    # Let normal termination unwind the SSH reader before releasing watch.lock.
    signal.signal(signal.SIGTERM, terminate)
    if streaming:
        stop_with_parent()
    with state_file(work / 'watch.lock') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                raise SystemExit('One laptop mailbox watcher is already active.') from None
            raise
        with state_file(work / 'seen.lock') as seen_lock, state_file(work / 'seen.jsonl') as journal:
            watch(work, seen_lock, journal, streaming)


if __name__ == '__main__':
    if sys.argv[1:] == ['--remote']:
        remote()
    elif sys.argv[1:] == ['--remote', '--stream']:
        remote(metadata_only=True)
    elif not sys.argv[1:]:
        local()
    elif sys.argv[1:] == ['--stream']:
        local(streaming=True)
    elif len(sys.argv) == 4 and sys.argv[1] == '--ack':
        local((sys.argv[2], sys.argv[3]))
    else:
        raise SystemExit('usage: laptop-mailbox-watch.py [--stream | --ack SENDER ID]')
