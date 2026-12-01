#!/usr/bin/env python3
"""Read explicit laptop alerts from both installed, credential-free EC2 mail lanes."""
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time

PREFIX = 'laptop-alert-'
VALID_ID = re.compile(r'laptop-alert-[a-z0-9-]{1,51}\Z')
ROLES = ('lead', 'ops')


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
                for path in sorted(base.glob(PREFIX + '*.json')):
                    key = role, path.stem
                    if key in delivered or not VALID_ID.fullmatch(path.stem):
                        continue
                    row = mailbox['load'](path)
                    if row is None:
                        continue
                    if row.get('id') != path.stem or row.get('sender') != role:
                        raise ValueError(f'mismatched mailbox identity for {path.name}')
                    print(json.dumps({'event': 'alert', **row}, ensure_ascii=True), flush=True)
                    delivered.add(key)
            if not os.read(fd, 16384) or any(not p.is_dir() for p in paths.values()):
                raise RuntimeError('mailbox watch stopped')
    finally:
        os.close(fd)


def local():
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
            delay = 2
            print('LAPTOP_WATCHER_ARMED', flush=True)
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
                            print('LAPTOP_WATCHER_CONNECTED', flush=True)
                            continue
                        key = row['sender'], row['id']
                        if row['event'] != 'alert' or key[0] not in ROLES or not VALID_ID.fullmatch(key[1]):
                            raise ValueError('invalid alert frame from pinned EC2 host')
                        delay = 2
                        if key in seen:
                            continue
                        # The ordinary mailbox stays authoritative; this watcher never acknowledges or mutates it.
                        print('LAPTOP_ALERT ' + json.dumps(row, ensure_ascii=True, separators=(',', ':')), flush=True)
                        journal.write(json.dumps(dict(sender=key[0], id=key[1])) + '\n')
                        journal.flush()
                        os.fsync(journal.fileno())
                        seen.add(key)
                    session.wait()
                time.sleep(delay)
                delay = min(delay * 2, 30)


if __name__ == '__main__':
    if sys.argv[1:] == ['--remote']:
        remote()
    elif not sys.argv[1:]:
        local()
    else:
        raise SystemExit('usage: watch.py')
