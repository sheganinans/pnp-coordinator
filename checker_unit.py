"""One capped, transient systemd user service for an isolated checker attempt."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import select
import selectors
import subprocess
import sys
import tempfile
import time
import uuid

OWNER = 'pnp-ec2-lifecycle.service'
SLICE = 'pnp-heavy-checkers.slice'
UNIT_PREFIX = 'pnp-trusted-checker-'
CGROUP = Path('/sys/fs/cgroup')
BOOT_ID = Path('/proc/sys/kernel/random/boot_id')
STORE = Path('/nix/store')
SYSTEM_BIN = Path('/run/current-system/sw/bin')
MAX_MEMORY = 16 * 1024**3
MAX_SWAP = 1024**3
START_S = 10
STOP_S = 10
ID = re.compile(r'[0-9a-f]{32}')
OWNER_FIELDS = ('Id', 'LoadState', 'ActiveState', 'InvocationID', 'ControlGroup')
UNIT_FIELDS = OWNER_FIELDS + ('Transient', 'Description', 'Slice', 'OOMPolicy', 'KillMode',
                             'MemoryMax', 'MemorySwapMax', 'Type', 'ExitType', 'Restart', 'SubState',
                             'RemainAfterExit', 'Job', 'MainPID', 'ControlPID', 'Result',
                             'ExecMainCode', 'ExecMainStatus')


class UnitFault(RuntimeError):
    """No checker verdict can be inferred from the manager or containment fault."""

    def __init__(self, message, diagnostic=b''):
        super().__init__(message)
        self.diagnostic = diagnostic


def _small(path):
    with path.open('r', encoding='ascii') as f:
        return f.read(4096)


def _cgroup(pid):
    lines = _small(Path(f'/proc/{pid}/cgroup')).splitlines()
    if len(lines) != 1 or not lines[0].startswith('0::/'):
        raise UnitFault('unified cgroup v2 is unavailable')
    path = Path(lines[0][3:])
    if '..' in path.parts or str(path) == '/':
        raise UnitFault('unrecognized unified cgroup path')
    return path


def _pid_start(pid):
    return _small(Path(f'/proc/{pid}/stat')).rsplit(')', 1)[1].split()[19]


def _boot_id():
    raw = _small(BOOT_ID).strip()
    if str(uuid.UUID(raw)) != raw:
        raise UnitFault('invalid boot identity')
    return raw


def _tool(name):
    path = (SYSTEM_BIN / name).resolve(strict=True)
    if not path.is_relative_to(STORE) or not path.is_file() or not os.access(path, os.X_OK):
        raise UnitFault(f'missing pinned user-manager command: {name}')
    return path


def _identified(value):
    return ID.fullmatch(value) is not None and value != '0' * 32


def _save_custody(path, record, *, root=None):
    # Pending must reach disk before a start request is sent, including across runner/host failure.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write((json.dumps(record, sort_keys=True) + '\n').encode('ascii'))
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
            for directory in path.parents:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                if root is None or directory == root:
                    break
        finally:
            tmp.unlink(missing_ok=True)


class _Manager:
    def __init__(self):
        self.launcher = _tool('systemd-run')
        self.ctl = _tool('systemctl')
        self.env = {'XDG_RUNTIME_DIR': f'/run/user/{os.getuid()}', 'LC_ALL': 'C'}

    def _ctl(self, verb, unit, *options, timeout=2, show=False):
        try:
            return subprocess.run([self.ctl, '--user', '--no-pager', '--no-ask-password', *options, verb, '--', unit],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if show else subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, env=self.env, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None

    def show(self, unit, fields):
        response = self._ctl('show', unit, '--all', f'--property={",".join(fields)}', show=True)
        if response is None or response.returncode or len(response.stdout) > 4096:
            return None
        try:
            pairs = [line.split('=', 1) for line in response.stdout.decode('ascii').splitlines()]
            values = dict(pairs)
        except (ValueError, UnicodeError):
            return None
        if len(pairs) != len(values):
            return None
        if values.keys() == set(fields):
            return values
        # Not-found objects have no service properties. Accept only the manager's
        # exact absent-unit response, never an empty response or a failing bus call.
        absent = {'Id': unit, 'LoadState': 'not-found', 'ActiveState': 'inactive', 'Job': ''}
        if fields == UNIT_FIELDS and all(values.get(k) == v for k, v in absent.items()):
            return dict.fromkeys(fields, '') | {'MainPID': '0', 'ControlPID': '0'} | absent
        return None

    def launch(self, unit, attempt, properties, argv):
        return subprocess.Popen([self.launcher, '--user', '--no-ask-password', '--quiet',
                                 '--expand-environment=no', '--remain-after-exit', '--service-type=exec',
                                 f'--unit={unit}', f'--slice={SLICE}', f'--working-directory={attempt}',
                                 *(f'--property={p}' for p in properties), '--', *argv], env=self.env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                close_fds=True, start_new_session=True)

    def stop(self, unit):
        result = self._ctl('stop', unit, timeout=STOP_S + 2)
        return result is not None and result.returncode == 0

    def collect_failed(self, unit):
        self._ctl('reset-failed', unit)


def _current_owner(manager):
    owner = manager.show(OWNER, OWNER_FIELDS)
    path = _cgroup('self')
    user_manager = f'user@{os.getuid()}.service'
    if (owner is None or owner['Id'] != OWNER or owner['LoadState'] != 'loaded'
            or owner['ActiveState'] != 'active' or owner['ControlGroup'] != str(path)
            or path.name != OWNER or user_manager not in path.parts or not _identified(owner['InvocationID'])):
        raise UnitFault('current lifecycle owner is not the active pinned user unit')
    manager_root = Path(*path.parts[:path.parts.index(user_manager) + 1])
    return owner, manager_root / 'pnp.slice' / 'pnp-heavy.slice' / SLICE


def _slice_ready(manager, path):
    group = manager.show(SLICE, ('Id', 'LoadState', 'ActiveState', 'ControlGroup', 'FragmentPath'))
    if (group is None or group['Id'] != SLICE or group['LoadState'] != 'loaded'
            or group['ActiveState'] not in ('active', 'inactive') or not group['FragmentPath'].startswith('/')
            or group['ControlGroup'] not in ('', str(path))):
        raise UnitFault('qualified checker slice is not installed in the active user manager')


def _empty(path):
    real = CGROUP / path.relative_to('/')
    try:
        if not (CGROUP / 'cgroup.controllers').is_file():
            return False
        pairs = [line.split() for line in _small(real / 'cgroup.events').splitlines()]
        return dict(pairs).get('populated') == '0'
    except FileNotFoundError:
        try:
            real.stat()
        except FileNotFoundError:
            return True
        except OSError:
            pass
    except (OSError, ValueError):
        pass
    return False


class _Streams:
    def __init__(self, stack, attempt, output_limit, log_limit):
        self.selector = stack.enter_context(selectors.DefaultSelector())
        self.output_limit = output_limit
        self.log_limit = log_limit
        self.output = bytearray()
        self.log = bytearray()
        self.truncated = False
        for name in ('stdout', 'stderr'):
            path = attempt / f'.checker-{name}'
            os.mkfifo(path, mode=0o600)
            stack.callback(path.unlink, missing_ok=True)
            # The dummy writer avoids EOF before systemd opens its own blocking writer.
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
            stack.callback(os.close, fd)
            self.selector.register(fd, selectors.EVENT_READ, name)

    def drain(self, timeout):
        events = self.selector.select(timeout)
        for key, _ in events:
            try:
                data = os.read(key.fd, 65536)
            except BlockingIOError:
                continue
            if key.data == 'stdout':
                self.output += data[:max(0, self.output_limit + 1 - len(self.output))]
            else:
                self.log += data
                if len(self.log) > self.log_limit:
                    self.truncated = True
                    del self.log[:-self.log_limit]
        return bool(events)

    def result(self):
        lead = b'[earlier diagnostic omitted]\n' if self.truncated else b''
        return bytes(self.output), lead + self.log


def _unit_status(manager, evidence, expected):
    unit = evidence['unit']
    state = manager.show(unit, UNIT_FIELDS)
    if state is None or state['Id'] != unit:
        return None
    if state['LoadState'] == 'not-found' and state['ActiveState'] == 'inactive' and not state['Job']:
        return state
    if (state['LoadState'] != 'loaded' or not _identified(state['InvocationID'])
            or state['ControlGroup'] not in ('', evidence['cgroup'])
            or any(state[k] != v for k, v in expected.items())):
        return None
    known = evidence.setdefault('invocation', state['InvocationID'])
    return state if state['InvocationID'] == known else None


def _terminal(state):
    return (state is not None and not state['Job'] and state['MainPID'] == state['ControlPID'] == '0'
            and (state['ActiveState'] in ('inactive', 'failed') or
                 (state['ActiveState'], state['SubState']) == ('active', 'exited')))


def _run(manager, unit, attempt, properties, argv, streams, deadline, control, status):
    try:
        client = manager.launch(unit, attempt, properties, argv)
    except OSError:
        return None, None, 'could not start the user-manager client', False
    begin = time.monotonic()
    next_probe = begin
    state = None
    reason = None
    try:
        while True:
            now = time.monotonic()
            started = client.poll()
            if now >= next_probe:
                state = status()
                next_probe = now + 1
                if state is not None and state['LoadState'] == 'loaded' and _terminal(state) and started is not None:
                    break
            if control.requested.is_set():
                reason = 'cancelled'
            elif now >= begin + deadline:
                reason = 'deadline'
            elif started is None and now >= begin + START_S:
                reason = 'start acknowledgement timed out'
            elif started not in (None, 0):
                reason = 'start acknowledgement failed'
            elif started == 0 and (state is None or state['LoadState'] != 'loaded'):
                # Refresh once after the start acknowledgement, not an earlier observation during launch.
                state = status()
                if state is None or state['LoadState'] != 'loaded':
                    reason = 'manager could not identify the started service'
            if reason is not None:
                state = status()
                break
            streams.drain(max(0, min(next_probe, begin + deadline, begin + START_S if started is None else next_probe)
                                  - time.monotonic()))
        return started, state, reason, True
    finally:
        if client.poll() is None:
            client.kill()
        client.wait()  # This reaps only systemd-run; it says nothing about the service.


def run(argv, attempt, verifier_lock, source_sha256, resources, control, env_tool, *, deadline, output_limit,
        log_limit):
    """Return ('exited'|'cancelled'|'deadline', exit status, stdout, stderr) after verified reaping."""
    if (not isinstance(resources, tuple) or len(resources) != 2 or any(type(x) is not int for x in resources)
            or not 0 < resources[0] <= MAX_MEMORY or not 0 <= resources[1] <= MAX_SWAP):
        raise UnitFault('invalid checker memory/swap bounds')
    memory, swap = resources
    manager = _Manager()
    owner, slice_path = _current_owner(manager)
    _slice_ready(manager, slice_path)
    boot = _boot_id()
    unit = f'{UNIT_PREFIX}{uuid.uuid4().hex}.service'
    cgroup = slice_path / unit
    custody = attempt / 'check-unit.json'
    marker = attempt / '.checker-caps-verified'
    evidence = {'status': 'pending', 'unit': unit, 'boot_id': boot, 'attempt': attempt.name,
                'source_sha256': source_sha256, 'owner_invocation': owner['InvocationID'], 'cgroup': str(cgroup),
                'memory_bytes': memory, 'swap_bytes': swap}
    description = unit.removesuffix('.service')
    expected = {'Transient': 'yes', 'Description': description, 'Slice': SLICE, 'Type': 'exec', 'ExitType': 'cgroup',
                'OOMPolicy': 'kill', 'KillMode': 'control-group', 'Restart': 'no', 'RemainAfterExit': 'yes',
                'MemoryMax': str(memory), 'MemorySwapMax': str(swap)}
    properties = [*(f'{k}={v}' for k, v in expected.items()
                    if k not in ('Transient', 'Slice', 'Type', 'RemainAfterExit')),
                  'MemoryAccounting=yes', 'LimitCORE=0', 'KillSignal=SIGKILL', f'TimeoutStartSec={START_S}s',
                  f'TimeoutStopSec={STOP_S}s', f'RuntimeMaxSec={deadline}s',
                  # These dependencies do not pull in or restart the owner.
                  f'Requisite={OWNER}', f'After={OWNER}', f'StopPropagatedFrom={OWNER}',
                  f'StandardOutput=file:{attempt / ".checker-stdout"}',
                  f'StandardError=file:{attempt / ".checker-stderr"}']
    pid = os.getpid()
    # Nix coreutils can resolve bin/env to the multicall coreutils binary.
    # Preserve the trusted env alias so argv[0] selects the env personality.
    env_tool = Path(env_tool)
    if env_tool.name != 'env':
        alias = env_tool.with_name('env')
        try:
            if alias.resolve(strict=True) != env_tool.resolve(strict=True):
                raise UnitFault('pinned env alias does not name the selected executable')
        except OSError as exc:
            raise UnitFault('pinned env alias is unavailable') from exc
        env_tool = alias
    gate = [env_tool, '-i', Path(sys.executable).resolve(), '-IBS', Path(__file__).resolve(),
            str(cgroup), str(memory), str(swap), marker, verifier_lock, str(pid), _pid_start(pid), *argv]

    def status():
        observed = _unit_status(manager, evidence, expected)
        if observed is not None and observed['LoadState'] == 'loaded':
            evidence['last_observed'] = observed
            if observed['Result'] == 'oom-kill':
                evidence['oom_result'] = observed
        return observed

    with contextlib.ExitStack() as stack:
        streams = _Streams(stack, attempt, output_limit, log_limit)
        _save_custody(custody, evidence, root=verifier_lock.parent)
        control.child_running = True
        started, before, reason, sent = _run(manager, unit, attempt, properties, gate, streams, deadline, control, status)
        evidence['launcher_status'] = started
        evidence['disposition'] = reason
        evidence['before_stop'] = before
        # An observed loaded invocation is our stop authority; never address an alias, a lookalike or a second unit.
        seen = before is not None and before['LoadState'] == 'loaded'
        done = seen and _terminal(before) and _empty(cgroup)
        stopped = False
        after = before
        if not sent:
            reaped = True  # Popen failed before any start request could be sent.
        elif done and before is not None:
            # A terminal invocation, empty cgroup and no pending job already
            # prove reaping. Stopping remain-after-exit only drops its unit object.
            if before['ActiveState'] == 'active':
                _save_custody(custody, evidence)
                stopped = manager.stop(unit)
                after = status()
            reaped = (after is None or _terminal(after)) and _empty(cgroup)
        elif seen:
            _save_custody(custody, evidence)
            stopped = manager.stop(unit)
            after = status()
            reaped = (stopped and after is not None and _terminal(after) and after['ActiveState'] in ('inactive', 'failed')
                      and _empty(cgroup))
        else:
            reaped = False  # Even a not-found result cannot exclude an in-flight start request.
        evidence['after_stop'] = after
        evidence['stop_acknowledged'] = stopped
        if reaped and sent:
            try:
                active_owner, current_slice = _current_owner(manager)
                _slice_ready(manager, current_slice)
                reaped = active_owner == owner and current_slice == slice_path and _boot_id() == boot
            except (OSError, UnitFault, ValueError):
                reaped = False
        if reaped:
            while streams.drain(0):
                pass
        else:
            streams.drain(0)
        output, log = streams.result()
        states = [s for s in (before, after) if s is not None and s['LoadState'] == 'loaded']
        final = before if done else next((s for s in reversed(states) if _terminal(s)), None)
        outcome, exit_status = 'fault', None
        oom = 'oom_result' in evidence
        if not reaped:
            fault = ('manager reports oom-kill; ' if oom else '') + 'whole service reaping is unproved; reservation retained'
        elif oom:
            fault = 'manager reports oom-kill; no verdict'
        elif final is None or not _caps_marker(marker, memory, swap):
            fault = 'checker start or termination was not proved'
        else:
            result, code, status_value = (final[k] for k in ('Result', 'ExecMainCode', 'ExecMainStatus'))
            killed_by_stop = stopped and not done and (result, code, status_value) == ('signal', '2', '9')
            if reason == 'cancelled' and killed_by_stop:
                outcome = 'cancelled'
            elif (reason == 'deadline' and killed_by_stop) or (
                    reason in (None, 'deadline') and result == 'timeout'):
                outcome = 'deadline'
            elif started == 0 and done and code == '1' and (result, status_value) in (
                    ('success', '0'), ('exit-code', '1'), ('exit-code', '124')) and len(output) <= output_limit:
                outcome, exit_status = 'exited', int(status_value)
            fault = ('isolated checker: oversized response' if len(output) > output_limit else
                     'checker service did not exit with a recognized result')
        if reaped:
            evidence['status'] = 'reaped'
        evidence['outcome'] = outcome
        evidence['fault'] = fault if outcome == 'fault' else None
        _save_custody(custody, evidence)
        if reaped:
            control.child_running = False
        if reaped and after is not None and after['ActiveState'] == 'failed':
            manager.collect_failed(unit)
        if outcome == 'fault':
            raise UnitFault(f'{unit}: {fault}; see check-unit.json', log)
        if outcome == 'cancelled':
            return outcome, None, b'', log + b'\nisolated checker: stopped by operator; no verdict\n'
        if outcome == 'deadline':
            return outcome, None, b'', log + f'\nisolated checker: timed out after {deadline}s\n'.encode()
        return outcome, exit_status, output, log


def _caps_marker(marker, memory, swap):
    try:
        return _small(marker) == f'{memory} {swap} 1\n'
    except (OSError, ValueError):
        return False


def _gate(path, memory, swap, marker, lock, pid, start, argv):
    """Run inside the service, holding the verifier read lock until Bubblewrap exits."""
    if _cgroup('self') != path:
        raise UnitFault('wrong checker cgroup')
    real = CGROUP / path.relative_to('/')
    for name, expected in (('memory.max', memory), ('memory.swap.max', swap), ('memory.oom.group', '1')):
        if _small(real / name).strip() != expected:
            raise UnitFault('wrong effective checker limits')
    with contextlib.ExitStack() as stack:
        owner_fd = os.pidfd_open(pid)
        stack.callback(os.close, owner_fd)
        if _pid_start(pid) != start:
            raise UnitFault('lifecycle owner no longer matches')
        poll = select.poll()
        poll.register(owner_fd, select.POLLIN)
        if poll.poll(0):
            raise UnitFault('lifecycle owner exited')
        handle = stack.enter_context(lock.open('ab'))
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        with marker.open('x', encoding='ascii') as f:
            f.write(f'{memory} {swap} 1\n')
        child = subprocess.Popen(argv, env={}, close_fds=True)
        try:
            child_fd = os.pidfd_open(child.pid)
            stack.callback(os.close, child_fd)
            poll.register(child_fd, select.POLLIN)
            if any(fd == owner_fd for fd, _ in poll.poll()):
                raise UnitFault('lifecycle owner exited')
            rc = child.wait()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
        # Negative statuses are infrastructure faults, not numeric checker exits.
        return rc if rc >= 0 else 125


if __name__ == '__main__':
    _, path, memory, swap, marker, lock, owner_pid, start, *argv = sys.argv
    try:
        sys.exit(_gate(Path(path), memory, swap, Path(marker), Path(lock), int(owner_pid), start, argv))
    except (OSError, UnitFault, ValueError):
        sys.exit(125)
