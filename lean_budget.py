"""Account for optional Lean build budgets in delegated systemd user scopes."""
import argparse
from contextlib import contextmanager, suppress
import datetime as dt
import json
import os
from pathlib import Path
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid


class ResourceFault(RuntimeError):
    """The kernel recorded an out-of-memory kill in this build cgroup."""


class BudgetError(RuntimeError):
    """The configured budget could not be set up, measured, or cleaned up."""


_POLICY = 'lean-resources.json'
_ROLES = ('trusted', 'diagnostic')
_LIMITS = ('memory_max_bytes', 'swap_max_bytes')
_SLICE = 'pnp-lean.slice'
_POLL = 0.1
_STARTUP = 30
_DRAIN = 10
_OOM_MESSAGE = 'Lean build exhausted its memory budget (kernel cgroup OOM)'


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate field {key!r}')
        result[key] = value
    return result


def _policy(work):
    path = Path(work) / _POLICY
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise BudgetError(f'cannot open {path}: {e.strerror}') from e
    try:
        with os.fdopen(fd, encoding='utf-8') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError('expected a regular file')
            obj = json.load(f, object_pairs_hook=_unique_object)
        if not isinstance(obj, dict) or set(obj) != set(_ROLES):
            raise ValueError('expected trusted and diagnostic budgets')
        for role, budget in obj.items():
            if not isinstance(budget, dict) or set(budget) != set(_LIMITS):
                raise ValueError(f'{role}: expected memory_max_bytes and swap_max_bytes')
            for field, minimum in zip(_LIMITS, (1, 0)):
                value = budget[field]
                if value is not None and (type(value) is not int or value < minimum):
                    raise ValueError(f'{role}.{field}: expected an integer >= {minimum} or null')
        return obj
    except (OSError, ValueError, RecursionError) as e:
        raise BudgetError(f'invalid {path}: {e}') from e


def enabled(work):
    """Opt in on a valid policy; an existing invalid policy never disables enforcement."""
    return _policy(work) is not None


def _require_policy(work, kind):
    if kind not in _ROLES:
        raise BudgetError(f'unknown Lean budget role: {kind!r}')
    policy = _policy(work)
    if policy is None:
        raise BudgetError(f'Lean budget requires {Path(work) / _POLICY}')
    return policy[kind]


def _write_knob(path, value):
    # Do not create files: a missing controller or feature is a hard failure.
    with os.fdopen(os.open(path, os.O_WRONLY), 'w', encoding='ascii') as f:
        f.write(str(value))


def _scope_path(unit):
    for line in Path('/proc/self/cgroup').read_text().splitlines():
        if line.startswith('0::/'):
            path = Path(line[4:])
            if path.name == unit and path.parent.name == _SLICE and '..' not in path.parts:
                return Path('/sys/fs/cgroup') / path
    raise BudgetError('the launcher did not enter its delegated cgroup v2 scope')


def _counters(path):
    counters = {key: int(value) for key, value in
                (line.split() for line in path.read_text().splitlines())}
    if any(value < 0 for value in counters.values()):
        raise BudgetError(f'negative kernel counter: {path.name}')
    return counters


def _memory_events(build):
    events = _counters(build / 'memory.events')
    if not {'oom', 'oom_kill'} <= events.keys():
        raise BudgetError('cgroup memory.events is missing OOM counters')
    return events


def _oom(events):
    # `oom` alone can rise when an allocation fails without killing a process.
    return any(events.get(key, 0) for key in ('oom_kill', 'oom_group_kill'))


def _measure(build):
    peak, swap = (int((build / name).read_text()) for name in ('memory.peak', 'memory.swap.peak'))
    if peak < 0 or swap < 0:
        raise BudgetError('negative kernel memory peak')
    return {'memory_peak_bytes': peak, 'memory_swap_peak_bytes': swap,
            'memory_events': _memory_events(build)}


