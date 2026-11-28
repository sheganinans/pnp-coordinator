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

from brief import read_assignment
from proof_modes import candidate, module_of, value_number

ROOT = Path(__file__).resolve().parent
WORK = ROOT / '.workdir'
BASE = WORK / 'proofs'


def git(tree, *args):
    return subprocess.check_output(['git', '-C', tree, *args])


def _build_only(path, source, out, env, lock):
    """Build the pinned module without treating build success as acceptance."""
    relative = path.removeprefix('lean/').encode()
    errors = (b'error: ' + relative + b':', b'error: ./' + relative + b':',
              b'error: ' + os.fsencode(source) + b':')
    module = module_of(path)
    command = ['bash', ROOT / 'proof.sh', 'build', '+' + module]
    with tempfile.TemporaryFile(dir=out) as log:
        result = subprocess.run(command, env={**env, 'LAKE_ARTIFACT_CACHE': 'false'},
                                stdout=log, stderr=subprocess.STDOUT, pass_fds=(lock.fileno(),))
        log.seek(0)
        shutil.copyfileobj(log, sys.stderr.buffer)
        if result.returncode:
            log.seek(0)
            if result.returncode == 1 and any(line.startswith(errors) for line in log):
                sys.exit(f'REJECTED (does-not-compile): {module} did not build at its pinned source')
            sys.exit(f'check: pinned build failed before readiness (exit {result.returncode})')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', required=True, type=Path)
    parser.add_argument('--receipt', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--cut', type=int, choices=range(1, 1000), metavar='1..999')
    mode.add_argument('--value', type=value_number, metavar='0..9999')
    parser.add_argument('--build-only', action='store_true', help='one-file build preflight; no full kernel verdict')
    args = parser.parse_args()
    with (WORK / 'verifier.lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        verify(args, lock)


def verify(args, lock):
    tree = args.tree.resolve(strict=True)
    if not tree.is_relative_to(WORK) or tree == BASE or Path(os.fsdecode(git(tree, 'rev-parse', '--show-toplevel')).rstrip()) != tree:
        raise ValueError('use a separate proof worktree under .workdir, never the checker checkout')
    receipt = read_assignment(args.receipt)
    g = receipt['gap']
    path, statement, kind = candidate(receipt, cut=args.cut, value=getattr(args, 'value', None))
    if kind == 'reduce' and args.build_only:
        raise ValueError('reductions require the full checker')
    source = tree / path
    if source.resolve(strict=True) != source or not stat.S_ISREG(source.stat().st_mode) or source.stat().st_mode & 0o111 or not 0 < source.stat().st_size <= 512 * 1024:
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
        for name, command in zip(('gap', 'imports', 'closure'), commands, strict=True):
            result = subprocess.run(command, env=env, stdout=subprocess.PIPE, stderr=sys.stderr, pass_fds=(lock.fileno(),))
            sys.stderr.buffer.write(result.stdout)
            result.check_returncode()
            if result.stdout.splitlines()[-1:] != [f'GUARD OK: {name}'.encode()]:
                raise ValueError(f'accepted outside guard returned no {name} verdict')
        guarded_statement = (out / 'statement.txt').read_bytes()
        if guarded_statement != statement.encode() or (out / 'gap.kind').read_text() != kind + '\n':
            raise ValueError('accepted outside guard resolved a different statement or checker mode')
        if args.build_only:
            _build_only(path, source, out, env, lock)
        else:
            subprocess.run(['bash', ROOT / 'proof.sh', 'check', source, out / 'statement.txt', kind],
                           env=env, stdout=sys.stderr, pass_fds=(lock.fileno(),), check=True)
    if (source.read_bytes() != data or git(tree, 'rev-parse', 'HEAD').decode().strip() != rev
            or git(BASE, 'rev-parse', 'HEAD').decode().strip() != verifier
            or git(BASE, 'status', '--porcelain', '--untracked-files=all') or changed() != {path.encode()}):
        raise ValueError('source, run pin or verifier checkout changed during verification')
    ready = {'ready_at': dt.datetime.now(dt.UTC).isoformat(), 'base': rev, 'gap': g['id'], 'mode': kind,
             'verifier': verifier, 'path': path, 'git_blob': hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest(),
             'statement_sha256': hashlib.sha256(guarded_statement).hexdigest()}
    ready['validation'] = 'pinned-build' if args.build_only else 'full-kernel'
    print(json.dumps(ready))


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(e.returncode or 1)
    except (OSError, KeyError, TypeError, ValueError) as e:
        sys.exit(f'check: {e}')
