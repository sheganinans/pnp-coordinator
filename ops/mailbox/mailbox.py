#!/usr/local/lib/pnp-coordination/runtime/python/bin/python3 -I
"""Main-side mailbox. The installed forced SSH command pins each remote role."""

from contextlib import contextmanager
from datetime import datetime, timezone
import heapq
import os
from pathlib import Path
import pwd
import secrets
import stat
import sys

# Isolated Python does not add this directory. Both installed files must be root-owned.
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import pnp_mailbox_protocol as protocol

ROOT = '/var/lib/pnp-coordination/mail-v1'
ACCOUNT = {'ops': 'ace', 'lead': 'pnp-lead', 'research': 'ace', 'laptop': 'ace'}
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
DIRECTORY_PATH = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
REGULAR = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class MailboxError(ValueError):
    """Failure safe to report without displaying stored content or paths."""


class ConflictError(MailboxError):
    """A durable ID already binds different content on this route."""


@contextmanager
def directory(parts, parent=None, flags=DIRECTORY_PATH):
    """Pin each path component; never follow symlinks at any level."""
    fd = os.open('/', DIRECTORY_PATH) if parent is None else os.dup(parent)
    try:
        for index, component in enumerate(parts, start=1):
            child = os.open(component, flags if index == len(parts) else DIRECTORY_PATH, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def route_directory(root, sender, recipient, leaf):
    return directory((f'{sender}-to-{recipient}', leaf), root, DIRECTORY)


def load(fd, name):
    try:
        record = os.open(name, REGULAR, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(record, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise MailboxError('expected a regular record')
        body = stream.read(protocol.RESPONSE_LIMIT + 1)
    if len(body) > protocol.RESPONSE_LIMIT:
        raise MailboxError('mailbox record exceeds size limit')
    value = protocol.decode(body)
    if not isinstance(value, dict):
        raise MailboxError('mailbox record is not an object')
    return value


def publish(fd, name, record, mode):
    # Write privately, fsync the complete inode, and link only if the ID is new.
    row = {**record, 'at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    body = protocol.encode(row) + b'\n'
    if len(body) > protocol.RESPONSE_LIMIT:
        raise MailboxError('mailbox record exceeds size limit')
    temporary = '.write-' + secrets.token_hex(16)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o400, dir_fd=fd)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(body)
            stream.flush()
            # Enable the access ACL mask only after the entire body is written.
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        try:
            os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        except FileExistsError:
            if not protocol.matches_record(load(fd, name), record):
                raise ConflictError('ID already used for different content') from None
    finally:
        os.unlink(temporary, dir_fd=fd)
    # Sync even on replay: an earlier process may have stopped after linking.
    os.fsync(fd)


def ack_exists(fd, name):
    try:
        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise MailboxError('expected a regular acknowledgment')
    return True


def pending_pairs(root, recipient):
    for sender in protocol.PEERS[recipient]:
        with (route_directory(root, sender, recipient, 'messages') as messages,
              route_directory(root, sender, recipient, 'acks') as acks,
              os.scandir(messages) as entries):
            for entry in entries:
                message_id, suffix = os.path.splitext(entry.name)
                if suffix != '.json' or not protocol.valid_id(message_id):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise MailboxError('expected a regular message')
                if not ack_exists(acks, message_id + '.ack'):
                    yield sender, message_id


def health(root, role):
    read = os.R_OK | os.X_OK
    write = read | os.W_OK
    for peer in protocol.PEERS[role]:
        scopes = ((role, peer, 'messages', write), (peer, role, 'messages', read),
                  (peer, role, 'acks', write))
        for sender, recipient, leaf, modes in scopes:
            with route_directory(root, sender, recipient, leaf) as fd:
                if not os.access('.', modes, dir_fd=fd):
                    raise MailboxError('mailbox permissions are incomplete')
    return protocol.health_reply(role)


def incoming(root, sender, recipient, message_id, *, durable=False):
    with route_directory(root, sender, recipient, 'messages') as messages:
        value = load(messages, message_id + '.json')
        if not protocol.is_message(value, sender, recipient, message_id):
            raise MailboxError('no matching incoming message')
        if durable:
            # A reply or acknowledgment must not outlive a just-linked original.
            os.fsync(messages)
        return value


def operate(root, role, args):
    verb = args[0]
    if verb == 'health':
        return health(root, role)
    if verb == 'inbox':
        # Filter acknowledgments before applying the cap. Disposing this batch
        # exposes the next pending IDs without a second cursor or index.
        return [dict(sender=sender, id=message_id) for sender, message_id in
                heapq.nsmallest(protocol.PENDING_LIMIT, pending_pairs(root, role))]
    peer, message_id = args[1:3]
    if verb == 'send':
        reply_to = args[6] if len(args) == 7 else None
        if reply_to is not None:
            incoming(root, peer, role, reply_to, durable=True)
        fields = dict(id=message_id, sender=role, recipient=peer, summary=args[3], ref=args[4],
                      reply_to=reply_to, kind=None, action=None)
        with route_directory(root, role, peer, 'messages') as messages:
            publish(messages, message_id + '.json', fields, 0o440)
        return {'sent': message_id}
    value = incoming(root, peer, role, message_id, durable=verb == 'ack')
    if verb == 'read':
        return value
    decision = args[3] if len(args) == 4 else None
    with route_directory(root, peer, role, 'acks') as acks:
        publish(acks, message_id + '.ack',
                dict(id=message_id, sender=peer, recipient=role, decision=decision), 0o400)
    return {'acked': message_id}


def request(argv):
    root = ROOT
    # The root is an installed command argument, never a value from remote stdin.
    if len(argv) >= 2 and argv[0] == '--root':
        root, argv = argv[1], argv[2:]
    remote = bool(argv and argv[0] == 'remote')
    if remote:
        if len(argv) != 2 or argv[1] not in protocol.REMOTE_ROLES:
            raise protocol.UsageError('expected a pinned remote role')
        role = argv[1]
        # The claimed role is only an equality check, never the source of authority.
        if os.environ.get('SSH_ORIGINAL_COMMAND') != protocol.wire_command(role):
            raise protocol.UsageError('forced command did not match')
    else:
        if not argv or argv[0] not in protocol.LOCAL_ROLES:
            raise protocol.UsageError('expected [--root ROOT] ops|lead COMMAND')
        role = argv[0]
    try:
        expected = pwd.getpwnam(ACCOUNT[role]).pw_uid
    except KeyError:
        raise protocol.UsageError('mailbox account is not installed') from None
    if os.getuid() != expected or os.geteuid() != expected:
        raise protocol.UsageError('wrong Unix account for mailbox role')
    if remote:
        body = sys.stdin.buffer.read(protocol.REQUEST_LIMIT + 1)
        if len(body) > protocol.REQUEST_LIMIT:
            raise protocol.UsageError('request exceeds 4096 bytes')
        try:
            args = protocol.decode(body)
        except (ValueError, RecursionError):
            raise protocol.UsageError('request is not a UTF-8 JSON argv array') from None
    else:
        args = argv[1:]
    protocol.check_request(role, args)
    return root, role, args


def main(argv):
    try:
        root, role, args = request(argv)
        with directory(Path(os.path.abspath(root)).parts[1:]) as fd:
            response = protocol.encode(operate(fd, role, args)) + b'\n'
        if len(response) > protocol.RESPONSE_LIMIT:
            raise MailboxError('mailbox response exceeds size limit')
        sys.stdout.buffer.write(response)
        return 0
    except protocol.UsageError as error:
        print(f'mailbox: {error}', file=sys.stderr)
        return 2
    except ConflictError as error:
        print(f'mailbox: {error}', file=sys.stderr)
        return 3
    except MailboxError as error:
        print(f'mailbox: {error}', file=sys.stderr)
    except (OSError, ValueError, RecursionError):
        print('mailbox: mailbox unavailable or invalid', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