def _prepare_group(scope, limits):
    supervisor, build = scope / 'supervisor', scope / 'build'
    supervisor.mkdir()
    build.mkdir()
    _write_knob(supervisor / 'cgroup.procs', 0)
    _write_knob(scope / 'cgroup.subtree_control', '+memory')
    effective = {}
    page = os.sysconf('SC_PAGESIZE')
    for field, name in zip(_LIMITS, ('memory.max', 'memory.swap.max')):
        limit = limits[field]
        _write_knob(build / name, 'max' if limit is None else limit)
        expected = 'max' if limit is None else str(limit // page * page)
        if (build / name).read_text().strip() != expected:
            raise BudgetError(f'kernel did not establish {name} at {expected}')
        effective[field] = None if limit is None else int(expected)
    _write_knob(build / 'memory.oom.group', 1)
    if (build / 'memory.oom.group').read_text().strip() != '1':
        raise BudgetError('kernel did not establish group OOM killing')
    _write_knob(build / 'cgroup.kill', 1)  # Verify cleanup works before admitting a build.
    if _counters(build / 'cgroup.events').get('populated') != 0:
        raise BudgetError('expected an empty cgroup with population accounting')
    _measure(build)  # Verify precise reporting is available before admitting a build.
    return build, effective


@contextmanager
def _signals():
    """Record cancellation without interrupting migration, drain, or snapshot."""
    received = None

    def handle(number, _frame):
        nonlocal received
        received = received or number

    previous = {number: signal.signal(number, handle) for number in
                (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)}
    try:
        yield lambda: received
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _child(control_fd, lock_fd, gate, errors, plan):
    """Forked by the single-threaded supervisor; never exec before the gate opens."""
    try:
        os.close(control_fd)
        if lock_fd is not None:
            os.close(lock_fd)  # The supervisor, not the build, retains the verifier lock.
        if os.read(gate, 1) != b'1':
            os._exit(125)
        os.close(gate)
        # Python ignores these; restore regular subprocess defaults before exec.
        for name in ('SIGPIPE', 'SIGXFZ', 'SIGXFSZ'):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), signal.SIG_DFL)
        if plan['cwd'] is not None:
            os.chdir(plan['cwd'])
        os.execvpe(plan['argv'][0], plan['argv'], plan['env'])
    except (OSError, ValueError) as e:
        os.write(errors, str(e).encode(errors='replace')[:4096])
    finally:
        os._exit(125)


def _spawn(build, control, lock_fd, plan):
    read_gate, write_gate = os.pipe()
    try:
        read_errors, write_errors = os.pipe()
        try:
            pid = os.fork()
            if pid == 0:
                os.close(write_gate)
                os.close(read_errors)
                _child(control.fileno(), lock_fd, read_gate, write_errors, plan)
            try:
                _write_knob(build / 'cgroup.procs', pid)
                os.write(write_gate, b'1')
            except OSError:
                # In particular, a failed migration must not leave an unbounded child.
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                raise
        except BaseException:
            os.close(read_errors)
            raise
        finally:
            os.close(write_errors)
    finally:
        os.close(read_gate)
        os.close(write_gate)
    return pid, read_errors


def _stop_reason(control, deadline, cancelled):
    if deadline is not None and time.monotonic() >= deadline:
        return 'wall-timeout'
    if cancelled() or select.select([control], [], [], 0)[0]:
        # The caller never sends data. Readability is EOF, also on abrupt caller death.
        return 'cancelled'
    return None


def _reap(pid):
    waited, status = os.waitpid(pid, os.WNOHANG)
    return os.waitstatus_to_exitcode(status) if waited else None


def _drain(build, pid, returncode):
    # Kill descendants even on a normal exit; a grandchild can escape a process group.
    _write_knob(build / 'cgroup.kill', 1)
    end = time.monotonic() + _DRAIN
    while True:
        if pid is not None and returncode is None:
            returncode = _reap(pid)
        populated = _counters(build / 'cgroup.events').get('populated')
        if populated == 0 and (pid is None or returncode is not None):
            return returncode
        if populated not in (0, 1) or time.monotonic() >= end:
            raise BudgetError('failed to drain the Lean build cgroup')
        time.sleep(_POLL)


def _watch(build, control, lock_fd, plan, cancelled, report):
    pid = errors = None
    deadline = plan['deadline']
    failure = None
    try:
        outcome = _stop_reason(control, deadline, cancelled)
        if outcome is None:
            pid, errors = _spawn(build, control, lock_fd, plan)
            while True:
                report['returncode'] = _reap(pid)
                events = _memory_events(build)
                if _oom(events):
                    report['memory_events'] = events
                    outcome = 'oom'
                else:
                    outcome = _stop_reason(control, deadline, cancelled)
                    if outcome is None and report['returncode'] is not None:
                        outcome = 'exited'
                if outcome is not None:
                    break
                wait = _POLL if deadline is None else max(0, min(_POLL, deadline - time.monotonic()))
                select.select([control], [], [], wait)
    except (OSError, ValueError, BudgetError) as e:
        failure = e
    try:
        try:
            report['returncode'] = _drain(build, pid, report['returncode'])
        except (OSError, ValueError, BudgetError):
            # Preserve what the kernel already reported without accepting an
            # undrained process group or replacing the original cleanup fault.
            with suppress(OSError, ValueError, BudgetError):
                report.update(_measure(build))
            raise
        report.update(_measure(build))
        if _oom(report['memory_events']):
            return 'oom'  # Kernel evidence takes precedence over exit status, timeout, and exec errors.
        if failure is not None:
            raise failure
        if errors is not None:
            error = os.read(errors, 4096)
            if error:
                raise BudgetError(f'cannot execute Lean build: {error.decode(errors="replace")}')
    finally:
        if errors is not None:
            os.close(errors)
    return outcome


