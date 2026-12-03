"""Privileged publication adapter: no desk calls; only the runner owns action ordering."""
from dataclasses import asdict, dataclass
import datetime as dt
from email.utils import parsedate_to_datetime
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
from threading import Event
import unicodedata

import checker_unit
import desk
from brief import checker_mode, only_core_imports, receipt_fields
from check import BUILD_TIMEOUT_CAP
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
# A fresh stage can materialize a large pinned tree from a cold local cache.
GIT_CANDIDATE_CHECKOUT = 180
GIT_FETCH = 90
GIT_COLD_CACHE_FETCH = 1800
GH_TIMEOUT = 15
CHECK_TIMEOUT = BUILD_TIMEOUT_CAP
LOG_LIMIT = 128 * 1024
SOURCE_LIMIT = 512 * 1024
READY_FIELDS = {'ready_at', 'base', 'gap', 'mode', 'verifier', 'path', 'git_blob', 'statement_sha256'}
CHECK_CANCELLED = object()
SSH_OPTIONS = ('-F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes '
               '-o HostKeyAlias=github.com -o ConnectTimeout=8 '
               '-o ServerAliveInterval=10 -o ServerAliveCountMax=3')
TOOLS = ('bash', 'git', 'node', 'env', 'cat', 'cmp', 'dirname', 'flock', 'ln', 'mkdir',
         'nice', 'realpath', 'rm', 'sleep')
SPARSE_OUTSIDE = b'/*\n!/lean/PEqualNP/Outside/*\n'
OUTSIDE_PATTERN = re.compile(rb'/lean/PEqualNP/Outside/(?:[A-Za-z][A-Za-z0-9_]*/)*[A-Za-z][A-Za-z0-9_]*\.lean')

# Ask the same pinned guard the checker will run. Git supplies only files the
# guard visits, with checkout filters applied at the frozen pin. No proof is
# executed or judged here, and the guard still runs in the real checker.
OUTSIDE_PROJECTION = '''
import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { importClosure, MAX_BYTES } from '/guard.mjs';

const [git, pin, judged] = process.argv.slice(1);
const imports = JSON.parse(readFileSync(0, 'utf8'));
const run = (args) => execFileSync(git, ['-C', '/tree', ...args], {
  maxBuffer: MAX_BYTES + 1, stdio: ['ignore', 'pipe', 'pipe'],
});
const outside = new Set();
const read = (module) => {
  const path = `lean/${module.replaceAll('.', '/')}.lean`;
  const parent = path.slice(0, path.lastIndexOf('/'));
  let leaf, parentIsTree = false;
  for (const line of run(['ls-tree', '-ltz', '--full-tree', pin, '--', path]).toString().split('\\0')) {
    const tab = line.indexOf('\\t');
    if (line.slice(tab + 1) === path) leaf = line.slice(0, tab).split(/\\s+/);
    if (line.slice(tab + 1) === parent) parentIsTree = line.startsWith('040000 tree ');
  }
  // A missing leaf below an unverified ancestor may be reached via a symlink
  // at checkout. Leave ambiguous layouts to the existing full preparation.
  if (!parentIsTree) throw new Error('cannot project the module parent');
  if (!leaf || !/^100(644|755)$/.test(leaf[0])) return null;
  if (Number(leaf[3]) > MAX_BYTES) throw new Error('cannot project an oversized module');
  if (path.startsWith('lean/PEqualNP/Outside/')) outside.add(`/${path}`);
  const bytes = run([`--attr-source=${pin}`, 'cat-file', '--filters', `--path=${path}`, leaf[2]]);
  return bytes.length <= MAX_BYTES ? bytes : null;
};
try {
  importClosure(imports, read, judged);
} catch (error) {
  // A guard refusal needs only the inputs visited before it. The actual
  // checker will reproduce it, after its earlier gap and source checks.
  if (error?.constructor?.name !== 'Refused') throw error;
}
process.stdout.write([...outside].sort().map((path) => `${path}\\n`).join(''));
'''


