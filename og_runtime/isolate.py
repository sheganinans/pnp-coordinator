"""Launch a worker without mounting the owner's home or og credentials."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import ctypes
from itertools import combinations
import json
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
import uuid


_STORE = Path('/nix/store')
_SYSTEM_BIN = Path('/run/current-system/sw/bin')
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_ACTION_WAIT = (
    ' Run both proofctl check FILE and proofctl submit FILE with bash async: true and timeout: 0. '
    'For a proof, await the check result before submitting. For a certified split JSON, submit directly: '
    'native og checks and hands it in together. Await the submit result as well. '
    'A lost wait is not permission to repeat a mutation; inspect proofctl status instead.'
)
_WORKFLOW = (
    ' For permitted proof tasks, pursue a concrete route to a complete proof or refutation of the exact statement. '
    'Test its first load-bearing premise with the cheapest bounded diagnostic before expensive checks or choosing a split. '
    'Use a certified split only if a full answer is not feasible on this run: identify the failed premise or other '
    'concrete blocker. If there is no plausible full-answer route to test, identify why rather than running a token check. '
    'Split only if the children are materially easier and advance a credible completion route; choose the smallest '
    'useful fanout within all native limits, not just the pack maximum. '
    'A lemma, near-witness, or certified cut is not a completed answer to the original task. '
    'Use specialists for bounded independent checks that can change your next decision; '
    'keep proofctl mutations with the parent. '
    'Reuse prior evidence only after matching the exact task, mode, hypotheses and pin; '
    'never rerun an excluded route unchanged. '
    'Hand in complete checked bytes promptly and stop after confirmed hand-in. '
    'If no concrete feasible completion route remains, drop promptly with the evidenced blocker and an honest '
    'official reason; a timeout or one failed approach is not refutation. '
    'Do not delay hand-in or closeout for notes or extra partial formalization.'
)
_START = (
    'Complete this exact assigned task. Read assignment.txt and all pack context first. Use proofctl for task actions.'
    + _WORKFLOW + _ACTION_WAIT
)
_RESUME = (
    'Continue this exact assigned task from the retained session. Verify the lease with proofctl status before working.'
    + _WORKFLOW + _ACTION_WAIT
)


def _store_executable(name, value):
    path = Path(value).resolve(strict=True)
    mode = path.stat().st_mode
    if (not path.is_relative_to(_STORE) or not stat.S_ISREG(mode)
            or mode & (stat.S_ISUID | stat.S_ISGID) or not os.access(path, os.X_OK)):
        raise ValueError(f'{name} must be a pinned, non-setid Nix store executable')
    return path


def _directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, _DIR_FLAGS)
    os.close(fd)


@contextmanager
def command(*, bwrap, workspace, ipc, closure, profile, omp, python, model, thinking,
            service_tier, restore=None):
    """Yield the sandbox argv and descriptors to inherit across exec."""
    mounts = [Path(value).resolve(strict=True) for value in (workspace, ipc, closure, profile)]
    work, ipc, closure, profile = mounts
    home = Path.home().resolve()
    if any(not path.is_dir() or home.is_relative_to(path) for path in mounts):
        raise ValueError('expected dedicated directories, never the owner home or an ancestor')
    if any(a.is_relative_to(b) or b.is_relative_to(a) for a, b in combinations(mounts, 2)):
        raise ValueError('workspace, IPC, closure and model profile must not overlap')
    bwrap = _store_executable('bwrap', bwrap)
    omp = _store_executable('omp', omp)
    python = _store_executable('python', python)
    system_bin = _SYSTEM_BIN.resolve(strict=True)
    if not system_bin.is_relative_to(_STORE) or not system_bin.is_dir():
        raise ValueError('system tool directory must resolve inside the Nix store')
    proofctl = Path(__file__).resolve().with_name('proofctl')

    scratch = work / '.tmp'
    for directory in (work / 'closure', work / 'sessions', work / '.home', scratch):
        _directory(directory)
    if restore is not None:
        session = Path(restore)
        if session.name != restore or session.suffix != '.jsonl':
            raise ValueError('--restore requires the exact retained .jsonl basename')
        if not stat.S_ISREG((work / 'sessions' / session).lstat().st_mode):
            raise ValueError('--restore requires a regular session file (not a symlink)')

    with ExitStack() as stack:
        # Pin the directory so a workspace rename cannot redirect the bind.
        scratch_fd = os.open(scratch, _DIR_FLAGS)
        stack.callback(os.close, scratch_fd)
        profile_fd = os.open(profile, _DIR_FLAGS)
        stack.callback(os.close, profile_fd)
        names = set(os.listdir(profile_fd))
        if names != {'config.yml'}:
            raise ValueError('model profile must contain only JSON-form config.yml with auth.broker settings')
        cfg_fd = os.open('config.yml', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=profile_fd)
        with os.fdopen(cfg_fd) as config_file:
            supplied = json.load(config_file)
        broker = supplied.get('auth', {}).get('broker', {})
        if not isinstance(broker.get('url'), str) or not isinstance(broker.get('token'), str) or not broker['token']:
            raise ValueError('native model auth broker URL and token are required')
        if not broker['url'].startswith('http://127.0.0.1:'):
            raise ValueError('model auth broker must use explicit host loopback')

        args = [str(bwrap), '--die-with-parent', '--new-session', '--unshare-all',
                '--unshare-user', '--disable-userns', '--share-net', '--cap-drop', 'ALL',
                '--ro-bind', str(_STORE), str(_STORE), '--proc', '/proc', '--dev', '/dev',
                '--bind', f'/proc/self/fd/{scratch_fd}', '/tmp',
                '--symlink', str(system_bin), '/bin', '--symlink', str(system_bin), '/usr/bin',
                '--bind', str(work), '/work', '--ro-bind', str(ipc), '/ipc',
                '--ro-bind', str(closure), '/work/closure',
                '--ro-bind', str(proofctl), '/runtime/proofctl',
                '--symlink', str(python), '/runtime/python3',
                '--perms', '0700', '--tmpfs', '/model-profile',
                '--clearenv', '--setenv', 'HOME', '/work/.home',
                '--setenv', 'XDG_CACHE_HOME', '/work/.cache',
                '--ro-bind', str(work / 'rules.json'), '/work/rules.json',
                '--ro-bind', str(work / 'assignment.txt'), '/work/assignment.txt',
                '--setenv', 'PATH', '/runtime:/bin', '--setenv', 'TMPDIR', '/tmp',
                '--setenv', 'PI_CODING_AGENT_DIR', '/model-profile',
                '--setenv', 'SSL_CERT_FILE', '/etc/ssl/certs/ca-certificates.crt',
                '--setenv', 'PROOF_SOCKET', '/ipc/owner.sock',
                '--setenv', 'PYTHONDONTWRITEBYTECODE', '1', '--chdir', '/work']
        for dest in ('/etc/resolv.conf', '/etc/ssl/certs/ca-certificates.crt'):
            source = Path(dest).resolve(strict=True)
            args += ['--ro-bind', str(source), dest]

        # One native broker owns OAuth refresh/account selection. Never fork
        # stale credential exports into independent worker profiles.
        config = {'auth': {'broker': broker}, 'modelRoles': {'default': model + ':' + thinking},
                  'tier': {'openai': service_tier, 'subagent': service_tier},
                  'task': {'maxRecursionDepth': 2, 'enableLsp': True},
                  'compaction': {'enabled': True}, 'contextPromotion': {'enabled': False},
                  'dev': {'autoqaConsent': 'denied'}}
        config_file = stack.enter_context(tempfile.TemporaryFile())
        config_file.write(json.dumps(config).encode())
        config_file.flush()
        config_file.seek(0)
        inherit = [config_file.fileno(), scratch_fd]
        args += ['--perms', '0600', '--file', str(config_file.fileno()), '/model-profile/config.yml']

        args += ['--', str(omp), '--print', '--mode', 'json', '--wait-async', '--no-extensions',
                 '--no-context-files', '--no-rules', '--no-skills', '--no-title',
                 '--session-dir', '/work/sessions', '--model', model, '--thinking', thinking,
                 '--service-tier', service_tier, '--append-system-prompt', '/work/assignment.txt']
        args += ['--config', '/model-profile/config.yml']
        if restore is not None:
            args += ['--resume', '/work/sessions/' + restore, _RESUME]
        else:
            args.append(_START)
        yield args, tuple(inherit)


def _require_parent(parent_pid):
    if parent_pid <= 1 or os.getppid() != parent_pid:
        raise RuntimeError('the expected owner is not the launcher parent')


def _arm_parent_death(parent_pid):
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes = (ctypes.c_int,) + (ctypes.c_ulong,) * 4
    # Check *after* arming: the owner can exit before this call returns.
    if prctl(1, signal.SIGKILL, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))
    _require_parent(parent_pid)


def _record(path, mounted):
    if not path.is_absolute():
        raise ValueError('--launch-record must be absolute')
    parent = path.parent.resolve(strict=True)
    if any((parent / path.name).is_relative_to(Path(source).resolve(strict=True))
           for source in mounted):
        raise ValueError('--launch-record must be outside all mounted task data')
    directory = os.open(parent, _DIR_FLAGS)
    temp = '.' + uuid.uuid4().hex
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError('--launch-record requires an owner-private directory')
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        proc = Path('/proc/self/stat').read_text()
        start = proc[proc.rindex(')') + 2:].split()[19]
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, 'w') as out:
                os.fchmod(out.fileno(), 0o600)
                json.dump({'pid': os.getpid(), 'process_identity': boot + ':' + start}, out)
                out.write('\n')
                out.flush()
                os.fsync(out.fileno())
            # Publish atomically without overwriting a previous launch identity.
            os.link(temp, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            os.unlink(temp, dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('bwrap', 'workspace', 'ipc', 'closure', 'profile', 'omp', 'python',
                 'model', 'thinking', 'service-tier'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--restore', metavar='SESSION_BASENAME')
    parser.add_argument('--launch-record', required=True, type=Path)
    parser.add_argument('--parent-pid', required=True, type=int)
    args = vars(parser.parse_args())
    launch_record = args.pop('launch_record')
    parent_pid = args.pop('parent_pid')
    try:
        _arm_parent_death(parent_pid)
        with command(**args) as (argv, fds):
            for fd in fds:
                os.set_inheritable(fd, True)
            _record(launch_record, (args['workspace'], args['ipc'], args['closure'], args['profile']))
            _require_parent(parent_pid)
            os.execv(argv[0], argv)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(2, f'{parser.prog}: {exc}\n')


if __name__ == '__main__':
    sys.exit(main())
