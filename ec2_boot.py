"""Stage exact EC2 worker recovery and activate it only on an approved new kernel boot."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

import checker_admission
import desk

ROOT = Path(__file__).resolve().parent

TARGET = 'pnp-ec2-boot.target'
GATE = 'pnp-ec2-boot-check.service'
TRIGGER = 'pnp-ec2-boot-activate.service'
PROFILE = 'pnp-ec2-boot.json'
SLICES = ('pnp-heavy.slice', 'pnp-heavy-checkers.slice', 'pnp-heavy-diagnostics.slice')
STAGE = 'ec2-boot-staged'
BOOT_ID = Path('/proc/sys/kernel/random/boot_id')
MOUNT_WAIT_SEC = 120
MOUNT_POLL_SEC = 2
GATE_TIMEOUT_SEC = 130
WORKERS = {
    'desk': ('desk.py', 'schedule', '--proof-default'),
    'dispatch': ('dispatch_sweep.py', 'watch'),
    'lifecycle': ('lifecycle_runner.py', 'run'),
    'repair': ('repair_inbox.py', 'watch'),
    'policy': ('upstream_policy.py', 'watch'),
    'prune': ('prune_runs.py', 'watch'),
}
MAIN = 'pnp-ec2-main.service'
LIFECYCLE = 'pnp-ec2-lifecycle.service'
LEGACY_CHECKER = Path(LIFECYCLE + '.d/95-checker-resources.conf')
BOOT_CHECKER = Path(LIFECYCLE + '.d/99-z-pnp-boot.conf')
PRUNE = 'pnp-ec2-prune.service'
BOOT_PRUNE = Path(PRUNE + '.d/99-z-pnp-boot.conf')
LEGACY_PRUNE = Path(PRUNE + '.d/99-root-storage.conf')
QUALIFIED_PYSAT = Path('pnp-ec2-dispatch.service.d/90-qualified-pysat.conf')
PUBLICATION_DROPINS = tuple(Path(f'pnp-ec2-{role}.service.d/91-own-publication.conf')
                            for role in ('dispatch', 'lifecycle'))
LEGACY_CHECKER_PATH = Path(LIFECYCLE + '.d/92-runtime-path.conf')
LEGACY_REPAIR_CWD = Path('pnp-ec2-repair.service.d/90-omp-live.conf')
PYSAT = 'PNP_PYSAT_PYTHON'
PUBLICATION_INDEX = 'PNP_NATIVE_PUBLICATIONS_INDEX'
SESSION = 'pnp-main'
UID = os.geteuid()
RUNTIME_DIR = Path('/run/user') / str(UID)
SOCKET = RUNTIME_DIR / 'pnp-live/tmux'
PID_FILE = RUNTIME_DIR / 'pnp-ec2-main/server.pid'
BASH = '/run/current-system/sw/bin/bash'


class BootError(Exception):
    pass


class MountNotReady(BootError):
    pass


def boot_id():
    value = BOOT_ID.read_text().strip()
    require(re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value), 'invalid kernel boot ID')
    return value


def require(ok, message):
    if not ok:
        raise BootError(message)


def capture(*args, env=None, timeout=30):
    result = subprocess.run(args, env=env, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    require(result.returncode == 0, f'{Path(args[0]).name} {args[1]} failed')
    return result.stdout.strip()


def ctl(*args):
    return capture('systemctl', '--user', *args)


@contextmanager
def open_owned(path, *, private=False):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as f:
        info = os.fstat(f.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == UID
                and (not private or not info.st_mode & 0o077),
                f'expected an {"owner-only" if private else "owner-held"} regular file: {path}')
        yield f


def absolute(value):
    path = Path(value)
    require(path.is_absolute() and str(path) == value and '..' not in path.parts
            and not any(ord(ch) < 32 for ch in value), f'expected an absolute path: {value!r}')
    return path


def session_location(state, session):
    sessions = (state / 'sessions-live').resolve(strict=True)
    require(session.parent.resolve(strict=True) == sessions
            and re.fullmatch(r'.+_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\.jsonl', session.name),
            'select an exact absolute Main JSONL from sessions-live (not a symlink or latest file)')
    with open_owned(session) as f:
        require(f.read(1), 'saved Main transcript is empty')
    # Omp may prepend title records or rewrite the transcript during normal use.
    # Pin its exact UUID-bearing filename and canonical directory, not its bytes or inode.
    return str(sessions / session.name)


def prune_storage(spec, samples):
    target, sep, uuid = spec.rpartition('=')
    require(sep and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}', uuid),
            'give the approved prune archive as --prune-storage TARGET=UUID')
    mount = absolute(target)
    require(mount.anchor == '/', 'prune storage must be an absolute mountpoint')
    extra = [absolute(path) for path in samples]
    require(len(extra) <= 32 and len(set(extra)) == len(extra) and mount not in extra
            and all(path.anchor == '/' for path in extra), 'give distinct absolute prune sample mountpoints')
    return {'mount': str(mount), 'uuid': uuid, 'samples': [str(path) for path in extra]}


def make_profile(session, mounts, prune_spec, prune_samples):
    required = {}
    for entry in mounts:
        target, sep, uuid = entry.rpartition('=')
        require(sep and target not in required and re.fullmatch(r'[A-Za-z0-9-]+', uuid),
                'give each required mount exactly once as TARGET=UUID')
        required[str(absolute(target))] = uuid.lower()
    require('/' in required, 'include the exact root filesystem with --mount /=UUID')
    storage = prune_storage(prune_spec, prune_samples)
    require(storage['mount'] == '/' or storage['mount'] not in required,
            'optional prune archive must not gate the proof cohort; omit it from --mount')
    require(storage['mount'] != '/' or storage['uuid'].lower() == required['/'],
            'prune root UUID must match the required root UUID')
    home = absolute(os.environ['HOME'])
    state = state_directory()
    session = absolute(session)
    env = {'HOME': str(home), 'PATH': os.environ['PNP_BOOT_WORKER_PATH'],
           'OMP_PROFILE': 'pnp-live', 'XDG_RUNTIME_DIR': str(RUNTIME_DIR)}
    env['PNP_BWRAP'] = str(absolute(os.environ.get('PNP_BWRAP', str(ROOT / '.workdir/lifecycle-bwrap/bin/bwrap'))))
    for key, default in {'XDG_CONFIG_HOME': '.config', 'XDG_DATA_HOME': '.local/share',
                         'XDG_STATE_HOME': '.local/state', 'XDG_CACHE_HOME': '.cache'}.items():
        env[key] = str(absolute(os.environ.get(key) or str(home / default)))
    for name in (PUBLICATION_INDEX, PYSAT):
        if name in os.environ:
            env[name] = str(absolute(os.environ[name]))
    env.update(approved_environment(manager_directory(), env))
    return {'version': 2, 'staged_boot_id': boot_id(), 'root': str(ROOT), 'state': str(state), 'session': str(session),
            'session_location': session_location(state, session), 'mounts': required,
            'environment': env, 'prune_storage': storage}


def verify_mounts(profile):
    for mount, uuid in profile['mounts'].items():
        try:
            actual = capture('findmnt', '--noheadings', '--raw', '--nocanonicalize', '--output', 'UUID',
                             '--mountpoint', mount, timeout=5)
        except (BootError, subprocess.TimeoutExpired):
            raise MountNotReady(f'required filesystem {mount} is not mounted with UUID {uuid}') from None
        require(actual.lower() == uuid, f'required filesystem {mount} has the wrong UUID (expected {uuid})')


def wait_for_mounts(profile):
    deadline = time.monotonic() + MOUNT_WAIT_SEC
    reported = None
    while True:
        try:
            verify_mounts(profile)
            return
        except MountNotReady as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BootError(f'{exc}; boot mount wait expired') from None
            if str(exc) != reported:
                reported = str(exc)
                print(f'{reported}; waiting up to {MOUNT_WAIT_SEC}s for exact boot storage', flush=True)
            time.sleep(min(remaining, MOUNT_POLL_SEC))


def verify_existing_state(profile, *, wait=False):
    if wait:
        wait_for_mounts(profile)
    else:
        verify_mounts(profile)
    work = ROOT / '.workdir'
    require(work.resolve(strict=True) == work, 'active workflow directory was redirected')
    try:
        desk.authority(work)
    except desk.DeskError as e:
        raise BootError(str(e)) from None
    directory = work / 'desk'
    info = directory.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == UID and not info.st_mode & 0o077,
            'unsafe existing desk directory')
    # Never initialize, migrate, checkpoint, or open SQLite here (even read-only
    # SQLite may create shared-memory files). The scheduler owns its journal.
    with open_owned(directory / 'state.sqlite3', private=True) as f:
        require(f.read(16) == b'SQLite format 3\x00', 'existing desk journal is not SQLite')


def verify_native(profile):
    state = Path(profile['state'])
    require(session_location(state, Path(profile['session'])) == profile['session_location'],
            'saved Main transcript identity changed; reconcile the existing owner')
    runtime = state / 'runtime'
    engine = (runtime / 'omp/lib/omp/omp').resolve(strict=True)
    require(engine.is_relative_to('/nix/store') and engine.parts[-3:] == ('lib', 'omp', 'omp')
            and os.access(engine, os.X_OK), 'expected the pinned Nix Omp engine')
    require(capture(str(engine), '--version', env=profile['environment'] | {'BUN_BE_BUN': '1'}) == '1.4.5',
            'expected the Omp 19.1.0 Bun engine version 1.4.5')
    require((ROOT / '.workdir/native-runtime/node_modules/@oh-my-pi/pi-coding-agent').is_dir(),
            'missing pinned Main SDK; prepare it separately without starting Main')
    for tool in (BASH, runtime / 'tmux/bin/tmux'):
        require(Path(tool).is_file() and os.access(tool, os.X_OK), f'missing Main terminal tool: {tool}')
    for tool in ('flock', 'realpath'):
        require(shutil.which(tool, path=profile['environment']['PATH']), f'missing Main launcher tool: {tool}')
    require((ROOT / 'ops/native-main.sh').is_file() and (ROOT / 'ops/native-main.ts').is_file(),
            'missing native Main launcher files in the deployed checkout')


def verify_slices():
    for unit in SLICES:
        fields = ctl('show', '--property=LoadState,FragmentPath,Transient', '--', unit)
        values = dict(line.split('=', 1) for line in fields.splitlines() if '=' in line)
        fragment = Path(values.get('FragmentPath', ''))
        require(values.get('LoadState') == 'loaded' and values.get('Transient') == 'no'
                and fragment.is_absolute() and fragment.is_file()
                and not fragment.resolve().is_relative_to('/run'),
                f'{unit} must be persistently installed and loaded in the user manager')


def qualify_checkers(profile):
    path = Path(profile['state']) / 'checker-resources.json'
    try:
        policy = checker_admission.load(path)
        checker_admission.qualify(policy)
    except (OSError, ValueError, RecursionError) as e:
        raise BootError(f'checker qualification failed for {path}: {e}') from None


def verify_checker_runtime(profile):
    qualify_checkers(profile)
    verify_slices()
    require(subprocess.run([python(profile), '-B', '-u', ROOT / 'lifecycle_runner.py', 'check-runtime'],
                           cwd=ROOT, env=worker_env(profile, 'lifecycle'), timeout=30, check=False).returncode == 0,
            'lifecycle runtime check failed')


def native_owner_busy():
    path = ROOT / '.workdir/native-dispatch.owner.lock'
    try:
        with open_owned(path) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


def start_main(profile):
    verify_main_socket()
    SOCKET.parent.mkdir(mode=0o700, exist_ok=True)
    # Reserve the PID output before starting tmux. Failed prerequisites must not
    # leave behind a detached terminal or overwrite an existing server PID.
    with PID_FILE.open('x') as f:
        try:
            # The native launcher still acquires and holds the real exclusive owner lock.
            # Its argv goes straight to tmux, with no reconstructed shell command.
            pid = capture(str(Path(profile['state']) / 'runtime/tmux/bin/tmux'), '-f', '/dev/null', '-S', str(SOCKET),
                          'new-session', '-d', '-s', SESSION, '-c', str(ROOT), BASH, str(ROOT / 'ops/native-main.sh'),
                          'run', profile['session'], ';', 'set-option', '-w', '-t', f'{SESSION}:0', 'remain-on-exit', 'on',
                          ';', 'display-message', '-p', '-t', SESSION, '#{pid}', env=worker_env(profile, 'main'))
            require(re.fullmatch(r'[1-9][0-9]*', pid), 'tmux did not return a server PID')
            f.write(pid + '\n')
        except (BootError, OSError, subprocess.TimeoutExpired):
            PID_FILE.unlink()
            raise


def verify_main_socket():
    require(not os.path.lexists(SOCKET), 'Main tmux socket already exists; inspect the exact terminal, do not unlink it')
    require(not os.path.lexists(PID_FILE), 'Main tmux PID file already exists; inspect the exact terminal')
    info = PID_FILE.parent.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == UID and not info.st_mode & 0o077,
            'Main service runtime directory must be owner-only')
    try:
        info = SOCKET.parent.lstat()
    except FileNotFoundError:
        return
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == UID and not info.st_mode & 0o077,
            'Main tmux socket directory must be owner-only')


def python(profile):
    return str(Path(profile['state']) / 'runtime/python/bin/python3')


def worker_env(profile, role):
    env = profile['environment'].copy()
    for name, users in {'PNP_BWRAP': ('lifecycle',), PYSAT: ('dispatch',),
                        PUBLICATION_INDEX: ('dispatch', 'lifecycle')}.items():
        if role not in users:
            env.pop(name, None)
    return env


def worker_command(profile, worker):
    argv = [python(profile), '-B', '-u', str(ROOT / WORKERS[worker][0]), *WORKERS[worker][1:]]
    if worker == 'lifecycle':
        argv += ['--checker-resource-config', str(Path(profile['state']) / 'checker-resources.json')]
    if worker == 'prune':
        storage = profile['prune_storage']
        if storage['mount'] == '/' and not storage['samples']:
            return argv + ['--storage-root-uuid', storage['uuid']]
        argv += ['--storage-mount', storage['mount'], '--storage-uuid', storage['uuid']]
        for sample in storage['samples']:
            argv += ['--sample-mount', sample]
    return argv


def service(role):
    return f'pnp-ec2-{role}.service'


def systemd_word(arg):
    arg = str(arg)
    require(not any(ord(ch) < 32 or ord(ch) == 127 for ch in arg), 'invalid unit path or argument')
    return '"' + arg.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def render_trigger(profile, staged_profile):
    argv = [':' + python(profile), '-B', ROOT / 'ec2_boot.py', '--staged-profile', staged_profile]
    command = ' '.join(map(systemd_word, argv))
    return ('[Unit]\nDescription=Restore the original PNP cohort on a later kernel boot\n'
            '[Service]\nType=oneshot\nRemainAfterExit=yes\nUMask=0077\n'
            f'ExecCondition={command} check-next-boot\nExecStart={command} activate-next-boot\n').encode()


def render(profile, directory):
    launcher = [python(profile), '-B', str(ROOT / 'ec2_boot.py'), '--unit-profile', str(directory / PROFILE)]

    def invoke(role):
        # ':' disables systemd's $-variable expansion; percent specifiers are escaped above.
        return ' '.join(map(systemd_word, [':' + launcher[0], *launcher[1:], role]))

    unit = '\n[Service]\nUMask=0077\n'
    roles = [*map(service, WORKERS), MAIN]
    files = {PROFILE: (json.dumps(profile, indent=2, sort_keys=True) + '\n').encode(),
             TARGET: ('[Unit]\nDescription=PNP original Omp boot cohort\nWants=' + ' '.join(roles) + '\n').encode(),
             GATE: ('[Unit]\nDescription=Verify existing PNP authority and storage\n' + unit
                    + f'Type=oneshot\nTimeoutStartSec={GATE_TIMEOUT_SEC}s\nExecStart={invoke("check-storage")}\n').encode()}
    for role in WORKERS:
        after = [GATE]
        if role == 'dispatch':
            after.append(service('desk'))
        if role == 'lifecycle':
            after.extend([service('dispatch'), *SLICES])
        # Keep renewals, releases and recovery independent of checker qualification.
        requires = [GATE, *SLICES] if role == 'lifecycle' else [GATE]
        body = (f'[Unit]\nDescription=PNP EC2 {role}\nRequires={" ".join(requires)}\n'
                f'After={" ".join(after)}\n' + unit + 'Type=exec\nRestart=on-failure\nRestartSec=5s\n')
        if role == 'lifecycle':
            body += ('KillMode=mixed\nKillSignal=SIGINT\nSendSIGKILL=no\nTimeoutStopSec=infinity\n'
                     f'SuccessExitStatus=130\nExecCondition={invoke("check-lifecycle")}\n')
        else:
            body += 'KillMode=mixed\nSendSIGKILL=no\nTimeoutStopSec=90s\n'
        files[service(role)] = (body + f'ExecStart={invoke(role)}\n').encode()
    # Only published to the volatile unit path at the approved new-boot boundary.
    # The original persistent checker override is kept intact for transient recovery.
    for path, role in ((BOOT_CHECKER, 'lifecycle'), (BOOT_PRUNE, 'prune')):
        files[str(path)] = f'[Service]\nExecStart=\nExecStart={invoke(role)}\n'.encode()
    files[MAIN] = (f'[Unit]\nDescription=PNP exact original Omp Main terminal\nRequires={GATE}\n'
                   f'After={GATE} {service("desk")} {service("dispatch")}\n' + unit
                   + 'Type=forking\nRuntimeDirectory=pnp-ec2-main\nRuntimeDirectoryMode=0700\n'
                   'PIDFile=%t/pnp-ec2-main/server.pid\nKillMode=mixed\nSendSIGKILL=no\n'
                   'TimeoutStopSec=infinity\n'
                   f'ExecCondition={invoke("check-main-lock")}\nExecStartPre={invoke("check-main-runtime")}\n'
                   f'ExecStart={invoke("main")}\n').encode()
    return files


def manager_directory():
    # The live profile's XDG_CONFIG_HOME need not be the manager's unit directory.
    return Path(os.environ['HOME']) / '.config/systemd/user'


def dropin_statements(path):
    with open_owned(path) as f:
        content = f.read(4097)
    require(len(content) <= 4096, f'unit override is too large: {path}')
    lines = content.decode().splitlines()
    require(not any(line.rstrip().endswith('\\') for line in lines), f'unit override has a continuation: {path}')
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith(('#', ';'))]


def environment_path(path, variable):
    statements = dropin_statements(path)
    require(len(statements) == 2 and statements[0] == '[Service]',
            f'expected only the approved {variable} assignment: {path}')
    match = re.fullmatch(rf'Environment={variable}=(/[-A-Za-z0-9._/]+)', statements[1])
    if match is None:
        raise BootError(f'expected only the approved {variable} assignment: {path}')
    return absolute(match[1])


def approved_environment(directory, env, *, check_paths=True):
    selected = {}
    solver = directory / QUALIFIED_PYSAT
    if os.path.lexists(solver):
        interpreter = environment_path(solver, PYSAT)
        if check_paths:
            require(os.access(interpreter, os.X_OK) and interpreter.is_file(),
                    f'approved PySAT entrypoint is not executable: {interpreter}')
        # Keep the venv entrypoint, not its target lacking the venv site packages.
        selected[PYSAT] = str(interpreter)
    indexes = [directory / relative for relative in PUBLICATION_DROPINS]
    if any(os.path.lexists(path) for path in indexes):
        require(all(os.path.lexists(path) for path in indexes),
                'approved own-publication index must be selected in both dispatch and lifecycle')
        index, other = (environment_path(path, PUBLICATION_INDEX) for path in indexes)
        require(index == other, 'dispatch and lifecycle must select the same approved own-publication index')
        if check_paths:
            with open_owned(index) as evidence:
                require(not os.fstat(evidence.fileno()).st_mode & 0o022,
                        'approved own-publication index must be owner-controlled')
        selected[PUBLICATION_INDEX] = str(index)
    for name, path in selected.items():
        require(env.get(name, path) == path, f'{name} disagrees with the approved worker override')
    return selected


def verify_legacy_checker(path, profile):
    statements = dropin_statements(path)
    # Do not parse arbitrary systemd quoting, expansions or continuations. Only
    # the exact approved command and otherwise identical directives are accepted.
    expected = ['[Service]', 'ExecStart=',
                f'ExecStart={python(profile)} -u lifecycle_runner.py run --checker-resource-config '
                f'{Path(profile["state"]) / "checker-resources.json"}',
                'Restart=on-failure', 'KillMode=mixed', 'KillSignal=SIGINT', 'TimeoutStopSec=infinity']
    require(statements[:3] == expected[:3] and sorted(statements[3:]) == sorted(expected[3:]),
            f'legacy checker override differs from the approved command: {path}')


def state_directory():
    home = absolute(os.environ['HOME'])
    return absolute(os.environ.get('XDG_STATE_HOME') or str(home / '.local/state')) / 'pnp'


def runtime_units():
    return RUNTIME_DIR / 'systemd/user'


def verify_staging(directory, unit_paths):
    candidate = directory.resolve()
    for base in map(Path.resolve, unit_paths):
        require(not (candidate.is_relative_to(base) or base.is_relative_to(candidate)),
                f'boot staging overlaps the active unit path: {base}')


def manager_paths():
    require(UID != 0, 'run as the existing unprivileged worker owner')
    # Follow the manager that owns the existing units, not shell XDG unit lookup.
    paths = [Path(path) for path in ctl('show', '--property=UnitPath', '--value').split()]
    require(runtime_units() in paths and manager_directory() in paths,
            'connected user manager does not have the expected EC2 unit paths')
    return paths


def verify_manager(unit_paths, files, profile, *, allow_transient=False):
    directory = manager_directory()
    selected = approved_environment(directory, profile['environment'], check_paths=False)
    require(all(profile['environment'].get(name) == path for name, path in selected.items()),
            'approved worker overrides changed while preparing the boot profile')
    runtime = Path(profile['state']) / 'runtime'
    legacy_path = ':'.join([*(str(runtime / tool / 'bin') for tool in ('git', 'gh', 'python', 'node', 'tmux')),
                            '/run/current-system/sw/bin', '/usr/bin', '/bin'])
    expected_dropins = {
        directory / LEGACY_CHECKER_PATH: ['[Service]', f'Environment=\"PATH={legacy_path}\"'],
        directory / LEGACY_REPAIR_CWD: ['[Service]', f'WorkingDirectory={ROOT}'],
    }
    storage = profile['prune_storage']
    if storage['mount'] == '/':
        expected_dropins[directory / LEGACY_PRUNE] = [
            '[Service]', 'ExecStart=',
            f'ExecStart={python(profile)} -u prune_runs.py watch --storage-root-uuid {storage["uuid"]}'
        ]
    approved_paths = {directory / path for path in (QUALIFIED_PYSAT, *PUBLICATION_DROPINS)}
    for base in unit_paths:
        if allow_transient and base == RUNTIME_DIR / 'systemd/transient':
            continue  # Stage may run while the existing transient workers are live.
        for name in unit_names(files):
            require(not os.path.lexists(base / name), f'previous unit definition would conflict: {base / name}')
            stem, suffix = name.rsplit('.', 1)
            prefixes = [name, suffix, *(stem[:i + 1] + '.' + suffix for i, c in enumerate(stem) if c == '-')]
            for prefix in prefixes:
                for dropin in (base / f'{prefix}.d').glob('*.conf'):
                    if dropin == directory / LEGACY_CHECKER:
                        verify_legacy_checker(dropin, profile)
                        continue
                    if dropin in approved_paths:
                        continue  # approved_environment checks only the exact allowed assignments.
                    if dropin in expected_dropins:
                        require(dropin_statements(dropin) == expected_dropins[dropin],
                                f'worker override differs from the approved directives: {dropin}')
                        continue
                    raise BootError(f'check conflicting override before activation: {dropin}')


def unit_names(files):
    return [name for name in files if '/' not in name and name != PROFILE]


def owned_directory(path):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == UID and not info.st_mode & 0o022,
            f'unsafe boot bundle directory: {path}')


def validate_targets(directory, files, *, complete=False):
    if os.path.lexists(directory):
        owned_directory(directory)
    have_profile = os.path.lexists(directory / PROFILE)
    for name, contents in files.items():
        path = directory / name
        if path.parent != directory and os.path.lexists(path.parent):
            owned_directory(path.parent)
        if os.path.lexists(path):
            require(have_profile, f'refusing to replace previous boot file: {path}')
            with open_owned(path, private=True) as f:
                require(f.read(len(contents) + 1) == contents, f'different boot bundle bytes: {path}')
        elif complete:
            raise BootError(f'incomplete boot bundle: {path}')


def sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def stage_lock(state):
    owned_directory(state)
    path = state / 'pnp-ec2-boot.lock'
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), 'rb+') as lock:
        info = os.fstat(lock.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == UID and not info.st_mode & 0o077,
                'unsafe boot installation lock')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def publish_file(path, contents):
    with tempfile.NamedTemporaryFile(dir=path.parent) as temp:
        temp.write(contents)
        temp.flush()
        os.fsync(temp.fileno())
        os.link(temp.name, path)  # Never replace someone else's unit.


def validate_trigger(profile, staged_profile):
    directory = manager_directory()
    trigger = directory / TRIGGER
    enabled = directory / 'default.target.wants' / TRIGGER
    target = f'../{TRIGGER}'
    contents = render_trigger(profile, staged_profile)
    for path in (directory, enabled.parent):
        if os.path.lexists(path):
            owned_directory(path)
    if os.path.lexists(trigger):
        with open_owned(trigger, private=True) as f:
            require(f.read(len(contents) + 1) == contents, f'refusing to replace a different boot trigger: {trigger}')
    if os.path.lexists(enabled):
        require(enabled.is_symlink() and os.readlink(enabled) == target, f'conflicting boot enablement: {enabled}')
    return trigger, enabled, target, contents


def configure_trigger(profile, staged_profile, unit_paths, *, enable):
    trigger, enabled, target, contents = validate_trigger(profile, staged_profile)
    directory = trigger.parent
    if enable:
        require(capture('loginctl', 'show-user', str(UID), '--property=Linger', '--value') == 'yes',
                'unattended recovery requires existing user lingering; ask the host operator')
        for path in unit_paths:
            if path != directory:
                require(not os.path.lexists(path / TRIGGER), f'conflicting boot trigger: {path / TRIGGER}')
            for prefix in (TRIGGER, 'pnp-ec2-boot-.service', 'pnp-ec2-.service', 'pnp-.service', 'service'):
                require(not any((path / f'{prefix}.d').glob('*.conf')),
                        f'conflicting boot trigger drop-in at {path / (prefix + ".d")}')
        enabled.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not trigger.exists():
            publish_file(trigger, contents)
        sync_dir(directory)
        if not enabled.is_symlink():
            enabled.symlink_to(target)
        sync_dir(enabled.parent)
        sync_dir(directory)
    else:
        if enabled.is_symlink():
            enabled.unlink()
            sync_dir(enabled.parent)
        if trigger.exists():
            trigger.unlink()
            sync_dir(directory)


def publish(directory, files):
    validate_targets(directory, files)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, contents in files.items():
        path = directory / name
        if not path.exists():
            path.parent.mkdir(mode=0o700, exist_ok=True)
            publish_file(path, contents)
            if path.parent != directory:
                sync_dir(path.parent)
    sync_dir(directory)


def load_profile(path):
    with open_owned(path, private=True) as f:
        data = json.load(f)
    require(isinstance(data, dict) and data.get('version') == 2 and data.get('root') == str(ROOT),
            'boot profile does not belong to this exact deployed checkout')
    return data


def remove_bundle(directory, files):
    validate_targets(directory, files)
    for name in reversed(files):  # Preserve the profile until the matching definitions are gone.
        path = directory / name
        path.unlink(missing_ok=True)
        if path.parent != directory and path.parent.is_dir():
            sync_dir(path.parent)
    if directory.is_dir():
        sync_dir(directory)


def require_boundary(profile, approved):
    require(approved == boot_id(), 'approval does not name the current kernel boot')
    require(profile['staged_boot_id'] != approved, 'activation is forbidden on the boot that staged this bundle')


def activate(stage, profile, approved, unit_paths):
    require_boundary(profile, approved)
    directory = runtime_units()
    validate_targets(stage, render(profile, directory), complete=True)
    files = render(profile | {'activated_boot_id': approved}, directory)
    verify_manager(unit_paths, files, profile)
    for path in (RUNTIME_DIR, directory.parent):
        if os.path.lexists(path):
            owned_directory(path)
    units = unit_names(files)
    require(not ctl('list-units', '--all', '--plain', '--no-legend', '--full', '--', *units),
            'an EC2 cohort unit is already loaded; do not activate over existing ownership')
    publish(directory, files)
    ctl('daemon-reload')
    ctl('start', '--no-block', '--', TARGET)


def next_boot(action, staged_profile):
    profile = load_profile(staged_profile)
    state = Path(profile['state'])
    stage = state / STAGE
    require(staged_profile == stage / PROFILE, 'boot trigger requires the exact offline stage')
    current = boot_id()
    if action == 'check-next-boot':
        return int(profile['staged_boot_id'] == current)
    require(action == 'activate-next-boot', 'unknown boot trigger action')
    require_boundary(profile, current)
    os.environ.clear()
    os.environ.update(worker_env(profile, action))
    unit_paths = manager_paths()
    verify_staging(stage, unit_paths)
    with stage_lock(state):
        # Rollback can disarm the durable trigger after ExecCondition ran.
        trigger, enabled, _, _ = validate_trigger(profile, staged_profile)
        require(trigger.is_file() and enabled.is_symlink(), 'future boot trigger has not been enabled')
        activate(stage, profile, current, unit_paths)
    return 0


def deactivate(profile, approved):
    require_boundary(profile, approved)
    require(profile.get('activated_boot_id') == approved, 'bundle is not active on the approved boot')
    directory = runtime_units()
    files = render(profile, directory)
    units = unit_names(files)
    require(not ctl('list-units', '--state=active,activating,deactivating,reloading,refreshing',
                    '--plain', '--no-legend', '--full', '--', *units),
            'boot cohort still active; reconcile and stop it at the approved owner boundary first')
    require(not ctl('list-jobs', '--no-legend', '--full', '--', *units),
            'boot cohort still has queued jobs')
    remove_bundle(directory, files)
    ctl('daemon-reload')


def unit_action(action, profile):
    current = boot_id()
    require(profile.get('activated_boot_id') == current and profile['staged_boot_id'] != current,
            'boot units require approval for this new kernel boot')
    # Child commands use the pinned PATH/XDG only, not tokens inherited from the manager.
    os.environ.clear()
    os.environ.update(worker_env(profile, action))
    if action == 'check-storage':
        verify_existing_state(profile, wait=True)
        return 0
    os.chdir(ROOT)
    if action == 'check-lifecycle':
        verify_checker_runtime(profile)
    elif action == 'check-main-lock':
        if native_owner_busy():
            print('Existing native Main owner holds the lock; not starting another terminal.', flush=True)
            return 1
    elif action == 'check-main-runtime':
        verify_native(profile)
        verify_main_socket()
    elif action == 'main':
        start_main(profile)
    elif action in WORKERS:
        if action == 'desk':
            # Recheck before the existing scheduler opens its writer, including on restarts.
            verify_existing_state(profile)
        argv = worker_command(profile, action)
        os.execv(argv[0], argv)
    else:
        raise BootError('unknown boot unit action')
    return 0


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--unit-profile', type=Path, help=argparse.SUPPRESS)
    cli.add_argument('--staged-profile', type=Path, help=argparse.SUPPRESS)
    commands = cli.add_subparsers(dest='action', required=True)
    for action in ('boot-plan', 'boot-verify', 'boot-stage', 'boot-install'):
        sub = commands.add_parser(action)
        sub.add_argument('session', metavar='SESSION_FILE')
        sub.add_argument('--mount', action='append', required=True, metavar='TARGET=UUID')
        sub.add_argument('--prune-storage', required=True, metavar='TARGET=UUID',
                         help='pin approved storage telemetry; an optional archive never gates the proof cohort')
        sub.add_argument('--prune-sample-mount', action='append', default=[], metavar='TARGET')
    for action in ('boot-activate', 'boot-deactivate'):
        commands.add_parser(action).add_argument('--boot-id', required=True, metavar='APPROVED_BOOT_ID')
    for action in ('boot-rollback', 'boot-checkers', 'check-storage', 'check-lifecycle', 'check-main-lock',
                   'check-main-runtime', 'check-next-boot', 'activate-next-boot', *WORKERS, 'main'):
        commands.add_parser(action)
    args = cli.parse_args()
    action = args.action
    if args.staged_profile is not None:
        return next_boot(action, args.staged_profile)
    directory = runtime_units()
    active_profile = directory / PROFILE
    if args.unit_profile is not None:
        require(args.unit_profile == active_profile, 'unit actions use only the approved volatile boot profile')
        return unit_action(action, load_profile(active_profile))
    state = state_directory()
    stage = state / STAGE
    staged_profile = stage / PROFILE
    if action == 'boot-checkers':
        profile = load_profile(active_profile if active_profile.exists() else staged_profile)
        verify_checker_runtime(profile)
        print('Current boot checker resources and runtime qualified; no units started.')
        return 0
    if action in ('boot-activate', 'boot-deactivate', 'boot-rollback'):
        unit_paths = manager_paths()
        verify_staging(stage, unit_paths)
        with stage_lock(state):
            if action == 'boot-activate':
                activate(stage, load_profile(staged_profile), args.boot_id, unit_paths)
                print(f'Queued {TARGET} on the approved kernel boot. Inspect the gate and individual services.')
            elif action == 'boot-deactivate':
                deactivate(load_profile(active_profile), args.boot_id)
                print('Removed matching volatile boot definitions; no service stopped.')
            elif os.path.lexists(staged_profile):
                profile = load_profile(staged_profile)
                files = render(profile, directory)
                validate_targets(stage, files)
                configure_trigger(profile, staged_profile, unit_paths, enable=False)
                remove_bundle(stage, files)
                print('Removed future boot trigger and offline stage; active definitions and processes unchanged.')
        return 0
    require(action in ('boot-plan', 'boot-verify', 'boot-stage', 'boot-install'), 'unit action requires its boot profile')
    profile = make_profile(args.session, args.mount, args.prune_storage, args.prune_sample_mount)
    files = render(profile, directory)
    if action == 'boot-plan':
        print(f'Offline stage: {stage}')
        print('boot-install additionally enables one inert bootstrap for later kernel boots; no live workers are loaded.')
        print('The previous checker and storage overrides stay intact for transient recovery.')
        if PYSAT in profile['environment']:
            print(f'Preserve dispatch-only PySAT entrypoint: {profile["environment"][PYSAT]}')
        if PUBLICATION_INDEX in profile['environment']:
            print(f'Preserve dispatch/lifecycle own-publication index: {profile["environment"][PUBLICATION_INDEX]}')
        for target, uuid in profile['mounts'].items():
            print(f'Require mounted filesystem: {target} UUID={uuid}')
        for role in WORKERS:
            print(f'{service(role)}: {shlex.join(worker_command(profile, role))}')
        print('Prune sampling checks the optional archive and sample mounts independently of proof startup.')
        print(f'{MAIN}: {BASH} {ROOT}/ops/native-main.sh run {shlex.quote(profile["session"])}')
        tmux = [str(Path(profile['state']) / 'runtime/tmux/bin/tmux'), '-S', str(SOCKET)]
        print(f'Main attach: {shlex.join([*tmux, "attach", "-t", SESSION])}')
        print('Check Main pane: ' + shlex.join([*tmux, 'list-panes', '-t', SESSION, '-F',
                                             '#{pane_pid} dead=#{pane_dead} exit=#{pane_dead_status}']))
        print('For graceful checker drain, signal only the lifecycle parent; stop can propagate to checker units:')
        print(f'  systemctl --user kill --kill-whom=main --signal=SIGINT {service("lifecycle")}')
        print('After real current-boot qualification, publish the approved private config atomically, then run:')
        print('  bash ops/ec2-workers.sh boot-checkers')
        print(f'  systemctl --user start {service("lifecycle")}')
        print('The existing desk journal remains authoritative for arm, drain, STOP and uncertainty.')
        print('Stage never touches the unit search path. Install and rollback do not reload or touch running workers.')
        return 0
    unit_paths = manager_paths()
    verify_staging(stage, unit_paths)
    verify_manager(unit_paths, files, profile, allow_transient=True)
    verify_existing_state(profile)
    verify_native(profile)
    if action in ('boot-stage', 'boot-install'):
        with stage_lock(state):
            publish(stage, files)
            sync_dir(state)
            if action == 'boot-install':
                configure_trigger(profile, staged_profile, unit_paths, enable=True)
        print(f'Staged {stage} off the unit search path; no units reloaded or started.')
        if action == 'boot-install':
            print(f'Enabled only {TRIGGER}; it refuses activation on the current kernel boot.')
    else:
        print('Existing authority, exact mounts, journal and native runtime verified; checker qualification is separate.')
    return 0


if __name__ == '__main__':
    os.umask(0o077)
    try:
        raise SystemExit(main())
    except (BootError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f'pnp boot: {exc}', file=sys.stderr)
        # systemd ExecCondition reserves 1–254 for an intentional skip, 255 for failure.
        raise SystemExit(255 if 'check-main-lock' in sys.argv else 1) from None