class PublishError(RuntimeError):
    """The adapter could not establish the conditions for safe publication."""


@dataclass
class ForkPushTrace:
    """Redacted observation of one reserved invocation; not settlement authority."""
    stage: str = 'reservation'
    outcome: str = 'not_sent'
    preflight_ref: str = 'not_read'
    command: str = 'not_started'
    exit_status: int | None = None
    reaped: bool | None = None
    final_ref: str = 'not_read'



class ReadUnavailable(PublishError):
    """An exact read command failed; remote state was not established."""

    def __init__(self, message, *, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


FORK_READBACK_UNAVAILABLE = 'could not reconcile the exact fork ref'
# Exact diagnostics emitted before a PR reservation by the earlier runner.
# Do not include POST, local Git, response validation, or compatibility failures.
HISTORICAL_READ_BLOCKS = (
    FORK_READBACK_UNAVAILABLE,
    *(f'GitHub GET: command failed (exit {code})' for code in (1, 2, 4, 124)),
    *(f'upstream preflight fetch: command failed (exit {code})' for code in (1, 124, 128)),
)


class Rejected(PublishError):
    """The pinned guards or kernel checker rejected the candidate."""


class CheckTimedOut(PublishError):
    """The isolated verifier exhausted its wall-clock budget without a verdict."""


class CheckCancelled(PublishError):
    """The isolated check ended at the operator's request, without a verdict."""


class CheckControl:
    def __init__(self, *, resources=None):
        self.requested = Event()
        self.child_running = False
        self.resources = resources
        self.faulted = False
        self._verifier_lock = None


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
        data['kind'] = checker_mode(original.get('kind', 'check'))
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
    _require(ready.keys() == fields and ready.get('validation', 'pinned-build') == 'pinned-build'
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


def _wait_check(proc, deadline, control):
    end = time.monotonic() + deadline
    while not control.requested.is_set():
        remaining = max(0, end - time.monotonic())
        try:
            proc.wait(timeout=min(1, remaining))
        except subprocess.TimeoutExpired:
            if remaining <= 1:
                raise
        else:
            return False
    return True


def _exec(argv, label, env, *, deadline, cwd=None, data=None, output_limit=1024 * 1024, timeout_code=124,
          check_control=None, fork_trace=None):
    # Neither arbitrary compiler output nor remote messages belong in exceptions or the journal.
    # File-backed capture bounds RAM and keeps tool arguments/parent environment out of errors.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True, close_fds=True,
                                    stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                                    stdout=out, stderr=err)
        except OSError:
            if fork_trace is not None:
                fork_trace.command = 'start_failed'
                fork_trace.outcome = 'not_sent'
            raise PublishError(f'{label}: could not start command') from None
        if fork_trace is not None:
            fork_trace.command = 'started'
            fork_trace.reaped = False
        stop_reason = None
        cancelled = False
        if check_control is not None:
            check_control.child_running = True
        try:
            if check_control is None:
                proc.communicate(data, timeout=deadline)
            else:
                cancelled = _wait_check(proc, deadline, check_control)
                if cancelled:
                    stop_reason = f'{label}: stopped by operator; no verdict'
        except subprocess.TimeoutExpired:
            stop_reason = f'{label}: timed out after {deadline}s'
        if stop_reason is None:
            returncode = proc.returncode
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            err.seek(0, os.SEEK_END)
            err.write(f'\n{stop_reason}\n'.encode())
            returncode = CHECK_CANCELLED if cancelled else timeout_code
        if fork_trace is not None:
            fork_trace.command = 'exited' if stop_reason is None else 'timed_out'
            fork_trace.exit_status = proc.returncode
            fork_trace.reaped = True
        if check_control is not None:
            check_control.child_running = False
        out.seek(0)
        output = out.read(output_limit + 1) if returncode not in (None, CHECK_CANCELLED) else b''
        _require(len(output) <= output_limit, f'{label}: oversized response')
        size = err.seek(0, os.SEEK_END)
        err.seek(max(0, size - LOG_LIMIT))
        diagnostic = (b'[earlier diagnostic omitted]\n' if size > LOG_LIMIT else b'') + err.read(LOG_LIMIT)
        return returncode, output, diagnostic


def _ok(result, label, *, error=PublishError):
    code, output, _ = result
    if code != 0:
        raise error(f'{label}: command failed (exit {code})')
    return output


def _git(tree, *args, data=None, env=None, deadline=GIT_LOCAL, label='trusted Git operation'):
    result = _exec([_tool('git'), '-C', tree, *args], label, _git_env() if env is None else env,
                   data=data, deadline=deadline, timeout_code=None)
    _require(result[0] is not None, f'{label}: timed out after {deadline}s')
    return _ok(result, label)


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


def _save(path, data, *, durable=False):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write(data)
            if durable:
                output.flush()
                os.fsync(output.fileno())
            output.close()
            os.replace(tmp, path)
            if durable:
                fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)


