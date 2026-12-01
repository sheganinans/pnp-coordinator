"""Read exact GitHub acceptance for a bounded slice of native publications."""

from datetime import datetime
import json
import re
import subprocess


REPO = 'open-goat/pequalnp-proofs'
SHA = re.compile(r'[0-9a-f]{40}')
GAP = re.compile(r'L-[a-z][a-z0-9-]*-[0-9]+')
LIMIT = 8


def get(path):
    return json.loads(subprocess.run(
        ['gh', 'api', '--hostname', 'github.com', '--method', 'GET', f'repos/{REPO}/{path}'],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=5,
    ).stdout)


def exact_sha(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def accepted_at(row, holder, read=get):
    """Return a merged timestamp in milliseconds, or None if no exact proof is observed.

    Input: (pr_number, gap, current_confirmed_head, current_confirmed_blob).
    A remote read error propagates; never interpret it as an unmerged proof.
    """
    number, gap, head, blob = row
    if (type(number) is not int or not 0 < number < 2**63 or not isinstance(gap, str)
            or not GAP.fullmatch(gap) or not exact_sha(head) or not exact_sha(blob)):
        return None
    pr = read(f'pulls/{number}')
    if (pr['number'] != number or pr['title'] != gap or pr['head']['sha'] != head
            or pr['user']['login'].casefold() != holder.casefold()
            or pr['base']['repo']['full_name'] != REPO or pr['base']['ref'] != 'main'
            or pr['changed_files'] != 1 or pr['merged'] is not True
            or not exact_sha(pr['merge_commit_sha'])):
        return None
    stamp = datetime.fromisoformat(pr['merged_at'].replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        return None
    merge = pr['merge_commit_sha']
    comparison = read(f'compare/{merge}...main?per_page=1')
    if comparison['status'] not in ('ahead', 'identical') or comparison['merge_base_commit']['sha'] != merge:
        return None
    path = f"lean/PEqualNP/Outside/{gap.replace('-', '_')}.lean"
    proof = read(f'contents/{path}?ref={merge}')
    if proof.get('path') != path or proof.get('type') != 'file' or proof.get('sha') != blob:
        return None
    return int(stamp.timestamp() * 1000)


def observe(rows, holder, read=get):
    """Return exact accepted timestamps keyed by PR, with explicit coverage limits."""
    counts = dict(eligible=len(rows), queried=0, accepted=0, unavailable=0)
    accepted = {}
    for row in rows[:LIMIT]:
        counts['queried'] += 1
        try:
            when = accepted_at(row, holder, read)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError, subprocess.SubprocessError):
            counts['unavailable'] += 1
            continue
        if when is not None:
            accepted[row[0]] = when
    counts['accepted'] = len(accepted)
    return accepted, counts
