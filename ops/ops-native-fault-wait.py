#!/usr/bin/env python3
"""One-shot native dispatch fault waiter; does not notify or change dispatch.

Use an append-only source. Rotate by quiescing old writers, renaming in the
same directory, and retaining the old file until the checkpoint switches
inodes. Do not rotate again before that handoff. A file alone cannot prove
continuity after unseen intermediate generations or a byte-identical rewrite.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tempfile
import time
from uuid import uuid4


PAGE = 16
MAX_LINE = 16 * 1024  # Includes the terminating newline.
ANCHOR = MAX_LINE
MAX_STATE = 32 * 1024
MAX_DIRECTORY = 4096
POLL = 0.25
OPERATIONS = {'status', 'binding', 'mode', 'load-lead', 'load-frontier', 'policy',
              'reserve', 'mount', 'begin', 'cancel', 'invoke', 'record', 'lead-inactive'}
BLOCKED = {'owner-or-model', 'native-attachment'}
STAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z')
GAP = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+')
NATIVE_ID = re.compile(r'[A-Za-z0-9_.-]{1,160}')
DIGEST = re.compile(r'[0-9a-f]{64}')
PENDING_ID = re.compile(r'[0-9a-f]{32}')
CONTINUITY = 'source continuity not established; retain state and reconcile the gap'


class Refused(Exception):
    pass


def matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def integer(value):
    return type(value) is int and value >= 0


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def invalid_constant(_):
    raise ValueError


def decode(raw):
    return json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object,
                      parse_constant=invalid_constant)


def projection(row):
    """Validate the native-main envelope and report union; expose only safe fields."""
    at, pid, event = row['at'], row['pid'], row['event']
    if not matches(at, STAMP) or not integer(pid) or not 0 < pid < 2**31:
        raise ValueError
    datetime.fromisoformat(at[:-1] + '+00:00')
    kind = event['state']
    if kind in ('fault', 'dispatched', 'stale'):
        required = kind != 'fault'
        for field in ('gap', 'run', 'job', 'agent'):
            if not required and field not in event:
                continue
            value = event[field]
            if field == 'gap':
                valid = matches(value, GAP) and len(value) <= 160
            elif field == 'run':
                valid = isinstance(value, str) and value.startswith('/')
            else:
                valid = matches(value, NATIVE_ID)
            if not valid:
                raise ValueError
        if kind != 'fault':
            return None
        if event['operation'] not in OPERATIONS:
            raise ValueError
        safe = {'state': kind, 'operation': event['operation']}
        if 'gap' in event:
            safe['gap'] = event['gap']
    elif kind == 'blocked':
        if event['reason'] not in BLOCKED:
            raise ValueError
        safe = {'state': kind, 'reason': event['reason']}
    elif (kind == 'attached' or
          (kind == 'detached' and event['reason'] in ('stopped', 'owner-changed')) or
          (kind == 'policy' and matches(event['revision'], DIGEST))):
        return None
    else:
        raise ValueError
    return {'at': at, 'pid': pid, 'event': safe}


@contextmanager
def open_regular(path, *, missing=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        if not missing:
            raise
        yield None
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused('expected a regular file')
        yield fd
    finally:
        os.close(fd)


@contextmanager
def exclusive(path):
    lock = path.with_name(path.name + '.lock')
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    try:
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
            raise Refused('expected a regular, singly linked state lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('state already has an active waiter or update') from None
        yield
    finally:
        os.close(fd)


def persist(path, state):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            json.dump(state, file, separators=(',', ':'))
            file.write('\n')
            file.flush()
            os.fsync(file.fileno())
            file.close()
            tmp.replace(path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)


def anchor_ends(offset, size):
    return sorted({min(size, ANCHOR), offset, size})


def cursor_valid(cursor):
    return (all(integer(cursor[key]) for key in ('dev', 'ino', 'offset', 'size', 'mtime')) and
            cursor['offset'] <= cursor['size'] and isinstance(cursor['anchors'], list) and
            len(cursor['anchors']) == len(anchor_ends(cursor['offset'], cursor['size'])) and
            all(matches(digest, DIGEST) for digest in cursor['anchors']))


def read_state(path):
    try:
        with open_regular(path) as fd:
            raw = os.read(fd, MAX_STATE + 1)
            if len(raw) > MAX_STATE:
                raise ValueError
        state = decode(raw)
        if type(state['version']) is not int or state['version'] != 1:
            raise Refused('unsupported state version')
        source, cursor, successor, retired, pending = (
            state[key] for key in ('source', 'cursor', 'successor', 'retired', 'pending'))
        if (not Path(source).is_absolute() or not cursor_valid(cursor) or
                (successor is not None and
                 (not cursor_valid(successor) or successor['offset'] != 0 or
                  same_inode(cursor, successor))) or
                (retired is not None and
                 (retired['name'] in ('', '.', '..', Path(source).name) or
                  Path(retired['name']).name != retired['name'] or
                  not cursor_valid(retired['cursor']) or
                  retired['cursor']['offset'] != retired['cursor']['size'] or
                  same_inode(cursor, retired['cursor'])))):
            raise ValueError
        if pending is not None:
            events = pending['events']
            if (set(pending) != {'id', 'events'} or not matches(pending['id'], PENDING_ID) or
                    not isinstance(events, list) or not 0 < len(events) <= PAGE or
                    any(projection(row) != row for row in events)):
                raise ValueError
        return state
    except FileNotFoundError:
        raise Refused('state is missing; initialize explicitly from an overlap boundary') from None
    except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
        raise Refused('invalid state; retain it and reconcile before continuing') from None


def same_inode(left, right):
    return (left['dev'], left['ino']) == (right['dev'], right['ino'])


def is_inode(status, cursor):
    return (status.st_dev, status.st_ino) == (cursor['dev'], cursor['ino'])


def read_exact(fd, start, size):
    raw = os.pread(fd, size, start)
    if len(raw) != size:
        raise Refused(CONTINUITY)
    return raw


def anchors(fd, offset, size):
    return [sha256(read_exact(fd, max(0, end - ANCHOR), min(end, ANCHOR))).hexdigest()
            for end in anchor_ends(offset, size)]


def verify(fd, cursor, *, retired=False):
    status = os.fstat(fd)
    linked = status.st_nlink == 1 or (retired and status.st_nlink == 0)
    if (not is_inode(status, cursor) or not linked or status.st_size < cursor['size'] or
            (status.st_size == cursor['size'] and status.st_mtime_ns != cursor['mtime']) or
            anchors(fd, cursor['offset'], cursor['size']) != cursor['anchors']):
        raise Refused(CONTINUITY)
    return status


def snapshot(fd, status, offset):
    if status.st_nlink != 1 or not 0 <= offset <= status.st_size:
        raise Refused(CONTINUITY)
    cursor = {'dev': status.st_dev, 'ino': status.st_ino, 'offset': offset,
              'size': status.st_size, 'mtime': status.st_mtime_ns,
              'anchors': anchors(fd, offset, status.st_size)}
    verify(fd, cursor)
    return cursor


def scan(fd, cursor, status, *, sealed):
    """Read at most one bounded page; never checkpoint past an incomplete row."""
    offset = cursor['offset']
    raw = read_exact(fd, offset, min(status.st_size - offset, PAGE * MAX_LINE))
    pos, events = 0, []
    for _ in range(PAGE):
        if pos == len(raw):
            break
        end = raw.find(b'\n', pos, pos + MAX_LINE)
        if end == -1:
            if events:
                break  # Deliver earlier rows; the next wait handles this boundary.
            if len(raw) - pos >= MAX_LINE:
                raise Refused('oversized source row; retain state and reconcile')
            if sealed:
                raise Refused('incomplete rotated source row; retain state and reconcile')
            break
        try:
            alert = projection(decode(raw[pos:end]))
        except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
            if events:
                break
            raise Refused('malformed or unsupported source row; retain state and reconcile') from None
        if alert is not None:
            events.append(alert)
        pos = end + 1
    verify(fd, cursor)
    advanced = snapshot(fd, status, offset + pos)
    # Refuse a rewrite of this page that races parsing, not just one at a checkpoint anchor.
    if read_exact(fd, offset, len(raw)) != raw:
        raise Refused(CONTINUITY)
    return advanced, events


def locate_old(source, cursor):
    with os.scandir(source.parent) as entries:
        for i, entry in enumerate(entries):
            if i == MAX_DIRECTORY:
                raise Refused('source directory scan limit reached; retain state and reconcile')
            try:
                status = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (entry.name != source.name and stat.S_ISREG(status.st_mode) and
                    is_inode(status, cursor)):
                return source.with_name(entry.name)
    raise Refused(CONTINUITY)


def check_retired(source, retired):
    if retired is not None:
        archive = source.with_name(retired['name'])
        with open_regular(archive, missing=True) as fd:
            if fd is not None and is_inode(os.fstat(fd), retired['cursor']):
                if verify(fd, retired['cursor'], retired=True).st_size != retired['cursor']['size']:
                    raise Refused('retired source received a late write; retain state and reconcile')


def examine(state):
    source = Path(state['source'])
    cursor, successor = state['cursor'], state['successor']
    check_retired(source, state['retired'])
    with open_regular(source, missing=True) as head:
        if head is not None and is_inode(os.fstat(head), cursor):
            if successor is not None:
                raise Refused(CONTINUITY)
            advanced, events = scan(head, cursor, verify(head, cursor), sealed=False)
        else:
            if head is None:
                if successor is not None:
                    raise Refused(CONTINUITY)
            else:
                status = os.fstat(head) if successor is None else verify(head, successor)
                successor = snapshot(head, status, 0)
            old = locate_old(source, cursor)
            with open_regular(old) as fd:
                status = verify(fd, cursor)
                advanced, events = scan(fd, cursor, status, sealed=head is not None)
                if head is not None:
                    # Never commit a successor different from the one observed while
                    # draining. A missing head is allowed only before one is observed.
                    with open_regular(source) as current:
                        verify(current, successor)
                    if not events and advanced['offset'] == status.st_size:
                        latest = verify(fd, advanced)
                        if latest.st_size == status.st_size:
                            state['retired'] = {'name': old.name, 'cursor': advanced}
                            advanced, successor = successor, None
    return advanced, successor, events


def wait(path, state):
    while state['pending'] is None:
        old_cursor, old_successor = state['cursor'], state['successor']
        cursor, successor, events = examine(state)
        state['cursor'], state['successor'] = cursor, successor
        if events:
            state['pending'] = {'id': uuid4().hex, 'events': events}
        if cursor != old_cursor or successor != old_successor or events:
            persist(path, state)
        if not events and same_inode(cursor, old_cursor) and cursor['offset'] == old_cursor['offset']:
            time.sleep(POLL)
    pending = state['pending']
    return {'pending': pending['id'], 'count': len(pending['events'])}


def absolute_leaf(path):
    return path.parent.resolve(strict=True) / path.name


def initialize(path, source, offset):
    if os.path.lexists(path):
        raise Refused('state already exists; no automatic reset')
    with open_regular(source) as fd:
        status = os.fstat(fd)
        if offset < 0 or offset > status.st_size or (offset and read_exact(fd, offset - 1, 1) != b'\n'):
            raise Refused('overlap offset must point to a complete-line boundary in the source')
        cursor = snapshot(fd, status, offset)
    persist(path, {'version': 1, 'source': str(source), 'cursor': cursor, 'successor': None,
                   'retired': None, 'pending': None})


def print_json(value):
    print(json.dumps(value, separators=(',', ':')), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True, help='file in the private Ops state directory')
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init', help='explicitly bootstrap from a chosen physical overlap boundary')
    init.add_argument('--source', type=Path, required=True, help='native dispatch JSONL path')
    init.add_argument('--offset', type=int, required=True, help='byte offset at the start of a line (0 replays all)')
    commands.add_parser('wait', help='exit after one alert page is durably pending')
    commands.add_parser('pending', help='read the pending page without advancing')
    ack = commands.add_parser('ack', help='acknowledge an exact pending page after handling it')
    ack.add_argument('id')
    args = parser.parse_args()
    try:
        path = absolute_leaf(args.state)
        if args.command == 'init':
            args.source = absolute_leaf(args.source)
            if args.source in (path, path.with_name(path.name + '.lock')):
                raise Refused('source and state paths must differ')
        if args.command == 'pending':
            print_json(read_state(path)['pending'])
        else:
            with exclusive(path):
                if args.command == 'init':
                    initialize(path, args.source, args.offset)
                else:
                    state = read_state(path)
                    if args.command == 'ack':
                        pending = state['pending']
                        if pending is None or pending['id'] != args.id:
                            raise Refused('ID is not the pending page; no ACK recorded')
                        state['pending'] = None
                        persist(path, state)
                        print_json({'ack': args.id})
                    else:
                        print_json(wait(path, state))
    except Refused as exc:
        print(f'ops native fault wait: {exc}', file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, OverflowError):
        print('ops native fault wait: cannot safely access source or state; retain state and reconcile',
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


def terminate(signum, _frame):
    raise SystemExit(128 + signum)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, terminate)
    sys.exit(main())
