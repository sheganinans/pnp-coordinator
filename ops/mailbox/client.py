#!/usr/bin/env -S python3 -I
"""Request-only SSH client for Research and Laptop's dedicated Main keys."""

import os
import re
import selectors
import subprocess
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import pnp_mailbox_protocol as protocol

TIMEOUT = 15.0
HOST_ALIAS = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,252}')


def client_args(argv):
    if (len(argv) < 7 or argv[0] != '--role' or argv[1] not in protocol.REMOTE_ROLES
            or argv[2] != '--ssh-config' or not argv[3]
            or argv[4] != '--host' or not HOST_ALIAS.fullmatch(argv[5])):
        raise protocol.UsageError('expected --role research|laptop --ssh-config PATH --host ALIAS COMMAND')
    role, config, host = argv[1], os.path.abspath(argv[3]), argv[5]
    # Use the dedicated config and key directly, never an existing SSH master.
    # No request data becomes shell text. The server checks the fixed role
    # claim against the key's forced role before accepting the JSON argv.
    command = ('ssh', '-T', '-F', config, '-S', 'none',
               '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no',
               '-o', 'IdentitiesOnly=yes', '-o', 'IdentityAgent=none',
               '-o', 'ClearAllForwardings=yes', '-o', 'ForwardAgent=no', '-x',
               host, protocol.wire_command(role))
    return role, command, argv[6:]


def remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError('mailbox request timed out')
    return left


def exchange(ssh_command, request):
    deadline = time.monotonic() + TIMEOUT
    with subprocess.Popen(ssh_command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0) as child:
        try:
            assert child.stdin is not None and child.stdout is not None
            # The request fits into an empty Linux pipe even if SSH hasn't
            # connected. Closing stdin frames exactly one JSON argv array.
            if child.stdin.write(request) != len(request):
                raise OSError('incomplete mailbox request')
            child.stdin.close()
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                while True:
                    if not selector.select(remaining(deadline)):
                        raise TimeoutError('mailbox request timed out')
                    chunk = os.read(child.stdout.fileno(), protocol.RESPONSE_LIMIT + 1 - len(output))
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > protocol.RESPONSE_LIMIT:
                        raise ValueError('mailbox response exceeds size limit')
            return child.wait(timeout=remaining(deadline)), output
        finally:
            if child.poll() is None:
                child.kill()


def main(argv):
    try:
        role, ssh_command, args = client_args(argv)
        request = protocol.check_request(role, args)
    except protocol.UsageError as error:
        print(f'mailbox: {error}', file=sys.stderr)
        return 2
    try:
        status, body = exchange(ssh_command, request)
        if status == 2:
            print('mailbox: Main rejected the request', file=sys.stderr)
            return 2
        if status == 3:
            print('mailbox: ID already used for different content', file=sys.stderr)
            return 3
        if status != 0:
            print('mailbox: Main mailbox operation or SSH failed', file=sys.stderr)
            return 1
        response = protocol.decode(body)
        if not protocol.check_reply(role, args, response):
            raise ValueError('unexpected mailbox response')
        output = protocol.encode(response) + b'\n'
        if len(output) > protocol.RESPONSE_LIMIT:
            raise ValueError('mailbox response exceeds size limit')
        sys.stdout.buffer.write(output)
        return 0
    except (TimeoutError, subprocess.TimeoutExpired):
        print('mailbox: SSH mailbox request timed out', file=sys.stderr)
    except (OSError, ValueError, RecursionError):
        print('mailbox: SSH mailbox exchange failed or returned an invalid response', file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
