"""Read accepted upstream and bounded public PR evidence; never change desk or GitHub state."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time

from brief import digest, receipt_fields
from check import BASE, ROOT, git
from verdict import REPO

SHA = re.compile(r'[0-9a-f]{40}')
LIMIT = 6
BUDGET = 8


def comment_hint(comments, head, number):
    if not SHA.fullmatch(head):
        return None
    pr_url = f'https://github.com/{REPO}/pull/{number}'
    for comment in reversed(comments):
        if (comment.get('author', {}).get('login') != 'pequalnp-intake'
                or comment.get('includesCreatedEdit') or comment.get('isMinimized')):
            continue
        body = comment.get('body', '')
        prefix = re.match(r'Checked on the base repository at commit `([a-f0-9]{10,40})`\.', body)
        result = re.search(r'(?m)^\*\*(ACCEPTED|REJECTED|CHECKER FAULT)(?: \([^\n]*\))?\*\*$', body)
        url = comment.get('url', '')
        if prefix and result and re.fullmatch(re.escape(pr_url) + r'#issuecomment-[0-9]+', url):
            relation = ('other-head' if not head.startswith(prefix[1]) else
                        'exact-head' if head == prefix[1] else 'head-prefix-only')
            return {'reported_result': result[1], 'head_relation': relation, 'comment': url}
    return None


def public_evidence(gap, path, report):
    deadline = time.monotonic() + BUDGET

    def gh(*args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return json.loads(subprocess.check_output(['gh', *args], timeout=remaining,
                          stderr=subprocess.DEVNULL, env={**os.environ, 'GH_PROMPT_DISABLED': '1'}))

    matches = report['matching_prs']
    report['public_search'] = 'unavailable'
    try:
        rows = gh('search', 'prs', f'{gap} in:title', '--repo', REPO, '--limit', str(LIMIT),
                  '--sort', 'updated', '--order', 'desc', '--json', 'number')
        for row in rows:
            number = row['number']
            url = f'https://github.com/{REPO}/pull/{number}'
            pr = gh('pr', 'view', url, '--json', 'baseRefName,changedFiles,files,headRefOid,state,comments')
            files = pr['files']
            if (pr['baseRefName'] != 'main' or pr['changedFiles'] != 1 or len(files) != 1
                    or files[0]['path'] != path or files[0]['changeType'] != 'ADDED'):
                continue
            head = pr['headRefOid']
            if SHA.fullmatch(head) and pr['state'] in ('OPEN', 'CLOSED', 'MERGED'):
                matches.append({'pr': url, 'head': head, 'state': pr['state'],
                                'bot_comment': comment_hint(pr['comments'], head, number)})
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        report['public_search'] = 'partial' if matches else 'unavailable'
    else:
        report['public_search'] = 'bounded' if len(rows) == LIMIT else 'searched'


def preflight(args):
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
    present = bool(git(BASE, 'ls-tree', '-z', ref, '--', path))
    report = {'gap': gap['id'], 'path': path, 'upstream': ref, 'present': present,
              'public_search': 'skipped', 'matching_prs': []}
    if present:
        return report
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
    # Ordinary publication depends on accepted Git and the checked file,
    # not on the health, order or contents of competing PRs.
    if not args.ready or args.cut is not None:
        public_evidence(gap['id'], path, report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        f'Looks at at most {LIMIT} title-indexed PRs for {BUDGET}s total. A report is not a decision: '
        'search can miss PRs and a bot comment is advisory. Exit nonzero on local input or compatibility errors.'))
    parser.add_argument('--receipt', required=True, type=Path)
    parser.add_argument('--ref', required=True, help='exact fetched upstream SHA from proof.sh fetch')
    parser.add_argument('--ready', type=Path,
                        help='check upstream compatibility; skip advisory PR search for ordinary proofs')
    parser.add_argument('--cut', type=int, choices=range(1, 1000), metavar='1..999')
    args = parser.parse_args()
    try:
        print(json.dumps(preflight(args), indent=2))
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'race: {exc}\n')


if __name__ == '__main__':
    main()
