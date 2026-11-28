"""Pinned, read-only accepted source and bounded scratch for proof-method checks."""
import argparse
from contextlib import contextmanager
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
from uuid import uuid4


STORE = Path('/nix/store')
SYSTEM_BIN = '/run/current-system/sw/bin:/usr/bin:/bin'
ACCEPTED = 'refs/frontier/accepted-main'
MIRROR = Path('frontier/collection/main.git')
BARE_CONFIG = re.compile(rb'\[core\]\n\trepositoryformatversion = 0\n\tfilemode = (?:true|false)\n\tbare = true\n')
PINS = ('lean-toolchain', 'lake-manifest.json')
DEFS = ('lean/PEqualNP/Defs.lean', 'lean/PEqualNP/Defs')
SHA = re.compile(r'[a-f0-9]{40}')
PKG = re.compile(r'[A-Za-z0-9_-]+')
SCRIPT_LIMIT = 8192
OUTPUT_LIMIT = 9600
SCRATCH_LIMIT = 32 << 20
WALL_SECONDS = 40
TOOLS = ('bash', 'env', 'cat', 'cmp', 'cp', 'cut', 'diff', 'dirname', 'find', 'grep', 'head', 'ln',
         'ls', 'mkdir', 'mktemp', 'mv', 'readlink', 'realpath', 'rm', 'sed', 'sort', 'tail', 'tee', 'timeout', 'tr',
         'wc', 'xargs')
SOLVERS = ('bliss', 'cvc5', 'drat-trim', 'labelg', 'lrat-check', 'yosys', 'yosys-abc', 'z3')
GIT_ENV = {'PATH': SYSTEM_BIN, 'LC_ALL': 'C.UTF-8', 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_ATTR_NOSYSTEM': '1', 'GIT_OPTIONAL_LOCKS': '0',
           'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1', 'GIT_TERMINAL_PROMPT': '0',
           'GIT_ALLOW_PROTOCOL': '', 'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.hooksPath',
           'GIT_CONFIG_VALUE_0': '/dev/null'}


class WorkspaceError(ValueError):
    """A proof-method workspace could not be safely prepared or run."""


def _require(condition, message):
    if not condition:
        raise WorkspaceError(message)


def _owned_dir(path):
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077


def _attempt(work, attempt):
    work, attempt = Path(work), Path(attempt)
    _require(work.is_absolute() and work.resolve(strict=True) == work and work.is_dir(),
             'expected an absolute, direct coordinator work directory')
    _require(attempt.parent == work / 'proof-recovery/attempts' and attempt.resolve(strict=True) == attempt
             and _owned_dir(attempt), 'expected an owned private proof-recovery attempt')
    return work, attempt


def _store_exe(path):
    path = Path(path).resolve(strict=True)
    _require(path.is_relative_to(STORE) and path.is_file() and os.access(path, os.X_OK),
             'expected a trusted Nix runtime executable')
    return path


def _git_exe():
    installed = Path.home() / '.local/state/pnp/runtime/git/bin/git'
    if installed.exists():
        return _store_exe(installed)
    path = shutil.which('git', path=SYSTEM_BIN)
    if path is None:
        raise WorkspaceError('trusted Git is unavailable')
    return Path(path).resolve(strict=True)


def _git(repo, *args, check=True, extra_env=None, data=None, deadline=15):
    git = _git_exe()
    try:
        result = subprocess.run([git, '-C', repo, *args], input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env={**GIT_ENV, 'PATH': f'{git.parent}:{SYSTEM_BIN}',
                                                               **(extra_env or {})}, timeout=deadline)
    except subprocess.TimeoutExpired:
        raise WorkspaceError('trusted local Git operation exceeded its deadline') from None
    if check:
        _require(result.returncode == 0, 'trusted local Git operation failed')
    return result


def _ref(repo, ref):
    text = _git(repo, 'rev-parse', '--verify', ref).stdout.decode('ascii').strip()
    _require(SHA.fullmatch(text), 'invalid trusted Git reference')
    return text


def _base(work):
    base = work / 'proofs'
    meta = base / '.git'
    _require(meta.is_dir() and meta.resolve(strict=True) == meta, 'trusted proof checkout is not direct')
    return base


