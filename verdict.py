"""Compare one upstream PR to the local checker record without changing either."""
import argparse
import json
from pathlib import Path
import re
import subprocess

REPO = 'open-goat/pequalnp-proofs'


def api(route):
    return json.loads(subprocess.check_output(['gh', 'api', f'repos/{REPO}/{route}']))


def verdict(number, record):
    pr = api(f'pulls/{number}')
    if (pr['user']['login'].lower() != 'sheganinans' or pr['base']['ref'] != 'main'
            or pr['base']['repo']['full_name'] != REPO or pr['changed_files'] != 1):
        raise ValueError('not a one-file PR by this handle to upstream main')
    files = api(f'pulls/{number}/files?per_page=2')
    if (len(files) != 1 or files[0]['status'] != 'added' or files[0]['filename'] != record['path']
            or files[0]['sha'] != record['git_blob']):
        raise ValueError('PR does not add exactly the locally checked blob; check the submitted revision')
    if pr['merged']:
        merge = pr['merge_commit_sha']
        if not re.fullmatch('[a-f0-9]{40}', merge) or api(f"contents/{record['path']}?ref={merge}")['sha'] != record['git_blob']:
            raise ValueError('verified blob absent at recorded merge')
        outcome = 'merged-' + record['mode']
    else:
        outcome = pr['state'] + '-unmerged'
    return {'gap': record['gap'], 'outcome': outcome, 'local_ready': record['ready_at'], 'opened': pr['created_at'],
            'closed': pr['closed_at'], 'merged': pr['merged_at'], 'pr': pr['html_url'], 'blob': record['git_blob']}


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('pr', type=int)
    p.add_argument('ready', type=Path, help='JSON from check.py for the actually submitted revision')
    args = p.parse_args()
    if args.pr < 1:
        p.error('expected a positive PR number')
    try:
        print(json.dumps(verdict(args.pr, json.loads(args.ready.read_bytes())), indent=2))
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as e:
        p.exit(1, f'verdict: {e}\n')
