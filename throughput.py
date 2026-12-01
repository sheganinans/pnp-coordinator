"""Report measured desk, preparation and publication throughput from local evidence."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import time

import desk
import lifecycle


PREPARE_PHASES = ('fetch', 'fetch_batch_wait', 'race', 'checkout', 'attach', 'brief', 'total')
CHECK_ATTEMPT_PHASES = ('staging', 'sandbox', 'build', 'kernel_replay')
ARTIFACT_BYTES = 16 * 1024


def _number(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def _elapsed(first, last, as_of):
    return last - first if _number(first) and _number(last) and first <= last <= as_of else None


def _ready_at(raw):
    record = desk.response_object(raw)
    try:
        stamp = datetime.fromisoformat(record['ready_at'])
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (TypeError, ValueError, KeyError, OverflowError, OSError):
        return None


def _timing_file(directory, name, fields):
    try:
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), 'rb') as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return {}, None
            raw = file.read(ARTIFACT_BYTES + 1)
    except OSError:
        return {}, None
    record = desk.response_object(raw) if len(raw) <= ARTIFACT_BYTES else None
    if not record:
        return {}, None
    return {phase: record[key] for phase, key in fields.items() if _number(record.get(key))}, record.get('workspace')


def _run_name(work, run):
    if isinstance(run, str) and '\0' not in run:
        path = Path(run)
        if path.parent == work / 'runs' and path.name not in ('', '.', '..'):
            return path.name
    return None


def _prepare_timings(work, run):
    try:
        with lifecycle._directory(work / 'runs') as runs, lifecycle._directory(run, runs) as directory:
            phases, workspace = _timing_file(directory, 'prepare-timings.json', {name: name for name in PREPARE_PHASES})
    except OSError:
        return {}, None
    return (phases, workspace) if 'total' in phases else ({}, None)


def _check_attempts(work, run, revision):
    # Each direct attempt directory belongs to this exact run/revision, even
    # if the worker was interrupted and no verdict was durably attributed to it.
    # Never use the mutable stage-level check.log or guess a selected attempt.
    try:
        with (lifecycle._directory(work / 'verify') as verify,
              lifecycle._directory('lifecycle', verify) as checks,
              lifecycle._directory(run, checks) as per_run,
              lifecycle._directory(str(revision), per_run) as stage,
              os.scandir(stage) as attempts):
            for entry in attempts:
                if entry.name.startswith('attempt.') and entry.is_dir(follow_symlinks=False):
                    try:
                        with lifecycle._directory(entry.name, stage) as attempt:
                            phases, _ = _timing_file(attempt, 'check-timings.json',
                                                     {'staging': 'staging_s', 'sandbox': 'sandbox_s'})
                    except OSError:
                        continue
                    yield phases
    except OSError:
        return


def _seconds(values):
    values = sorted(x for x in values if _number(x))
    return {'n': len(values), **{name: round(values[math.ceil(q * len(values)) - 1], 3) if values else None
                                for name, q in (('p50', .5), ('p90', .9), ('max', 1))}}


def _conversion(rows):
    return {
        'grants': len(rows),
        'distinct_gaps': len({row['gap'] for row in rows}),
        'dispatch_acknowledged': sum(row['dispatched'] is not None for row in rows),
        'frozen_candidate': sum(row['candidate'] is not None for row in rows),
        'pr_confirmed': sum(row['confirmed'] for row in rows),
    }


def _cohort(db, start, now, tables):
    lead = 'lead_job' in tables
    timing = lead and 'lead_timing' in tables
    native = lead and 'native_dispatch' in tables
    job_fields = ("j.run,j.revision,j.submitted_at AS candidate,j.ready,"
                  "CASE WHEN j.phase='submitted' AND j.pr IS NOT NULL THEN 1 ELSE 0 END AS confirmed" if lead
                  else 'NULL AS run,NULL AS revision,NULL AS candidate,NULL AS ready,0 AS confirmed')
    check_fields = ('t.check_started_at AS claim,t.check_finished_at AS verdict,t.pr_confirmed_at AS pr'
                    if timing else 'NULL AS claim,NULL AS verdict,NULL AS pr')
    native_field = 'n.phase' if native else 'NULL'
    job_join = 'LEFT JOIN lead_job j ON j.lease=g.lease' if lead else ''
    timing_join = 'LEFT JOIN lead_timing t ON t.lease=j.lease AND t.revision=j.revision' if timing else ''
    # A checker retry on a newer pin updates lead_job.base, not the original
    # native dispatch. Lease generation and immutable native run bind it.
    native_join = ("""LEFT JOIN native_dispatch n ON n.lease=g.lease AND n.run=j.run
                    AND n.phase IN ('dispatched','stale') AND n.job<>'' AND n.agent<>''""" if native else '')
    return db.execute(f"""
        WITH grants AS (
            SELECT coalesce(json_extract(CASE WHEN json_valid(r.body) THEN r.body END,'$.lease.id'),
                            json_extract(r.evidence,'$.body.lease.id')) AS lease,
                   coalesce(r.received,json_extract(r.evidence,'$.observed_at')) AS granted
            FROM request r WHERE r.action='next' AND r.outcome GLOB 'grant *'
        ), releases AS (
            SELECT lease,min(sent) AS first_send FROM request
            WHERE action='release' AND sent BETWEEN ? AND ? GROUP BY lease
        )
        SELECT l.gap,l.closed,l.expiry,g.granted,d.at AS dispatched,
               json_extract(l.receipt,'$.gap.level') AS level,
               releases.first_send AS release_sent,
               {job_fields}, {check_fields}, {native_field} AS native_receipt
        FROM grants g JOIN lease l ON l.id=g.lease
        LEFT JOIN dispatched d ON d.lease=g.lease
        LEFT JOIN releases ON releases.lease=g.lease
        {job_join} {timing_join} {native_join}
        WHERE g.granted BETWEEN ? AND ?
        """, (start, now, start, now))


def _report(path, start, now):
    work = path.parent.parent
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')  # One snapshot; no production writer or credentials.
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cohorts = {name: [] for name in ('next', 'beat', 'release')}
        outcomes = Counter()
        for action, sent, received, outcome in db.execute(
                'SELECT action,sent,received,outcome FROM request WHERE sent BETWEEN ? AND ?', (start, now)):
            if action not in cohorts:
                continue
            cohorts[action].append(_elapsed(sent, received, now))
            if action == 'next':
                outcomes['grant' if outcome and outcome.startswith('grant ') else outcome or 'pending'] += 1
        levels, dispositions = defaultdict(list), Counter()
        stages = {name: [] for name in (
            'grant_to_dispatch', 'dispatch_to_candidate', 'candidate_queue', 'checker',
            'candidate_to_ready', 'ready_to_pr', 'pr_to_release_send', 'grant_to_release_send',
            'grant_to_first_durable_task_proxy', 'grant_to_dispatch_outside_timed_prepare',
            *(f'prepare_{phase}' for phase in PREPARE_PHASES),
        )}
        coverage = dict(prepared_run_bindings=0, prepare_timing_records=0, native_receipts=0,
                        native_stale_receipts=0, native_durable_task_timestamps=0,
                        check_attempt_directories=0, check_timing_records=0)
        prepare_by_workspace = {}
        attempt_stages = {name: [] for name in CHECK_ATTEMPT_PHASES}
        rows = list(_cohort(db, start, now, tables))
        for row in rows:
            closed, expiry, grant, dispatch, level, released, candidate, claim, verdict = (
                row[k] for k in ('closed', 'expiry', 'granted', 'dispatched', 'level', 'release_sent',
                                 'candidate', 'claim', 'verdict'))
            ready = _ready_at(row['ready'])
            pr = row['pr'] if row['confirmed'] else None
            levels[level if level in ('warmup', 'solid', 'hard', 'open') else 'not_posted'].append(row)
            dispositions[closed or ('held' if expiry > now else 'expired_unconfirmed')] += 1
            intervals = {
                'grant_to_dispatch': (grant, dispatch),
                'dispatch_to_candidate': (dispatch, candidate),
                'candidate_queue': (candidate, claim),
                'checker': (claim, verdict),
                'candidate_to_ready': (candidate, ready),
                'ready_to_pr': (ready, pr),
                'pr_to_release_send': (pr, released),
                'grant_to_release_send': (grant, released),
            }
            for name, (first, last) in intervals.items():
                if (elapsed := _elapsed(first, last, now)) is not None:
                    stages[name].append(elapsed)
            if row['native_receipt'] is not None:
                coverage['native_receipts'] += 1
                coverage['native_stale_receipts'] += row['native_receipt'] == 'stale'
                if row['native_receipt'] == 'dispatched' and (ack := _elapsed(grant, dispatch, now)) is not None:
                    stages['grant_to_first_durable_task_proxy'].append(ack)
            if (run := _run_name(work, row['run'])) is None:
                continue
            coverage['prepared_run_bindings'] += 1
            phases, workspace = _prepare_timings(work, run)
            if phases:
                coverage['prepare_timing_records'] += 1
                by_phase = (prepare_by_workspace.setdefault(workspace, {phase: [] for phase in PREPARE_PHASES})
                            if workspace in ('sparse', 'full') else None)
                for phase, duration in phases.items():
                    stages[f'prepare_{phase}'].append(duration)
                    if by_phase is not None:
                        by_phase[phase].append(duration)
                if (elapsed := _elapsed(grant, dispatch, now)) is not None and phases['total'] <= elapsed:
                    stages['grant_to_dispatch_outside_timed_prepare'].append(elapsed - phases['total'])
            if type(row['revision']) is int and row['revision'] > 0:
                for phases in _check_attempts(work, run, row['revision']):
                    coverage['check_attempt_directories'] += 1
                    coverage['check_timing_records'] += bool(phases)
                    for phase, duration in phases.items():
                        attempt_stages[phase].append(duration)
    return {
        'window_epoch': {'start': start, 'as_of': now},
        'rpc': {action: {'sent': len(xs), 'with_receipt_s': _seconds(xs)} for action, xs in cohorts.items()},
        'next_outcomes': dict(outcomes),
        'grant_cohort': {**_conversion(rows), 'by_level': {name: _conversion(xs) for name, xs in levels.items()},
                         'dispositions': dict(dispositions)},
        'coverage': coverage,
        'stage_s': {name: _seconds(xs) for name, xs in stages.items()},
        'prepare_stage_s_by_workspace': {workspace: {phase: _seconds(xs) for phase, xs in by_phase.items()}
                                         for workspace, by_phase in prepare_by_workspace.items()},
        'check_attempt_stage_s': {phase: _seconds(xs) for phase, xs in attempt_stages.items()},
        'measurement_notes': {
            'grant_to_first_durable_task_proxy': 'Native receipt acknowledgement after Omp registered the task; '
                                                  'not the task creation or first-work timestamp.',
            'grant_to_dispatch_outside_timed_prepare': 'Grant-to-ack minus prepare total on the same bound run. '
                                                       'Includes time on both sides of preparation, not idle time. '
                                                       'No exact preparation wall-clock boundaries are journaled.',
            'checker': 'Current revision claim to recorded end, including staging and any interruption.',
            'check_attempt_stage_s': 'Per retained attempt of the current revision, including failed attempts. '
                                     'Sandbox covers guards and pinned build together; no separate build clock. '
                                     'Local publication preflight does not run upstream kernel replay.',
            'ready_to_pr': 'Readiness to durable PR confirmation, not acceptance; no push or PR-call split.',
        },
    }


def main(argv=None, *, work=desk.WORK):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--hours', type=float, default=6, help='lookback in hours (default: 6)')
    p.add_argument('--work', type=Path, default=work, help='local work directory (point at the isolated fixture offline)')
    args = p.parse_args(argv)
    if not math.isfinite(args.hours) or not 0 < args.hours <= 24 * 30:
        p.error('--hours must be positive and at most 720')
    now = time.time()
    try:
        result = _report(args.work.resolve() / 'desk/state.sqlite3', now - 3600 * args.hours, now)
    except sqlite3.Error:
        p.exit(1, 'throughput: cannot read the local desk journal\n')
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
