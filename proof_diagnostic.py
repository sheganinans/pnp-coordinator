"""Run a proof diagnostic in a capped, caller-owned user service."""

import array
import contextlib
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
import uuid


SLICE = 'pnp-heavy-diagnostics.slice'
MEMORY = 4 * 1024**3
SWAP = 1024**3
SYSTEMD_RUN = '/run/current-system/sw/bin/systemd-run'
CGROUP = Path('/sys/fs/cgroup')
LOCK_FD = 9  # proof.sh holds this flock across checkout selection and the build.
INTERVAL = 0.1
CANCEL_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


def _group(pid, unit):
    uid = os.getuid()
    expected = (Path(f'/user.slice/user-{uid}.slice/user@{uid}.service')
                / 'pnp.slice' / 'pnp-heavy.slice' / SLICE / unit)
    if '0::' + str(expected) in Path(f'/proc/{pid}/cgroup').read_text().splitlines():
        return CGROUP / expected.relative_to('/')
    raise RuntimeError('diagnostic service is not in the expected cgroup')


def _require_caps(unit):
    group = _group('self', unit)
    for directory in (group, group.parent):
        for name, cap in (('memory.max', MEMORY), ('memory.swap.max', SWAP)):
            limit = (directory / name).read_text().strip()
            if not limit.isascii() or not limit.isdecimal() or int(limit) > cap:
                raise RuntimeError(f'diagnostic resource limit not enforced: {directory}/{name}')


def _peer(sock):
    return struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[:2]


def _run_child(control, lock, cwd, env, argv):
    watcher = select.poll()
    watcher.register(control, select.POLLIN | select.POLLHUP | select.POLLERR)
    if watcher.poll(0):
        return 125
    child = subprocess.Popen(argv, cwd=cwd, env=env, pass_fds=(lock,))
    with contextlib.ExitStack() as stack:
        pidfd = os.pidfd_open(child.pid)
        stack.callback(os.close, pidfd)
        watcher.register(pidfd, select.POLLIN)
        events = dict(watcher.poll())
        if control.fileno() in events:
            # Do not wait on a live child here. Exiting the service main process
            # makes systemd stop the whole cgroup, including reparented children.
            return 125
        status = child.wait()
        return status if status >= 0 else 128 - status


def _gate(unit, address, caller):
    _require_caps(unit)
    with socket.socket(socket.AF_UNIX) as control:
        control.connect('\0' + address)
        if _peer(control) != (caller, os.getuid()):
            raise RuntimeError('diagnostic control socket owner changed')
        size = array.array('i').itemsize
        marker, ancillary, flags, _ = control.recvmsg(1, socket.CMSG_SPACE(size), socket.MSG_CMSG_CLOEXEC)
        if not marker:
            return 125
        if (marker != b'B' or flags & socket.MSG_CTRUNC or len(ancillary) != 1
                or ancillary[0][:2] != (socket.SOL_SOCKET, socket.SCM_RIGHTS)
                or len(ancillary[0][2]) != size):
            raise RuntimeError('diagnostic verifier lock was not transferred')
        lock, = array.array('i', ancillary[0][2])
        try:
            with control.makefile('rb') as data:
                request = data.readline()
            if not request.endswith(b'\n'):
                return 125
            return _run_child(control, lock, *json.loads(request))
        finally:
            os.close(lock)


def _run(argv):
    unit = f'pnp-proof-diagnostic-{uuid.uuid4().hex}.service'
    address = unit
    request = json.dumps((os.getcwd(), dict(os.environ), argv)).encode('ascii') + b'\n'
    cancelled = 0

    def cancel(signum, _frame):
        nonlocal cancelled
        if not cancelled:
            cancelled = signum

    with contextlib.ExitStack() as stack:
        for signum in CANCEL_SIGNALS:
            stack.callback(signal.signal, signum, signal.signal(signum, cancel))
        listener = stack.enter_context(socket.socket(socket.AF_UNIX))
        listener.bind('\0' + address)
        listener.listen(1)
        listener.settimeout(INTERVAL)
        if cancelled:
            return 128 + cancelled
        # Only the control endpoint (not the request or its environment) goes
        # through the manager. --pipe passes the original stdio descriptors.
        print(f'proof diagnostic unit: {unit}', file=sys.stderr, flush=True)
        client = subprocess.Popen([
            SYSTEMD_RUN, '--user', '--quiet', '--pipe', '--wait', '--collect',
            '--no-ask-password', '--service-type=exec', '--expand-environment=no',
            f'--unit={unit}', f'--slice={SLICE}', f'-pMemoryMax={MEMORY}',
            f'-pMemorySwapMax={SWAP}', '-pKillMode=control-group', '-pOOMPolicy=kill',
            '-pDelegate=no', '-pExitType=main', '-pTimeoutStopSec=10s', '-pUMask=0077', '--',
            sys.executable, '-I', str(Path(__file__).resolve()), '--gate', unit, address,
            str(os.getpid()),
        ], start_new_session=True)
        try:
            while not cancelled and client.poll() is None:
                try:
                    control, _ = listener.accept()
                except TimeoutError:
                    continue
                with control:
                    pid, uid = _peer(control)
                    if uid != os.getuid():
                        continue
                    try:
                        _group(pid, unit)
                    except (OSError, RuntimeError):
                        continue
                    control.settimeout(1)
                    control.sendmsg([b'B'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array('i', [LOCK_FD]))])
                    control.sendall(request)
                    while not cancelled:
                        try:
                            client.wait(timeout=INTERVAL)
                            break
                        except subprocess.TimeoutExpired:
                            pass
                    break
        finally:
            # Also close the listener: a late-starting gate must fail closed.
            # An established socket closes on SIGKILL too; only the caller
            # owns that endpoint, never the systemd client or a build child.
            listener.close()
            status = client.wait()
        result = 128 + cancelled if cancelled else status if status >= 0 else 128 - status
        if result:
            print(f'proof diagnostic exited: unit={unit} status={result}', file=sys.stderr, flush=True)
        return result


if __name__ == '__main__':
    try:
        if sys.argv[1] == '--gate':
            unit, address, pid = sys.argv[2:]
            sys.exit(_gate(unit, address, int(pid)))
        sys.exit(_run(sys.argv[1:]))
    except (OSError, RuntimeError) as exc:
        print(f'proof diagnostic: {exc}', file=sys.stderr)
        sys.exit(125)
