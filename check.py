"""Check one isolated candidate against a private receipt. On success emit a readiness record."""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile

from brief import receipt_fields

ROOT = Path(__file__).resolve().parent
WORK = ROOT / '.workdir'
BASE = WORK / 'proofs'

# First-run budget from upstream authoritative.yml. Reruns/reductions are not
# part of this build-only path. The outer cap also bounds the sandbox preamble.
BUILD_TIMEOUT_BASE = 1200
BUILD_TIMEOUT_PER_OUTSIDE = 240
BUILD_TIMEOUT_CAP = 2700


def _build_budget(out):
    with (out / 'outside-imports.txt').open('rb') as modules:
        return min(BUILD_TIMEOUT_BASE + BUILD_TIMEOUT_PER_OUTSIDE * sum(line != b'\n' for line in modules),
                   BUILD_TIMEOUT_CAP)


def git(tree, *args):
    return subprocess.check_output(['git', '-C', tree, *args])


def _build_only(gap, source, out, env, lock):
    """Build the pinned module without treating build success as acceptance."""
    relative = gap['file'].removeprefix('lean/').encode()
    errors = (b'error: ' + relative + b':', b'error: ./' + relative + b':',
              b'error: ' + os.fsencode(source) + b':')
    command = ['bash', ROOT / 'proof.sh', 'build', '+' + gap['module']]
    deadline = _build_budget(out)
    with tempfile.TemporaryFile(dir=out) as log:
        with subprocess.Popen(command, env={**env, 'LAKE_ARTIFACT_CACHE': 'false'},
                              stdout=log, stderr=subprocess.STDOUT, pass_fds=(lock.fileno(),),
                              start_new_session=True) as proc:
            try:
                code = proc.wait(timeout=deadline)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                code = None
        log.seek(0)
        shutil.copyfileobj(log, sys.stderr.buffer)
        if code is None:
            print(f'pinned build timed out after {deadline}s', file=sys.stderr)
            print(json.dumps({'build_timeout_s': deadline}))
            sys.exit(124)
        if code:
            log.seek(0)
            if code == 1 and any(line.startswith(errors) for line in log):
                sys.exit(f"REJECTED (does-not-compile): {gap['module']} did not build at its pinned source")
            sys.exit(f'check: pinned build failed before readiness (exit {code})')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', required=True, type=Path)
    parser.add_argument('--receipt', required=True, type=Path)
    parser.add_argument('--cut', type=int, choices=range(1, 1000), metavar='1..999')
    parser.add_argument('--build-only', action='store_true', help='ordinary PR preflight; no full kernel verdict')
    args = parser.parse_args()
    with (WORK / 'verifier.lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        verify(args, lock)


def verify(args, lock):
    tree = args.tree.resolve(strict=True)
    if not tree.is_relative_to(WORK) or tree == BASE or Path(os.fsdecode(git(tree, 'rev-parse', '--show-toplevel')).rstrip()) != tree:
        raise ValueError('use a separate proof worktree under .workdir, never the checker checkout')
    g, _ = receipt_fields(args.receipt)
    path, kind = g['file'], g.get('kind', 'check')
    if args.cut is not None:
        if args.build_only:
            raise ValueError('reductions require the full checker')
        if kind != 'check' or g.get('reductions') is not True:
            raise ValueError('receipt does not authorize a reduction')
        path = path.replace('/L_', '/R_').removesuffix('.lean') + f'_{args.cut}.lean'
        kind = 'reduce'
    source = tree / path
    if source.resolve(strict=True) != source or not stat.S_ISREG(source.stat().st_mode) or source.stat().st_mode & 0o111 or source.stat().st_size > 512 * 1024:
        raise ValueError('expected a non-executable regular proof file of at most 512 KiB')
    rev = git(tree, 'rev-parse', 'HEAD').decode().strip()
    verifier = git(BASE, 'rev-parse', 'HEAD').decode().strip()
    if git(BASE, 'status', '--porcelain', '--untracked-files=all'):
        raise ValueError('trusted checker checkout is not clean')
    subprocess.run(['bash', ROOT / 'proof.sh', 'compatible', rev, verifier], check=True)
    if subprocess.run(['git', '-C', BASE, 'cat-file', '-e', f'{rev}:{path}'], stderr=subprocess.DEVNULL).returncode == 0:
        raise ValueError('the assigned path already exists on the pinned base')
    def changed():
        return set(filter(None, (git(tree, 'diff', '--name-only', '-z', rev, '--') + git(tree, 'ls-files', '--others', '--exclude-standard', '-z')).split(b'\0')))
    if changed() != {path.encode()}:
        raise ValueError('candidate must be the only source change relative to the trusted checkout')
    data = source.read_bytes()
    guard = ['node', BASE / '.github/scripts/outside-guard.mjs']
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        out = Path(tmp)
        (out / 'gap.json').write_text(json.dumps({'gaps': [g]}))
        env = {**os.environ, 'PNP_TREE': str(tree)}
        commands = [guard + ['gap', out / 'gap.json', g['id'], path, out, kind],
                    guard + ['imports', source, out / 'imports.json', path, kind],
                    guard + ['closure', tree, out / 'imports.json', path, out, kind]]
        for command in commands:
            subprocess.run(command, env=env, stdout=sys.stderr, pass_fds=(lock.fileno(),), check=True)
        if args.build_only:
            _build_only(g, source, out, env, lock)
        else:
            subprocess.run(['bash', ROOT / 'proof.sh', 'check', source, out / 'statement.txt', kind],
                           env=env, stdout=sys.stderr, pass_fds=(lock.fileno(),), check=True)
    if (source.read_bytes() != data or git(tree, 'rev-parse', 'HEAD').decode().strip() != rev
            or git(BASE, 'rev-parse', 'HEAD').decode().strip() != verifier
            or git(BASE, 'status', '--porcelain', '--untracked-files=all') or changed() != {path.encode()}):
        raise ValueError('source, run pin or verifier checkout changed during verification')
    ready = {'ready_at': dt.datetime.now(dt.UTC).isoformat(), 'base': rev, 'gap': g['id'], 'mode': kind,
             'verifier': verifier, 'path': path, 'git_blob': hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest(),
             'statement_sha256': hashlib.sha256(g['statement'].encode()).hexdigest()}
    if args.build_only:
        ready['validation'] = 'pinned-build'
    print(json.dumps(ready))


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(e.returncode or 1)
    except (OSError, KeyError, TypeError, ValueError) as e:
        sys.exit(f'check: {e}')