def _save_json(path, data, *, durable=False):
    _save(path, (json.dumps(data, indent=2) + '\n').encode(), durable=durable)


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


def _sandbox_tools():
    python = Path(sys.executable).resolve()
    _require(python.is_relative_to(STORE) and os.access(python, os.X_OK), 'expected a pinned Nix Python executable')
    return python, {name: _tool(name) for name in TOOLS}


def check_runtime(work):
    """Resolve the runner's required trusted executables without opening the desk."""
    _sandbox_runtime(work)
    _sandbox_tools()
    for name in ('gh', 'ssh'):
        _tool(name)


def _accepted_objects(work, base):
    """Keep one accepted-only object store; staged repositories never write to it."""
    cache = work / 'verifier-objects.git'
    with (work / 'verifier-objects.lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not cache.exists() and not cache.is_symlink():
            with tempfile.TemporaryDirectory(prefix='verifier-objects.', dir=work) as tmp:
                seed = Path(tmp) / 'repo'
                seed.mkdir()
                _git(seed, 'init', '--bare', '--quiet', '--object-format=sha1', '--template=',
                     label='verifier object cache initialization')
                seed.rename(cache)
        objects = cache / 'objects'
        _require(cache.resolve(strict=True) == cache and
                 all(p.is_file() and not p.is_symlink() for p in (cache / 'HEAD', cache / 'config')) and
                 all(p.is_dir() and not p.is_symlink() for p in (objects, objects / 'info', objects / 'pack')) and
                 not any(os.path.lexists(objects / 'info' / name) for name in ('alternates', 'http-alternates')),
                 'verifier object cache is not an independent accepted store')
        head = _digest(_git(base, 'rev-parse', '--verify', UPSTREAM_REF, label='trusted accepted ref read'))
        cached = _git(cache, 'for-each-ref', '--format=%(objectname)', CACHE_REF,
                      label='verifier object cache ref read')
        if cached != (head + '\n').encode():
            _git(cache, '-c', 'protocol.allow=never', '-c', 'protocol.file.allow=always',
                 'fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head', '--no-auto-maintenance',
                 str(base), f'{UPSTREAM_REF}:{CACHE_REF}', deadline=GIT_FETCH if cached else GIT_COLD_CACHE_FETCH,
                 label='verifier object cache local fetch')
            head = _digest(_git(cache, 'rev-parse', '--verify', CACHE_REF, label='verifier object cache ref check'))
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


def _lock_full_preparation(lock, control):
    if control is None:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return
    while not control.requested.is_set():
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            control.requested.wait(1)
        else:
            if not control.requested.is_set():
                return
            break
    raise CheckCancelled('isolated checker cancelled before sandbox; no verdict')


def _sparse_outside(work, base, tree, pin, gap, bwrap):
    objects = work / 'verifier-objects.git/objects'
    guard = base / '.github/scripts/outside-guard.mjs'
    argv = [bwrap, '--unshare-all', '--unshare-user', '--disable-userns', '--die-with-parent',
            '--new-session', '--clearenv', '--ro-bind', STORE, STORE, '--dev', '/dev', '--tmpfs', '/tmp',
            '--dir', '/tmp/home', '--ro-bind', tree, '/tree', '--ro-bind', objects, objects,
            '--ro-bind', guard, '/guard.mjs']
    for key, value in {**_git_env(), 'HOME': '/tmp/home', 'GIT_ALLOW_PROTOCOL': ''}.items():
        argv += ['--setenv', key, value]
    argv += ['--remount-ro', '/', '--chdir', '/', '--', _tool('node'), '--input-type=module', '-e',
             OUTSIDE_PROJECTION, _tool('git'), pin, gap['module']]
    code, patterns, _ = _exec(argv, 'pinned Outside projection', {}, deadline=GIT_LOCAL,
                              data=json.dumps(gap['imports']).encode(), output_limit=64 * 1024)
    paths = patterns.splitlines()
    if code != 0 or not all(OUTSIDE_PATTERN.fullmatch(path) for path in paths):
        return None
    return SPARSE_OUTSIDE + b''.join(path + b'\n' for path in paths)


def _prepare(work, attempt, job, gap, runtime, bwrap=None):
    base = _base(work)
    pin = _sha(job['base'])
    verifier = _digest(_git(base, 'rev-parse', '--verify', 'HEAD^{commit}', label='trusted verifier HEAD read'))
    _require(not _git(base, 'status', '--porcelain', '--untracked-files=all', label='trusted verifier cleanliness check'),
             'trusted verifier is not clean')
    tree = attempt / 'tree'
    tree.mkdir(mode=0o700)
    _git(tree, '-c', 'init.templateDir=', 'init', '-q', '--object-format=sha1', label='candidate Git initialization')
    objects, accepted = _accepted_objects(work, base)
    (tree / '.git/objects/info/alternates').write_text(str(objects) + '\n')
    _git(tree, 'update-ref', UPSTREAM_REF, accepted, label='candidate accepted ref setup')
    _git(tree, 'merge-base', '--is-ancestor', pin, UPSTREAM_REF, label='candidate pin ancestry check')
    _git(tree, 'merge-base', '--is-ancestor', verifier, UPSTREAM_REF, label='trusted verifier ancestry check')
    if _git(tree, 'ls-tree', '-z', accepted, '--', gap['file'], label='accepted candidate path check'):
        raise Settled(f'assigned path already exists on accepted main at {accepted}')
    # Sparse checkouts still retain the full pinned Git index and object graph
    # for base compatibility and the candidate's one-file diff checks.
    _require(not _git(tree, 'ls-tree', '-z', pin, '--', gap['file'], label='frozen candidate path check'),
             'assigned path already exists at the frozen base')
    patterns = (SPARSE_OUTSIDE if only_core_imports(gap['imports'])
                else _sparse_outside(work, base, tree, pin, gap, bwrap))
    if patterns is not None:
        _git(tree, 'sparse-checkout', 'set', '--no-cone', '--stdin',
             data=patterns, label='candidate sparse checkout setup')
    _git(tree, 'checkout', '--quiet', '--detach', pin, deadline=GIT_CANDIDATE_CHECKOUT, label='candidate checkout')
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
    _git(meta, '-c', 'init.templateDir=', 'init', '-q', '--object-format=sha1', label='checker Git metadata initialization')
    meta = meta / '.git'
    # The checker's worktree is mounted read-only; its independent Git metadata uses only the
    # accepted-only object store above. Keep its native absolute path for warm Lake traces.
    (meta / 'objects/info/alternates').write_text(str(work / '.lifecycle-tree/.git/objects') + '\n')
    (meta / 'HEAD').write_text(verifier + '\n')
    ref = meta / UPSTREAM_REF
    ref.parent.mkdir(parents=True)
    ref.write_text(accepted + '\n', encoding='ascii')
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


def _sandbox(work, bwrap, runtime, tree, meta, receipt, backing):
    base = _base(work)
    judge = work / '.lifecycle-tree'
    synthetic = work / '.lifecycle-checker-receipt.json'
    python, tools = _sandbox_tools()
    exec_path = os.fsdecode(_git(base, '--exec-path').rstrip())
    _require(Path(exec_path).is_relative_to(STORE), 'expected a pinned Git exec path')
    argv = [bwrap, '--unshare-all', '--unshare-user', '--disable-userns', '--die-with-parent',
            '--new-session', '--clearenv',
            '--ro-bind', STORE, STORE, '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/tmp', '--dir', '/tmp/home',
            '--tmpfs', work, '--ro-bind', base, base, '--ro-bind', meta, base / '.git',
            '--tmpfs', base / 'lean/.lake', '--remount-ro', base / 'lean/.lake',
            '--ro-bind', work / 'verifier-objects.git/objects', work / 'verifier-objects.git/objects',
            '--ro-bind', runtime, runtime,
            '--ro-bind', tree, judge, '--bind', tree / 'lean/.lake', judge / 'lean/.lake',
            '--ro-bind', receipt, synthetic]
    argv += ['--ro-bind', work.parent / 'check.py', '/run/pnp-trusted-checker']
    argv += ['--overlay-src', backing, '--tmp-overlay', judge / 'lean/.lake/build']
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
            work.parent / 'check.py', '--tree', judge, '--receipt', synthetic, '--build-only']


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


