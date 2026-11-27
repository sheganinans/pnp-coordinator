#!/usr/bin/env python3
"""Read completed proof assignments and predecessor evidence without desk authority."""
import argparse
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import re
import socket
import sqlite3
import sys
from time import monotonic


ROOT = Path('/home/ace/src/pnp')
SOCKET = '/var/lib/pnp-coordination/history.sock'
GAP = re.compile(r'L-[a-z0-9]+(?:-[a-z0-9]+)+')
PIN = re.compile(r'[0-9a-f]{40}')
OUTCOMES = frozenset(('does_not_elaborate', 'exhausted', 'gone', 'inactive', 'missing_lemma',
                      'operator_dropped', 'other', 'out_of_time', 'statement_seems_false', 'submitted'))
VERDICTS = frozenset(('merged-check', 'merged-refute', 'open-unmerged', 'closed-unmerged'))
GRANT_TIMES = """
    SELECT COALESCE(json_extract(CASE WHEN json_valid(body) THEN body END, '$.lease.id'),
                    json_extract(CASE WHEN json_valid(evidence) THEN evidence END, '$.body.lease.id')) AS grant_identity,
           MIN(COALESCE(received, json_extract(CASE WHEN json_valid(evidence) THEN evidence END,
                                             '$.observed_at')))
    FROM request WHERE action='next' AND outcome GLOB 'grant *' GROUP BY grant_identity
"""
RELEASE_TIMES = """
    SELECT lease, MIN(received) FROM request
    WHERE action='release' AND outcome IN ('released', 'gone') GROUP BY lease
"""
QUERY = """
    SELECT l.id AS lease, l.gap, l.receipt, l.closed, j.run, j.base, j.pr, j.ready,
           d.at AS dispatched_at, j.submitted_at AS candidate_at,
           t.check_started_at, t.check_finished_at, t.pr_confirmed_at
    FROM lease l
    LEFT JOIN dispatched d ON d.lease=l.id
    LEFT JOIN lead_job j ON j.lease=l.id
    LEFT JOIN lead_timing t ON t.lease=j.lease AND t.revision=j.revision
    WHERE l.closed IS NOT NULL AND (? IS NULL OR l.gap=?)
    ORDER BY l.rowid
"""
TIMES = ('dispatched_at', 'candidate_at', 'check_started_at', 'check_finished_at', 'pr_confirmed_at')


def valid_gap(value):
    return isinstance(value, str) and len(value) <= 160 and GAP.fullmatch(value) is not None


