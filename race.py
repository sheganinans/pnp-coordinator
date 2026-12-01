"""Check the exact assignment against accepted upstream Git; never mutate it."""
import argparse
import json
from pathlib import Path
import re
import subprocess

from _upstream_controls import _git
from brief import digest, receipt_fields
from check import BASE, ROOT, git

SHA = re.compile(r'[0-9a-f]{40}')
PROJECT_IMPORT = re.compile(r'PEqualNP(?:\.[A-Za-z][A-Za-z0-9_]*)*')


def _listed_imports_at(base, ref, path, imports):
    paths = {('lean/' + name.replace('.', '/') + '.lean').encode('ascii'): name
             for name in imports if PROJECT_IMPORT.fullmatch(name)}
    if not paths:
        return bool(git(base, 'ls-tree', '-z', ref, '--', path)), {}
    raw = _git(base, 'ls-tree', '-t', '-z', '--full-tree', ref, '--', path, *paths)
    modes = {}
    for entry in raw.split(b'\0')[:-1]:
        meta, filename = entry.split(b'\t', 1)
        modes[filename], _, _ = meta.split()
    findings = {}
    for filename, name in paths.items():
        # A base-tree symlink in a parent can affect the checker's lstat.
        # Do not infer a missing leaf unless Git actually traversed its parent.
        if modes.get(filename.rsplit(b'/', 1)[0]) != b'040000':
            continue
        mode = modes.get(filename)
        if mode not in (b'100644', b'100755'):
            findings[name] = 'missing' if mode is None else 'not-plain'
    return path.encode('ascii') in modes, findings


def preflight(args, *, listed_imports=False):
    gap, _ = receipt_fields(args.receipt)
    path, mode = gap['file'], gap.get('kind', 'check')
    if args.cut is not None:
        if mode != 'check' or gap.get('reductions') is not True:
            raise ValueError('receipt does not authorize a reduction')
        path = path.replace('/L_', '/R_').removesuffix('.lean') + f'_{args.cut}.lean'
        mode = 'reduce'
    ref = args.ref
    if not SHA.fullmatch(ref) or subprocess.run(
        ['git', '-C', BASE, 'merge-base', '--is-ancestor', ref, 'refs/remotes/upstream/main'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode != 0:
        raise ValueError('expected an exact commit on fetched upstream/main')
    imports = gap['imports'] if listed_imports and mode == 'check' and 'search_assignment' not in gap else ()
    present, blockers = _listed_imports_at(BASE, ref, path, imports)
    report = {'gap': gap['id'], 'path': path, 'upstream': ref, 'present': present}
    if present:
        return report
    if blockers:
        report['blocked_imports'] = blockers
    if args.ready:
        record = json.loads(args.ready.read_bytes())
        if (record['gap'], record['path'], record['mode'], record['statement_sha256']) != (
            gap['id'], path, mode, digest(gap['statement'].encode())
        ) or not SHA.fullmatch(record['git_blob']):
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
    parser.add_argument('--listed-imports', action='store_true', help='report direct canonical imports absent from the pin')
    args = parser.parse_args()
    try:
        print(json.dumps(preflight(args, listed_imports=args.listed_imports), indent=2))
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'race: {exc}\n')


if __name__ == '__main__':
    main()
