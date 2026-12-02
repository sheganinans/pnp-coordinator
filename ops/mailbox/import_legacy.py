#!/usr/bin/env python3
"""Import three frozen local spool copies into one private, unactivated staging tree."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import pnp_mailbox_protocol as protocol


COORDINATION = Path('/var/lib/pnp-coordination')
LAPTOP_OUTBOX = Path('.local/state/omp-research/laptop-outbox')
LIVE_ROOTS = (COORDINATION / 'mail-v1', COORDINATION / 'mailbox', COORDINATION / 'peer-mail',
              Path('/home/ace') / LAPTOP_OUTBOX, Path.home() / LAPTOP_OUTBOX)
ROLES = ('lead', 'laptop', 'ops', 'research')
PEER_ROUTES = (('ops', 'research'), ('lead', 'research'),
               ('research', 'ops'), ('research', 'lead'))
SOURCE_LIMITS = {'main-local': 4096, 'main-peer': 8192, 'research-laptop': 16384}
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
DIRECTORY_PATH = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
REGULAR = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
LAPTOP_TEMP = re.compile(r'tmp[a-z0-9_]{8}')  # tempfile.NamedTemporaryFile's default name


class ImportFailure(ValueError):
    """A diagnostic safe to print without exposing record IDs, paths, or contents."""


def absolute(path):
    # Collapse the special double-leading-slash spelling as well on Linux.
    return Path('/', *Path(os.path.abspath(path)).parts[1:])


def overlaps(first, second):
    return first == second or first in second.parents or second in first.parents


@contextmanager
def open_directory(path):
    """Pin the path without following symlinks, including in its parents."""
    parts = path.parts[1:]
    fd = os.open('/', DIRECTORY_PATH if parts else DIRECTORY)
    try:
        for index, name in enumerate(parts, start=1):
            child = os.open(name, DIRECTORY if index == len(parts) else DIRECTORY_PATH, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def subdirectory(fd, name):
    child = os.open(name, DIRECTORY, dir_fd=fd)
    try:
        yield child
    finally:
        os.close(child)


def directory_entries(fd, source, folders=()):
    names = set(os.listdir(fd))
    if not names.issuperset(folders):
        raise ImportFailure('missing expected legacy directory')
    for name in sorted(names.difference(folders)):
        if not name.lower().endswith(('.json', '.ack')) and (
            name.startswith('.write-') or (source == 'research-laptop' and LAPTOP_TEMP.fullmatch(name))
        ):
            continue
        yield name


def require_folders(fd, source, folders):
    if next(directory_entries(fd, source, folders), None) is not None:
        raise ImportFailure('unexpected entry alongside legacy directories')


def load_bytes(fd, name, limit):
    descriptor = os.open(name, REGULAR, dir_fd=fd)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ImportFailure('legacy record is not a regular file')
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ImportFailure('legacy record exceeds its source limit')
    return raw


def unique_object(pairs):
    row = {}
    for key, value in pairs:
        if key in row:
            raise ImportFailure('duplicate key in legacy record')
        row[key] = value
    return row


def decode(raw, required, optional):
    row = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object)
    if not isinstance(row, dict) or not required <= row.keys() <= required | optional:
        raise ImportFailure('unexpected legacy record fields')
    return row


def normalize(raw, source, key, suffix):
    sender, recipient, message_id = key
    identity = dict(id=message_id, sender=sender, recipient=recipient)
    if suffix == '.json':
        required = {'id', 'sender', 'summary', 'ref'}
        if source == 'main-peer':
            required.add('recipient')
        legacy_fields = {'reply_to', 'kind', 'action'}
        optional = legacy_fields | {'at'} if source == 'main-local' else {'at'}
        row = decode(raw, required, optional)
        if any(row[field] != identity[field] for field in required & identity.keys()):
            raise ImportFailure('legacy message does not match its route or filename')
        canonical = dict(identity, summary=row['summary'], ref=row['ref'], at=row.get('at'),
                         reply_to=row.get('reply_to'), kind=row.get('kind'), action=row.get('action'))
        valid = protocol.is_message
    else:
        if source == 'research-laptop':
            if raw:
                raise ImportFailure('legacy Laptop acknowledgment marker is not empty')
            row = {}
        elif source == 'main-local':
            row = decode(raw, {'id', 'reviewer'}, {'decision', 'at'})
            if row['id'] != message_id or row['reviewer'] != recipient:
                raise ImportFailure('legacy acknowledgment does not match its route or filename')
        else:
            row = decode(raw, set(identity), {'at'})
            if any(row[field] != value for field, value in identity.items()):
                raise ImportFailure('legacy acknowledgment does not match its route or filename')
        canonical = dict(identity, decision=row.get('decision'), at=row.get('at'))
        valid = protocol.is_ack
    if not valid(canonical, sender, recipient, message_id):
        raise ImportFailure('invalid legacy record values')
    return canonical


def collect(fd, source, route, suffixes, records, *, reverse_acks=False):
    for name in directory_entries(fd, source):
        message_id, suffix = os.path.splitext(name)
        if suffix not in suffixes or not protocol.valid_id(message_id):
            raise ImportFailure('unexpected or malformed legacy entry')
        direction = route[::-1] if reverse_acks and suffix == '.ack' else route
        key = (*direction, message_id)
        raw = load_bytes(fd, name, SOURCE_LIMITS[source])
        previous = records[suffix].get(key)
        if previous is not None:
            if previous[0] != raw:
                raise ImportFailure('duplicate routed record has different bytes')
            continue
        canonical = normalize(raw, source, key, suffix)
        body = protocol.encode(canonical) + b'\n'
        if len(body) > protocol.RESPONSE_LIMIT:
            raise ImportFailure('canonical record exceeds the mailbox read limit')
        records[suffix][key] = (raw, body, canonical.get('reply_to'))


def collect_source(path, source, records):
    try:
        with open_directory(path) as root:
            if source == 'main-peer':
                lanes = {f'{s}-to-{r}': (s, r) for s, r in PEER_ROUTES}
                require_folders(root, source, lanes)
                for name, route in lanes.items():
                    with subdirectory(root, name) as lane:
                        require_folders(lane, source, ('messages', 'acks'))
                        for leaf, suffix in (('messages', '.json'), ('acks', '.ack')):
                            with subdirectory(lane, leaf) as fd:
                                collect(fd, source, route, (suffix,), records)
            else:
                local = source == 'main-local'
                roles = ('ops', 'lead') if local else ('laptop', 'research')
                require_folders(root, source, roles)
                for role, peer in (roles, roles[::-1]):
                    with subdirectory(root, role) as fd:
                        # Main local writes outgoing JSON and incoming ACKs in its own
                        # folder; Research/Laptop instead files both by recipient.
                        route = (role, peer) if local else (peer, role)
                        collect(fd, source, route, ('.json', '.ack'), records, reverse_acks=local)
    except ImportFailure as error:
        raise ImportFailure(f'{source}: {error}') from None
    except OSError:
        raise ImportFailure(f'{source}: cannot open or read the frozen spool') from None
    except (ValueError, RecursionError):
        raise ImportFailure(f'{source}: invalid legacy record encoding') from None


def write_stage(destination, records):
    digest = hashlib.sha256()
    with open_directory(destination.parent) as parent:
        try:
            os.mkdir(destination.name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        with subdirectory(parent, destination.name) as root:
            info = os.fstat(root)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700 or os.listdir(root):
                raise ImportFailure('destination must be a new or empty staging directory owned by you (0700)')
            by_route = {}
            for suffix, rows in records.items():
                for (sender, recipient, message_id), (_, body, _) in rows.items():
                    by_route.setdefault((sender, recipient, suffix), []).append((message_id, body))
            for sender in ROLES:
                for recipient in ROLES:
                    if sender == recipient:
                        continue
                    route = f'{sender}-to-{recipient}'
                    os.mkdir(route, 0o700, dir_fd=root)
                    with subdirectory(root, route) as lane:
                        for leaf, suffix, mode in (('messages', '.json', 0o440), ('acks', '.ack', 0o400)):
                            os.mkdir(leaf, 0o700, dir_fd=lane)
                            with subdirectory(lane, leaf) as fd:
                                for message_id, body in sorted(by_route.get((sender, recipient, suffix), ())):
                                    name = message_id + suffix
                                    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                                         0o600, dir_fd=fd)
                                    with os.fdopen(descriptor, 'wb') as stream:
                                        stream.write(body)
                                        stream.flush()
                                        os.fchmod(stream.fileno(), mode)
                                        os.fsync(stream.fileno())
                                    digest.update(f'{route}/{leaf}/{name}\0'.encode('ascii'))
                                    digest.update(body)
                                    digest.update(b'\0')
                                os.fsync(fd)
                        os.fsync(lane)
            os.fsync(root)
        os.fsync(parent)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in SOURCE_LIMITS:
        parser.add_argument(f'--{name}', type=Path, required=True, help='offline copy of this legacy spool root')
    parser.add_argument('--destination', type=Path, required=True,
                        help='new path or existing empty owner-only (0700) staging directory, never the live spool')
    args = parser.parse_args()
    sources = {name: absolute(getattr(args, name.replace('-', '_'))) for name in SOURCE_LIMITS}
    destination = absolute(args.destination)
    paths = [*sources.values(), destination]
    for index, path in enumerate(paths):
        if any(overlaps(path, other) for other in (*LIVE_ROOTS, *paths[:index])):
            parser.exit(1, 'import-legacy: live roots and overlapping inputs or destination are not allowed\n')

    records = {'.json': {}, '.ack': {}}
    messages, acks = records['.json'], records['.ack']
    try:
        for source, path in sources.items():
            collect_source(path, source, records)
        if acks.keys() - messages.keys():
            raise ImportFailure('orphan legacy acknowledgment')
        unresolved = hashlib.sha256()
        unresolved_count = 0
        for (sender, recipient, message_id), (_, _, reply_to) in sorted(messages.items()):
            if reply_to is not None and (recipient, sender, reply_to) not in messages:
                # Keep the original link; missing historical targets are evidence, not a reason to drop mail.
                unresolved_count += 1
                unresolved.update(f'{sender}/{recipient}/{message_id}/{reply_to}\n'.encode('ascii'))
        os.umask(0o077)
        digest = write_stage(destination, records)
    except ImportFailure as error:
        parser.exit(1, f'import-legacy: {error}\n')
    except OSError:
        parser.exit(1, 'import-legacy: could not write the staging tree; do not activate a partial stage\n')
    print(json.dumps(dict(messages=len(messages), acks=len(acks), unacknowledged=len(messages) - len(acks),
                          unresolved_reply_links=unresolved_count, unresolved_reply_links_sha256=unresolved.hexdigest(),
                          sha256=digest), sort_keys=True))


if __name__ == '__main__':
    main()