def object_json(payload):
    try:
        value = json.loads(payload)
    except (TypeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def read_object(path):
    if path.is_symlink() or not path.is_file():
        return {}
    with path.open('rb') as stream:
        data = stream.read(262145)
    return object_json(data) if len(data) <= 262144 else {}


def number(value):
    return value if type(value) in (int, float) and 0 <= value < math.inf else None


def pin(value):
    return value if isinstance(value, str) and PIN.fullmatch(value) and value != '0' * 40 else None


def outcome(value):
    return value if isinstance(value, str) and value in OUTCOMES else None


def target(receipt, project):
    posted, lease = receipt.get('gap'), receipt.get('lease')
    if not isinstance(posted, dict) or not isinstance(lease, dict):
        return None
    secret = lease.get('id')
    if not isinstance(secret, str) or not secret:
        return None
    result = project(posted, secret=secret)
    if result is None or secret in json.dumps(result, ensure_ascii=False):
        return None
    terms = lease.get('terms')
    points = terms.get('points') if isinstance(terms, dict) else None
    return {**result, 'points': points if type(points) is int and points > 0 else None,
            'statement_sha256': hashlib.sha256(result['statement'].encode()).hexdigest(),
            'requires_shard': bool(posted.get('shard_spec') or receipt.get('shard') is not None)}


def run_results(work, row):
    pr = row['pr'] if type(row['pr']) is int and row['pr'] > 0 else None
    base = pin(row['base'])
    ready = object_json(row['ready'])
    blob = pin(ready.get('git_blob')) if ready.get('gap') == row['gap'] else None
    result = {'proof_pin': base, 'checked_blob': blob, 'pr': pr, 'upstream_verdict': None,
              'prepare_seconds': None}
    if not row['run']:
        return result
    run = Path(row['run'])
    if (run.parent != work / 'runs' or run.is_symlink()
            or re.fullmatch(re.escape(row['gap']) + r'-[0-9]+-[a-z0-9_]{4,16}', run.name) is None):
        return result
    preparation = read_object(run / 'prepare-timings.json')
    result['prepare_seconds'] = number(preparation.get('total'))
    if blob is not None and pr is not None:
        for name in ('verdict.json', 'pr-verdict.json'):
            data = read_object(run / name)
            value = data.get('outcome')
            if (isinstance(value, str) and value in VERDICTS and data.get('gap') == row['gap']
                    and data.get('blob') == blob
                    and data.get('pr') == f'https://github.com/open-goat/pequalnp-proofs/pull/{pr}'):
                result['upstream_verdict'] = value
                break
    return result


def completed(work, gap, project):
    with closing(sqlite3.connect((work / 'desk/state.sqlite3').as_uri() + '?mode=ro', uri=True, timeout=0.05)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA temp_store=MEMORY')
        # Read under a short shared lock; never hold it while streaming to Lead.
        deadline = monotonic() + 0.75
        db.set_progress_handler(lambda: monotonic() >= deadline, 1000)
        db.execute('BEGIN')
        grants = dict(db.execute(GRANT_TIMES))
        releases = dict(db.execute(RELEASE_TIMES))
        rows = db.execute(QUERY, (gap, gap)).fetchall()
    for row in rows:
        if not valid_gap(row['gap']):
            continue
        posted = target(object_json(row['receipt']), project)
        times = {key: number(row[key]) for key in TIMES}
        start, end = number(grants.get(row['lease'])), number(releases.get(row['lease']))
        times.update(granted_at=start, release_observed_at=end)
        yield {'gap': row['gap'], 'grant': posted if posted and posted['id'] == row['gap'] else None,
               'disposition': outcome(row['closed']), 'timeline_epoch_s': times,
               'observed_holding_seconds': end - start if start is not None and end is not None and end >= start else None,
               **run_results(work, row)}


def predecessors(work, gap, project):
    # Legacy files lack exact attempt joins. Do not turn a gap-level release into a run outcome.
    for archive in sorted((work / 'retirement/checkouts').glob('pequalnp*')):
        if archive.name not in ('pequalnp', 'pequalnp2', 'pequalnp3', 'pequalnp4', 'pequalnp5'):
            continue
        seen = set()
        for directory in (archive / 'files/.workdir', archive / 'files/.pnp'):
            for path in sorted(directory.glob('*.json')):
                item = read_object(path)
                posted = target(item, project)
                released = item.get('released')
                if posted:
                    record = {'gap': posted['id'], 'grant': posted}
                elif valid_gap(released) and (reason := outcome(item.get('reason'))):
                    record = {'gap': released, 'archived_release': reason}
                else:
                    continue
                if gap is not None and record['gap'] != gap:
                    continue
                signature = json.dumps(record, sort_keys=True)
                if signature not in seen:
                    seen.add(signature)
                    yield {'archive': archive.name, **record}


def serve():
    request = sys.stdin.buffer.readline(192)
    words = request.strip().split()
    if (not request.endswith(b'\n') or not 1 <= len(words) <= 2 or words[0] not in (b'runs', b'legacy')
            or (len(words) == 2 and (not words[1].isascii() or not valid_gap(words[1].decode())))):
        print('{"error":"expected runs or legacy and an optional canonical gap"}')
        return
    sys.path.insert(0, str(ROOT))
    from frontier_grants import project_target

    gap = words[1].decode() if len(words) == 2 else None
    source = completed if words[0] == b'runs' else predecessors
    try:
        for record in source(ROOT / '.workdir', gap, project_target):
            print(json.dumps(record, ensure_ascii=False, separators=(',', ':')), flush=True)
        print('{"complete":true}', flush=True)
    except (OSError, sqlite3.Error):
        print('{"error":"history unavailable"}', flush=True)
        raise


def main():
    if sys.argv[1:] == ['serve']:
        serve()
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('view', choices=('runs', 'legacy'))
    parser.add_argument('gap', nargs='?')
    args = parser.parse_args()
    if args.gap is not None and not valid_gap(args.gap):
        parser.error('expected a canonical gap')
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(20)
            conn.connect(SOCKET)
            conn.sendall(' '.join(filter(None, (args.view, args.gap))).encode() + b'\n')
            with conn.makefile('rb') as reply:
                for line in reply:
                    if line == b'{"complete":true}\n':
                        return 0
                    if line.startswith(b'{"error":'):
                        sys.stderr.buffer.write(line)
                        return 1
                    sys.stdout.buffer.write(line)
    except OSError as error:
        print(f'proof history: {error}', file=sys.stderr)
        return 1
    print('proof history: incomplete response', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
