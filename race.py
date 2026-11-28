"""Check the exact assignment against accepted upstream Git; never mutate it."""
import argparse
import json
from pathlib import Path
import re
import subprocess

from brief import digest, read_assignment
from check import BASE, ROOT, git
from proof_modes import OUTSIDE, candidate, value_number, value_paths

SHA = re.compile(r'[0-9a-f]{40}')

def path_status(gap, tree, ref, path, *, cut=False, read=git):
    """Return (settled path, cut collision); a numbered cut never settles its parent."""
    if gap.get('kind') == 'value':
        names = read(tree, 'ls-tree', '-rz', '--full-tree', '--name-only', ref, '--', OUTSIDE)
        return next(value_paths(gap, names), None), False
    if read(tree, 'ls-tree', '-z', ref, '--', gap['file']):
        return gap['file'], False
    return None, cut and bool(read(tree, 'ls-tree', '-z', ref, '--', path))


def preflight(args):
    """Check an explicit candidate, or the whole value step during grant preparation."""
    receipt = read_assignment(args.receipt)
    gap = receipt['gap']
    value = getattr(args, 'value', None)
    if gap.get('kind') == 'value' and args.cut is None and value is None and not args.ready:
        path, statement, mode = gap['file_form'], None, 'check'
    else:
        path, statement, mode = candidate(receipt, cut=args.cut, value=value)
    ref = args.ref
    if not SHA.fullmatch(ref) or subprocess.run(
        ['git', '-C', BASE, 'merge-base', '--is-ancestor', ref, 'refs/remotes/upstream/main'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode != 0:
        raise ValueError('expected an exact commit on fetched upstream/main')
    settled, collision = path_status(gap, BASE, ref, path, cut=mode == 'reduce')
    report = {'gap': gap['id'], 'path': path, 'upstream': ref, 'present': settled is not None}
    if mode == 'reduce':
        report['cut_collision'] = collision
    if settled or collision:
        if settled and settled != path:
            report['settled_path'] = settled
        return report
    if args.ready:
        record = json.loads(args.ready.read_bytes())
        if (record['gap'], record['path'], record['mode'], record['statement_sha256']) != (
            gap['id'], path, mode, digest(statement.encode())
        ) or not SHA.fullmatch(record['git_blob']):
            raise ValueError('readiness record is not for this exact assignment and mode')
        if mode == 'reduce' and record.get('validation', 'full-kernel') != 'full-kernel':
            raise ValueError('reductions require readiness from the full checker')
        subprocess.run(['bash', ROOT / 'proof.sh', 'compatible', record['base'], ref], check=True)
        if git(BASE, 'diff', '--name-only', '-z', '--no-renames', '--diff-filter=DMT', record['base'], ref,
               '--', 'lean/PEqualNP/Outside'):
            raise ValueError('existing outside dependencies may have changed; recheck on current upstream')
        report['checked_base'] = record['base']
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt', required=True, type=Path)
    parser.add_argument('--ref', required=True, help='exact fetched upstream SHA from proof.sh fetch')
    parser.add_argument('--ready', type=Path, help='check the exact readiness record against accepted Git')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--cut', type=int, choices=range(1, 1000), metavar='1..999')
    mode.add_argument('--value', type=value_number, metavar='0..9999')
    args = parser.parse_args()
    try:
        print(json.dumps(preflight(args), indent=2))
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'race: {exc}\n')


if __name__ == '__main__':
    main()
