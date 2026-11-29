"""Privileged publication adapter: no desk calls; only the runner owns action ordering."""
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata

import desk
import lean_budget
from brief import only_core_imports, receipt_fields
from desk import uuid_ok
from verdict import REPO

ROOT = Path(__file__).resolve().parent
STORE = Path('/nix/store')
OWNER = 'sheganinans'
FORK = f'{OWNER}/pequalnp-proofs'
FORK_SSH = f'ssh://git@ssh.github.com:443/{FORK}.git'
UPSTREAM = f'https://github.com/{REPO}.git'
UPSTREAM_REF = 'refs/remotes/upstream/main'
CACHE_REF = 'refs/heads/main'
NOREPLY = '2146203+sheganinans@users.noreply.github.com'
SHA = re.compile(r'[a-f0-9]{40}')
GAP = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+')
GIT_LOCAL = 45
GIT_FETCH = 90
GH_TIMEOUT = 15
CHECK_TIMEOUT = 20 * 60
OUTSIDE_IMPORT_TIMEOUT = 4 * 60
MAX_CHECK_TIMEOUT = 45 * 60
LOG_LIMIT = 128 * 1024
SOURCE_LIMIT = 512 * 1024
READY_FIELDS = {'ready_at', 'base', 'gap', 'mode', 'verifier', 'path', 'git_blob', 'statement_sha256'}
SSH_OPTIONS = ('-F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes '
               '-o HostKeyAlias=github.com -o ConnectTimeout=8 '
               '-o ServerAliveInterval=10 -o ServerAliveCountMax=3')
TOOLS = ('bash', 'git', 'node', 'env', 'cat', 'cmp', 'dirname', 'flock', 'ln', 'mkdir',
         'nice', 'realpath', 'rm', 'sleep')


class PublishError(RuntimeError):
    """The adapter could not establish the conditions for safe publication."""


class Rejected(PublishError):
    """The pinned guards or kernel checker rejected the candidate."""


class CheckTimedOut(PublishError):
    """The isolated verifier exhausted its wall-clock budget without a verdict."""


class CheckResourceFault(PublishError):
    """The kernel reported an OOM in the isolated verifier's build cgroup."""

    def __init__(self, message, stderr=b''):
        super().__init__(message)
        self.stderr = stderr


class Settled(PublishError):
    """The exact assigned path already exists on accepted upstream."""


def _require(condition, message):
    if not condition:
        raise PublishError(message)


def _sha(value):
    _require(isinstance(value, str) and SHA.fullmatch(value), 'expected an exact Git SHA')
    return value


def _base(work):
    work = Path(work)
    base = work / 'proofs'
    git_dir = base / '.git'
    _require(work.is_absolute() and git_dir.resolve() == git_dir and git_dir.is_dir(),
             'expected a direct trusted proof checkout under .workdir')
    return base


def _stage(work, stage, *, create=False):
    stage = Path(stage)
    verify_root = Path(work) / 'verify'
    _require(stage.is_absolute() and stage.resolve() == stage and stage.is_relative_to(verify_root)
             and stage != verify_root, 'expected a direct stage under .workdir/verify')
    if create:
        stage.mkdir(mode=0o700, parents=True, exist_ok=True)
    _require(stage.is_dir() and stage.stat().st_uid == os.getuid() and not stage.stat().st_mode & 0o077,
             'expected an owned private stage under .workdir/verify')
    return stage


def _candidate(job):
    gap = job['gap']
    _require(isinstance(gap, str) and len(gap) <= 160 and GAP.fullmatch(gap), 'invalid publication gap')
    module = 'PEqualNP.Outside.' + gap.replace('-', '_')
    path = 'lean/' + module.replace('.', '/') + '.lean'
    source = job['source']
    _require(isinstance(source, bytes) and len(source) <= SOURCE_LIMIT, 'invalid frozen candidate bytes')
    _require(hashlib.sha256(source).hexdigest() == job['source_sha'], 'frozen candidate digest differs')
    blob = hashlib.sha1(b'blob %d\0' % len(source) + source).hexdigest()
    return gap, path, blob


def _gap(job):
    gap, path, _ = _candidate(job)
    try:
        original = json.loads(job['receipt'])['gap']
        data = {key: original[key] for key in ('id', 'file', 'module', 'statement', 'imports')}
        data['kind'] = original.get('kind', 'check')
    except (KeyError, TypeError, ValueError, AttributeError):
        raise PublishError('invalid frozen publication receipt') from None
    _require(data['id'] == gap and data['file'] == path and data['kind'] in ('check', 'refute')
             and isinstance(data['statement'], str), 'receipt is not for this ordinary assigned path')
    return data


def _ready(job, ready, verifier=None):
    gap, path, blob = _candidate(job)
    data = _gap(job)
    _require(isinstance(ready, dict) and
             (ready.get('base'), ready.get('gap'), ready.get('path'), ready.get('mode'), ready.get('git_blob'),
              ready.get('statement_sha256')) ==
             (_sha(job['base']), gap, path, data['kind'], blob, hashlib.sha256(data['statement'].encode()).hexdigest()),
             'readiness does not match the frozen assignment, base and blob')
    _sha(ready.get('verifier'))
    _require(verifier is None or ready['verifier'] == verifier, 'readiness has the wrong verifier pin')
    raw = ready.get('ready_at')
    fields = READY_FIELDS if 'validation' not in ready else READY_FIELDS | {'validation'}
    _require(ready.keys() == fields and ready.get('validation', 'pinned-build') in ('pinned-build', 'pinned-kernel')
             and isinstance(raw, str) and len(raw) <= 40, 'unexpected readiness fields, validation or time')
    try:
        stamp = dt.datetime.fromisoformat(raw)
    except ValueError:
        raise PublishError('invalid readiness time') from None
    _require(stamp.utcoffset() == dt.timedelta(0), 'readiness time must be UTC')


