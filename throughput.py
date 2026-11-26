"""Aggregate observed desk and publication throughput without making desk calls."""
import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import sqlite3
import time

import desk


def _seconds(values):
    values = sorted(x for x in values if x is not None and x >= 0)
    return {'n': len(values), **{name: round(values[math.ceil(q * len(values)) - 1], 3) if values else None
                                for name, q in (('p50', .5), ('p90', .9), ('max', 1))}}


def _conversion(rows):
    return {
        'grants': len(rows),
        'distinct_gaps': len({row['gap'] for row in rows}),
        'dispatch_acknowledged': sum(row['dispatched'] is not None for row in rows),
        'frozen_candidate': sum(row['submitted_at'] is not None for row in rows),
        'pr_confirmed': sum(row['pr'] is not None for row in rows),
    }


def _cohort(db, start, tables):
    lead = 'lead_job' in tables
    timing = lead and 'lead_timing' in tables
    job_fields = ("j.submitted_at,j.pr,unixepoch(json_extract(j.ready,'$.ready_at'),'subsec')" if lead
                  else 'NULL AS submitted_at,NULL AS pr,NULL')
    check_fields = ('t.check_started_at,t.check_finished_at,t.pr_confirmed_at' if timing else 'NULL,NULL,NULL')
    job_join = 'LEFT JOIN lead_job j ON j.lease=g.lease' if lead else ''
    timing_join = 'LEFT JOIN lead_timing t ON t.lease=j.lease AND t.revision=j.revision' if timing else ''
    return db.execute(f"""
        WITH grants AS (
            SELECT coalesce(json_extract(CASE WHEN json_valid(r.body) THEN r.body END,'$.lease.id'),
                            json_extract(r.evidence,'$.body.lease.id')) AS lease,
                   coalesce(r.received,json_extract(r.evidence,'$.observed_at')) AS granted
            FROM request r WHERE r.action='next' AND r.outcome GLOB 'grant *'
        ), releases AS (
            SELECT lease,min(sent) AS first_send FROM request
            WHERE action='release' AND sent>=? GROUP BY lease
        )
        SELECT l.gap,l.closed,l.expiry,g.granted,d.at AS dispatched,
               json_extract(l.receipt,'$.gap.level') AS level,
               releases.first_send AS release_sent,
               {job_fields}, {check_fields}
        FROM grants g JOIN lease l ON l.id=g.lease
        LEFT JOIN dispatched d ON d.lease=g.lease
        LEFT JOIN releases ON releases.lease=g.lease
        {job_join} {timing_join}
        WHERE g.granted>=?
        """, (start, start))


def _report(path, start, now):
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')  # One snapshot; no production writer or credentials.
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cohorts = {name: [] for name in ('next', 'beat', 'release')}
        outcomes = Counter()
        for action, sent, received, outcome in db.execute('SELECT action,sent,received,outcome FROM request WHERE sent>=?', (start,)):
            if action not in cohorts:
                continue
            cohorts[action].append(received - sent if received is not None else None)
            if action == 'next':
                outcomes['grant' if outcome and outcome.startswith('grant ') else outcome or 'pending'] += 1
        levels, dispositions = defaultdict(list), Counter()
        stages = defaultdict(list)
        names = ('grant_to_dispatch', 'dispatch_to_candidate', 'candidate_queue', 'checker',
                 'candidate_to_ready', 'ready_to_pr', 'pr_to_release_send', 'grant_to_release_send')
        rows = list(_cohort(db, start, tables))
        for row in rows:
            _, closed, expiry, grant, dispatch, level, released, candidate, _, ready, claim, verdict, pr = row
            levels[level if level in ('warmup', 'solid', 'hard', 'open') else 'not_posted'].append(row)
            dispositions[closed or ('held' if expiry > now else 'expired_unconfirmed')] += 1
            for name, (first, last) in zip(names, ((grant, dispatch), (dispatch, candidate), (candidate, claim),
                                         (claim, verdict), (candidate, ready), (verdict, pr), (pr, released), (grant, released))):
                if first is not None and last is not None:
                    stages[name].append(last - first)
    return {
        'window_epoch': {'start': start, 'as_of': now},
        'rpc': {action: {'sent': len(xs), 'with_receipt_s': _seconds(xs)} for action, xs in cohorts.items()},
        'next_outcomes': dict(outcomes),
        'grant_cohort': {**_conversion(rows), 'by_level': {name: _conversion(xs) for name, xs in levels.items()},
                         'dispositions': dict(dispositions)},
        'stage_s': {name: _seconds(stages[name]) for name in names},
    }


def main(argv=None, *, work=desk.WORK):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--hours', type=float, default=6, help='lookback in hours (default: 6)')
    args = p.parse_args(argv)
    if not math.isfinite(args.hours) or not 0 < args.hours <= 24 * 30:
        p.error('--hours must be positive and at most 720')
    now = time.time()
    try:
        result = _report(Path(work).resolve() / 'desk/state.sqlite3', now - 3600 * args.hours, now)
    except sqlite3.Error:
        p.exit(1, 'throughput: cannot read the local desk journal\n')
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
