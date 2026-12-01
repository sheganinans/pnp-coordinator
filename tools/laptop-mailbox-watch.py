#!/usr/bin/env python3
"""Settle one session-owned Omp job when an explicit EC2 wakeup arrives."""
import ctypes
import errno
import fcntl
import json
from itertools import chain
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time

VALID_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z')
ALERT_PREFIX = 'laptop-alert-'
ROLLOUT_PREFIX = 'ops-rollout-wakeup-'
ROLES = ('lead', 'ops')


def eligible(role, ident, kind=None):
    if role not in ROLES or not VALID_ID.fullmatch(ident):
        return False
    if ident.startswith(ALERT_PREFIX) and len(ident) > len(ALERT_PREFIX):
        return True
    return (role == 'ops' and ident.startswith(ROLLOUT_PREFIX)
            and len(ident) > len(ROLLOUT_PREFIX) and kind in (None, 'handoff'))


def remote():
    mailbox = runpy.run_path('/usr/local/lib/pnp-coordination/coord_mail.py')
    paths = {role: mailbox['ROOT'] / role for role in ROLES}
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), 'inotify_init1')
    try:
        # Watch before scanning so an atomic publish between scan and wait is not lost.
        for base in paths.values():
            if libc.inotify_add_watch(fd, os.fsencode(base), 0x100 | 0x80 | 0x400 | 0x800) < 0:
                raise OSError(ctypes.get_errno(), f'inotify_add_watch {base}')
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
                    print(json.dumps({'event': 'alert', **row}, ensure_ascii=True), flush=True)
                    delivered.add(key)
            if not os.read(fd, 16384) or any(not p.is_dir() for p in paths.values()):
                raise RuntimeError('mailbox watch stopped')
    finally:
        os.close(fd)


def local(ack=None):
    me = Path(__file__).resolve()
    os.umask(0o077)
    work = Path.cwd() / '.workdir/laptop-alerts'
    config = (work.parent / 'ec2/ssh_config').resolve(strict=True)
    work.mkdir(mode=0o700, exist_ok=True)
    with (work / 'watch.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                raise SystemExit('One laptop mailbox watcher is already active.') from None
            raise
        with (work / 'seen.jsonl').open('a+', encoding='utf-8') as journal:
            journal.seek(0)
            seen = {(x['sender'], x['id']) for x in map(json.loads, journal) if isinstance(x, dict)}
            if ack is not None:
                if not eligible(*ack):
                    raise SystemExit('expected an alert sender and exact wakeup ID')
                if ack not in seen:
                    journal.write(json.dumps(dict(sender=ack[0], id=ack[1])) + '\n')
                    journal.flush()
                    os.fsync(journal.fileno())
                print(json.dumps(dict(handled=ack[1], sender=ack[0])))
                return
            delay = 2
            print('LAPTOP_WAITER_ARMED', file=sys.stderr, flush=True)
            command = ['ssh','-F',str(config),'-o','BatchMode=yes','-o','ConnectTimeout=8',
                       '-o','ServerAliveInterval=10','-o','ServerAliveCountMax=3','pnp-ec2',
                       'exec "$HOME/.local/state/pnp/runtime/python/bin/python3" -u -B - --remote']
            while True:
                with me.open('rb') as source, subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE,
                                                                text=True, encoding='utf-8') as session:
                    stream = session.stdout
                    assert stream is not None
                    for line in stream:
                        row = json.loads(line)
                        if row == {'event': 'ready'}:
                            delay = 2
                            print('LAPTOP_WAITER_CONNECTED', file=sys.stderr, flush=True)
                            continue
                        key = row['sender'], row['id']
                        if row['event'] != 'alert' or not eligible(*key, row.get('kind', '')):
                            raise ValueError('invalid alert frame from pinned EC2 host')
                        delay = 2
                        if key in seen:
                            continue
                        # A successful finite job wakes the owning session. Only
                        # the handling turn marks the ID; an unhandled result
                        # can be replayed after a crash or manual resume.
                        print('LAPTOP_ALERT ' + json.dumps(row, ensure_ascii=True, separators=(',', ':')), flush=True)
                        session.terminate()
                        return
                    session.wait()
                time.sleep(delay)
                delay = min(delay * 2, 30)


if __name__ == '__main__':
    if sys.argv[1:] == ['--remote']:
        remote()
    elif not sys.argv[1:]:
        local()
    elif len(sys.argv) == 4 and sys.argv[1] == '--ack':
        local((sys.argv[2], sys.argv[3]))
    else:
        raise SystemExit('usage: laptop-mailbox-watch.py [--ack SENDER ID]')