def _pin(mirror, pin):
    _require(isinstance(pin, str) and SHA.fullmatch(pin), 'expected an exact accepted commit ID')
    accepted = _ref(mirror, ACCEPTED + '^{commit}')
    _require(_git(mirror, 'cat-file', '-t', pin, check=False).stdout == b'commit\n'
             and _git(mirror, 'merge-base', '--is-ancestor', pin, accepted, check=False).returncode == 0,
             'commit is not on trusted accepted main')


@contextmanager
def _lock(path, flags):
    fd = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'rb') as stream:
        try:
            fcntl.flock(stream, flags | fcntl.LOCK_NB)
        except BlockingIOError:
            raise WorkspaceError('trusted proof workspace is busy') from None
        yield


def _objects(work):
    # Mirror provisioning fetches only public upstream main. Mount only objects;
    # not its refs, config, or coordinator metadata. Never fetch from here.
    mirror = work / MIRROR
    objects, config = mirror / 'objects', mirror / 'config'
    _require(all(p.is_dir() and p.resolve() == p for p in (mirror, objects, objects / 'info', objects / 'pack'))
             and config.is_file() and not config.is_symlink() and config.stat().st_size <= 128
             and BARE_CONFIG.fullmatch(config.read_bytes())
             and not any(os.path.lexists(mirror / name) for name in
                         ('commondir', 'gitdir', 'config.worktree', 'shallow', 'info/grafts',
                          'objects/info/alternates', 'objects/info/http-alternates')),
             'accepted Git mirror is not independent or provisioned')
    return objects


def _runtime(work, tree):
    runtime = (work / 'runtime').resolve(strict=True)
    _require(runtime.parent == work and runtime.is_dir(), 'expected trusted local Lean runtime')
    inputs = []
    for name in PINS:
        source = tree / 'lean' / name
        _require(source.resolve(strict=True) == source and source.is_file() and source.stat().st_size <= 65536,
                 'pinned Lean input is invalid')
        data = source.read_bytes()
        _require(data == (runtime / name).read_bytes(), 'accepted pin does not match the cached Lean runtime')
        inputs.append(data)
    release = re.fullmatch(rb'leanprover/lean4:(v\d+\.\d+\.\d+)\s*', inputs[0])
    if release is None:
        raise WorkspaceError('unsupported Lean release pin')
    toolchain = runtime / 'elan/toolchains' / ('leanprover--lean4---' + release[1].decode('ascii'))
    _require(toolchain.resolve(strict=True) == toolchain and all(
        (toolchain / 'bin' / tool).is_file() and os.access(toolchain / 'bin' / tool, os.X_OK)
        for tool in ('lean', 'lake', 'cadical')), 'missing pinned Lean tools')
    manifest = json.loads(inputs[1])
    packages = {}
    names = set()
    specs = manifest.get('packages') if isinstance(manifest, dict) else None
    if not isinstance(specs, list) or len(specs) > 64:
        raise WorkspaceError('invalid Lean package manifest')
    for spec in specs:
        if not isinstance(spec, dict) or 'name' not in spec:
            raise WorkspaceError('invalid Lean package manifest')
        name = spec['name']
        _require(isinstance(name, str) and PKG.fullmatch(name) and name not in names, 'invalid Lean package pin')
        names.add(name)
        build = runtime / 'packages' / name / '.lake/build/lib/lean'
        # The provisioned CLI package has source but no compiled imports.
        if os.path.lexists(build):
            _require(build.is_dir() and build.resolve(strict=True) == build, 'redirected pinned Lean package build')
            packages[name] = build
    _require('mathlib' in packages and (packages['mathlib'] / 'Mathlib.olean').is_file(), 'missing pinned Mathlib')
    return toolchain, packages


def _mathlib_source_mounts(package):
    """Expose the pinned source, never the package checkout or its Git state."""
    root = package / 'Mathlib.lean'
    modules = package / 'Mathlib'
    if not (root.is_file() and modules.is_dir() and root.resolve() == root and modules.resolve() == modules):
        return []
    return ['--ro-bind', root, '/mathlib-source/Mathlib.lean',
            '--ro-bind', modules, '/mathlib-source/Mathlib',
            '--setenv', 'PNP_MATHLIB_SOURCE', '/mathlib-source']


