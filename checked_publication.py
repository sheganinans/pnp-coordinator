"""Main-only reacquisition evidence and explicit publication of a previously checked proof."""
import argparse
import json
from pathlib import Path
import sqlite3
import time

import desk
import lifecycle
import lifecycle_publish as publish
from proof_modes import candidate, search_assignment


SCHEMA = """
CREATE TABLE IF NOT EXISTS unleased_publication (
    run TEXT PRIMARY KEY, gap TEXT UNIQUE NOT NULL, revision INTEGER NOT NULL,
    phase TEXT NOT NULL, queued REAL NOT NULL, recheck REAL NOT NULL,
    commit_sha TEXT, pr INTEGER, message TEXT);
"""
RECHECK = 60
FAULTS = (desk.DeskError, publish.PublishError, OSError, ValueError, sqlite3.Error)


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _has(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='unleased_publication'").fetchone() is not None


def _job(work, run, revision):
    job = lifecycle.frozen_job(work, run, revision)
    _require(job['ready'] is not None and job['commit_sha'] is None and job['pr'] is None,
             'expected a checked frozen revision without an earlier publication reservation')
    # These modes are authorized by an exact live reduction or search assignment.
    data = json.loads(job['receipt'])
    _require(job.get('cut') is None and data.get('shard') is None and data.get('shards') is None
             and not data['gap'].get('shard_spec'), 'cut and search revisions require their authorized live lease')
    publish._ready(job, job['ready'])
    return job


def _available(db, gap, now):
    return (db.execute('SELECT 1 FROM lease WHERE gap=? AND closed IS NULL AND expiry>?', (gap, now)).fetchone() is None
            and db.execute("""SELECT 1 FROM request WHERE outcome IS NULL
                              AND (gap=? OR (action='next' AND gap IS NULL))""", (gap,)).fetchone() is None
            and db.execute("""SELECT 1 FROM lead_job j JOIN lease l ON j.lease=l.id WHERE l.gap=?
                              AND (j.pr IS NOT NULL OR j.commit_sha IS NOT NULL)""", (gap,)).fetchone() is None)


def _eligible(db, job, now, *, reacquire=False):
    row = db.execute('SELECT closed,expiry FROM lease WHERE id=? AND gap=?', (job['lease'], job['gap'])).fetchone()
    # A fresh exact desk acquisition can arbitrate a prior bare `gone`.
    # For publication it is not affirmative evidence of expiry over withdrawal.
    return (row is not None and (row['closed'] in desk.REASONS and row['closed'] not in ('submitted', 'reduced')
                                or reacquire and row['closed'] == 'gone'
                                or row['closed'] is None and row['expiry'] <= now)
            and _available(db, job['gap'], now))


def checked_reference(work, db, gap, now):
    """Select one known checked revision for upstream's have=proof route."""
    if _has(db):
        _require(not db.execute('SELECT 1 FROM unleased_publication WHERE gap=?', (gap,)).fetchone(),
                 'an explicit unleased publication is already recorded for this gap')
    if lifecycle._has_table(db):
        for run, revision in db.execute('''SELECT j.run,j.revision FROM lead_job j JOIN lease l ON l.id=j.lease
                WHERE l.gap=? AND j.ready IS NOT NULL AND j.commit_sha IS NULL AND j.pr IS NULL
                ORDER BY j.submitted_at DESC,j.run''', (gap,)):
            try:
                job = _job(work, Path(run), revision)
                if _eligible(db, job, now, reacquire=True):
                    return run, revision
            except (desk.DeskError, publish.PublishError, ValueError):
                continue
    raise ValueError('no eligible previously checked frozen proof for this exact gap')


def reusable_candidate(work, lease, receipt):
    """Give only a confirmed checked-proof reacquisition its immutable matching bytes."""
    with lifecycle._reader(work) as db:
        if db is None or not db.execute("SELECT 1 FROM sqlite_master WHERE name='intake_choice'").fetchone():
            return None
        prior = db.execute("SELECT proof_run,proof_revision FROM intake_choice WHERE granted_lease=?",
                           (lease,)).fetchone()
    if prior is None:
        return None
    try:
        job = _job(work, Path(prior['proof_run']), prior['proof_revision'])
        old, path, statement, mode = publish._assignment(job)
        if (receipt['gap']['id'] == job['gap'] and search_assignment(receipt) is None
                and old['gap']['imports'] == receipt['gap']['imports']
                and candidate(receipt, value=job.get('value')) == (path, statement, mode)):
            return job, Path(path).name
    except (desk.DeskError, publish.PublishError, KeyError, ValueError):
        return None
    return None


def queue(work, run, revision, now):
    desk.authority(work)
    desk._guard_stop(work)
    work, run = lifecycle._run_paths(work, run)
    job = _job(work, run, revision)
    with desk._local_writer(work) as db:
        desk.authority(work)
        _require(not desk._latched_stop(db) and _eligible(db, job, now),
                 'expected confirmed release or expiry, with no live lease, withdrawal or uncertain request')
        _require(not db.execute('SELECT 1 FROM intake_target WHERE gap=?', (job['gap'],)).fetchone()
                 and not db.execute('SELECT 1 FROM intake_choice WHERE gap=? AND request IS NULL',
                                    (job['gap'],)).fetchone(), 'cancel the pending targeted intake first')
        db.execute(SCHEMA)
        row = db.execute('SELECT run,revision,phase FROM unleased_publication WHERE gap=?', (job['gap'],)).fetchone()
        if row is not None:
            _require((row['run'], row['revision']) == (str(run), revision),
                     'another unleased revision is already recorded for this gap')
            return row['phase']
        db.execute('''INSERT INTO unleased_publication(run,gap,revision,phase,queued,recheck)
                      VALUES (?,?,?,'queued',?,?)''', (str(run), job['gap'], revision, now, now))
    return 'queued'


def cancel(work, run, revision):
    desk.authority(work)
    work, run = lifecycle._run_paths(work, run)
    with desk._local_writer(work) as db:
        desk.authority(work)
        _require(_has(db) and db.execute("""DELETE FROM unleased_publication WHERE run=? AND revision=?
            AND phase IN ('queued','blocked') AND commit_sha IS NULL AND pr IS NULL""",
            (str(run), revision)).rowcount == 1, 'expected an exact unleased revision with no remote reservation')
    return 'cancelled'


def inventory(work):
    with lifecycle._reader(work) as db:
        if db is None or not _has(db):
            return []
        return [dict(r) for r in db.execute('''SELECT run,gap,revision,phase,commit_sha,pr,message
                                              FROM unleased_publication ORDER BY queued DESC''')]


def next_job(work, now, *, armed):
    with lifecycle._reader(work) as db:
        if db is None or not _has(db):
            return None
        row = db.execute('''SELECT * FROM unleased_publication WHERE recheck<=?
            AND (phase IN ('push_pending','pr_pending') OR
                (? AND (SELECT armed FROM intake)=1 AND NOT EXISTS(SELECT 1 FROM upstream_stop)
                   AND phase IN ('queued','pushed')))
            ORDER BY queued LIMIT 1''', (now, armed)).fetchone()
        if row is None or lifecycle._authorization(work) is None:
            return None
        return dict(row)


def _advance(work, task, phase, now, *, commit=None, pr=None, message=None, reserve=False):
    with desk._local_writer(work) as db:
        desk.authority(work)
        if reserve:
            _require(not desk._latched_stop(db) and db.execute('SELECT armed FROM intake').fetchone()[0],
                     'publication paused before remote reservation')
            _require(_available(db, task['gap'], now), 'live lease or uncertain request appeared before publication')
        return db.execute('''UPDATE unleased_publication SET phase=?,recheck=?,commit_sha=coalesce(?,commit_sha),
            pr=coalesce(?,pr),message=? WHERE run=? AND revision=? AND phase=?''',
            (phase, now + (RECHECK if phase == task['phase'] else 0), commit, pr, message,
             task['run'], task['revision'], task['phase'])).rowcount == 1


def process(work, task, *, clock=time.time, backend=publish):
    """Advance one queued job in the existing single publication slot; never release an old lease."""
    phase = task['phase']
    try:
        desk.authority(work)
        job = {**_job(work, Path(task['run']), task['revision']), 'unleased': True}
        ready = job['ready']
        stage = work / 'verify' / 'lifecycle' / Path(task['run']).name / str(task['revision'])
        commit = task['commit_sha']
        if phase == 'push_pending':
            if backend.find_push(work, job, commit):
                _advance(work, task, 'pushed', clock())
            else:
                _advance(work, task, phase, clock(), message='Exact fork push not confirmed; no replay.')
            return
        if phase == 'pr_pending':
            number = task['pr'] or backend.find_pr(work, job, commit)
            if number is None:
                _advance(work, task, phase, clock(), message='Exact upstream PR not confirmed; no replay.')
                return
            backend.confirm_pr(work, job, ready, commit, number)
            if _advance(work, task, 'submitted', clock(), pr=number):
                print(f'lifecycle submitted unleased {task["gap"]} PR #{number}', flush=True)
            return
        desk._guard_stop(work)
        backend.preflight(work, job, ready, stage)
        public_state = desk.upstream.step_state(job['gap'])
        if public_state == 'not_open':
            raise publish.Settled('Desk reports exact step no longer open')
        _require(public_state in ('open', 'leased'), 'could not confirm the exact public step is still posted')
        desk._guard_stop(work)
        if phase == 'queued':
            commit = backend.make_commit(work, job, ready, stage)
            if _advance(work, task, 'push_pending', clock(), commit=commit, reserve=True):
                task = {**task, 'phase': 'push_pending', 'commit_sha': commit}
                desk._guard_stop(work)
                backend.push(work, job, commit)
                _advance(work, task, 'pushed', clock())
        elif phase == 'pushed':
            backend.confirm_actor()
            found = backend.find_pr(work, job, commit)
            if found is not None:
                _advance(work, task, 'pr_pending', clock(), pr=found)
            else:
                _require(backend.find_push(work, job, commit), 'exact fork ref no longer confirmed')
                if _advance(work, task, 'pr_pending', clock(), reserve=True):
                    task = {**task, 'phase': 'pr_pending'}
                    desk._guard_stop(work)
                    number = backend.create_pr(work, job, commit)
                    _advance(work, task, 'pr_pending', clock(), pr=number)
                    backend.confirm_pr(work, job, ready, commit, number)
                    if _advance(work, task, 'submitted', clock(), pr=number):
                        print(f'lifecycle submitted unleased {task["gap"]} PR #{number}', flush=True)
    except desk._UpstreamStopped:
        return
    except publish.Settled:
        if _advance(work, task, 'settled', clock(), message='Exact step or proof path already settled.'):
            print(f'lifecycle settled unleased {task["gap"]}', flush=True)
    except FAULTS:
        phase = task['phase']
        text = 'Unleased operation not confirmed; inspect the exact revision. No remote replay.'
        if _advance(work, task, 'blocked' if phase == 'queued' else phase, clock(), message=text):
            if task['message'] != text:
                print(f'lifecycle reconcile unleased {task["gap"]} {phase}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    submit = sub.add_parser('submit', help='queue an exact previously checked frozen revision')
    submit.add_argument('run', type=Path)
    submit.add_argument('--revision', required=True, type=int)
    submit.add_argument('--unleased', required=True, action='store_true', help='explicitly forgo leased credit')
    undo = sub.add_parser('cancel', help='cancel an exact revision before any remote reservation')
    undo.add_argument('run', type=Path)
    undo.add_argument('--revision', required=True, type=int)
    sub.add_parser('status')
    args = parser.parse_args()
    try:
        if args.command == 'status':
            result = inventory(desk.WORK)
        elif args.command == 'cancel':
            result = cancel(desk.WORK, args.run, args.revision)
        else:
            result = queue(desk.WORK, args.run, args.revision, time.time())
    except (*FAULTS, desk._UpstreamStopped) as exc:
        parser.exit(2, f'checked publication: {exc}\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