def _prior_unit_fault(stage):
    for custody in stage.glob('attempt.*/check-unit.json'):
        try:
            with custody.open('rb') as record:
                data = json.loads(record.read(8192))
            if (isinstance(data, dict) and data.get('status') == 'reaped'
                    and data.get('outcome') in ('exited', 'cancelled', 'deadline')):
                continue
        except (OSError, ValueError):
            pass
        return True
    return False


def _run_isolated(argv, attempt, work, job, control):
    if control is None or control.resources is None:
        return _exec(argv, 'isolated checker', {}, deadline=CHECK_TIMEOUT, output_limit=8192, cwd=attempt,
                     timeout_code=None, check_control=control)
    try:
        outcome, code, output, diagnostic = checker_unit.run(
            argv, attempt, work / 'verifier.lock', job['source_sha'], control.resources, control, _tool('env'),
            deadline=CHECK_TIMEOUT, output_limit=8192, log_limit=LOG_LIMIT)
    except checker_unit.UnitFault as exc:
        control.faulted = True
        diagnostic = _safe_log(exc.diagnostic, work)
        log = f'{diagnostic}\n{exc}\n'.lstrip('\n').encode()
        _save(attempt / 'check.log', log)
        _save(attempt.parent / 'check.log', log)
        raise PublishError(str(exc)) from None
    except PublishError:
        control.faulted = True
        raise
    except (OSError, ValueError):
        control.faulted = True
        raise PublishError('could not supervise the isolated checker; inspect attempt custody') from None
    if outcome == 'cancelled':
        code = CHECK_CANCELLED
    return code, output, diagnostic


