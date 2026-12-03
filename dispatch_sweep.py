"""Prepare or queue a local accepted-path release; never launch, acknowledge or contact the desk."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import Lock
import time

import desk
import lifecycle
import native_dispatch
import prepare_grant


RUN_NAME = re.compile(r'[A-Za-z0-9_.-]+')
DECISIONS = ('release', 'submitted')
PREPARE_WORKERS = 5


def _snapshot(work):
    """Read held generations and their fences in one local SQLite snapshot."""
    try:
        retired = set(desk.authority(work)['retired'])
    except desk.DeskError:
        return False, False, None, []
    stopped = desk._observed_stop(work)
    path = work / 'desk' / 'state.sqlite3'
    if not path.exists():
        return True, False, stopped, []
    with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='intake'").fetchone():
            return True, False, stopped, []  # The scheduler may be initializing its schema.
        stopped = desk._latched_stop(db) or stopped
        armed = not stopped and db.execute('SELECT 1 FROM intake WHERE armed=1').fetchone() is not None
        if desk._has_lead_jobs(db):
            binding = 'j.run, j.base, j.phase, j.revision'
            job_join = 'LEFT JOIN lead_job j ON j.lease=l.id'
        else:
            binding = 'NULL AS run, NULL AS base, NULL AS phase, NULL AS revision'
            job_join = ''
        if native_dispatch._has_table(db):
            claim = ('n.attempt, n.session, n.phase AS claim_phase, n.run AS claim_run, n.ref AS claim_ref, '
                     'n.job AS claim_job, n.agent AS claim_agent')
            claim_join = 'LEFT JOIN native_dispatch n ON n.lease=l.id'
        else:
            claim = ('NULL AS attempt, NULL AS session, NULL AS claim_phase, NULL AS claim_run, NULL AS claim_ref, '
                     'NULL AS claim_job, NULL AS claim_agent')
            claim_join = ''
        research = ("EXISTS(SELECT 1 FROM research_intake s WHERE s.lease=l.id)"
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='research_intake'").fetchone()
                    else '0')
        rows = db.execute(f"""
            SELECT l.id AS lease, l.gap, l.expiry, d.at IS NOT NULL AS dispatched,
                   q.lease IS NOT NULL AS queued_release, {binding}, {claim}, {research} AS research,
                   EXISTS(SELECT 1 FROM request r WHERE r.lease=l.id AND r.outcome IS NULL) AS pending,
                   EXISTS(SELECT 1 FROM request r WHERE r.lease=l.id AND r.outcome IS NULL
                          AND r.action='release') AS pending_release
              FROM lease l LEFT JOIN dispatched d ON d.lease=l.id
              LEFT JOIN release_queue q ON q.lease=l.id {job_join} {claim_join}
             WHERE l.closed IS NULL AND NOT EXISTS(SELECT 1 FROM retired t WHERE t.id=l.id)
             ORDER BY l.gap
        """)
        return True, armed, stopped, [row for row in rows if row['lease'] not in retired]


def _run_fields(work, run, ref=None):
    if not isinstance(run, (Path, str)):
        return {}
    run = Path(run)
    if (run.parent != work.resolve() / 'runs' or not RUN_NAME.fullmatch(run.name)
            or lifecycle.UUID.search(run.name)):
        return {}
    fields = {'run': str(run)}
    if isinstance(ref, str) and lifecycle.BASE_SHA.fullmatch(ref):
        fields['ref'] = ref
    return fields


def _project(work, row, now, stopped):
    gap = row['gap']
    desk.require(desk.valid_gap(gap), 'invalid held gap')
    run = _run_fields(work, row['run'], row['base'])
    if row['pending_release']:
        release = 'pending-release'
    elif row['queued_release']:
        release = 'queued-release'
    elif row['phase'] in DECISIONS:
        release = 'stranded-decision'
    else:
        release = None
    claim = {}
    if claim_phase := row['claim_phase']:
        # Report the actual claimed binding, not a later binding on this lease.
        run = _run_fields(work, row['claim_run'], row['claim_ref'])
        claim['claim'] = {'attempt': row['attempt'], 'session': row['session'], 'phase': claim_phase}
        if claim_phase in ('dispatched', 'stale'):
            claim['claim'].update(job=row['claim_job'], agent=row['claim_agent'])
        if claim_phase in ('invoking', 'dispatched') and release is None:
            if (row['run'], row['base']) != (row['claim_run'], row['claim_ref']):
                claim['worker_phase'] = 'unbound'
            elif row['phase'] in ('working', 'repair'):
                claim['worker_phase'] = row['phase']
                claim['worker_revision'] = row['revision']
    if row['expiry'] <= now:
        state = 'expired-held'
    elif claim and claim_phase != 'dispatched':
        state = 'dispatch-' + row['claim_phase']
    elif claim_phase == 'dispatched' or row['dispatched']:
        state = 'dispatched'
    elif release is not None or row['pending']:
        state = 'fenced'
    elif stopped:
        state = 'paused'
    elif row['research']:
        if row['run'] is None:
            state = 'research-staged'
        else:
            state = 'research-queued' if row['phase'] == 'queued' else 'research-bound'
    elif row['phase'] == 'working' and 'ref' in run:
        state = 'ready'
    elif row['run'] is not None:
        state = 'bound'
    else:
        state = 'unprepared'
    return {'gap': gap, 'expiry': row['expiry'], 'state': state, 'release': release,
            'dispatched': bool(row['dispatched']), 'pending_action': bool(row['pending']), **run, **claim}


def status(work, now):
    authorized, armed, stopped, rows = _snapshot(work)
    return {'authority': 'authorized' if authorized else 'standby', 'intake_armed': armed,
            'upstream_stop': stopped, 'held': [_project(work, row, now, stopped) for row in rows]}


def _wait_ready(work, clock):
    # A finite completion wakes Main independently of the service's stdout
    # notification budget. Read the level immediately, then while it is empty.
    while True:
        state = status(work, clock())
        if not state['intake_armed']:
            return {'state': 'paused', 'ready': []}
        ready = [row for row in state['held'] if row['state'] == 'ready']
        if ready:
            return {'state': 'ready', 'ready': ready}
        time.sleep(1)


def _alert(event, gap, fields):
    suffix = ' ' + json.dumps(fields, separators=(',', ':')) if fields else ''
    return f'dispatch {event} {gap}{suffix}'


class _BatchPin:
    """Share one successful fresh fetch among the workers selected by a sweep step."""

    def __init__(self, work):
        self.work = work
        self.lock = Lock()
        self.pin = None

    def __call__(self, remaining, timed):
        if not timed('fetch_batch_wait', self.lock.acquire, timeout=remaining()):
            raise TimeoutError('preparation batch pin deadline exceeded')
        try:
            if self.pin is None:
                # Waits and failures affect only these prepare workers. A failed
                # fetch never replaces an independent member's attempt to fetch.
                prepare_grant._guard_stop(self.work)
                self.pin = timed('fetch', prepare_grant._fetch_pin, remaining())
            return self.pin
        finally:
            self.lock.release()


class Sweep:
    def __init__(self, work, executor, *, clock=time.time, emit=print):
        self.work = work
        self.executor = executor
        self.clock = clock
        self.emit = emit
        self.in_flight = {}
        self.outcomes = {}
        self.reported = {}
        self.authorized = None

    def _collect(self):
        for lease, future in tuple(self.in_flight.items()):
            if not future.done():
                continue
            del self.in_flight[lease]
            try:
                result = future.result()
            except prepare_grant.Ineligible:
                continue  # Re-evaluate the exact generation on the next snapshot.
            except prepare_grant.PreparationFault as exc:
                self.outcomes[lease] = ('fault', {**_run_fields(self.work, exc.run),
                                                  'phase': exc.phase, 'cause': exc.cause})
            except Exception:
                self.outcomes[lease] = ('fault', {})
            else:
                if result['state'] == 'settled':
                    self.outcomes[lease] = ('settled', _run_fields(self.work, result['run'], result['ref']))
                elif result['state'] == 'import-blocked':
                    self.outcomes[lease] = ('import-blocked', _run_fields(self.work, result['run'], result['ref']))
                elif result['state'] == 'own-pr-queued':
                    self.outcomes[lease] = ('own-pr-queued', {
                        **_run_fields(self.work, result['run']), 'pr': result['pr'], 'head': result['head'],
                    })
                # Success is announced only from the committed lead_job row.

    def step(self):
        self._collect()
        authorized, armed, stopped, rows = _snapshot(self.work)
        if not authorized:
            if self.authorized is not False:
                self.emit('dispatch standby')
            self.authorized = False
            self.reported.clear()
            return
        self.authorized = True
        if stopped:
            desk._observe_stop(self.work)
        now = self.clock()
        held = {row['lease'] for row in rows}
        self.outcomes = {lease: outcome for lease, outcome in self.outcomes.items() if lease in held}
        alerts = {}
        batch = []
        for row in rows:
            lease, gap = row['lease'], row['gap']
            projected = _project(self.work, row, now, stopped)
            state, release = projected['state'], projected['release']
            if state == 'ready':
                alerts[lease, state] = _alert(state, gap, {'run': projected['run'], 'ref': projected['ref']})
            elif state == 'research-queued':
                alerts[lease, state] = _alert(state, gap, _run_fields(self.work, row['run'], row['base']))
            elif row['expiry'] <= now:
                alerts[lease, 'expired-held'] = _alert('expired-held', gap, {})
            if release is not None:
                fields = {'decision': row['phase']} if release == 'stranded-decision' else {}
                alerts[lease, release] = _alert(release, gap, fields)
            if lease in self.outcomes:
                event, fields = self.outcomes[lease]
                if state != 'ready':
                    alerts[lease, event] = _alert(event, gap, fields)
            elif (armed and state in ('unprepared', 'research-staged') and lease not in self.in_flight
                  and len(self.in_flight) + len(batch) < PREPARE_WORKERS):
                batch.append((lease, gap, row['research']))
        batch_pin = _BatchPin(self.work) if sum(not research for _, _, research in batch) > 1 else None
        for lease, gap, research in batch:
            if research:
                self.in_flight[lease] = self.executor.submit(
                    prepare_grant.prepare_research, gap, expected_lease=lease, work=self.work, clock=self.clock)
            else:
                self.in_flight[lease] = self.executor.submit(
                    prepare_grant.prepare, gap, None, None, expected_lease=lease, work=self.work,
                    clock=self.clock, batch_pin=batch_pin)
        for key, line in alerts.items():
            if self.reported.get(key) != line:
                self.emit(line)
        self.reported = alerts


def main(argv=None, *, work=desk.WORK, clock=time.time):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('watch', help='own preparation and report local dispatch transitions')
    sub.add_parser('status', help='read redacted held generations and readiness, not service or job liveness')
    sub.add_parser('wait-ready', help='wait for a live prepared grant or an intake pause; read only')
    args = parser.parse_args(argv)
    try:
        if args.command == 'status':
            print(json.dumps(status(work, clock())))
            return 0
        if args.command == 'wait-ready':
            print(json.dumps(_wait_ready(work, clock)))
            return 0
        with prepare_grant.ownership(work), ThreadPoolExecutor(max_workers=PREPARE_WORKERS) as executor:
            print('dispatch sweep ready', flush=True)
            sweep = Sweep(work, executor, clock=clock, emit=lambda line: print(line, flush=True))
            while True:
                sweep.step()
                time.sleep(1)
    except KeyboardInterrupt:
        return 130
    except Exception:
        # No private journal contents or subprocess diagnostics in service output.
        print('dispatch fault could not reconcile local ledger or acquire preparation ownership', flush=True)
        return 1


if __name__ == '__main__':
    os.umask(0o077)
    raise SystemExit(main())