def prepare(work: Path, pin: str, attempt: Path) -> None:
    """Freeze one accepted pin before starting the native research session."""
    work, attempt = _attempt(work, attempt)
    objects = _objects(work)
    _pin(objects.parent, pin)
    workspace = attempt / 'proof-workspace'
    _require(not os.path.lexists(workspace), 'proof workspace already exists')
    with tempfile.TemporaryDirectory(prefix='.prepare.', dir=attempt) as temporary:
        stage = Path(temporary) / 'workspace'
        tree = stage / 'accepted'
        tree.mkdir(mode=0o700, parents=True)
        stage.chmod(0o700)
        _git(tree, 'init', '--quiet', '--object-format=sha1', '--template=')
        # The public Outside corpus exceeds 2 GiB. Keep every path readable by
        # git show HEAD:path, but materialize only the (small) remaining source.
        env = {'GIT_ALTERNATE_OBJECT_DIRECTORIES': str(objects)}
        _git(tree, 'sparse-checkout', 'set', '--no-cone', '--stdin',
             data=b'/*\n!/lean/PEqualNP/Outside/*\n', extra_env=env)
        _git(tree, 'checkout', '--quiet', '--detach', pin, extra_env=env, deadline=40)
        _runtime(work, tree)
        stage.rename(workspace)


# Fixed PID 1 program. A writable tmpfs is fresh each call. The only writeback
# is a bounded opaque archive; neither archive extraction nor user path lookup
# runs in the host namespace. Background children never survive the command.
_RUNNER = r'''
import ctypes, os, resource, signal, struct, subprocess, sys, tarfile
from pathlib import Path

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
resource.setrlimit(resource.RLIMIT_FSIZE, (int(sys.argv[1]),) * 2)
resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
if os.getpid() != 1 or ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
    sys.exit(125)

# The archive is never evaluated as code and cannot escape the writable tmpfs.
with open('/scratch-next', 'wb') as saved:
    if os.path.isfile('/scratch-previous'):
        with tarfile.open('/scratch-previous', 'r:') as old:
            old.extractall('/scratch', filter='data')
    scratch = Path('/scratch/hypothesis')
    scratch.mkdir(exist_ok=True)
    os.mkdir('/scratch/tmp', 0o700)
    os.mkdir('/scratch/home', 0o700)
    result = subprocess.run(['/bin/bash', '--noprofile', '--norc', '/script'], cwd=scratch,
                            stdin=subprocess.DEVNULL).returncode
    while True:
        try:
            os.kill(-1, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(-1, 0)
        except ChildProcessError:
            break
    def keep(entry):
        if entry.isfile() or entry.isdir() or entry.islnk():
            return entry
        return None
    os.fchmod(saved.fileno(), 0o600)
    saved.seek(0)
    saved.truncate()
    with tarfile.open(fileobj=saved, mode='w', dereference=False) as archive:
        archive.add(scratch, 'hypothesis', filter=keep)
    saved.flush()
    os.fchmod(saved.fileno(), 0o400)
    sys.exit(result if result >= 0 else 128 - result)
'''


def _seccomp():
    # Linux x86-64 cBPF: reject alternate syscall ABIs (including x32), then
    # deny sockets even in the private network namespace (e.g. AF_VSOCK),
    # indirectly via io_uring, the inherited host keyring, and cross-process memory.
    _require(sys.platform == 'linux' and os.uname().machine == 'x86_64', 'unsupported proof sandbox syscall ABI')
    instructions = [(0x20, 0, 0, 4), (0x15, 1, 0, 0xC000003E), (0x06, 0, 0, 0x80000000),
                    (0x20, 0, 0, 0), (0x35, 0, 1, 0x40000000), (0x06, 0, 0, 0x80000000)]
    deny = (0x06, 0, 0, 0x50000 | errno.EPERM)
    for number in (41, 53, 101, 248, 249, 250, 285, 298, 310, 311, 321, 425, 426, 427, 438):
        instructions += [(0x15, 0, 1, number), deny]
    # Block filesystem allocation and clone ioctls that could otherwise bypass
    # the writeback file's hard file size rlimit. Other ioctls (e.g. isatty) work.
    reflink = (0x40049409, 0x4020940D, 0xC0189436)  # FICLONE, FICLONERANGE, FIDEDUPERANGE
    instructions += [(0x15, 0, 1 + 2 * len(reflink), 16), (0x20, 0, 0, 24)]
    for request in reflink:
        instructions += [(0x15, 0, 1, request), deny]
    instructions.append((0x06, 0, 0, 0x7FFF0000))
    return b''.join(struct.pack('=HBBI', *item) for item in instructions)