def verify(work, job, stage, check_control=None):
    """Run pinned build preflight on frozen bytes, not the upstream kernel replay."""
    work = Path(work)
    stage = _stage(work, stage, create=True)
    if _prior_unit_fault(stage):
        if check_control is not None:
            check_control.faulted = True
        raise PublishError('previous checker infrastructure fault or unknown custody; see attempt check-unit.json')
    attempt = Path(tempfile.mkdtemp(prefix='attempt.', dir=stage))
    log_path = attempt / 'check.log'
    preparation = None
    try:
        bwrap, runtime = _sandbox_runtime(work)
        gap = _gap(job)
        start = time.monotonic()
        # Non-core checks can fall back to a full pinned tree if the guard
        # cannot project it. Queue them without holding the rotation lock.
        if not only_core_imports(gap['imports']):
            preparation = (work / 'verifier-prepare.lock').open('ab')
            _lock_full_preparation(preparation, check_control)
        lock = (work / 'verifier.lock').open('ab')
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PublishError('trusted verifier is rotating; no candidate was judged') from None
            verifier, tree, meta, receipt = _prepare(work, attempt, job, gap, runtime, bwrap)
            desk._guard_stop(work)
            backing = Path(tempfile.mkdtemp(prefix='defs.', dir=attempt))
            try:
                _defs_backing(_base(work), backing)
                if preparation is not None:
                    preparation.close()
                    preparation = None
                staged = time.monotonic()
                if check_control is not None and check_control.requested.is_set():
                    raise CheckCancelled('isolated checker cancelled before sandbox; no verdict')
                try:
                    result = _run_isolated(_sandbox(work, bwrap, runtime, tree, meta, receipt, backing),
                                           attempt, work, job, check_control)
                finally:
                    _save_json(attempt / 'check-timings.json', {
                        'staging_s': round(staged - start, 3),
                        'sandbox_s': round(time.monotonic() - staged, 3),
                    })
            finally:
                if check_control is None or not check_control.child_running:
                    shutil.rmtree(backing)
        finally:
            if check_control is not None and check_control.child_running:
                check_control._verifier_lock = lock
            else:
                lock.close()
        code, output, stderr = result
        log = _safe_log(stderr, work)
        _save(log_path, log.encode())
        _save(stage / 'check.log', log.encode())
        if code is CHECK_CANCELLED:
            raise CheckCancelled('isolated checker stopped by operator; no verdict, see check.log')
        if code is None:
            raise CheckTimedOut(f'isolated checker exceeded {CHECK_TIMEOUT}s; no verdict, see check.log')
        if code == 124 and output:
            timeout = _json(output, 'isolated checker deadline')
            seconds = timeout.get('build_timeout_s')
            _require(type(seconds) is int and 0 < seconds <= CHECK_TIMEOUT
                     and timeout.keys() == {'build_timeout_s'}, 'invalid isolated checker deadline response')
            raise CheckTimedOut(f'isolated build exceeded {seconds}s; no verdict, see check.log')
        if code:
            if reason := _rejection(code, log):
                raise Rejected(reason)
            raise PublishError(f'isolated checker did not produce readiness (exit {code}); see check.log')
        ready = _json(output, 'isolated checker')
        _ready(job, ready, verifier)
        _require(ready.get('validation') == 'pinned-build', 'isolated preflight did not identify its validation')
        _require((tree / gap['file']).read_bytes() == job['source'], 'the frozen staged candidate moved during verification')
        _save_json(stage / 'publisher-ready.json', {'attempt': attempt.name, 'ready': ready})
        return ready
    except (OSError, PublishError) as exc:
        if not log_path.exists():
            msg = str(exc) if isinstance(exc, PublishError) else 'could not prepare the isolated checker'
            line = (msg + '\n').encode()
            _save(log_path, line)
            _save(stage / 'check.log', line)
        # Do not remove anything mounted by an ambiguously live service.
        if check_control is None or not check_control.child_running:
            shutil.rmtree(attempt / 'tree', ignore_errors=True)
        if isinstance(exc, OSError):
            raise PublishError('could not prepare or preserve isolated verification; see check.log') from None
        raise
    finally:
        if preparation is not None:
            preparation.close()