def _tool(name):
    path = shutil.which(name)
    _require(path is not None, f'missing trusted runtime command: {name}')
    resolved = Path(path).resolve()
    _require(resolved.is_relative_to(STORE) and resolved.is_file() and os.access(resolved, os.X_OK),
             f'expected a Nix store executable for {name}')
    return resolved


def _git_env():
    return {'PATH': f'{_tool("git").parent}:/run/current-system/sw/bin', 'LC_ALL': 'C.UTF-8',
            'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_ATTR_NOSYSTEM': '1',
            'GIT_CONFIG_COUNT': '3', 'GIT_CONFIG_KEY_0': 'core.hooksPath', 'GIT_CONFIG_VALUE_0': '/dev/null',
            'GIT_CONFIG_KEY_1': 'core.preloadIndex', 'GIT_CONFIG_VALUE_1': 'false',
            'GIT_CONFIG_KEY_2': 'index.threads', 'GIT_CONFIG_VALUE_2': '1',
            'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_REPLACE_OBJECTS': '1',
            'GIT_NO_LAZY_FETCH': '1'}


def _network_env(*, github=False, ssh=False):
    env = _git_env()
    if home := os.environ.get('HOME'):
        env['HOME'] = home
    if github:
        env.update(PATH=f'{_tool("gh").parent}:{env["PATH"]}', GH_HOST='github.com', GH_PROMPT_DISABLED='1',
                   GH_NO_UPDATE_NOTIFIER='1', GH_NO_EXTENSION_UPDATE_NOTIFIER='1', GH_PAGER='cat')
        for key in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_CONFIG_DIR'):
            if key in os.environ:
                env[key] = os.environ[key]
    if ssh:
        env['GIT_SSH_COMMAND'] = f'{_tool("ssh")} {SSH_OPTIONS}'
        if 'SSH_AUTH_SOCK' in os.environ:
            env['SSH_AUTH_SOCK'] = os.environ['SSH_AUTH_SOCK']
    return env


def _exec(argv, label, env, *, deadline, cwd=None, data=None, output_limit=1024 * 1024,
          timeout_code=124, budget=None):
    # Neither arbitrary compiler output nor remote messages belong in exceptions or the journal.
    # File-backed capture bounds RAM and keeps tool arguments/parent environment out of errors.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        resource_fault = False
        returncode = None
        try:
            if budget is not None and lean_budget.enabled(budget[0]):
                returncode = lean_budget.run(budget[0], argv, kind='trusted', report=budget[1],
                                             deadline=time.monotonic() + deadline,
                                             cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                             stdout=out, stderr=err)
            else:
                proc = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True, close_fds=True,
                                        stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                                        stdout=out, stderr=err)
                try:
                    proc.communicate(data, timeout=deadline)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
                    returncode = None
                else:
                    returncode = proc.returncode
        except lean_budget.ResourceFault:
            resource_fault = True
        except lean_budget.BudgetError:
            raise PublishError(f'{label}: could not establish or account for the Lean build budget') from None
        except OSError:
            raise PublishError(f'{label}: could not start or wait for command') from None
        if not resource_fault and returncode is None:
            err.seek(0, os.SEEK_END)
            err.write(f'\n{label}: timed out after {deadline}s\n'.encode())
            returncode = timeout_code
        size = err.seek(0, os.SEEK_END)
        err.seek(max(0, size - LOG_LIMIT))
        diagnostic = (b'[earlier diagnostic omitted]\n' if size > LOG_LIMIT else b'') + err.read(LOG_LIMIT)
        if resource_fault:
            raise CheckResourceFault('isolated checker exhausted its memory budget; no verdict, see check.log',
                                     diagnostic)
        out.seek(0)
        output = out.read(output_limit + 1) if returncode is not None else b''
        _require(len(output) <= output_limit, f'{label}: oversized response')
        return returncode, output, diagnostic


def _ok(result, label):
    code, output, _ = result
    _require(code == 0, f'{label}: command failed (exit {code})')
    return output


def _git(tree, *args, data=None, env=None, deadline=GIT_LOCAL):
    label = 'trusted Git operation'
    return _ok(_exec([_tool('git'), '-C', tree, *args], label, _git_env() if env is None else env,
                     data=data, deadline=deadline), label)


def _digest(text):
    try:
        return _sha(text.decode('ascii').strip())
    except UnicodeError:
        raise PublishError('invalid Git SHA response') from None


def _json(data, label):
    try:
        return json.loads(data)
    except (UnicodeError, ValueError):
        raise PublishError(f'{label}: invalid JSON') from None


def _save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write(data)
            output.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _save_json(path, data):
    _save(path, (json.dumps(data, indent=2) + '\n').encode())


