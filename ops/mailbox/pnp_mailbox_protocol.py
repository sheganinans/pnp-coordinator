"""Shared vocabulary for the Main mailbox and its request-only SSH client."""

from datetime import datetime
import json
import re

WIRE_COMMAND = 'pnp-mailbox-v1'
HEALTH_SCHEMA = 'pnp-mailbox-health-v1'
REQUEST_LIMIT = 4096  # Linux PIPE_BUF; the client can write before SSH connects.
RESPONSE_LIMIT = 32768  # Also bounds stored records, including migrated Laptop mail.
PENDING_LIMIT = 25
ROLES = ('ops', 'lead', 'research', 'laptop')
LOCAL_ROLES = ('ops', 'lead')
REMOTE_ROLES = ('research', 'laptop')
PEERS = {role: tuple(peer for peer in ROLES if peer != role) for role in ROLES}
ID = re.compile(r'[a-z0-9][a-z0-9-]{0,63}')
RECORD_CONTROL = re.compile(r'[\x00-\x1f\x7f\ud800-\udfff]')
TIMESTAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
                       r'(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})?')
ARITY = {'send': (5, 7), 'inbox': (1,), 'read': (3,), 'ack': (3, 4), 'health': (1,)}
MESSAGE_FIELDS = {'id', 'sender', 'recipient', 'summary', 'ref', 'at', 'reply_to', 'kind', 'action'}
ACK_FIELDS = {'id', 'sender', 'recipient', 'decision', 'at'}


class UsageError(ValueError):
    """Invalid request before any mailbox operation."""


def wire_command(role):
    return f'{WIRE_COMMAND} {role}'


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode('utf-8')


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate JSON key')
    return obj


def decode(data):
    return json.loads(data.decode('utf-8'), object_pairs_hook=unique_fields)


def valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def valid_text(value):
    return isinstance(value, str) and value.isprintable() and bool(value.strip())


def record_text(value):
    # Imported records retain the older, less restrictive Unicode text policy.
    return isinstance(value, str) and bool(value.strip()) and RECORD_CONTROL.search(value) is None


def valid_timestamp(value):
    if value is None:
        return True  # Legacy source did not record a known time.
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
    except ValueError:
        return False
    return True


def check_request(role, args):
    if not isinstance(args, list) or not args or not all(isinstance(arg, str) for arg in args):
        raise UsageError('expected a command array of strings')
    verb = args[0]
    if len(args) not in ARITY.get(verb, ()):
        raise UsageError('expected send RECIPIENT ID SUMMARY REF [--reply-to ID], inbox, '
                         'read SENDER ID, ack SENDER ID [DECISION], or health')
    if len(args) >= 3:
        if args[1] not in PEERS[role]:
            raise UsageError('route is not allowed')
        if not valid_id(args[2]):
            raise UsageError('expected a lowercase ASCII ID of up to 64 characters')
    if verb == 'send':
        if not valid_text(args[3]) or not valid_text(args[4]):
            raise UsageError('summary and reference must be nonempty printable single-line text')
        if len(args) == 7 and (args[5] != '--reply-to' or not valid_id(args[6])):
            raise UsageError('expected --reply-to followed by a lowercase ASCII ID of up to 64 characters')
    if verb == 'ack' and len(args) == 4 and not valid_text(args[3]):
        raise UsageError('decision must be nonempty printable single-line text')
    data = encode(args)
    if len(data) > REQUEST_LIMIT:
        raise UsageError('request exceeds 4096 bytes')
    return data


def matches_record(value, expected):
    return (isinstance(value, dict) and 'at' in value and valid_timestamp(value['at'])
            and len(value) == len(expected) + 1
            and all(key in value and value[key] == item for key, item in expected.items()))


def is_message(value, sender, recipient, message_id):
    return (isinstance(value, dict) and value.keys() == MESSAGE_FIELDS
            and value['sender'] == sender and value['recipient'] == recipient and value['id'] == message_id
            and valid_timestamp(value['at']) and record_text(value['summary']) and record_text(value['ref'])
            and (value['reply_to'] is None or valid_id(value['reply_to']))
            and (value['kind'] is None or record_text(value['kind']))
            and (value['action'] is None or record_text(value['action'])))


def is_ack(value, sender, recipient, message_id):
    return (isinstance(value, dict) and value.keys() == ACK_FIELDS
            and value['sender'] == sender and value['recipient'] == recipient and value['id'] == message_id
            and valid_timestamp(value['at']) and (value['decision'] is None or record_text(value['decision'])))


def health_reply(role):
    return {'schema': HEALTH_SCHEMA, 'role': role, 'ok': True}


def check_reply(role, args, value):
    """Reject malformed, out-of-route, or mismatched SSH responses before printing."""
    verb = args[0]
    if verb == 'health':
        return value == health_reply(role) and value['ok'] is True
    if verb == 'inbox':
        return (isinstance(value, list) and len(value) <= PENDING_LIMIT
                and all(isinstance(row, dict) and row.keys() == {'sender', 'id'}
                        and row['sender'] in PEERS[role] and valid_id(row['id']) for row in value)
                and len({(row['sender'], row['id']) for row in value}) == len(value))
    if verb == 'read':
        return is_message(value, args[1], role, args[2])
    return value == ({'sent': args[2]} if verb == 'send' else {'acked': args[2]})