def _preflight_env():
    env = _git_env()
    env['PATH'] = f'{_tool("bash").parent}:{env["PATH"]}'
    return env


def preflight(work, job, ready, stage):
    """Check current accepted main with the trusted race.py compatibility rules."""
    work = Path(work)
    stage = _stage(work, stage)
    _ready(job, ready)
    _, attempt = _verified(stage, ready)
    base = _base(work)
    env = _preflight_env()
    _require(_git(base, 'remote', 'get-url', 'upstream').strip() == UPSTREAM.encode(),
             'trusted proof checkout upstream is not the fixed public repository')
    label = 'upstream preflight fetch'
    result = _exec([_tool('bash'), work.parent / 'proof.sh', 'fetch'], label, env,
                   deadline=GIT_FETCH, cwd=work.parent)
    if result[0]:
        _save(stage / 'preflight.log', _safe_log(result[2], work).encode())
    current = _digest(_ok(result, label, error=ReadUnavailable))
    _check_preflight_at(work, job, ready, stage, attempt, current, env)
    return current


def _check_preflight_at(work, job, ready, stage, attempt, current, env):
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


def recheck_preflight(work, job, ready, stage, pin):
    """Apply trusted compatibility to an accepted advance without fetching again."""
    current = _digest(_git(_base(work), 'rev-parse', '--verify', UPSTREAM_REF))
    if current == pin:
        return
    stage = _stage(work, stage)
    _ready(job, ready)
    _, attempt = _verified(stage, ready)
    _check_preflight_at(work, job, ready, stage, attempt, current, _preflight_env())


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


