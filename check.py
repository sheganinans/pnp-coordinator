"""Check one isolated candidate against a private receipt. On success emit a readiness record."""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

from brief import receipt_fields

ROOT = Path(__file__).resolve().parent
WORK = ROOT / '.workdir'
BASE = WORK / 'proofs'


def git(tree, *args):
    return subprocess.check_output(['git', '-C', tree, *args])


def _build_only(gap, source, out, env, lock):
    """Build the pinned module without treating build success as acceptance."""
    relative = gap['file'].removeprefix('lean/').encode()
    errors = (b'error: ' + relative + b':', b'error: ./' + relative + b':',
              b'error: ' + os.fsencode(source) + b':')
    command = ['bash', ROOT / 'proof.sh', 'build', '+' + gap['module']]
    with tempfile.TemporaryFile(dir=out) as log:
        result = subprocess.run(command, env={**env, 'LAKE_ARTIFACT_CACHE': 'false'},
                                stdout=log, stderr=subprocess.STDOUT, pass_fds=(lock.fileno(),))
        log.seek(0)
        shutil.copyfileobj(log, sys.stderr.buffer)
        if result.returncode:
            log.seek(0)
            if result.returncode == 1 and any(line.startswith(errors) for line in log):
                sys.exit(f"REJECTED (does-not-compile): {gap['module']} did not build at its pinned source")
            sys.exit(f'check: pinned build failed before readiness (exit {result.returncode})')


def _kernel_replay(tree, gap, out):
    """Replay with the operator's read-only executable and immutable statement."""
    statement = WORK / '.lifecycle-statement'
    checker = WORK / '.lifecycle-checklemma'
    if statement.read_bytes() != gap['statement'].encode():
        raise ValueError('mounted kernel statement does not match the receipt')
    with checker.open('rb') as exe:
        if exe.read(7) != b'\x7fELF\x02\x01\x01':
            raise ValueError('mounted kernel checker is not a native executable')
    elan = WORK / 'runtime/elan'
    env = {**os.environ, 'ELAN_HOME': str(elan), 'LAKE_ARTIFACT_CACHE': 'false'}
    with tempfile.TemporaryFile(dir=out) as log:
        result = subprocess.run([elan / 'bin/lake', 'env', checker, gap['module'],
                                 statement, gap['kind']], cwd=tree / 'lean', env=env, stdout=log)
        size = log.seek(0, os.SEEK_END)
        log.seek(max(0, size - 128 * 1024))
        diagnostic = log.read()
    sys.stderr.buffer.write(diagnostic)
    sys.stderr.flush()
    lines = diagnostic.splitlines()
    if result.returncode == 1 and lines and lines[-1].startswith(b'REJECTED ('):
        sys.exit(1)
    module = gap['module'].encode()
    acceptance = f"ACCEPTED ({gap['kind']}): {gap['module']}; axioms ".encode()
    if (result.returncode != 0 or not lines or not lines[-1].startswith(acceptance)
            or not any(module in line.split()[1:] for line in lines if line.startswith(b'MODULES '))
            or not any(b'PEqualNP.Defs' in line.split()[1:] for line in lines if line.startswith(b'DEFS '))):
        raise ValueError(f'pinned kernel checker ended without an exact verdict (exit {result.returncode})')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', required=True, type=Path)
    parser.add_argument('--receipt', required=True, type=Path)
    parser.add_argument('--cut', type=int, choices=range(1, 1000), metavar='1..999')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--build-only', action='store_true', help='ordinary PR preflight; no full kernel verdict')
    mode.add_argument('--kernel-replay', action='store_true', help='replay a fresh guarded build in the publisher sandbox')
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
    kernel = getattr(args, 'kernel_replay', False)
    if kernel and (args.cut is not None or kind not in ('check', 'refute')):
        raise ValueError('kernel race replay is only for check or refute')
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
        elif kernel:
            _kernel_replay(tree, g, out)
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
    elif kernel:
        ready['validation'] = 'pinned-kernel'
    print(json.dumps(ready))


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(e.returncode or 1)
    except (OSError, KeyError, TypeError, ValueError) as e:
        sys.exit(f'check: {e}')