def _sandbox(work, workspace, script, saved, seccomp):
    bwrap = _store_exe(work / 'lifecycle-bwrap/bin/bwrap')
    python = _store_exe(sys.executable)
    git = _store_exe(_git_exe())
    launcher = _store_exe(shutil.which('systemd-run', path=SYSTEM_BIN) or '/missing-systemd-run')
    objects = _objects(work)
    tree = workspace / 'accepted'
    pin = (tree / '.git/HEAD').read_text().strip()
    _pin(objects.parent, pin)
    toolchain, packages = _runtime(work, tree)
    cmd = [launcher, '--user', '--scope', '--quiet', '--collect', '--no-ask-password', '--expand-environment=no',
           '--unit=pnp-research-' + uuid4().hex + '.scope', '-p', 'MemoryMax=3G', '-p', 'MemorySwapMax=0',
           '-p', 'TasksMax=48', '-p', 'CPUQuota=200%', '-p', f'RuntimeMaxSec={WALL_SECONDS + 2}s',
           '-p', 'TimeoutStopSec=1s', '--', bwrap, '--unshare-all', '--unshare-user', '--disable-userns',
           '--die-with-parent', '--as-pid-1', '--new-session', '--clearenv', '--seccomp', str(seccomp),
           '--ro-bind', STORE, STORE, '--dev', '/dev', '--proc', '/proc',
           '--size', str(SCRATCH_LIMIT), '--perms', '0700', '--tmpfs', '/scratch',
           '--ro-bind', tree, '/accepted', '--ro-bind', objects, '/accepted/.git/objects',
           '--ro-bind', toolchain, '/toolchain', '--ro-bind', script, '/script',
           '--bind', saved, '/scratch-next']
    previous = workspace / 'scratch.tar'
    if previous.exists():
        cmd += ['--ro-bind', previous, '/scratch-previous']
    env = {**GIT_ENV, 'PATH': '/bin:/toolchain/bin:/proof-tools/bin:/sat/bin',
           'HOME': '/scratch/home', 'TMPDIR': '/scratch/tmp', 'TERM': 'dumb',
           'PYTHONDONTWRITEBYTECODE': '1', 'GIT_PAGER': 'cat', 'LEAN_NUM_THREADS': '2',
           'PNP_ACCEPTED_PIN': pin}
    lean_path = ['/scratch/hypothesis']
    base = _base(work)
    defs = base / 'lean/.lake/build/lib/lean/PEqualNP'
    # Only matched Defs outputs are visible; no verifier tree or worker build.
    verifier = _ref(base, 'HEAD^{commit}')
    if ((defs / 'Defs.olean').is_file() and defs.resolve() == defs
            and _git(objects.parent, 'diff', '--quiet', '--no-ext-diff', pin, verifier, '--', *DEFS,
                     *('lean/' + p for p in PINS), check=False).returncode == 0):
        for entry in sorted(defs.iterdir()):
            if entry.name == 'Defs' or entry.name.startswith('Defs.'):
                _require(entry.resolve() == entry, 'redirected Lean Defs artifact')
                cmd += ['--ro-bind', entry, '/defs/PEqualNP/' + entry.name]
        lean_path.append('/defs')
    for name, path in packages.items():
        target = '/packages/' + name
        cmd += ['--ro-bind', path, target]
        lean_path.append(target)
    # The compiled package path is <package>/.lake/build/lib/lean.
    cmd += _mathlib_source_mounts(packages['mathlib'].parents[3])
    env['LEAN_PATH'] = ':'.join(lean_path)
    for name in TOOLS:
        path = _store_exe(shutil.which(name, path=SYSTEM_BIN) or '/missing-proof-command')
        cmd += ['--symlink', path, '/bin/' + name]
    for name, path in {'sh': '/bin/bash', 'git': git, 'python': python, 'python3': python}.items():
        cmd += ['--symlink', path, '/bin/' + name]
    cmd += ['--symlink', '/bin/env', '/usr/bin/env']
    sat = work / 'search-tools/pysat-1.9.dev25-r1/lib' / f'python{sys.version_info.major}.{sys.version_info.minor}' / 'site-packages'
    if sat.is_dir():
        _require(sat.resolve() == sat, 'redirected cached Python SAT bundle')
        cmd += ['--ro-bind', sat, '/sat/site-packages', '--symlink', python, '/sat/bin/python']
        env['PYTHONPATH'] = '/sat/site-packages'
    cmd += ['--symlink', '/toolchain/bin/cadical', '/sat/bin/cadical']
    env['SAT_BIN'] = '/sat/bin'
    solvers = work / 'search-tools/nix-21a67dc47014/bin'
    if solvers.is_dir():
        for name in SOLVERS:
            cmd += ['--symlink', _store_exe(solvers / name), '/proof-tools/bin/' + name]
        env['PROOF_TOOLS_BIN'] = '/proof-tools/bin'
    for key, value in env.items():
        cmd += ['--setenv', key, value]
    return [*cmd, '--remount-ro', '/dev', '--remount-ro', '/proc', '--remount-ro', '/', '--chdir', '/scratch',
            '--', python, '-I', '-B', '-S', '-c', _RUNNER,
            str(SCRATCH_LIMIT)]