def _ssh_git(work, *args, deadline, fork_trace=None):
    return _exec([_tool('git'), '-C', _base(work), '-c', 'protocol.allow=never', '-c',
                  'protocol.ssh.allow=always', *args], 'fixed fork SSH', _network_env(ssh=True), deadline=deadline,
                 fork_trace=fork_trace)




def _rest_fork_ref(job, commit, ref):
    observed = _gh_request('GET', f'repos/{FORK}/git/ref/heads/{_branch(job)}')
    _require(isinstance(observed, dict) and observed.get('ref') == ref,
             'fork REST readback did not identify the exact ref')
    obj = observed.get('object')
    _require(isinstance(obj, dict) and obj.get('type') == 'commit' and obj.get('sha') == commit,
             'fork ref differs from the checked commit; refusing to overwrite')


def find_push(work, job, commit, *, prefer_rest=False):
    """True only for the exact fork ref; False only for definite SSH ref absence."""
    _assert_commit(work, job, commit)
    ref = f'refs/heads/{_branch(job)}'
    if prefer_rest:
        try:
            _rest_fork_ref(job, commit, ref)
        except ReadUnavailable as exc:
            if exc.retry_after is not None:
                raise
        else:
            return True
    code, output, _ = _ssh_git(work, 'ls-remote', '--exit-code', '--refs', FORK_SSH, ref, deadline=GH_TIMEOUT)
    if code == 2 and not output:
        return False
    if code != 0:
        # Only positive exact REST evidence can settle a fork write. Neither a
        # REST 404 nor a transport failure is authority to retry.
        if prefer_rest:
            raise ReadUnavailable(FORK_READBACK_UNAVAILABLE)
        try:
            _rest_fork_ref(job, commit, ref)
        except ReadUnavailable as exc:
            raise ReadUnavailable(FORK_READBACK_UNAVAILABLE, retry_after=exc.retry_after) from None
        return True
    _require(output.splitlines() == [f'{commit}\t{ref}'.encode()], 'fork ref differs from the checked commit; refusing to overwrite')
    return True


def _exact_remote_rejection(output, commit, ref):
    # Git's porcelain status records have a one-character flag and two tab-separated fields.
    statuses = [line.split(b'\t', 2) for line in output.splitlines() if line[:2] in
                (b' \t', b'+\t', b'-\t', b'*\t', b'=\t', b'!\t')]
    return (len(statuses) == 1 and len(statuses[0]) == 3 and
            statuses[0][:2] == [b'!', f'{commit}:{ref}'.encode()] and
            statuses[0][2].startswith(b'[remote rejected] (') and statuses[0][2].endswith(b')'))


def send_push(work, job, commit, *, trace):
    """Send one non-force write after the owner reserved it and established SSH absence."""
    trace.stage = 'pre_send_guard'
    desk._guard_stop(work)
    ref = f'refs/heads/{_branch(job)}'
    desk.require_unfenced_publication(work, job['gap'])
    trace.stage = 'push'
    trace.outcome = 'ambiguous'
    result = _ssh_git(work, '-c', 'push.negotiate=true', 'push', '--porcelain', '--no-verify',
                      '--no-follow-tags', FORK_SSH, f'{commit}:{ref}', deadline=GIT_FETCH, fork_trace=trace)
    if trace.command == 'exited' and result[0] == 1 and _exact_remote_rejection(result[1], commit, ref):
        trace.outcome = 'remote_rejected'
    _ok(result, 'fixed fork push')


