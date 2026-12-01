#!/usr/bin/env python3
"""Group reviewed failure observations without changing grant routing or release."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys


FIELDS = {'take_attempt', 'matcher_sha256', 'family', 'category', 'reason'}
CATEGORIES = {
    'unsupported-shape', 'missing-data', 'safety-refusal', 'local-check-failure',
    'upstream-verdict',
}
LABEL = re.compile(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*')
SHA256 = re.compile(r'[0-9a-f]{64}')
MAX_BYTES = 1_048_576


def label(value):
    return isinstance(value, str) and len(value) <= 64 and LABEL.fullmatch(value)


def review(desk_state, observations):
    records = []
    if observations is not None:
        with observations.open('rb') as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError('observation file too large')
        records = json.loads(raw)
    if not isinstance(records, list):
        raise ValueError('expected a list of reviewed observations')

    exact = {}
    for row in records:
        if (not isinstance(row, dict) or row.keys() != FIELDS
                or type(row['take_attempt']) is not int or not 0 < row['take_attempt'] < 2**63
                or not isinstance(row['matcher_sha256'], str) or not SHA256.fullmatch(row['matcher_sha256'])
                or not label(row['family']) or not label(row['reason'])
                or not isinstance(row['category'], str) or row['category'] not in CATEGORIES):
            raise ValueError('invalid reviewed observation')
        attempt = row['take_attempt']
        key = ('matcher_sha256', 'family', 'category', 'reason')
        exact.setdefault(attempt, set()).add(tuple(row[k] for k in key))

    counts = Counter()
    unmatched = conflicts = 0
    path = (desk_state / 'intake.sqlite3').resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.execute('BEGIN')
        db.execute('SELECT id FROM intake_attempts LIMIT 0')
        db.execute('SELECT take_attempt FROM intake_leases LIMIT 0')
        for attempt, reviews in exact.items():
            leases, = db.execute('''SELECT count(*) FROM intake_leases AS l
                JOIN intake_attempts AS a ON a.id=l.take_attempt
                WHERE a.id=? AND a.kind='take' AND a.reply_status=200''', (attempt,)).fetchone()
            if leases != 1:
                unmatched += 1
            elif len(reviews) != 1:
                conflicts += 1
            else:
                counts[next(iter(reviews))] += 1

    return {
        'distinct_reviewed_attempts': len(exact),
        'unmatched_or_ambiguous_attempts': unmatched,
        'conflicting_reviews': conflicts,
        'cohorts': [dict(matcher_sha256=matcher, family=family, category=category,
                         reason=reason, distinct_grants=count)
                    for (matcher, family, category, reason), count in
                    sorted(counts.items(), key=lambda item: (-item[1], item[0]))],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--desk-state', required=True, type=Path)
    parser.add_argument('--observations', type=Path, help='operator-reviewed JSON; omitted means none recorded')
    args = parser.parse_args()
    try:
        print(json.dumps(review(args.desk_state, args.observations), separators=(',', ':')))
    except (OSError, sqlite3.Error, TypeError, ValueError, RecursionError):
        print('proof family review: invalid observations or unavailable native ledger', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