def _sandbox_runtime(work):
    configured = os.environ.get('PNP_BWRAP')
    bwrap = Path(configured) if configured is not None else work / 'lifecycle-bwrap/bin/bwrap'
    _require(bwrap.is_absolute(), 'PNP_BWRAP must name an absolute trusted executable')
    bwrap = bwrap.resolve()
    _require(bwrap.is_file() and os.access(bwrap, os.X_OK), 'trusted Bubblewrap is not installed')
    runtime = (work / 'runtime').resolve()
    _require(STORE.is_dir() and runtime.parent == work and (runtime / 'elan/bin/lake').is_file()
             and (runtime / 'packages/mathlib/.lake/build/lib/lean/Mathlib.olean').is_file(),
             'private pinned Lean runtime or Nix store is missing')
    return bwrap, runtime


def _accepted_objects(work, base):
    """Keep one accepted-only object store; staged repositories never write to it."""
    cache = work / 'verifier-objects.git'
    with (work / 'verifier-objects.lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not cache.exists() and not cache.is_symlink():
            with tempfile.TemporaryDirectory(prefix='verifier-objects.', dir=work) as tmp:
                seed = Path(tmp) / 'repo'
                seed.mkdir()
                _git(seed, 'init', '--bare', '--quiet', '--object-format=sha1', '--template=')
                seed.rename(cache)
        objects = cache / 'objects'
        _require(cache.resolve(strict=True) == cache and
                 all(p.is_file() and not p.is_symlink() for p in (cache / 'HEAD', cache / 'config')) and
                 all(p.is_dir() and not p.is_symlink() for p in (objects, objects / 'info', objects / 'pack')) and
                 not any(os.path.lexists(objects / 'info' / name) for name in ('alternates', 'http-alternates')),
                 'verifier object cache is not an independent accepted store')
        head = _digest(_git(base, 'rev-parse', '--verify', UPSTREAM_REF))
        if _git(cache, 'for-each-ref', '--format=%(objectname)', CACHE_REF) != (head + '\n').encode():
            _git(cache, '-c', 'protocol.allow=never', '-c', 'protocol.file.allow=always',
                 'fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head', '--no-auto-maintenance',
                 str(base), f'{UPSTREAM_REF}:{CACHE_REF}', deadline=GIT_FETCH)
            head = _digest(_git(cache, 'rev-parse', '--verify', CACHE_REF))
    return objects, head


def _defs_backing(base, backing):
    """Link only trusted Defs build outputs; Bubblewrap gives each check private writes."""
    build = base / 'lean/.lake/build'
    for rel in ('ir/PEqualNP', 'lib/lean/PEqualNP'):
        source, target = build / rel, backing / rel
        target.mkdir(parents=True)
        if not source.is_dir():
            continue
        _require(source.resolve(strict=True) == source, 'trusted Defs build outputs are redirected')
        for entry in source.iterdir():
            if entry.name == 'Defs':
                _require(entry.is_dir() and not entry.is_symlink(), 'invalid trusted Defs build directory')
                for parent, dirs, files in os.walk(entry):
                    parent = Path(parent)
                    _require(not any((parent / name).is_symlink() for name in dirs),
                             'trusted Defs build directory is redirected')
                    dest = target / parent.relative_to(source)
                    dest.mkdir()
                    for name in files:
                        artifact = parent / name
                        _require(stat.S_ISREG(artifact.lstat().st_mode), 'invalid trusted Defs artifact')
                        os.link(artifact, dest / name, follow_symlinks=False)
            elif entry.name.startswith('Defs.'):
                _require(stat.S_ISREG(entry.lstat().st_mode), 'invalid trusted Defs artifact')
                os.link(entry, target / entry.name, follow_symlinks=False)


def _prepare(work, attempt, job, gap, runtime):
    base = _base(work)
    pin = _sha(job['base'])
    verifier = _digest(_git(base, 'rev-parse', '--verify', 'HEAD^{commit}'))
    _require(not _git(base, 'status', '--porcelain', '--untracked-files=all'), 'trusted verifier is not clean')
    tree = attempt / 'tree'
    tree.mkdir(mode=0o700)
    _git(tree, '-c', 'init.templateDir=', 'init', '-q', '--object-format=sha1')
    objects, accepted = _accepted_objects(work, base)
    (tree / '.git/objects/info/alternates').write_text(str(objects) + '\n')
    _git(tree, 'update-ref', UPSTREAM_REF, accepted)
    _git(tree, 'merge-base', '--is-ancestor', pin, UPSTREAM_REF)
    _git(tree, 'merge-base', '--is-ancestor', verifier, UPSTREAM_REF)
    if _git(tree, 'ls-tree', '-z', accepted, '--', gap['file']):
        raise Settled(f'assigned path already exists on accepted main at {accepted}')
    # Ordinary Mathlib/Defs candidates never need accepted Outside files. Keep the
    # complete index/objects for the checker's base and one-file diff checks.
    if only_core_imports(gap['imports']):
        _git(tree, 'sparse-checkout', 'set', '--no-cone', '--stdin',
             data=b'/*\n!/lean/PEqualNP/Outside/*\n')
    _git(tree, 'checkout', '--quiet', '--detach', pin)
    _require(not _git(tree, 'ls-tree', '-z', pin, '--', gap['file']), 'assigned path already exists at the frozen base')
    source = tree / gap['file']
    _require(source.parent.resolve() == source.parent and not os.path.lexists(source),
             'staged proof path is redirected or already exists')
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(job['source'])
    source.chmod(0o400)
    for name in ('lean-toolchain', 'lake-manifest.json'):
        _require((tree / 'lean' / name).read_bytes() == (runtime / name).read_bytes(), 'pinned Lean runtime inputs differ')
    lake = tree / 'lean/.lake'
    lake.mkdir(mode=0o700)
    (lake / 'packages').symlink_to(runtime / 'packages', target_is_directory=True)

    meta = attempt / 'checker-meta'
    meta.mkdir(mode=0o700)
    _git(meta, '-c', 'init.templateDir=', 'init', '-q', '--object-format=sha1')
    meta = meta / '.git'
    # The checker's worktree is mounted read-only; its independent Git metadata uses only the
    # accepted-only object store above. Keep its native absolute path for warm Lake traces.
    (meta / 'objects/info/alternates').write_text(str(work / '.lifecycle-tree/.git/objects') + '\n')
    (meta / 'HEAD').write_text(verifier + '\n')
    ref = meta / UPSTREAM_REF
    ref.parent.mkdir(parents=True)
    ref.write_bytes(_git(tree, 'rev-parse', '--verify', UPSTREAM_REF))
    shutil.copyfile(base / '.git/index', meta / 'index')

    receipt = attempt / 'checker-receipt.json'
    _save_json(receipt, {'gap': gap, 'lease': {'id': '00000000-0000-0000-0000-000000000000'}})
    # Apply the normal receipt parser before invoking the isolated checker, but never put the real
    # lease, receipt, run or worker tree into the namespace.
    try:
        receipt_fields(receipt)
    except (TypeError, ValueError):
        raise PublishError('unsupported ordinary assignment metadata') from None
    receipt.chmod(0o400)
    return verifier, tree, meta, receipt

def _warmed_checker(work, verifier):
    marker = work / 'verifier-warmed'
    binary = _base(work) / 'lean/.lake/build/bin/checklemma'
    for file in (marker, binary):
        info = file.lstat()
        _require(file.resolve(strict=True) == file and stat.S_ISREG(info.st_mode)
                 and info.st_uid == os.getuid() and not info.st_mode & 0o022,
                 'warmed kernel inputs are not owned, direct operator artifacts')
    _require(marker.read_bytes() == (verifier + '\n').encode(), 'kernel checker is not warmed at the verifier pin')
    _require(os.access(binary, os.X_OK), 'warmed kernel checker is not executable')
    with binary.open('rb') as exe:
        _require(exe.read(7) == b'\x7fELF\x02\x01\x01', 'warmed kernel checker is not a native executable')
    return binary


def _replay_artifacts(upper, backing, module):
    """Project only Lean module data, never build executables or Lake configuration."""
    source = upper / 'lib/lean/PEqualNP'
    target = backing / 'lib/lean/PEqualNP'
    _require(source.is_dir() and source.resolve(strict=True) == source, 'no built project modules for kernel replay')
    for directory, dirs, files in os.walk(source):
        parent = Path(directory)
        # The statement elaborates against the trusted warm Defs, not copies
        # or overrides written during the candidate build.
        if parent == source and 'Defs' in dirs:
            dirs.remove('Defs')
        _require(not any((parent / name).is_symlink() for name in dirs), 'redirected kernel artifact directory')
        dest = target / parent.relative_to(source)
        dest.mkdir(parents=True, exist_ok=True)
        for name in files:
            if ((parent == source and name.startswith('Defs.'))
                    or not name.endswith(('.olean', '.olean.private', '.olean.server'))):
                continue
            artifact = parent / name
            _require(stat.S_ISREG(artifact.lstat().st_mode), 'invalid kernel module artifact')
            os.link(artifact, dest / name, follow_symlinks=False)
    _require((backing / 'lib/lean' / (module.replace('.', '/') + '.olean')).is_file(),
             'the exact candidate module was not built for kernel replay')


def _sandbox(work, bwrap, runtime, tree, meta, receipt, backing, *, build_overlay=None, kernel=None):
    base = _base(work)
    judge = work / '.lifecycle-tree'
    synthetic = work / '.lifecycle-checker-receipt.json'
    python = Path(sys.executable).resolve()
    _require(python.is_relative_to(STORE) and os.access(python, os.X_OK), 'expected a pinned Nix Python executable')
    tools = {name: _tool(name) for name in TOOLS}
    exec_path = os.fsdecode(_git(base, '--exec-path').rstrip())
    _require(Path(exec_path).is_relative_to(STORE), 'expected a pinned Git exec path')
    argv = [bwrap, '--unshare-all', '--unshare-user', '--disable-userns', '--die-with-parent',
            '--new-session', '--clearenv',
            '--ro-bind', STORE, STORE, '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/tmp', '--dir', '/tmp/home',
            '--tmpfs', work, '--ro-bind', base, base, '--ro-bind', meta, base / '.git',
            '--tmpfs', base / 'lean/.lake', '--remount-ro', base / 'lean/.lake',
            '--ro-bind', work / 'verifier-objects.git/objects', work / 'verifier-objects.git/objects',
            '--ro-bind', runtime, runtime, '--ro-bind', tree, judge, '--ro-bind', receipt, synthetic]
    if kernel is None:
        argv += ['--bind', tree / 'lean/.lake', judge / 'lean/.lake', '--overlay-src', backing]
        if build_overlay is None:
            argv += ['--tmp-overlay', judge / 'lean/.lake/build']
        else:
            argv += ['--overlay', *build_overlay, judge / 'lean/.lake/build']
    else:
        binary, statement = kernel
        argv += ['--tmpfs', judge / 'lean/.lake',
                 '--symlink', runtime / 'packages', judge / 'lean/.lake/packages',
                 '--ro-bind', backing, judge / 'lean/.lake/build',
                 '--ro-bind', binary, work / '.lifecycle-checklemma',
                 '--ro-bind', statement, work / '.lifecycle-statement']
    if runtime != work / 'runtime':
        argv += ['--symlink', runtime, work / 'runtime']
    for name in ('check.py', 'brief.py', 'proof.sh'):
        file = work.parent / name
        argv += ['--ro-bind', file, file]
    for name, file in tools.items():
        argv += ['--symlink', file, '/bin/' + name]
    argv += ['--symlink', tools['bash'], '/bin/sh', '--symlink', tools['env'], '/usr/bin/env']
    for key, value in {**_git_env(), 'PATH': '/bin', 'HOME': '/tmp/home', 'TMPDIR': '/tmp',
                       'GIT_EXEC_PATH': exec_path, 'GIT_ALLOW_PROTOCOL': '',
                       'PYTHONDONTWRITEBYTECODE': '1'}.items():
        argv += ['--setenv', key, value]
    # This is the sandbox PID namespace's /proc, not the host's. No host home, sockets or env.
    return [*argv, '--remount-ro', '/', '--chdir', work.parent, '--', python,
            work.parent / 'check.py', '--tree', judge, '--receipt', synthetic,
            '--build-only' if kernel is None else '--kernel-replay']


def _safe_log(raw, work):
    text = raw.decode('utf-8', errors='replace').replace(str(work.parent), '<coordinator>')
    return ''.join(c if c in '\n\t' or not unicodedata.category(c).startswith('C') else '?' for c in text)


def _rejection(code, log):
    if code != 1:
        return None
    # The guard prints REFUSED: and exits 1. The checker likewise reserves exit 1 plus
    # REJECTED (family): for actual rejections, including source compilation errors, and
    # can append the kernel process's stderr after the verdict. Do not infer from exit 1 alone.
    for line in reversed(log.splitlines()):
        if line.startswith(('CHECKER FAULT:', 'CHECKER MEMORY:', 'FAULT:', 'bwrap:', 'check:')):
            return None
        if re.match(r'REJECTED \([a-z0-9-]+\): ', line) or (
                line.startswith('REFUSED: ') and not line.startswith('REFUSED: ... and ')):
            return line[:512]
    return None


def _check_timeout(work, gap, tree, attempt):
    if only_core_imports(gap['imports']):
        return CHECK_TIMEOUT
    # The public wall budget includes the transitive Outside closure of the
    # posted import list, not just the imports written in the candidate.
    # This guard invocation reads accepted files as text; the complete guards
    # and the only Lean build still run inside the sandbox.
    imports = attempt / 'deadline-imports.json'
    _save_json(imports, gap['imports'])
    guard = _base(work) / '.github/scripts/outside-guard.mjs'
    code, stdout, stderr = _exec(
        [_tool('node'), guard, 'closure', tree, imports, gap['file'], attempt, gap['kind']],
        'checker deadline import closure', {}, deadline=GIT_LOCAL, cwd=attempt,
    )
    if code:
        _save(attempt / 'import-closure.log', _safe_log(stdout + b'\n' + stderr, work).encode())
        raise PublishError('could not determine the checker deadline; see import-closure.log')
    with (attempt / 'outside-imports.txt').open('rb') as lines:
        outside = sum(1 for line in lines if line.strip())
    return min(CHECK_TIMEOUT + OUTSIDE_IMPORT_TIMEOUT * outside, MAX_CHECK_TIMEOUT)


def _run_kernel(work, bwrap, runtime, tree, meta, receipt, backing, attempt, gap, job, verifier, deadline):
    binary = _warmed_checker(work, verifier)
    identity = binary.stat()
    statement = attempt / 'kernel-statement.txt'
    _save(statement, gap['statement'].encode())
    statement.chmod(0o400)
    end = time.monotonic() + deadline
    with tempfile.TemporaryDirectory(prefix='build-overlay.', dir=attempt) as tmp:
        upper, overlay_work = Path(tmp) / 'upper', Path(tmp) / 'work'
        upper.mkdir()
        overlay_work.mkdir()
        build = _sandbox(work, bwrap, runtime, tree, meta, receipt, backing, build_overlay=(upper, overlay_work))
        remaining = end - time.monotonic()
        if remaining <= 0:
            return None, b'', b'\nisolated guarded build: wall-clock budget exhausted\n'
        code, output, build_log = _exec(build, 'isolated guarded build', {}, deadline=remaining, output_limit=8192,
                                       cwd=attempt, timeout_code=None, budget=(work, attempt / 'memory.json'))
        if code != 0:
            return code, output, build_log
        _save(attempt / 'build.log', _safe_log(build_log, work).encode())
        ready = _json(output, 'isolated guarded build')
        _ready(job, ready, verifier)
        _require(ready.get('validation') == 'pinned-build', 'isolated guarded build did not identify its validation')
        # The build namespace is gone before the executable or the frozen
        # statement is exposed. No compiler process can observe the replay.
        desk._guard_stop(work)
        _replay_artifacts(upper, backing, gap['module'])
        replay = _sandbox(work, bwrap, runtime, tree, meta, receipt, backing, kernel=(binary, statement))
        remaining = end - time.monotonic()
        if remaining <= 0:
            return None, b'', build_log + b'\nisolated kernel replay: wall-clock budget exhausted\n'
        code, output, replay_log = _exec(replay, 'isolated kernel replay', {}, deadline=remaining, output_limit=8192,
                                        cwd=attempt, timeout_code=None, budget=(work, attempt / 'kernel-memory.json'))
        after = binary.stat()
        _require((after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns, after.st_size)
                 == (identity.st_dev, identity.st_ino, identity.st_mtime_ns, identity.st_ctime_ns, identity.st_size),
                 'warmed kernel checker changed during verification')
        return code, output, replay_log


def verify(work, job, stage):
    """Run pinned build preflight on frozen bytes, not the upstream kernel replay."""
    return _verify(work, job, stage, validation='pinned-build')


def verify_kernel(work, job, stage):
    """Build frozen bytes, then run the pinned kernel replay before readiness."""
    return _verify(work, job, stage, validation='pinned-kernel')


def _verify(work, job, stage, *, validation):
    work = Path(work)
    stage = _stage(work, stage, create=True)
    attempt = Path(tempfile.mkdtemp(prefix='attempt.', dir=stage))
    log_path = attempt / 'check.log'
    try:
        bwrap, runtime = _sandbox_runtime(work)
        gap = _gap(job)
        with (work / 'verifier.lock').open('ab') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PublishError('trusted verifier is rotating; no candidate was judged') from None
            start = time.monotonic()
            verifier, tree, meta, receipt = _prepare(work, attempt, job, gap, runtime)
            desk._guard_stop(work)
            deadline = _check_timeout(work, gap, tree, attempt)
            with tempfile.TemporaryDirectory(prefix='defs.', dir=attempt) as tmp:
                backing = Path(tmp)
                _defs_backing(_base(work), backing)
                staged = time.monotonic()
                try:
                    if validation == 'pinned-kernel':
                        result = _run_kernel(work, bwrap, runtime, tree, meta, receipt, backing,
                                             attempt, gap, job, verifier, deadline)
                    else:
                        result = _exec(_sandbox(work, bwrap, runtime, tree, meta, receipt, backing),
                                       'isolated checker', {}, deadline=deadline, output_limit=8192, cwd=attempt,
                                       timeout_code=None, budget=(work, attempt / 'memory.json'))
                except CheckResourceFault as exc:
                    log = _safe_log(exc.stderr, work) + f'\n{exc}\n'
                    _save(log_path, log.encode())
                    _save(stage / 'check.log', log.encode())
                    raise
                finally:
                    _save_json(attempt / 'check-timings.json', {
                        'staging_s': round(staged - start, 3),
                        'wall_limit_s': deadline,
                        'sandbox_s': round(time.monotonic() - staged, 3),
                    })
        code, output, stderr = result
        log = _safe_log(stderr, work)
        _save(log_path, log.encode())
        _save(stage / 'check.log', log.encode())
        if code is None:
            raise CheckTimedOut(f'isolated checker exceeded {deadline}s; no verdict, see check.log')
        if code:
            if reason := _rejection(code, log):
                raise Rejected(reason)
            raise PublishError(f'isolated checker did not produce readiness (exit {code}); see check.log')
        ready = _json(output, 'isolated checker')
        _ready(job, ready, verifier)
        _require(ready.get('validation') == validation, 'isolated checker did not identify its validation')
        _require((tree / gap['file']).read_bytes() == job['source'], 'the frozen staged candidate moved during verification')
        _save_json(stage / 'publisher-ready.json', {'attempt': attempt.name, 'ready': ready})
        return ready
    except (OSError, PublishError) as exc:
        if not log_path.exists():
            msg = str(exc) if isinstance(exc, PublishError) else 'could not prepare the isolated checker'
            line = (msg + '\n').encode()
            _save(log_path, line)
            _save(stage / 'check.log', line)
        # The retained candidate digest and log suffice to diagnose or retry a
        # failed check. This is a newly allocated attempt, not a worker tree.
        shutil.rmtree(attempt / 'tree', ignore_errors=True)
        if isinstance(exc, OSError):
            raise PublishError('could not prepare or preserve isolated verification; see check.log') from None
        raise


def preflight(work, job, ready, stage):
    """Check current accepted main with the trusted race.py compatibility rules."""
    work = Path(work)
    stage = _stage(work, stage)
    _ready(job, ready)
    _, attempt = _verified(stage, ready)
    base = _base(work)
    env = _git_env()
    env['PATH'] = f'{_tool("bash").parent}:{env["PATH"]}'
    _require(_git(base, 'remote', 'get-url', 'upstream').strip() == UPSTREAM.encode(),
             'trusted proof checkout upstream is not the fixed public repository')
    label = 'upstream preflight fetch'
    result = _exec([_tool('bash'), work.parent / 'proof.sh', 'fetch'], label, env,
                   deadline=GIT_FETCH, cwd=work.parent)
    desk._guard_stop(work)
    if result[0]:
        _save(stage / 'preflight.log', _safe_log(result[2], work).encode())
    out = _ok(result, label)
    current = _digest(out)
    ready_path = stage / 'preflight-ready.json'
    _save_json(ready_path, ready)
    # Ordinary race.py --ready checks accepted Git only, with no GitHub credentials.
    label = 'upstream compatibility preflight'
    result = _exec([sys.executable, work.parent / 'race.py', '--receipt', attempt / 'checker-receipt.json',
                    '--ref', current, '--ready', ready_path], label, env, deadline=45, cwd=work.parent)
    if result[0]:
        _save(stage / 'preflight.log', _safe_log(result[2], work).encode())
    report = _json(_ok(result, label), label)
    gap, path, _ = _candidate(job)
    _require(isinstance(report, dict) and (report.get('gap'), report.get('path'), report.get('upstream')) ==
             (gap, path, current), 'upstream preflight did not identify the frozen assignment')
    _save_json(stage / 'race-submit.json', report)
    if report.get('present') is True:
        raise Settled(f'assigned path already exists on accepted main at {current}')
    _require(report.get('present') is False, 'upstream preflight did not establish path status')
    _require(report.get('checked_base') == job['base'], 'upstream preflight did not validate the checked base')


def _verified(stage, ready):
    data = _json((stage / 'publisher-ready.json').read_bytes(), 'selected verification')
    _require(isinstance(data, dict) and data.get('ready') == ready and isinstance(data.get('attempt'), str)
             and re.fullmatch(r'attempt\.[a-z0-9_]+', data['attempt']), 'no selected checkout for this readiness')
    attempt = stage / data['attempt']
    tree = attempt / 'tree'
    _require(tree.resolve(strict=True) == tree and tree.is_dir(), 'selected verified checkout moved')
    return tree, attempt


def _commit_stamp(job):
    submitted = job['submitted_at']
    _require(type(submitted) in (int, float) and math.isfinite(submitted) and submitted >= 0, 'invalid revision time')
    return f'{int(submitted)} +0000'


def _assert_commit(work, job, commit):
    base = _base(work)
    commit = _sha(commit)
    gap, path, blob = _candidate(job)
    pin = _sha(job['base'])
    tree, _, metadata = _git(base, 'cat-file', 'commit', commit).partition(b'\n')
    identity = f'{OWNER} <{NOREPLY}> {_commit_stamp(job)}'
    _require(re.fullmatch(rb'tree [a-f0-9]{40}', tree) and metadata ==
             f'parent {pin}\nauthor {identity}\ncommitter {identity}\n\n{gap}\n'.encode(),
             'published commit differs from the deterministic checked parent or identity')
    changed = _git(base, 'diff-tree', '-r', '--no-commit-id', '--no-renames', '--name-status', '-z', pin, commit)
    _require(changed == b'A\0' + path.encode() + b'\0', 'published commit must add only the assigned path')
    expected = f'100644 blob {blob}\t{path}'.encode() + b'\0'
    _require(_git(base, 'ls-tree', '-z', commit, '--', path) == expected, 'published commit does not contain the checked blob')


def make_commit(work, job, ready, stage):
    """Write an exact one-parent/one-blob commit without executing worker hooks or filters."""
    stage = _stage(work, stage)
    _ready(job, ready)
    tree, attempt = _verified(stage, ready)
    gap, path, blob = _candidate(job)
    pin = _sha(job['base'])
    source = tree / path
    mode = source.lstat().st_mode
    _require(source.resolve(strict=True) == source and stat.S_ISREG(mode) and not mode & 0o111
             and source.read_bytes() == job['source'], 'staged source no longer matches the checked bytes')
    _require(_digest(_git(tree, 'rev-parse', '--verify', 'HEAD^{commit}')) == pin
             and not _git(tree, 'diff', '--name-only', '-z', pin, '--')
             and _git(tree, 'ls-files', '--others', '--exclude-standard', '-z') == path.encode() + b'\0',
             'verified checkout is no longer the checked base plus one file')
    date = '@' + _commit_stamp(job)
    base = _base(work)
    # Use an isolated index seeded from the exact staged base, not either checkout's working index.
    with tempfile.TemporaryDirectory(prefix='commit.', dir=attempt) as temp:
        env = {**_git_env(), 'GIT_INDEX_FILE': str(Path(temp) / 'index'),
               'GIT_AUTHOR_NAME': OWNER, 'GIT_AUTHOR_EMAIL': NOREPLY, 'GIT_AUTHOR_DATE': date,
               'GIT_COMMITTER_NAME': OWNER, 'GIT_COMMITTER_EMAIL': NOREPLY, 'GIT_COMMITTER_DATE': date}
        _require(_digest(_git(base, 'hash-object', '-w', '--stdin', data=job['source'], env=env)) == blob,
                 'stored Git blob differs from the checked source')
        _git(base, 'read-tree', pin, env=env)
        _git(base, 'update-index', '--add', '--cacheinfo', '100644', blob, path, env=env)
        root_tree = _digest(_git(base, 'write-tree', env=env))
        commit = _digest(_git(base, '-c', 'commit.gpgSign=false', 'commit-tree', root_tree, '-p', pin,
                              '-m', gap, env=env))
    _assert_commit(work, job, commit)
    return commit


def _branch(job):
    gap, _, _ = _candidate(job)
    return f"{gap}-{job['source_sha'][:16]}"


def _ssh_git(work, *args, deadline):
    return _exec([_tool('git'), '-C', _base(work), '-c', 'protocol.allow=never', '-c',
                  'protocol.ssh.allow=always', *args], 'fixed fork SSH', _network_env(ssh=True), deadline=deadline)


def find_push(work, job, commit):
    """True only for the exact fork ref; False only for definite ref absence."""
    _assert_commit(work, job, commit)
    ref = f'refs/heads/{_branch(job)}'
    code, output, _ = _ssh_git(work, 'ls-remote', '--exit-code', '--refs', FORK_SSH, ref, deadline=GH_TIMEOUT)
    if code == 2 and not output:
        return False
    _require(code == 0, 'could not reconcile the exact fork ref')
    _require(output.splitlines() == [f'{commit}\t{ref}'.encode()], 'fork ref differs from the checked commit; refusing to overwrite')
    return True


def push(work, job, commit):
    """Make one non-force attempt and require the exact remote ref before returning."""
    if find_push(work, job, commit):
        return
    # The exact readback may have taken time. Once the runner has reserved the
    # operation, a newly observed STOP leaves it for reconciliation, not replay.
    desk._guard_stop(work)
    ref = f'refs/heads/{_branch(job)}'
    try:
        _ok(_ssh_git(work, '-c', 'push.negotiate=true', 'push', '--no-verify', '--no-follow-tags', FORK_SSH,
                     f'{commit}:{ref}', deadline=GIT_FETCH), 'fixed fork push')
    except PublishError:
        if find_push(work, job, commit):
            return
        raise PublishError('push not confirmed; exact fork ref is absent, no retry attempted') from None
    _require(find_push(work, job, commit), 'push not confirmed at the exact fork ref')


def _gh_request(method, route, *fields):
    label = f'GitHub {method}'
    argv = [_tool('gh'), 'api', '--hostname', 'github.com', '--method', method, route]
    for key, value in fields:
        argv += ['-f', f'{key}={value}']
    return _json(_ok(_exec(argv, label, _network_env(github=True), deadline=GH_TIMEOUT,
                           cwd=ROOT), label), label)


def _gh(method, route, *fields):
    return _gh_request(method, f'repos/{REPO}/{route}', *fields)


def confirm_actor():
    """Check the authenticated GitHub account before the caller obtains its final beat."""
    user = _gh_request('GET', 'user')
    login = user.get('login') if isinstance(user, dict) else None
    _require(isinstance(login, str) and login.lower() == OWNER,
             'GitHub authentication does not identify the fixed publication owner')


def _number(number):
    _require(type(number) is int and number > 0, 'invalid upstream PR number')
    return number


def _lease_line(job):
    # The intake links credit to the public Lease line. Do not include any
    # other field from the private receipt, or accept a token from the lead.
    token = job.get('lease')
    try:
        recorded = json.loads(job['receipt'])['lease']['id']
    except (KeyError, TypeError, ValueError):
        raise PublishError('missing exact publication lease in the private journal') from None
    _require(uuid_ok(token) and token == recorded, 'publication lease does not match the private journal')
    return f'Lease: {token}'


def _pr_identity(pr, job, commit):
    try:
        number = _number(pr['number'])
        head, base = pr['head'], pr['base']
        _sha(base['sha'])
        matches = (pr['user']['login'].lower() == OWNER and pr['html_url'] == f'https://github.com/{REPO}/pull/{number}'
                   and base['ref'] == 'main' and base['repo']['full_name'] == REPO
                   and head['ref'] == _branch(job) and head['repo']['full_name'] == FORK and head['sha'] == _sha(commit))
    except (AttributeError, KeyError, TypeError):
        raise PublishError('GitHub did not return a complete PR identity') from None
    _require(matches, 'upstream PR identity differs from the fixed owner, base, head or commit')
    body = pr.get('body')
    _require(isinstance(body, str) and body.partition('\n')[0].rstrip('\r') == _lease_line(job),
             'upstream PR does not identify this exact lease')
    return number


def find_pr(work, job, commit):
    """Read upstream PRs (all states) for the exact owner/branch/base combination."""
    _assert_commit(work, job, commit)
    rows = _gh('GET', 'pulls', ('state', 'all'), ('head', f'{OWNER}:{_branch(job)}'), ('base', 'main'), ('per_page', '2'))
    _require(isinstance(rows, list) and len(rows) <= 1, 'upstream head lookup is ambiguous')
    return _pr_identity(rows[0], job, commit) if rows else None


def create_pr(_work, job, commit):
    """Exactly one POST, after the caller has obtained its final exact desk beat."""
    # Pure checks here only: the runner already pinned and checked the commit, looked for a PR,
    # and performed the last desk beat. Do not add any external interaction before the POST.
    _sha(commit)
    branch = _branch(job)
    pr = _gh('POST', 'pulls', ('title', job['gap']), ('head', f'{OWNER}:{branch}'),
             ('base', 'main'), ('body', _lease_line(job) + '\n'))
    return _pr_identity(pr, job, commit)


def confirm_pr(work, job, ready, commit, number):
    """Return the canonical upstream URL only after checking author, head and full file blob."""
    _ready(job, ready)
    _assert_commit(work, job, commit)
    number = _number(number)
    pr = _gh('GET', f'pulls/{number}')
    _require(_pr_identity(pr, job, commit) == number and type(pr.get('changed_files')) is int
             and pr['changed_files'] == 1 and type(pr.get('merged')) is bool
             and (pr['state'], pr['merged']) in (('open', False), ('closed', True)),
             'upstream PR is not an open or merged one-file PR')
    files = _gh('GET', f'pulls/{number}/files', ('per_page', '2'))
    _require(isinstance(files, list) and len(files) == 1 and isinstance(files[0], dict) and
             (files[0].get('filename'), files[0].get('status'), files[0].get('sha')) ==
             (ready['path'], 'added', ready['git_blob']), 'upstream PR does not add exactly the checked blob')
    if pr['merged']:
        merge = _sha(pr.get('merge_commit_sha'))
        contents = _gh('GET', f"contents/{ready['path']}", ('ref', merge))
        _require(isinstance(contents, dict) and contents.get('sha') == ready['git_blob'],
                 'checked blob is absent at the recorded merge')
    return pr['html_url']