def record_fork_push(work, stage, job, trace):
    path = _stage(work, stage) / 'fork-push-outcome.json'
    _save_json(path, {'schema': 1, 'run': Path(job['run']).name, 'revision': job['revision'],
                      'source_sha256': job['source_sha'], 'commit': job['commit_sha'], **asdict(trace)}, durable=True)


def fork_not_sent_trace(work, job, *, archive=False):
    """Read or retain the exact durable trace of a failed pre-push ref lookup."""
    run = Path(job['run']).name
    stage = _stage(work, Path(work) / 'verify' / 'lifecycle' / run / str(job['revision']))
    path = stage / 'fork-push-outcome.json'
    expected = {'schema': 1, 'run': run, 'revision': job['revision'], 'source_sha256': job['source_sha'],
                'commit': job['commit_sha'],
                **asdict(ForkPushTrace(stage='preflight_read', preflight_ref='unknown'))}

    def read_exact(path):
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
                info = os.fstat(file.fileno())
                _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                         'expected a private fork push trace')
                raw = file.read(4097)
        except OSError:
            raise PublishError('could not read the private fork push trace') from None
        _require(len(raw) <= 4096, 'oversized fork push trace')
        trace = _json(raw, 'fork push trace')
        _require(trace == expected and type(trace['schema']) is int and type(trace['revision']) is int,
                 'expected the exact preflight-read trace proving the push command never started')
        return raw

    raw = read_exact(path)
    if archive:
        saved = stage / 'fork-push-outcome-not-sent.json'
        try:
            os.link(path, saved, follow_symlinks=False)
        except FileExistsError:
            pass
        _require(read_exact(saved) == raw, 'archived fork push trace does not match the observed trace')
        # The original trace was fsynced before publication; make its retained name durable.
        fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return raw


def _gh_read_body(result, label):
    _, output, _ = result
    parts = re.split(rb'\r?\n\r?\n', output, maxsplit=1)
    lines = parts[0].splitlines() if len(parts) == 2 and parts[0].startswith(b'HTTP/') else ()
    status = lines[0].split() if lines else ()
    if len(status) >= 2 and status[1] in (b'403', b'429'):
        fields = {}
        for line in lines[1:]:
            name, colon, value = line.partition(b':')
            if colon:
                fields[name.lower()] = value.strip()
        retry = fields.get(b'retry-after', b'')
        reset = fields.get(b'x-ratelimit-reset', b'')
        delay = 60
        if retry.isdigit():
            delay = float(retry)
        elif retry:
            try:
                stamp = parsedate_to_datetime(retry.decode('ascii'))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=dt.timezone.utc)
                delay = stamp.timestamp() - time.time()
            except (OSError, OverflowError, ValueError):
                pass
        if fields.get(b'x-ratelimit-remaining') == b'0' and reset.isdigit():
            delay = max(delay, float(reset) - time.time())
        raise ReadUnavailable(f'{label}: rate limited', retry_after=max(0, delay))
    _ok(result, label, error=ReadUnavailable)
    _require(len(status) >= 2 and status[1] == b'200', f'{label}: missing successful response status')
    return parts[1]


def _gh_request(method, route, *fields):
    label = f'GitHub {method}'
    argv = [_tool('gh'), 'api', '--hostname', 'github.com', '--method', method, route]
    if method == 'GET':
        argv.append('--include')
    for key, value in fields:
        argv += ['-f', f'{key}={value}']
    result = _exec(argv, label, _network_env(github=True), deadline=GH_TIMEOUT, cwd=ROOT)
    return _json(_gh_read_body(result, label) if method == 'GET' else _ok(result, label), label)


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