def _capture(cmd, fds, cwd, deadline):
    env = {'PATH': SYSTEM_BIN, 'LC_ALL': 'C.UTF-8', 'XDG_RUNTIME_DIR': f'/run/user/{os.geteuid()}'}
    with subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, pass_fds=fds, start_new_session=True, umask=0o077) as proc:
        if proc.stdout is None:
            raise WorkspaceError('proof shell output pipe is missing')
        output_fd = proc.stdout.fileno()
        output = bytearray()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(output_fd, selectors.EVENT_READ)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0 or not selector.select(left):
                        return 124, output, 'wall-clock limit reached'
                    chunk = os.read(output_fd, OUTPUT_LIMIT + 1 - len(output))
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > OUTPUT_LIMIT:
                        return 125, output[:OUTPUT_LIMIT], 'output limit reached'
            return proc.wait(timeout=max(0, deadline - time.monotonic())), output, None
        except subprocess.TimeoutExpired:
            return 124, output, 'wall-clock limit reached'
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()


def shell(work: Path, attempt: Path, script: bytes):
    """Run one script and return (exit status, bounded human-readable output)."""
    _require(0 < len(script) <= SCRIPT_LIMIT and b'\0' not in script and script.strip(), 'invalid proof shell script')
    start = time.monotonic()
    work, attempt = _attempt(work, attempt)
    workspace = attempt / 'proof-workspace'
    _require(_owned_dir(workspace), 'proof workspace has not been prepared')
    with (_lock(workspace / 'shell.lock', fcntl.LOCK_EX), _lock(work / 'verifier.lock', fcntl.LOCK_SH),
          tempfile.TemporaryDirectory(prefix='.shell.', dir=workspace) as temporary,
          tempfile.TemporaryFile(dir=temporary) as seccomp):
        source, saved = (Path(temporary) / name for name in ('script', 'scratch.tar'))
        source.write_bytes(script)
        saved.touch(mode=0o600)
        seccomp.write(_seccomp())
        seccomp.seek(0)
        cmd = _sandbox(work, workspace, source, saved, seccomp.fileno())
        code, output, problem = _capture(cmd, (seccomp.fileno(),), workspace, start + WALL_SECONDS)
        info = saved.stat()
        if problem is None and stat.S_IMODE(info.st_mode) == 0o400 and 10240 <= info.st_size <= SCRATCH_LIMIT:
            saved.replace(workspace / 'scratch.tar')
        elif problem is None:
            code, problem = 125, 'scratch checkpoint or sandbox startup failed'
    text = output.decode('utf-8', errors='replace').replace(str(work), '<work>')
    text = ''.join(c if c in '\n\t' or not unicodedata.category(c).startswith('C') else '?' for c in text)
    code = code if code >= 0 else 128 - code
    return code, (text.rstrip('\n') + '\n' if text else '') + (
        f'proof shell: {problem} (exit {code})' if problem else f'proof shell: exit {code}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--attempt', type=Path, required=True)
    parser.add_argument('action', choices=('shell',))
    args = parser.parse_args(argv)

    def cancelled(_signum, _frame):
        raise WorkspaceError('interrupted')

    signal.signal(signal.SIGTERM, cancelled)
    signal.signal(signal.SIGINT, cancelled)
    try:
        code, report = shell(args.work, args.attempt, sys.stdin.buffer.read(SCRIPT_LIMIT + 1))
    except WorkspaceError as exc:
        code, report = 125, f'proof shell: {exc}'
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        code, report = 125, 'proof shell: could not establish the pinned sandbox'
    print(report)
    return code


if __name__ == '__main__':
    sys.exit(main())
