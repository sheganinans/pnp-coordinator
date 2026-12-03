"""Run the trusted side of lead completion; no proof lead receives network credentials."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import time
from time import monotonic

import _upstream_controls as upstream
import checker_admission
import desk
import lifecycle
import lifecycle_publish as publisher
import own_publication

# More than one GitHub create timeout plus time to journal its result.
CREATE_RESERVE = 45
RECOVERY_INTERVAL = 60
READ_RETRY_INTERVAL = 15
PUBLICATION_READ_SLOTS = 2
TERMINAL_INTERVAL = 30
CHECK_SLOTS = checker_admission.CHECKER_ONLY_SLOTS
MAX_CHECK_SLOTS = 5
STEP_TERMINAL = 'desk step status confirmed not_open for the exact assigned gap'
PARKED_PUBLICATION = 'Terminal after confirmed fork write; reconcile exact PR before disposition: '
UNCERTAIN = ('push_pending', 'pr_pending')
LOCAL_FAILURE = (desk.DeskError, OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError)
BOOT_ID = Path('/proc/sys/kernel/random/boot_id')
CUSTODY_SCHEMA = """CREATE TABLE IF NOT EXISTS runner_check_custody (
    lease TEXT NOT NULL, run TEXT NOT NULL, revision INTEGER NOT NULL, source_sha TEXT NOT NULL,
    state TEXT, boot TEXT, incident INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (lease, run, revision, source_sha)
)"""


class Runner:
    def __init__(self, work, *, clock=time.time, transport=desk.send, publish=publisher):
        self.work = work
        self.clock = clock
        self.transport = transport
        self.publish = publish
        self.checker_resources = None

    def stage(self, job):
        return self.work / 'verify' / 'lifecycle' / Path(job['run']).name / str(job['revision'])

    @staticmethod
    def _custody_key(job):
        return Path(job['run']).name, str(job['revision']), job['source_sha']

    @staticmethod
    def _journal_key(job):
        return job['lease'], job['run'], job['revision'], job['source_sha']

    def _record_custody(self, job, state, boot=None):
        with desk._local_writer(self.work) as db:
            db.execute(CUSTODY_SCHEMA)
            db.execute('''INSERT INTO runner_check_custody (lease,run,revision,source_sha,state,boot)
                          VALUES (?,?,?,?,?,?)
                          ON CONFLICT (lease,run,revision,source_sha)
                          DO UPDATE SET state=excluded.state,boot=excluded.boot,incident=0''',
                       (*self._journal_key(job), state, boot))

    def _read_custody(self, job):
        with lifecycle._reader(self.work) as db:
            if db is None or not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='runner_check_custody'").fetchone():
                return None
            return db.execute('''SELECT state,boot,incident FROM runner_check_custody
                                 WHERE lease=? AND run=? AND revision=? AND source_sha=?''',
                              self._journal_key(job)).fetchone()

    def _mark_custody_incident(self, job):
        with desk._local_writer(self.work) as db:
            db.execute(CUSTODY_SCHEMA)
            changed = db.execute('''INSERT INTO runner_check_custody (lease,run,revision,source_sha,incident)
                                    VALUES (?,?,?,?,1)
                                    ON CONFLICT (lease,run,revision,source_sha) DO UPDATE SET incident=1
                                    WHERE runner_check_custody.incident=0''', self._journal_key(job)).rowcount
        if changed:
            self._notice(job, 'checker-custody fault', generation=self._generation(job))

    def _known_no_checker(self, job, record):
        state, boot, _ = record
        if state in ('prepared', 'reaped'):
            return True
        if state == 'direct':
            # The uncapped path has no start receipt. Never infer that its
            # process group is gone on this boot, even if a PID is missing.
            try:
                current = BOOT_ID.read_text().strip()
                return (checker_admission._valid_boot_id(boot)
                        and checker_admission._valid_boot_id(current) and current != boot)
            except (OSError, ValueError):
                return False
        if state != 'managed':
            return False
        # The transient backend fsyncs the exact unit record and every
        # ancestor before sending any start request. With the runner lock
        # held and no thread for this job, absence proves it never started.
        stage = self.stage(job)
        try:
            if stage.resolve() != stage:
                return False
            try:
                attempts = list(stage.iterdir())
            except FileNotFoundError:
                return True
            return all(self._reaped_unit(job, attempt) for attempt in attempts
                       if attempt.name.startswith('attempt.'))
        except (OSError, ValueError, RuntimeError):
            return False

    @staticmethod
    def _reaped_unit(job, attempt):
        if not stat.S_ISDIR(attempt.lstat().st_mode):
            return False
        try:
            with os.fdopen(os.open(attempt / 'check-unit.json',
                                  os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    return False
                payload = file.read(4097)
                unit = json.loads(payload, object_pairs_hook=checker_admission._unique_object)
        except FileNotFoundError:
            return True
        return (len(payload) <= 4096 and checker_admission._valid_custody_record(unit, attempt.name)
                and unit['source_sha256'] == job['source_sha'] and unit.get('status') == 'reaped'
                and unit.get('outcome') in ('exited', 'cancelled', 'deadline') and unit.get('fault', '') is None)

    def _verify_with_custody(self, job, control):
        tracked = control is not None
        if tracked:
            backend = 'managed' if control.resources is not None else 'direct'
            boot = BOOT_ID.read_text().strip() if backend == 'direct' else None
            if backend == 'direct' and not checker_admission._valid_boot_id(boot):
                raise OSError('cannot establish local checker boot')
            self._record_custody(job, backend, boot)
        try:
            result = self.publish.verify(self.work, job, self.stage(job), control)
        except Exception:
            if tracked and not control.child_running and not control.faulted:
                self._record_custody(job, 'reaped')
            raise
        if tracked and not control.child_running and not control.faulted:
            self._record_custody(job, 'reaped')
        return result

    @staticmethod
    def _notice(job, topic, **fields):
        identity = {'run': Path(job['run']).name, 'revision': job['revision'], **fields}
        try:
            print(f'lifecycle {topic} {job["gap"]} ' + json.dumps(identity, separators=(',', ':')), flush=True)
        except OSError:
            pass  # The committed phase, not delivery of a notice, owns the work.

    def change(self, job, phase, **fields):
        changed = lifecycle.transition(self.work, job, phase, now=self.clock(), **fields)
        if changed and phase != job['phase'] and phase in (
                'checking', 'blocked', 'repair', 'ready', 'push_pending', 'pushed', 'pr_wait', 'pr_pending'):
            signal = {'checking': 'checker-started', 'blocked': 'blocked', 'repair': 'repair',
                      'ready': 'candidate-ready', 'push_pending': 'converting',
                      'pushed': 'fork-confirmed', 'pr_wait': 'publication-wait',
                      'pr_pending': 'pr-reserved'}[phase]
            self._notice(job, signal)
        return changed

    def settle(self, job, evidence):
        if lifecycle.settled_before_push(self.work, job, evidence, now=self.clock()):
            print(f'lifecycle settled {job["gap"]}; release queued', flush=True)

    @staticmethod
    def _parked(job):
        return (job['phase'] == 'pr_wait' and isinstance(job['message'], str)
                and job['message'].startswith(PARKED_PUBLICATION))

    def verify(self, job, check_control=None):
        try:
            desk._guard_stop(self.work)
            if job['phase'] == 'queued':
                if check_control is not None:
                    self._record_custody(job, 'prepared')
                if not self.change(job, 'checking'):
                    return
                job = {**job, 'phase': 'checking'}
            if upstream.terminal_step(job['gap']):
                self.settle(job, STEP_TERMINAL)
                return
            desk._guard_stop(self.work)
            ready = self._verify_with_custody(job, check_control)
            self.change(job, 'ready', ready=ready, message=None)
        except (desk._UpstreamStopped, publisher.CheckCancelled):
            return
        except publisher.Settled as exc:
            self.settle(job, str(exc))
        except publisher.Rejected as exc:
            phase = 'blocked' if job.get('provenance') == 'research' else 'repair'
            self.change(job, phase, message=str(exc)[-2000:])
        except publisher.CheckTimedOut as exc:
            if lifecycle.check_timed_out(self.work, job, str(exc), now=self.clock()):
                self._notice(job, 'check-timeout')
        except publisher.PublishError as exc:
            if check_control is not None and check_control.faulted:
                self._block_checker_fault(job, str(exc))
            else:
                self.change(job, 'blocked', message=str(exc))
        except LOCAL_FAILURE:
            self.change(job, 'blocked', message='Verifier infrastructure or local state failed; inspect the stage check log.')

    def _block_checker_fault(self, job, message):
        if lifecycle.block_check_fault(self.work, job, message, now=self.clock()):
            self._notice(job, 'blocked')
            return True
        return False

    def _can_write_remote(self, db, job, reserve=0):
        a = desk.require_unfenced_publication(self.work, job['gap'])
        if desk._latched_stop(db) or not db.execute('SELECT armed FROM intake').fetchone()[0]:
            return None
        current = db.execute(
            'SELECT l.expiry FROM lease l JOIN lead_job j ON j.lease=l.id '
            'WHERE l.id=? AND l.gap=? AND l.closed IS NULL AND l.expiry>? '
            'AND j.run=? AND j.revision=? AND j.source_sha=? AND j.base=? AND j.phase=? '
            'AND j.commit_sha IS ? AND j.pr IS ? AND NOT EXISTS '
            '(SELECT 1 FROM release_queue WHERE lease=l.id) AND NOT EXISTS '
            '(SELECT 1 FROM request WHERE lease=l.id AND outcome IS NULL)',
            (job['lease'], job['gap'], self.clock() + reserve, job['run'], job['revision'], job['source_sha'],
             job['base'], job['phase'], job['commit_sha'], job['pr']),
        ).fetchone()
        if current is None or job['lease'] in a['retired']:
            return None
        if (job.get('provenance') == 'research'
                and lifecycle._current_job(db, self.work, job, self.clock() + reserve) is None):
            return None
        return a

    def _final_beat(self, job):
        # Do not hold the desk lock during GitHub IO. pr_pending fences release,
        # not routine renewal or unrelated intake. The normal scheduler still owns their cadence.
        try:
            desk._guard_stop(self.work)
            with desk.writer(self.work) as db:
                a = self._can_write_remote(db, job)
                if a is None:
                    return False
                delay = desk._turn_at(db, a['not_before']) - self.clock()
                if delay > desk.SPACING:
                    return False
                if delay > 0:
                    # Reserve only the normal transport interval, not a long
                    # server cooldown. Intake cannot steal every final-beat turn.
                    time.sleep(delay)
                    desk._guard_stop(self.work)
                now = self.clock()
                if desk._schedule_plan(desk.status(self.work, now, _read_ref=False), now).blocker == 'release_queued':
                    return False
                code, message = desk.dispatch(db, argparse.Namespace(command='beat', gap=job['gap']),
                                              a, self.clock, self.transport)
                if code or not message.startswith(f'renewed {job["gap"]} until '):
                    if message != 'rate_limited':
                        print(f'lifecycle final_beat_failed {job["gap"]}', flush=True)
                    return False
                if self._can_write_remote(db, job, reserve=CREATE_RESERVE) is None:
                    return False
                return self.change(job, 'pr_pending', message=None)
        except desk._UncertainRequest as exc:
            # Safe request ID/disposition; the captured reply belongs to desk recovery.
            print(f'lifecycle final_beat_uncertain {job["gap"]}: {exc}', flush=True)
        except desk.DeskError as exc:
            if str(exc) != 'another desk command is in progress':
                raise
        return False

    def _mark_pending(self, job, message):
        if message != job['message'] and self.change(job, job['phase'], message=message):
            self._notice(job, 'reconcile', phase=job['phase'])

    def _confirm(self, job, number):
        if lifecycle.submitted(self.work, job, number, now=self.clock()):
            print(f'lifecycle submitted {job["gap"]} PR #{number}; release queued', flush=True)
        else:
            print(f'lifecycle confirmed {job["gap"]} PR #{number}; release not queued (inspect lease)', flush=True)

    def _before_write(self, job, read):
        # A fetch can discover STOP. Only the owner can observe/latch it, even
        # when the read failed or the preflight found the path already accepted.
        try:
            value = yield job, read
        except LOCAL_FAILURE:
            desk._guard_stop(self.work)
            raise
        desk._guard_stop(self.work)
        return value

    def _recheck_preflight(self, job, stage, pin):
        try:
            self.publish.recheck_preflight(self.work, job, job['ready'], stage, pin)
        finally:
            # Another fetch can discover STOP during the local compatibility
            # check, including when the assigned path has just landed.
            desk._guard_stop(self.work)

    def _read_ready(self, job, stage):
        pin = self.publish.preflight(self.work, job, job['ready'], stage)
        if upstream.terminal_step(job['gap']):
            return pin, True, None
        try:
            prior = own_publication.find_open(self.work, job['receipt'])
        except own_publication.Unverified as exc:
            raise publisher.PublishError('Earlier own publication unverified; no fork write attempted.') from exc
        return pin, False, prior

    def _record_fork_push(self, stage, job, trace):
        try:
            publisher.record_fork_push(self.work, stage, job, trace)
        except (OSError, publisher.PublishError):
            self._notice(job, 'fork-push-diagnostic-unavailable')

    def _push(self, job):
        stage = self.stage(job)
        pin, terminal, prior = yield from self._before_write(job, partial(self._read_ready, job, stage))
        if terminal:
            self.settle(job, STEP_TERMINAL)
            return
        desk.require_unfenced_publication(self.work, job['gap'])
        if prior is not None:
            self.settle(job, f'Exact earlier own PR #{prior.pr} remains open at {prior.head}; no new fork write.')
            return
        commit = self.publish.make_commit(self.work, job, job['ready'], stage)
        present = yield from self._before_write(job, partial(self.publish.find_push, self.work, job, commit))
        if type(present) is not bool:
            raise publisher.PublishError('fork readback did not establish exact ref status')
        self._recheck_preflight(job, stage, pin)
        # Only a successful read can reach reservation. Once reserved, only
        # this owner turn may send; every restarted turn does readback only.
        with desk._journal(desk._desk_directory(self.work)) as db:
            if self._can_write_remote(db, job) is None or not self.change(job, 'push_pending', commit_sha=commit):
                return
        pending = {**job, 'phase': 'push_pending', 'commit_sha': commit}
        if present:
            trace = publisher.ForkPushTrace(stage='preflight_read', outcome='confirmed', preflight_ref='present')
            self._record_fork_push(stage, pending, trace)
            self.change(pending, 'pushed', message=None)
            return
        trace = publisher.ForkPushTrace(stage='pre_send_guard', preflight_ref='absent')
        try:
            with desk._journal(desk._desk_directory(self.work)) as db:
                if self._can_write_remote(db, pending) is None:
                    self._mark_pending(pending, 'Publication guard changed after fork reservation; checking only the exact fork ref.')
                    return
            self.publish.send_push(self.work, pending, commit, trace=trace)
        except desk._UpstreamStopped:
            self._mark_pending(pending, 'Stopped after push reservation; checking only the exact fork ref.')
            return
        except LOCAL_FAILURE:
            pass  # Only exact readback can discharge the reservation.
        finally:
            # Preserve write diagnostics before yielding; cancellation or
            # restart can discard only the upcoming read, never replay a send.
            self._record_fork_push(stage, pending, trace)
        trace.stage = 'post_push_read'
        trace.final_ref = 'unknown'
        try:
            present = yield pending, partial(self.publish.find_push, self.work, pending, commit, prefer_rest=True)
        except LOCAL_FAILURE:
            present = None
        if present is not None:
            trace.final_ref = 'present' if present else 'absent'
        if present:
            trace.outcome = 'confirmed'
        self._record_fork_push(stage, pending, trace)
        if present:
            self.change(pending, 'pushed', message=None)
        else:
            self._mark_pending(pending, 'Push outcome uncertain; checking only the exact fork ref.')
            return RECOVERY_INTERVAL

    def _read_pr(self, job):
        commit = job['commit_sha']
        number = job['pr'] or self.publish.find_pr(self.work, job, commit)
        if number is not None:
            self.publish.confirm_pr(self.work, job, job['ready'], commit, number)
        return number

    def _read_pr_wait(self, job):
        pin = self.publish.preflight(self.work, job, job['ready'], self.stage(job))
        existing = self._read_pr(job)
        if existing is not None:
            return pin, existing, False
        if upstream.terminal_step(job['gap']):
            return pin, None, True
        if not self.publish.find_push(self.work, job, job['commit_sha'], prefer_rest=True):
            raise ValueError('verified ref no longer present on the fork')
        self.publish.confirm_actor()
        return pin, None, False

    def _create(self, job, state):
        if self._parked(job) or job['gap'] in state.get('pending_on_active', ()):
            return
        pin, existing, terminal = yield from self._before_write(job, partial(self._read_pr_wait, job))
        if existing is not None:
            if self.change(job, 'pr_pending', pr=existing):
                self._confirm({**job, 'phase': 'pr_pending', 'pr': existing}, existing)
            return
        if terminal:
            self._mark_pending(job, PARKED_PUBLICATION + STEP_TERMINAL)
            return
        self._recheck_preflight(job, self.stage(job), pin)
        if not self._final_beat(job):
            return READ_RETRY_INTERVAL
        pending = {**job, 'phase': 'pr_pending', 'message': None}
        try:
            desk._guard_stop(self.work)
            desk.require_unfenced_publication(self.work, job['gap'])
            number = self.publish.create_pr(self.work, pending, pending['commit_sha'])
            if self.change(pending, 'pr_pending', pr=number):
                pending = {**pending, 'pr': number}
                confirmed = yield pending, partial(self._read_pr, pending)
                self._confirm(pending, confirmed)
        except desk._UpstreamStopped:
            self._mark_pending(pending, 'Stopped after PR reservation; checking only the exact upstream head.')
            return RECOVERY_INTERVAL
        except LOCAL_FAILURE:
            self._mark_pending(pending, 'PR operation not verified; finding its exact head without another POST.')
            return RECOVERY_INTERVAL

    def _prepare_fork_recovery(self, job, *, unsent):
        return lifecycle._prepare_fork_recovery(self.work, Path(job['run']), job['revision'],
                                                job['source_sha'], job['commit_sha'], unsent=unsent, now=self.clock())

    def _reconcile_push(self, job):
        commit = job['commit_sha']
        try:
            recovery = self._prepare_fork_recovery(job, unsent=True)
        except (desk.DeskError, publisher.PublishError):
            recovery = None
        if recovery is None:
            present = yield job, partial(self.publish.find_push, self.work, job, commit, prefer_rest=True)
        else:
            result = yield job, partial(lifecycle._read_fork_recovery, recovery)
            present = lifecycle._fork_readback_present(recovery, result)
        if present:
            self.change(job, 'pushed', message=None)
            return
        # Absence is never authority to retry without the exact durable,
        # one-use not-sent trace and a guarded owner-side compare-and-swap.
        if recovery is not None:
            try:
                lifecycle._apply_fork_recovery(recovery, result, now=self.clock())
            except desk._UpstreamStopped:
                raise
            except (desk.DeskError, publisher.PublishError):
                pass
            else:
                self._notice(job, 'candidate-ready', recovery='unsent-fork', commit_sha=commit, fork_readback='absent')
                return
        self._mark_pending(job, 'No exact fork ref found. No automatic retry; Main must reconcile.')

    def _advance(self, job, state):
        """Owner-only writes, yielding one bounded read and its exact snapshot at a time."""
        phase = job['phase']
        if state['authority'] != 'authorized':
            return
        if phase not in (*UNCERTAIN, 'blocked') and not state['intake_armed']:
            if state['upstream_stop']:
                desk._observe_stop(self.work)
            return
        try:
            if phase not in UNCERTAIN:
                desk._guard_stop(self.work)
            if phase == 'ready':
                return (yield from self._push(job))
            if phase == 'pushed':
                self.change(job, 'pr_wait')
            elif phase == 'pr_wait':
                return (yield from self._create(job, state))
            elif phase == 'push_pending':
                yield from self._reconcile_push(job)
            elif phase == 'pr_pending':
                number = yield job, partial(self._read_pr, job)
                if number is not None:
                    self._confirm(job, number)
                else:
                    self._mark_pending(job, 'No exact upstream PR found. No automatic retry; Main must reconcile.')
            elif phase == 'blocked':
                # A guarded readback may journal 'pushed' while disarmed;
                # it cannot reserve or perform the next write.
                recovery = self._prepare_fork_recovery(job, unsent=False)
                result = yield job, partial(lifecycle._read_fork_recovery, recovery)
                lifecycle._apply_fork_recovery(recovery, result, now=self.clock())
                self._notice(job, 'fork-confirmed')
        except desk._UpstreamStopped:
            return
        except publisher.Settled as exc:
            if phase == 'ready':
                self.settle(job, str(exc))
            elif phase == 'pr_wait':
                self._mark_pending(job, PARKED_PUBLICATION + str(exc))
        except LOCAL_FAILURE as exc:
            if phase in UNCERTAIN:
                self._mark_pending(job, 'Could not confirm exact remote state; Main must reconcile.')
            elif phase in ('ready', 'pr_wait') and isinstance(exc, publisher.ReadUnavailable):
                self._mark_pending(job, str(exc))
                return READ_RETRY_INTERVAL
            elif phase != 'blocked':
                cause = str(exc) if isinstance(exc, publisher.PublishError) else 'Publication infrastructure or local state failed.'
                self.change(job, 'blocked', message=cause)

    def resolve_no_effect(self, run, evidence):
        """Record Main's independently established absence; never replay a remote write."""
        desk.require(evidence.strip() and len(evidence.encode()) <= 2048,
                     'provide short independent evidence that the write did not occur')
        desk.authority(self.work)
        with desk._desk_lock(self.work, 'lifecycle.lock', 'stop and reconcile the lifecycle runner first'):
            job = next((job for job in lifecycle.jobs(self.work, now=self.clock())
                        if Path(job['run']) == run and (job['phase'] in UNCERTAIN or self._parked(job))), None)
            desk.require(job is not None, 'expected one live exact run with a pending write or parked PR')
            commit = job['commit_sha']
            if job['phase'] == 'push_pending':
                effect = self.publish.find_push(self.work, job, commit)
            else:
                effect = job['pr'] or self.publish.find_pr(self.work, job, commit)
            desk.require(not effect, 'an exact remote result is recorded or present; reconcile it, do not discard it')
            disposition = 'Operator confirmed no PR created: ' if self._parked(job) else 'Operator confirmed no effect: '
            desk.require(self.change(job, 'blocked', message=disposition + evidence),
                         'exact run changed during reconciliation')

    @staticmethod
    def _check_identity(job):
        return job['run'], job['revision'], job['source_sha']

    @classmethod
    def _publication_key(cls, job):
        return cls._journal_key(job), job['phase']

    def _publication_step(self, pool, job, steps, recovery, future=None):
        try:
            if future is None:
                snapshot, read = next(steps)
            else:
                try:
                    result = future.result()
                except LOCAL_FAILURE as exc:
                    snapshot, read = steps.throw(exc)
                else:
                    snapshot, read = steps.send(result)
        except StopIteration as done:
            delay = done.value
            if job['phase'] in (*UNCERTAIN, 'blocked'):
                delay = max(delay or 0, RECOVERY_INTERVAL)
            if delay:
                recovery[self._publication_key(job)] = self.clock() + delay
            return None
        return snapshot, steps, pool.submit(read)

    def _terminal_notice(self, job, *, checker_reaped=False):
        self._notice(job, 'terminal', release='queued', evidence='desk/step HTTP 200 exact gap not_open',
                     generation=self._generation(job), checker_reaped=checker_reaped)

    @staticmethod
    def _generation(job):
        return sha256(job['lease'].encode('ascii')).hexdigest()

    def _cancel_ended_checks(self, seen, checking, reaped, now):
        current = set()
        events = [(lifecycle.ended_dispatches(self.work, now=now), False)]
        if checking or reaped:
            events.append((lifecycle.ended_research_checks(self.work, now=now), True))
        for grants, research in events:
            for job, state, evidence in grants:
                lease = job['lease']
                check = self._check_identity(job)
                owned = checking.get(lease)
                if research and not ((owned is not None and owned[0] == check) or reaped.get(lease) == check):
                    continue
                identity = lease, state
                current.add(identity)
                if identity not in seen:
                    self._notice(job, 'grant-ended', state=state, evidence=evidence,
                                 expiry=job['expiry'], generation=self._generation(job))
                    if owned is not None and owned[0] == check:
                        owned[1].requested.set()
                if research and owned is None and reaped.get(lease) == check:
                    lifecycle.finish_ended_research_check(self.work, job, now=now)
        return current

    def _cancel_requested_checks(self, jobs, checking, reaped):
        pending = {}
        for job in jobs:
            if job['phase'] != lifecycle.CHECK_CANCELLING:
                continue
            lease = job['lease']
            identity = self._check_identity(job)
            owned = checking.get(lease)
            if owned is not None and owned[0] == identity:
                owned[1].requested.set()
                if owned[1].faulted and owned[1].child_running:
                    self._mark_custody_incident(job)
                continue
            record = self._read_custody(job)
            if (reaped.get(lease) == identity
                    or (record is not None and self._known_no_checker(job, record))):
                if lifecycle.finish_check_cancel(self.work, job, now=self.clock()):
                    if job['reason'] == 'other':
                        self._terminal_notice(job, checker_reaped=True)
                    else:
                        self._notice(job, 'repair')
                else:
                    pending[lease] = identity
            elif record is None or not record['incident']:
                self._mark_custody_incident(job)
        return pending

    @staticmethod
    def _resource_notice(topic, payload):
        try:
            print(f'lifecycle {topic} ' + json.dumps(payload, separators=(',', ':')), flush=True)
        except OSError:
            pass  # Checker admission must not depend on notice delivery.

    def run(self, check_slots=CHECK_SLOTS):
        with desk._desk_lock(self.work, 'lifecycle.lock', 'another lifecycle runner is active'):
            admission = self.checker_resources
            unresolved, prior_faults, prior_cancelled = checker_admission.scan_custody(
                self.work / 'verify' / 'lifecycle')
            workers = check_slots
            if admission is not None:
                workers = (checker_admission.CHECKER_ONLY_SLOTS if admission.checker_only
                           else checker_admission.MAX_SLOTS)
                admission.unresolved_prior_custody = unresolved
            with ThreadPoolExecutor(workers + PUBLICATION_READ_SLOTS + 1) as pool:
                checking = {}
                reservations = {}
                last_resources = None
                reaped = {}
                publication_reads = {}
                read_not_before = 0
                ended = set()
                recovery = {}
                publication_turns = {}
                publication_sequence = 0
                next_survey = 0
                targets = iter(())
                probe = None
                previous_stop = None
                decoder = ('queued', 'checking')
                if admission is None:
                    print(f'lifecycle ready ({check_slots} check slots)', flush=True)
                else:
                    print('lifecycle ready (opt-in checker resource policy)', flush=True)
                if unresolved and admission is None:
                    self._resource_notice('checker-resource maintenance fault',
                                          {'reason': 'unresolved prior verifier unit; new checks held'})
                while True:
                    for lease, (identity, control, future) in tuple(checking.items()):
                        if future.done() and not control.child_running:
                            future.result()
                            if not control.child_running and not control.faulted:
                                reaped[lease] = identity
                            del checking[lease]
                            reservations.pop(lease, None)
                    ended = self._cancel_ended_checks(ended, checking, reaped, self.clock())
                    # Consume each positive reply before the next lookup. No desk
                    # transport, checker or publication slot is used for these GETs.
                    if probe is not None and probe[1].done():
                        target, result = probe
                        probe = None
                        try:
                            if result.result():
                                owned = checking.get(target['lease'])
                                if lifecycle.apply_terminal(
                                        self.work, target, now=self.clock(),
                                        owned_check=owned is not None and owned[0] == self._check_identity(target)):
                                    self._terminal_notice(target)
                        except LOCAL_FAILURE:
                            self._notice(target, 'terminal-monitor fault')
                    # Read after reaping so a completed check cannot be relaunched
                    # from a snapshot taken before its final journal transition.
                    now = self.clock()
                    jobs = lifecycle.jobs(self.work, now=now, include_publication_read_blocks=True)
                    if prior_faults:
                        current = []
                        for job in jobs:
                            key = self._custody_key(job)
                            if key in prior_faults and job['phase'] in (*decoder, lifecycle.CHECK_CANCELLING):
                                if self._block_checker_fault(job, prior_faults[key]):
                                    del prior_faults[key]
                            else:
                                current.append(job)
                        jobs = current
                    if prior_cancelled:
                        for job in jobs:
                            if job['phase'] != lifecycle.CHECK_CANCELLING:
                                continue
                            key = self._custody_key(job)
                            if key in prior_cancelled:
                                lease = job['lease']
                                record = self._read_custody(job)
                                if lease not in checking and (record is None or record['state'] is None):
                                    reaped[lease] = self._check_identity(job)
                                prior_cancelled.remove(key)
                    reaped = self._cancel_requested_checks(jobs, checking, reaped)
                    active = {self._publication_key(job) for job in jobs}
                    recovery = {key: until for key, until in recovery.items() if key in active}
                    state = desk.status(self.work, now) if jobs else {}
                    stopped = state.get('upstream_stop')
                    pending = set(state.get('pending_on_active', ()))
                    if stopped and stopped != previous_stop:
                        desk._observe_stop(self.work)
                    previous_stop = stopped
                    # The owner, not the worker holding this disconnected job
                    # snapshot, decides whether the exact observation still
                    # belongs to a live generation and may advance it.
                    current = {job['lease']: job for job in jobs}
                    completed = []
                    for lease, (snapshot, steps, future) in publication_reads.items():
                        if future.done():
                            error = future.exception()
                            throttled = isinstance(error, publisher.ReadUnavailable) and error.retry_after is not None
                            if throttled:
                                read_not_before = max(read_not_before,
                                                      now + max(READ_RETRY_INTERVAL, error.retry_after))
                            completed.append((lease, snapshot, steps, future, throttled))
                    for lease, snapshot, steps, future, throttled in completed:
                        phase = snapshot['phase']
                        if (current.get(lease) != snapshot or state.get('authority') != 'authorized'
                                or (phase not in (*UNCERTAIN, 'blocked') and
                                    (not state['intake_armed'] or snapshot['gap'] in pending))):
                            del publication_reads[lease]
                            steps.close()
                        elif throttled or now >= read_not_before:
                            resumed = self._publication_step(pool, snapshot, steps, recovery, future)
                            if resumed is None:
                                del publication_reads[lease]
                                # This tick's job snapshot predates the owner
                                # turn. Never relaunch from it.
                                del current[lease]
                            else:
                                publication_reads[lease] = resumed
                    if admission is not None and admission.refresh():
                        self._resource_notice('checker-resource maintenance fault',
                                              {'reason': 'invalid config; retaining last valid policy if present'})
                    if not stopped and probe is None:
                        target = next(targets, None)
                        if target is None and monotonic() >= next_survey:
                            next_survey = monotonic() + TERMINAL_INTERVAL
                            try:
                                targets = iter(lifecycle.terminal_targets(self.work, now=now))
                            except LOCAL_FAILURE:
                                print('lifecycle terminal-monitor fault: held snapshot unavailable', flush=True)
                            target = next(targets, None)
                        if target is not None:
                            probe = target, pool.submit(upstream.terminal_step, target['gap'])
                    if not stopped and not unresolved:
                        for job in jobs:
                            if job['phase'] not in decoder or job['lease'] in checking:
                                continue
                            if job['phase'] == 'checking':
                                record = self._read_custody(job)
                                if (record is not None and record['state'] is not None
                                        and not self._known_no_checker(job, record)):
                                    if not record['incident']:
                                        self._mark_custody_incident(job)
                                    continue
                            if admission is None:
                                if len(checking) >= check_slots:
                                    break
                                resources = None
                            else:
                                resources = admission.next_resources(reservations.values())
                                if resources is None:
                                    break
                            if prior_cancelled:
                                # An older reaped attempt cannot prove a new one has stopped.
                                prior_cancelled.discard(self._custody_key(job))
                            control = publisher.CheckControl()
                            if admission is not None:
                                control.resources = resources
                                reservations[job['lease']] = resources
                            checking[job['lease']] = (self._check_identity(job), control,
                                                      pool.submit(self.verify, job, control))
                    if (len(publication_reads) < PUBLICATION_READ_SLOTS and now >= read_not_before
                            and state.get('authority') == 'authorized'):
                        candidates = [
                            job for lease, job in current.items()
                            if lease not in publication_reads and recovery.get(self._publication_key(job), 0) <= now
                            and (job['phase'] in UNCERTAIN
                                 or (not stopped and job['phase'] in ('ready', 'pushed', 'pr_wait', 'blocked')
                                     and (state['intake_armed'] or job['phase'] == 'blocked')
                                     and job['gap'] not in pending and job['lease'] not in checking
                                     and not self._parked(job)))
                        ]
                        current_publications = {self._check_identity(job) for job in jobs}
                        publication_turns = {key: turn for key, turn in publication_turns.items()
                                             if key in current_publications}
                        if candidates:
                            job = min(candidates, key=lambda item:
                                      publication_turns.get(self._check_identity(item), -1))
                            publication_sequence += 1
                            publication_turns[self._check_identity(job)] = publication_sequence
                            started = self._publication_step(pool, job, self._advance(job, state), recovery)
                            if started is not None:
                                publication_reads[job['lease']] = started
                    if admission is not None:
                        resources = admission.state(reservations.values())
                        if resources != last_resources:
                            self._resource_notice('checker-resource state', resources)
                            last_resources = resources
                    time.sleep(1)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    run = sub.add_parser(
        'run', help='process queued completions under current authority',
        epilog='Publish changes to a private resource config by fsyncing a same-directory temporary file, '
               'renaming it over the config, and fsyncing the directory. Never update the file in place.')
    limits = run.add_mutually_exclusive_group()
    limits.add_argument('--check-slots', type=int, choices=range(1, MAX_CHECK_SLOTS + 1), default=CHECK_SLOTS,
                        help=f'independent isolated checks; publication has its own slot (default: {CHECK_SLOTS})')
    limits.add_argument('--checker-resource-config', type=Path,
                        help='opt in to private checker + diagnostic policy (up to 8 configured slots)')
    limits.add_argument('--checker-only-resource-config', type=Path,
                        help='opt in to capped baseline checks only (up to 2 slots; no diagnostic protection)')
    sub.add_parser('status', help='inspect recent redacted runs and phase timings')
    sub.add_parser('check-runtime', help='check pinned runtime layout and trusted tool PATH without opening the desk')
    sub.add_parser('warm-object-cache', help='seed the verifier cache from the trusted local accepted ref')
    retry = sub.add_parser('retry-check', help='requeue a frozen candidate blocked before publication (Main only)')
    retry.add_argument('run', type=Path)
    retry.add_argument('--revision', required=True, type=int)
    retry.add_argument('--pin', help='forward recheck of a locally ready candidate before a fork write')
    replace = sub.add_parser('replace-queued', help='replace the original lead’s known-invalid queued bytes (Main only)')
    replace.add_argument('run', type=Path)
    replace.add_argument('--revision', required=True, type=int)
    replace.add_argument('--sha256', required=True, help='SHA-256 of the exact queued bytes')
    replace.add_argument('--filename', required=True, help='corrected candidate basename in assigned scratch')
    replace.add_argument('--replacement-sha256', required=True, help='SHA-256 of the corrected bytes')
    cancel = sub.add_parser('cancel-check', help='stop one operator-invalidated active check (Main only)')
    cancel.add_argument('run', type=Path)
    cancel.add_argument('--revision', required=True, type=int)
    cancel.add_argument('--sha256', required=True, help='SHA-256 of the exact active frozen bytes')
    cancel.add_argument('--evidence', required=True, help='short reason for invalidation: candidate defect or exact accepted path')
    resolve = sub.add_parser('resolve-no-effect', help='record affirmative no-write evidence without replay')
    resolve.add_argument('run', type=Path)
    resolve.add_argument('--evidence', required=True)
    reconcile = sub.add_parser('reconcile-blocked-push', help='read back one exact blocked fork ref (Main only)')
    reconcile.add_argument('run', type=Path)
    reconcile.add_argument('--revision', required=True, type=int)
    reconcile.add_argument('--sha256', required=True, help='SHA-256 of the frozen candidate')
    reconcile.add_argument('--commit', required=True, help='full recorded publication commit SHA')
    unsent = sub.add_parser('recover-unsent-push', help='restore one proven unsent fork reservation to ready (Main only)')
    unsent.add_argument('run', type=Path)
    unsent.add_argument('--revision', required=True, type=int)
    unsent.add_argument('--sha256', required=True, help='SHA-256 of the frozen candidate')
    unsent.add_argument('--commit', required=True, help='full reserved publication commit SHA')
    args = p.parse_args()
    try:
        if args.command == 'check-runtime':
            publisher.check_runtime(desk.WORK)
            print('lifecycle runtime available')
            return
        if args.command == 'warm-object-cache':
            try:
                base = publisher._base(desk.WORK)
                publisher._accepted_objects(desk.WORK, base)
            except publisher.PublishError as exc:
                p.exit(1, f'verifier object cache warmup failed: {exc}\n')
            except LOCAL_FAILURE:
                p.exit(1, 'verifier object cache warmup failed: check local checkout and cache access\n')
            print('verifier accepted-object cache warmed')
            return
        if args.command == 'status':
            print(json.dumps(lifecycle.inventory(desk.WORK)))
            return
        if args.command == 'retry-check':
            print(json.dumps(lifecycle.retry_check(desk.WORK, args.run, args.revision, pin=args.pin)))
            return
        if args.command == 'replace-queued':
            print(json.dumps(lifecycle.replace_queued(desk.WORK, args.run, args.revision, args.sha256,
                                                     args.filename, args.replacement_sha256)))
            return
        if args.command == 'cancel-check':
            print(json.dumps(lifecycle.request_check_cancel(desk.WORK, args.run, args.revision, args.sha256,
                                                            args.evidence)))
            return
        if args.command == 'reconcile-blocked-push':
            print(json.dumps(lifecycle.reconcile_blocked_push(desk.WORK, args.run, args.revision,
                                                               args.sha256, args.commit)))
            return
        if args.command == 'recover-unsent-push':
            print(json.dumps(lifecycle.recover_unsent_push(desk.WORK, args.run, args.revision,
                                                           args.sha256, args.commit)))
            return
        runner = Runner(desk.WORK)
        if args.command == 'resolve-no-effect':
            runner.resolve_no_effect(args.run.absolute(), args.evidence)
            return
        desk.authority(desk.WORK)
        if args.checker_resource_config is not None:
            runner.checker_resources = checker_admission.Admission(args.checker_resource_config)
        elif args.checker_only_resource_config is not None:
            runner.checker_resources = checker_admission.Admission(args.checker_only_resource_config, checker_only=True)
        runner.run(args.check_slots)
    except LOCAL_FAILURE as exc:
        p.exit(1, f'lifecycle stopped: {exc}\n')


if __name__ == '__main__':
    main()