def _report(plan):
    return {'version': 1, 'kind': plan['kind'], 'started_at': plan['started_at'],
            'elapsed_seconds': None, 'outcome': None, 'returncode': None,
            'memory_peak_bytes': None, 'memory_swap_peak_bytes': None, 'memory_events': None,
            **plan['limits']}


def _supervise(request_fd, control_fd, unit, lock_fd):
    with socket.socket(fileno=control_fd) as control, _signals() as cancelled:
        with os.fdopen(request_fd, encoding='utf-8') as f:
            plan = json.load(f)
        report = {**_report(plan), 'scope': unit}
        try:
            control.sendall(b'R')  # Startup acknowledgment, not an admission to run.
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            if lock_fd is not None:
                os.fstat(lock_fd)
            outcome = _stop_reason(control, plan['deadline'], cancelled)
            if outcome is None:
                build, effective = _prepare_group(_scope_path(unit), plan['limits'])
                report.update(effective)
                outcome = _watch(build, control, lock_fd, plan, cancelled, report)
            report['outcome'] = outcome
        except (OSError, ValueError, BudgetError) as e:
            report.update(outcome='infrastructure-error', error=str(e))
        report['elapsed_seconds'] = time.monotonic() - plan['started']
        try:
            control.sendall(json.dumps(report).encode('ascii') + b'\n')
        except OSError:
            # The caller died. Any admitted build has already been drained and sampled.
            pass


def _receive(control, plan, cancelled):
    ready = False
    interrupt = False
    stopped_at = None
    startup_end = plan['started'] + _STARTUP
    deadline = plan['deadline']
    data = bytearray()
    while True:
        try:
            now = time.monotonic()
            if stopped_at is None and (interrupt or cancelled() or
                                        (deadline is not None and now >= deadline)):
                stopped_at = now
                if interrupt or cancelled():
                    control.shutdown(socket.SHUT_WR)
            if (not ready and now >= startup_end) or (stopped_at is not None and now > stopped_at + _DRAIN + 2):
                raise BudgetError('Lean scope did not start or finish draining in time')
            if not select.select([control], [], [], _POLL)[0]:
                continue
            chunk = control.recv(8192)
            if not chunk:
                return None, interrupt
            if not ready:
                if chunk[:1] != b'R':
                    raise BudgetError('invalid Lean scope startup message')
                chunk = chunk[1:]
                ready = True
            data.extend(chunk)
            if len(data) > 65536:
                raise BudgetError('Lean scope report too large')
            if data.endswith(b'\n'):
                return json.loads(data), interrupt
        except KeyboardInterrupt:
            interrupt = True


def _stop_scope(proc, unit):
    # Emergency path only, after supervisor loss or failed accounting/cleanup.
    # Name only the transient scope we created, never the shared slice.
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        subprocess.run(['systemctl', '--user', '--no-ask-password', 'stop', unit],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=_DRAIN, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _launch(plan, *, stdin, stdout, stderr, cancelled, lock_fd):
    if sys.platform != 'linux':
        raise BudgetError('Lean cgroup budgets require Linux and a systemd user manager')
    if subprocess.PIPE in (stdin, stdout, stderr):
        raise BudgetError('Lean budget stdio requires inherited or open streams, not PIPE')
    unit = f'pnp-lean-{uuid.uuid4().hex}.scope'
    with tempfile.TemporaryFile(mode='w+', encoding='utf-8') as request:
        json.dump(plan, request)
        request.seek(0)
        parent, supervisor = socket.socketpair()
        with parent, supervisor:
            command = ['systemd-run', '--user', '--scope', '--quiet', '--collect', '--no-ask-password',
                       '--expand-environment=no', f'--unit={unit}', f'--slice={_SLICE}',
                       '-p', 'Delegate=memory', '-p', 'MemoryAccounting=yes',
                       sys.executable, '-I', str(Path(__file__).resolve()), '--_supervise',
                       str(request.fileno()), str(supervisor.fileno()), unit,
                       str(lock_fd) if lock_fd is not None else '-']
            inherit = (request.fileno(), supervisor.fileno())
            proc = subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=stderr,
                                    start_new_session=plan['kind'] == 'trusted',
                                    pass_fds=inherit if lock_fd is None else (*inherit, lock_fd))
            supervisor.close()
            try:
                report, interrupt = _receive(parent, plan, cancelled)
                if proc.wait(timeout=2) != 0 or report is None:
                    if interrupt or cancelled():
                        _stop_scope(proc, unit)
                        return {**_report(plan), 'outcome': 'cancelled'}, interrupt
                    raise BudgetError('Lean scope supervisor exited without a resource report')
                if report['outcome'] == 'infrastructure-error':
                    _stop_scope(proc, unit)
                return report, interrupt
            except BaseException:
                parent.close()
                _stop_scope(proc, unit)
                raise


