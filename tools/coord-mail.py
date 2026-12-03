#!/usr/bin/env python3
"""Local, durable mailbox for Proof Ops and its producers."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time


ROOT = Path('/var/lib/pnp-coordination/mailbox')
KINDS = {
    'lead': ('handoff', 'priority', 'finding', 'decision', 'receipt'),
    'ops': ('handoff', 'result', 'blocker', 'escalation', 'receipt'),
    'tree-shadow': ('finding',),
}
ID = re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z')
LIMIT = 4096


def message_id(value):
    if not ID.fullmatch(value):
        raise argparse.ArgumentTypeError('expected a lowercase ASCII ID of up to 64 characters')
    return value


def checked_text(value):
    if not value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise argparse.ArgumentTypeError('expected nonempty single-line text without control characters')
    return value


def load(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f'{path.name}: expected a regular file')
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError(f'{path.name}: record too large')
    row = json.loads(data)
    if not isinstance(row, dict):
        raise ValueError(f'{path.name}: expected an object')
    return row


def publish(path, record):
    row = {**record, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    body = (json.dumps(row, ensure_ascii=True, sort_keys=True) + '\n').encode()
    if len(body) > LIMIT:
        raise ValueError('record too large; send a short finding and a pinned reference')
    fd, tmp = tempfile.mkstemp(prefix='.write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            existing = load(path)
            if existing is None or {k: v for k, v in existing.items() if k != 'at'} != record:
                raise ValueError(f'{path.name}: ID already used for different content') from None
        # Sync even on an exact retry: an earlier sender may have died after link.
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        os.unlink(tmp)


def pending(mine, peers):
    return sorted({
        path.stem for sender, peer in peers for path in peer.glob('*.json')
        if ID.fullmatch(path.stem) and path.stem.startswith('tree-shadow-') == (sender == 'tree-shadow')
        and not (mine / f'{path.stem}.ack').exists()
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default=ROOT, type=Path, help='mailbox root (alternate for smoke tests)')
    parser.add_argument('role', choices=KINDS)
    sub = parser.add_subparsers(dest='command', required=True)
    send = sub.add_parser('send', help='persist one message; exact retries keep the same ID')
    send.add_argument('id', type=message_id)
    send.add_argument('kind', choices=sorted({kind for kinds in KINDS.values() for kind in kinds}))
    send.add_argument('summary', type=checked_text)
    send.add_argument('--ref', required=True, type=checked_text, help='pinned source or durable evidence reference')
    send.add_argument('--action', required=True, type=checked_text, help='next decision or "none"')
    send.add_argument('--reply-to', type=message_id, help='ID of a message from the other session')
    sub.add_parser('inbox', help='list incoming IDs without a recorded review')
    sub.add_parser('wait', help='return incoming IDs; run once as an async Omp job, without notify')
    sub.add_parser('outbox', help='list sent IDs and which have been reviewed')
    read = sub.add_parser('read', help='read a specific incoming message without acknowledging it')
    read.add_argument('id', type=message_id)
    ack = sub.add_parser('ack', help='record the decision after review; safe to retry exactly')
    ack.add_argument('id', type=message_id)
    ack.add_argument('decision', type=checked_text)
    args = parser.parse_args()
    peer_role = 'lead' if args.role == 'ops' else 'ops'
    mine, peer = args.root / args.role, args.root / peer_role
    incoming = [(peer_role, peer)]
    if args.role == 'ops':
        incoming.append(('tree-shadow', args.root / 'tree-shadow'))
    try:
        if not (mine.is_dir() and peer.is_dir()):
            raise ValueError('both installed role directories are required')
        if args.command == 'send':
            if args.kind not in KINDS[args.role]:
                raise ValueError(f'{args.role} cannot send {args.kind}')
            if args.id.startswith('tree-shadow-') != (args.role == 'tree-shadow'):
                raise ValueError('tree-shadow- IDs are reserved for the tree observer')
            if args.reply_to and load(peer / f'{args.reply_to}.json') is None:
                raise ValueError('reply-to ID does not exist in the peer outbox')
            record = dict(id=args.id, sender=args.role, kind=args.kind, summary=args.summary,
                          ref=args.ref, action=args.action, reply_to=args.reply_to)
            publish(mine / f'{args.id}.json', record)
            value = {'sent': args.id}
        elif args.command in ('inbox', 'wait'):
            value = pending(mine, incoming)
            while args.command == 'wait' and not value:
                time.sleep(1)
                value = pending(mine, incoming)
        elif args.command == 'outbox':
            value = {path.stem: load(peer / f'{path.stem}.ack') for path in sorted(mine.glob('*.json'))
                     if ID.fullmatch(path.stem)}
        else:
            record = None
            for sender, directory in incoming:
                if args.role == 'ops' and args.id.startswith('tree-shadow-') != (sender == 'tree-shadow'):
                    continue
                record = load(directory / f'{args.id}.json')
                if record is not None and record.get('id') == args.id and record.get('sender') == sender:
                    break
            else:
                raise ValueError('no matching incoming record')
            if args.command == 'ack':
                publish(mine / f'{args.id}.ack', dict(id=args.id, reviewer=args.role, decision=args.decision))
                value = {'reviewed': args.id}
            else:
                value = record
        print(json.dumps(value, ensure_ascii=True, sort_keys=True))
    except (OSError, ValueError) as error:
        parser.exit(1, f'coordination: {error}\n')


if __name__ == '__main__':
    main()
