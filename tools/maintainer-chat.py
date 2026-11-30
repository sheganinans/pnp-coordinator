#!/usr/bin/env python3
"""Talk directly to the Gleam maintainer over its owner-private local socket."""

import argparse
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
import time
from collections import deque

FRAME = struct.Struct('>I')
LIMIT = 4 * 1024 * 1024
TARGET = 'persistent:maintainer'


class ConsoleError(Exception):
    pass


def plain(text):
    return ''.join(c if c.isprintable() or c == '\n' else ' ' for c in text)


def private_socket(state):
    state = state.resolve(strict=True)
    path = state / 'operator.sock'
    root, endpoint = state.stat(), path.lstat()
    if not (stat.S_ISDIR(root.st_mode) and stat.S_IMODE(root.st_mode) == 0o700
            and stat.S_ISSOCK(endpoint.st_mode) and stat.S_IMODE(endpoint.st_mode) == 0o600
            and root.st_uid == endpoint.st_uid == os.geteuid()):
        raise ConsoleError('expected the owner-private Gleam state and socket')
    return path


def request(path, command, **fields):
    body = json.dumps({'command': command, **fields}, ensure_ascii=False).encode()
    if len(body) > LIMIT:
        raise ConsoleError('message is too long')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(10)
        conn.connect(str(path))
        conn.sendall(FRAME.pack(len(body)) + body)
        with conn.makefile('rb') as stream:
            prefix = stream.read(FRAME.size)
            if len(prefix) != FRAME.size:
                raise ConsoleError('no complete reply from Gleam')
            size, = FRAME.unpack(prefix)
            if not 0 < size <= LIMIT:
                raise ConsoleError('invalid Gleam reply size')
            reply = stream.read(size)
            if len(reply) != size:
                raise ConsoleError('incomplete Gleam reply')
    row = json.loads(reply)
    if not isinstance(row, dict):
        raise ConsoleError('invalid Gleam reply')
    if row.get('ok') is not True or 'data' not in row:
        error = row.get('error')
        raise ConsoleError(plain(error)[:200] if isinstance(error, str) else 'request not confirmed')
    return row['data']


def maintainer(path):
    after = ''
    while True:
        page = request(path, 'peers', after=after)
        for peer in page['peers']:
            if peer['name'] == 'maintainer' and type(peer['id']) is int and peer['id'] > 0:
                return peer['id']
        if not page['more']:
            raise ConsoleError('no maintainer is registered on this generation')
        cursor = page['cursor']
        if not isinstance(cursor, str) or cursor <= after:
            raise ConsoleError('maintainer directory cursor did not advance')
        after = cursor


def inbox(path, agent, after):
    # Reports are self-addressed by the native PersistentReport transition.
    # Advance past input and internal notices without rendering them as replies.
    reports = deque(maxlen=8)
    for _ in range(32):
        rows = request(path, 'inbox', target=TARGET, after=after)
        if not isinstance(rows, list):
            raise ConsoleError('invalid maintainer inbox')
        for row in rows:
            message_id = row['id']
            if type(message_id) is not int or message_id <= after:
                raise ConsoleError('maintainer inbox cursor did not advance')
            after = message_id
            if row['sender'] == agent and isinstance(row['body'], str):
                reports.append(plain(row['body']))
        if len(rows) < 8:
            break
    return after, reports


def display(reports):
    for report in reports:
        print(f'\nmaintainer> {report}\n', flush=True)


def chat(path):
    agent = maintainer(path)
    cursor, reports = inbox(path, agent, 0)
    print(f'Connected directly to Gleam {TARGET} (agent {agent}).')
    print('Type a message. /read shows new reports, /wait waits for a report, /exit closes the console.')
    if reports:
        display([reports[-1]])
    while True:
        try:
            text = input('you> ').strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if text == '/exit':
            return 0
        if not text:
            continue
        if text == '/read':
            cursor, reports = inbox(path, agent, cursor)
            if reports:
                display(reports)
            else:
                print('No new report.')
            continue
        if text != '/wait':
            if text.startswith('/'):
                print('Commands: /read, /wait, /exit')
                continue
            try:
                request(path, 'send', target=TARGET, text=text)
            except (ConsoleError, OSError, ValueError, KeyboardInterrupt):
                print('Delivery not confirmed. Do not resend blindly; inspect the native inbox.')
                continue
        print('Waiting for the next maintainer report (Ctrl-C returns to the prompt).')
        deadline = time.monotonic() + 180
        try:
            while time.monotonic() < deadline:
                cursor, reports = inbox(path, agent, cursor)
                if reports:
                    display(reports)
                    break
                time.sleep(2)
            else:
                print('No report yet. Use /wait to continue without resending.')
        except KeyboardInterrupt:
            print('\nStill available with /wait; no message was resent.')
        except (ConsoleError, OSError, ValueError, KeyError, TypeError):
            print('Cannot read reports now. Use /wait to reconnect without resending.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('state', type=Path, help='managed state that owns persistent:maintainer')
    args = parser.parse_args()
    try:
        return chat(private_socket(args.state))
    except (ConsoleError, OSError, ValueError, KeyError, TypeError) as error:
        print(f'Gleam maintainer console unavailable: {plain(str(error))[:240]}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