def _run(limits, argv, *, kind, report, deadline=None, cwd=None, env=None, stdin=None,
         stdout=None, stderr=None, cancelled=lambda: None, lock_fd=None):
    if not argv:
        raise BudgetError('expected a Lean build command')
    plan = {'kind': kind, 'limits': limits, 'deadline': deadline,
            'started': time.monotonic(), 'started_at': dt.datetime.now(dt.UTC).isoformat(),
            'argv': [os.fsdecode(arg) for arg in argv],
            'cwd': os.fsdecode(cwd) if cwd is not None else None,
            # systemd-run adds its own environment entries. Only exec sees this map.
            'env': {os.fsdecode(k): os.fsdecode(v) for k, v in (os.environ if env is None else env).items()}}
    path = Path(report)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as f:
            temporary = Path(f.name)
            interrupt = False
            try:
                if deadline is not None and time.monotonic() >= deadline:
                    result = {**_report(plan), 'outcome': 'wall-timeout'}
                else:
                    result, interrupt = _launch(plan, stdin=stdin, stdout=stdout, stderr=stderr,
                                                cancelled=cancelled, lock_fd=lock_fd)
            except (OSError, ValueError, BudgetError, subprocess.SubprocessError) as e:
                result = {**_report(plan), 'outcome': 'infrastructure-error', 'error': str(e)}
            if result['elapsed_seconds'] is None:
                result['elapsed_seconds'] = time.monotonic() - plan['started']
            json.dump(result, f)
            f.write('\n')
        os.replace(temporary, path)
    except OSError as e:
        raise BudgetError(f'cannot publish Lean resource report {path}: {e}') from e
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    outcome = result['outcome']
    if outcome == 'oom':
        raise ResourceFault(_OOM_MESSAGE)
    if interrupt:
        raise KeyboardInterrupt
    if outcome == 'wall-timeout':
        return None
    if outcome == 'infrastructure-error':
        raise BudgetError(result['error'])
    if outcome == 'cancelled':
        if number := cancelled():
            return -number
        raise BudgetError('Lean scope was cancelled')
    return result['returncode']


def run(work, argv, *, kind, report, deadline=None, cwd=None, env=None, stdin=None,
        stdout=None, stderr=None) -> int | None:
    """Run a configured build; ``deadline`` is an absolute monotonic timestamp."""
    limits = _require_policy(work, kind)
    return _run(limits, argv, kind=kind, report=report, deadline=deadline, cwd=cwd, env=env,
                stdin=stdin, stdout=stdout, stderr=stderr)


def _diagnostic_lock(work):
    # proof.sh holds a shared lock on fd 9. Keep a copy in the supervisor so even
    # caller death cannot release it before that supervisor has drained the build.
    try:
        if os.path.samestat(os.fstat(9), (work / 'verifier.lock').stat()):
            return 9
    except OSError:
        pass
    return None


def _archive(work):
    directory = work / 'lean-diagnostics'
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory / f'build-{uuid.uuid4().hex}.json'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', required=True, type=Path)
    parser.add_argument('--kind', required=True, choices=['diagnostic'])
    parser.add_argument('--report', type=Path)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if len(args.command) < 2 or args.command[0] != '--':
        parser.error('expected -- COMMAND [ARG ...]')
    try:
        limits = _require_policy(args.work, args.kind)
        with _signals() as cancelled:
            code = _run(limits, args.command[1:], kind=args.kind, report=args.report or _archive(args.work),
                        cancelled=cancelled, lock_fd=_diagnostic_lock(args.work))
            if number := cancelled():
                return 128 + number
        return 124 if code is None else 128 - code if code < 0 else code
    except ResourceFault as e:
        print(f'lean-budget: {e}', file=sys.stderr)
        return 137
    except (BudgetError, OSError) as e:
        print(f'lean-budget: {e}', file=sys.stderr)
        return 125


if __name__ == '__main__':
    if len(sys.argv) == 6 and sys.argv[1] == '--_supervise':
        _supervise(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4],
                   None if sys.argv[5] == '-' else int(sys.argv[5]))
    else:
        sys.exit(main())
