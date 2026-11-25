"""Check one isolated candidate against a private receipt. On success emit a readiness record."""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', required=True, type=Path)
    parser.add_argument('--receipt', required=True, type=Path)
    parser.add_argument('--cut', type=int, choices=range(1, 1000), metavar='1..999')
    args = parser.parse_args()
    tree = args.tree.resolve(strict=True)
    if not tree.is_relative_to(WORK) or tree == BASE or Path(os.fsdecode(git(tree, 'rev-parse', '--show-toplevel')).rstrip()) != tree:
        raise ValueError('use a separate proof worktree under .workdir, never the checker checkout')
    g, _ = receipt_fields(args.receipt)
    path, kind = g['file'], g.get('kind', 'check')
    if args.cut is not None:
        if kind != 'check' or g.get('reductions') is not True:
            raise ValueError('receipt does not authorize a reduction')
        path = path.replace('/L_', '/R_').removesuffix('.lean') + f'_{args.cut}.lean'
        kind = 'reduce'
    source = tree / path
    if source.resolve(strict=True) != source or not stat.S_ISREG(source.stat().st_mode) or source.stat().st_mode & 0o111 or source.stat().st_size > 512 * 1024:
        raise ValueError('expected a non-executable regular proof file of at most 512 KiB')
    rev = git(BASE, 'rev-parse', 'HEAD').decode().strip()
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
        commands = [guard + ['gap', out / 'gap.json', g['id'], path, out, kind],
                    guard + ['imports', source, out / 'imports.json', path, kind],
                    guard + ['closure', BASE, out / 'imports.json', path, out, kind],
                    ['bash', ROOT / 'proof.sh', 'check', source, out / 'statement.txt', kind]]
        for command in commands:
            subprocess.run(command, env={**os.environ, 'PNP_TREE': str(tree)}, stdout=sys.stderr, check=True)
    if source.read_bytes() != data or git(BASE, 'rev-parse', 'HEAD').decode().strip() != rev or changed() != {path.encode()}:
        raise ValueError('source or base changed during verification')
    print(json.dumps({'ready_at': dt.datetime.now(dt.UTC).isoformat(), 'base': rev, 'gap': g['id'], 'mode': kind,
                      'path': path, 'git_blob': hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest(),
                      'statement_sha256': hashlib.sha256(g['statement'].encode()).hexdigest()}))


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(e.returncode or 1)
    except (OSError, KeyError, TypeError, ValueError) as e:
        sys.exit(f'check: {e}')
