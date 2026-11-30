"""Check the exact assignment against accepted upstream Git; never mutate it."""
import argparse
import json
from pathlib import Path
import re
import subprocess

from brief import digest, receipt_fields
from check import BASE, ROOT, git
import value_grant

SHA = re.compile(r'[0-9a-f]{40}')

def preflight(args):
    filename = getattr(args, 'value_filename', None)
    cut_receipt_sha256 = None
    if args.cut is not None:
        if filename is not None:
            raise ValueError('reductions do not take a value candidate')
        import cut_grant

        raw = args.receipt.read_bytes()
        gap = cut_grant.bind(raw)
        path, mode, value = cut_grant.path(gap, args.cut), 'reduce', False
        cut_receipt_sha256 = digest(raw)
    else:
        gap, _ = receipt_fields(args.receipt, value_filename=filename, confirm_refute=True)
        mode = gap.get('kind', 'check')
        value = mode == 'value' or filename is not None
        if mode == 'value' and args.ready is not None:
            raise ValueError('value readiness requires its canonical candidate basename')
        path = gap['file_form'] if mode == 'value' else gap['file']
    ref = args.ref
    if not SHA.fullmatch(ref) or subprocess.run(
        ['git', '-C', BASE, 'merge-base', '--is-ancestor', ref, 'refs/remotes/upstream/main'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode != 0:
        raise ValueError('expected an exact commit on fetched upstream/main')
    settled = (value_grant.accepted_path(gap, BASE, ref) if value else
               path if git(BASE, 'ls-tree', '-z', ref, '--', path) else None)
    if mode == 'value' and settled is not None:
        path = settled
    present = settled is not None
    report = {'gap': gap['id'], 'path': path, 'upstream': ref, 'present': present}
    if settled is not None and settled != path:
        report['settled_path'] = settled
    if present:
        return report
    if args.ready:
        record = json.loads(args.ready.read_bytes())
        if (record['gap'], record['path'], record['mode'], record['statement_sha256']) != (
            gap['id'], path, mode, digest(gap['statement'].encode())
        ) or not SHA.fullmatch(record['git_blob']) or (
            cut_receipt_sha256 is not None and record.get('cut_receipt_sha256') != cut_receipt_sha256
        ):
            raise ValueError('readiness record is not for this exact assignment and mode')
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
    parser.add_argument('--cut', type=int, choices=range(1, 1000), metavar='1..999')
    parser.add_argument('--value-filename', help='canonical basename selected for a value receipt')
    args = parser.parse_args()
    try:
        print(json.dumps(preflight(args), indent=2))
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'race: {exc}\n')


if __name__ == '__main__':
    main()
