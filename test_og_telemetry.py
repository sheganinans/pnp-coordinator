import asyncio
import json
from pathlib import Path
import stat
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from og_runtime.supervisor import Journal, Supervisor, atomic
from og_runtime.telemetry import _Publisher


_TASK = 'a' * 64
_UNTIL = 4_000_000_000_000


def _success(**payload):
    return {'returncode': 0, 'failure': None, 'uncertain': False, 'payload': payload}


def _held():
    return _success(account={'signed-in': True}, takes=[{'task': _TASK, 'until': _UNTIL}])


class SupervisorTelemetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = root / 'config.json'
        self.owner = Supervisor(root, root / 'og-home', self.config)
        self.owner.journal = Journal(root)
        self.addCleanup(self.owner.journal.db.close)
        self.owner.controls = root / 'controls'
        self.owner.controls.mkdir(mode=0o700)
        self.owner.status_limit = asyncio.Semaphore(0)
        self.owner.renew_limit = asyncio.Semaphore(0)
        self.owner.write_limit = asyncio.Semaphore(0)
        self.addAsyncCleanup(self.cancel_jobs)

    async def cancel_jobs(self):
        jobs = [job.future for jobs in self.owner.operations.values() for job in jobs.values()]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    def row(self, index, state, **fields):
        agent, aid = f'proof-{index:04d}', f'{index:032x}'
        self.owner._save(agent, {}, 'fixture', state=state, admission=aid, generation='staged', started_ns=1, **fields)
        return agent, aid

    def sample(self, observed_at=None):
        return self.owner._telemetry_snapshot(time.time() if observed_at is None else observed_at, time.monotonic())

    def assert_lane(self, lane, queued, running):
        self.assertEqual((lane['queued'], lane['running']), (queued, running))
        if queued:
            self.assertGreaterEqual(lane['oldest_queued_seconds'], 0)
            self.assertGreaterEqual(lane['oldest_seconds'], lane['oldest_queued_seconds'])
        else:
            self.assertIsNone(lane['oldest_queued_seconds'])
        if queued or running:
            self.assertGreaterEqual(lane['oldest_seconds'], 0)
        else:
            self.assertIsNone(lane['oldest_seconds'])

    async def test_admission_sample_predicts_multiple_reservations_with_fences_and_retries(self):
        self.row(1, 'review')
        self.row(2, 'idle', retry_at=time.time() + 300)
        self.row(3, 'closed', unresolved={'opaque': {'args': ['wait']}})
        self.row(5, 'idle', retry_at=0)
        self.row(8, 'halted')  # already charged even though outside the configured identity range
        config = {'armed': True, 'slots': 7, 'admission_slots': 2}
        atomic(self.config, config)
        self.owner.config_values.update(config)
        entered = []

        async def wait(agent, aid, args, timeout, job):
            entered.append(agent)
            await asyncio.Future()

        self.enterContext(patch.object(self.owner, '_call', wait))
        self.enterContext(patch.object(self.owner.store, 'active', return_value=SimpleNamespace(id='staged')))
        self.assertEqual(self.sample()['admission'],
                         {'configured': 7, 'charged': 1, 'headroom': 6, 'reusable': 4, 'available': 2,
                          'acquiring': 0, 'acquisition_limit': 2, 'armed': True, 'gate': 'open',
                          'blocked': {'state': 1, 'retry': 1, 'work': 1}})
        self.owner._tick()
        sample = self.sample()
        self.assertEqual(sample['admission']['gate'], 'acquisition-limit')
        self.assertEqual(sample['admission']['available'], 0)
        self.assert_lane(sample['lanes']['admission'], 2, 0)
        later = self.owner._telemetry_snapshot(time.time() + 600, time.monotonic() + 5)
        self.assertGreaterEqual(later['lanes']['admission']['oldest_queued_seconds'], 5)
        self.assertLess(later['lanes']['admission']['oldest_queued_seconds'], 600)
        await asyncio.sleep(0)
        self.assertEqual(entered, ['proof-0004', 'proof-0005'])
        self.assert_lane(self.sample()['lanes']['admission'], 0, 2)
        atomic(self.config, config | {'slots': 1, 'admission_slots': 1})
        self.owner._tick()
        sample = self.sample()
        self.assertEqual((sample['admission']['gate'], sample['admission']['headroom']), ('worker-limit', 0))
        self.assert_lane(sample['lanes']['admission'], 0, 2)

    async def test_global_gates_prevent_reservations_and_retry_generation_activation(self):
        atomic(self.config, {'armed': False, 'slots': 1})
        active = self.enterContext(patch.object(self.owner.store, 'active', return_value=None))
        self.owner._tick()
        self.assertEqual(self.sample()['admission']['gate'], 'unarmed')
        atomic(self.config, {'armed': True, 'slots': 0})
        self.owner._tick()
        self.assertEqual(self.sample()['admission']['gate'], 'config-error')
        agent, _ = self.row(1, 'review')
        atomic(self.config, {'armed': True, 'slots': 1})
        self.owner._tick()
        self.assertEqual(self.sample()['admission']['gate'], 'no-reusable')
        active.assert_not_called()
        self.owner._save(agent, self.owner.rows[agent], 'fixture', state='idle')
        with self.assertRaisesRegex(ValueError, 'no active generation'):
            self.owner._tick()
        self.assertEqual(self.sample()['admission']['gate'], 'generation-unavailable')
        self.assertEqual(self.sample()['admission']['available'], 0)
        active.return_value = SimpleNamespace(id='staged')
        self.enterContext(patch.object(self.owner, '_admit', side_effect=self.wait_forever))
        self.owner._tick()
        self.assertEqual(self.sample()['admission']['gate'], 'worker-limit')
        await asyncio.sleep(0)

    async def wait_forever(self, *args):
        await asyncio.Future()

    async def test_status_renew_and_write_move_to_running_only_on_semaphore_acquisition(self):
        release = asyncio.Event()
        entered = asyncio.Queue()

        async def call(agent, aid, args, timeout, job):
            entered.put_nowait(args[0])
            await release.wait()
            if args[0] == 'status':
                return _held()
            if args[0] == 'renew':
                return _success(cause='pnp', task=_TASK, lease={'until': _UNTIL + 1})
            return _success(cause='pnp', task=_TASK)

        self.enterContext(patch.object(self.owner, '_call', call))
        status_agent, status_aid = self.row(1, 'halted', task=_TASK, until=_UNTIL, lease_status='held')
        renew_agent, renew_aid = self.row(2, 'running', task=_TASK, until=_UNTIL, lease_status='held')
        write_agent, write_aid = self.row(3, 'running', task=_TASK, until=_UNTIL, lease_status='held')
        jobs = [self.owner._start(status_agent, status_aid, 'status', 'status',
                                  lambda job: self.owner._status(status_agent, status_aid, job)),
                self.owner._start(renew_agent, renew_aid, 'renew', 'renew',
                                  lambda job: self.owner._renew(renew_agent, renew_aid, job)),
                self.owner._start(write_agent, write_aid, 'action', 'drop', lambda job: self.owner._execute_action(
                    write_agent, write_aid, 'action', ['drop', _TASK], job))]
        await asyncio.sleep(0)
        for name in ('status', 'renew', 'write'):
            self.assert_lane(self.sample()['lanes'][name], 1, 0)
        for limiter in (self.owner.status_limit, self.owner.renew_limit, self.owner.write_limit):
            limiter.release()
        self.assertEqual({await asyncio.wait_for(entered.get(), 1) for _ in jobs}, {'status', 'renew', 'drop'})
        for name in ('status', 'renew', 'write'):
            self.assert_lane(self.sample()['lanes'][name], 0, 1)
        release.set()
        await asyncio.gather(*jobs)
        for name in ('status', 'renew', 'write'):
            self.assert_lane(self.sample()['lanes'][name], 0, 0)

    async def test_checker_types_track_queued_and_running_jobs_when_saturated(self):
        self.owner.config_values['checker_slots'] = 2
        entered = asyncio.Queue()
        releases = [asyncio.Event() for _ in range(5)]

        async def mutate(agent, row, channel, args, job, digest):
            index = int(agent.rsplit('-', 1)[1]) - 1
            entered.put_nowait(index)
            await releases[index].wait()
            return _success()

        self.enterContext(patch.object(self.owner, '_mutate_action', mutate))
        proof = ['check', _TASK]
        split = ['add', _TASK, '--split', 'split.json']

        def start(index, args):
            agent, aid = self.row(index + 1, 'running', task=_TASK, until=_UNTIL, lease_status='held')
            return self.owner._start(agent, aid, 'action', args[0], lambda job: self.owner._execute_action(
                agent, aid, 'action', args, job))

        jobs = [start(index, args) for index, args in enumerate((split, split, proof, split, proof))]
        await asyncio.wait_for(entered.get(), 1)
        await asyncio.wait_for(entered.get(), 1)
        sample = self.sample()
        self.assert_lane(sample['lanes']['check'], 3, 2)
        self.assertEqual(sample['checker_types'], {'proof': {'queued': 2, 'running': 0},
                                                  'split': {'queued': 1, 'running': 2},
                                                  'other': {'queued': 0, 'running': 0}})

        releases[0].set()
        await jobs[0]
        self.assertEqual(await asyncio.wait_for(entered.get(), 1), 2)
        sample = self.sample()
        self.assert_lane(sample['lanes']['check'], 2, 2)
        self.assertEqual(sample['checker_types'], {'proof': {'queued': 1, 'running': 1},
                                                  'split': {'queued': 1, 'running': 1},
                                                  'other': {'queued': 0, 'running': 0}})

    async def test_recovered_checker_cleanup_charge_is_not_a_running_check(self):
        prior_agent, _ = self.row(1, 'running', task=_TASK, until=_UNTIL, lease_status='held')
        self.owner._intent(prior_agent, self.owner.rows[prior_agent], 'action', ['check', _TASK])
        self.owner._recover()
        self.owner.config_values['checker_slots'] = 1
        agent, aid = self.row(2, 'running', task=_TASK, until=_UNTIL, lease_status='held')
        entered, release = asyncio.Event(), asyncio.Event()

        async def call(*args):
            entered.set()
            await release.wait()
            return _success(cause='pnp', receipt={})

        self.enterContext(patch.object(self.owner, '_call', call))
        check = self.owner._start(agent, aid, 'action', 'check', lambda job: self.owner._execute_action(
            agent, aid, 'action', ['check', _TASK], job))
        await asyncio.sleep(0)
        sample = self.sample()
        self.assert_lane(sample['lanes']['check'], 1, 0)
        self.assertEqual(sample['lanes']['check']['limit'], 1)
        self.assertEqual(sample['checker_types'], {'proof': {'queued': 1, 'running': 0},
                                                  'split': {'queued': 0, 'running': 0},
                                                  'other': {'queued': 0, 'running': 0}})
        self.assertEqual(sample['attention']['checker_cleanup_unknown'], 1)
        self.assertEqual(sample['attention']['uncertain_actions'], 1)
        self.assertIsNone(sample['attention']['oldest_uncertain_seconds'])
        self.assertNotIn('uncertain_since_ms', self.owner.journal.rows()[prior_agent])
        self.owner.config_values['checker_slots'] = 2
        await asyncio.wait_for(entered.wait(), 1)
        self.assert_lane(self.sample()['lanes']['check'], 0, 1)
        release.set()
        await check
        self.assert_lane(self.sample()['lanes']['check'], 0, 0)

    async def test_claimed_controls_and_resume_launch_expose_actual_sublanes(self):
        agent, aid = self.row(1, 'halted', task=_TASK, until=_UNTIL, lease_status='held', session='retained.jsonl')
        claim = self.owner.controls / ('a' * 32 + '.json')
        atomic(claim, {'agent': agent, 'task': _TASK, 'verb': 'resume'})
        status, ready, launch, done = (asyncio.Event() for _ in range(4))

        async def call(*args):
            status.set()
            await ready.wait()
            return _held()

        async def worker_launch(*args, **kwargs):
            launch.set()
            await done.wait()

        self.enterContext(patch.object(self.owner, '_call', call))
        self.enterContext(patch.object(self.owner, '_session', return_value='retained.jsonl'))
        self.enterContext(patch.object(self.owner, '_launch', side_effect=worker_launch))
        self.owner._controls()
        self.assert_lane(self.sample()['lanes']['control'], 1, 0)
        future = self.owner.operations[aid]['control'].future
        await asyncio.sleep(0)
        lanes = self.sample()['lanes']
        self.assert_lane(lanes['control'], 0, 1)
        self.assert_lane(lanes['status'], 1, 0)
        self.assert_lane(lanes['launch'], 0, 0)
        self.owner.status_limit.release()
        await asyncio.wait_for(status.wait(), 1)
        self.assert_lane(self.sample()['lanes']['status'], 0, 1)
        ready.set()
        await asyncio.wait_for(launch.wait(), 1)
        lanes = self.sample()['lanes']
        self.assert_lane(lanes['control'], 0, 1)
        self.assert_lane(lanes['status'], 0, 0)
        self.assert_lane(lanes['launch'], 0, 1)
        done.set()
        await future
        self.assert_lane(self.sample()['lanes']['control'], 0, 0)
        self.assert_lane(self.sample()['lanes']['launch'], 0, 0)

    async def test_attention_uses_live_lease_evidence_and_durable_uncertainty_transition(self):
        self.row(1, 'running', task=_TASK, until=1_060_000, lease_status='held')
        self.row(2, 'halted', task=_TASK, until=1_061_000, lease_status='held')
        self.row(3, 'closing', task=_TASK, until=900_000, lease_status='gone', lease_gone=True)
        self.row(4, 'halted', task=_TASK, until=1_000_000, lease_status='held')
        agent, aid = self.row(5, 'halted', task=_TASK, until=1_020_000, lease_status='held')
        self.owner.status_limit.release()
        response = self.enterContext(patch.object(self.owner, '_call', return_value={
            'returncode': 1, 'failure': 'unknown', 'uncertain': False, 'payload': None}))

        async def readback(now):
            with patch('og_runtime.supervisor._ms', return_value=now):
                await self.owner._start(agent, aid, 'status', 'status', lambda job: self.owner._status(agent, aid, job))

        await readback(998_000)
        await readback(999_000)
        self.owner.rows = self.owner.journal.rows()
        self.assertEqual(self.sample(1000.)['attention'],
                         {'uncertain_slots': 1, 'uncertain_actions': 0, 'oldest_uncertain_seconds': 2.,
                          'due_soon': 1, 'overdue': 1, 'nearest_expiry_seconds': 60., 'checker_cleanup_unknown': 0})
        response.return_value = _held()
        await readback(1_001_000)
        self.assertNotIn('uncertain_since_ms', self.owner.journal.rows()[agent])
        self.assertIsNone(self.sample(1001.)['attention']['oldest_uncertain_seconds'])


class SupervisorPublicationTests(unittest.TestCase):
    def test_slow_failed_sample_does_not_queue_writes_and_next_sample_is_private(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner = Supervisor(root, root / 'og-home', root / 'unused-config.json')
        owner.rows['sensitive-agent'] = {'admission': 'sensitive-admission', 'state': 'uncertain',
                                        'task': 'sensitive-task', 'reason': 'sensitive-credentials'}
        target = root / 'supervisor-telemetry.json'
        entered, release = Event(), Event()
        writes = []

        def write(path, sample):
            writes.append(sample['observed_at'])
            if sample['observed_at'] == 100.:
                entered.set()
                release.wait(timeout=2)
                raise OSError('unavailable')
            atomic(path, sample)

        publisher = _Publisher(target, write)
        clock = SimpleNamespace(wall=100., mono=0.)
        times = SimpleNamespace(time=lambda: clock.wall, monotonic=lambda: clock.mono)
        with patch('og_runtime.telemetry.time', times):
            publisher.poll(owner._telemetry_snapshot)
            first = publisher.thread
            try:
                self.assertTrue(entered.wait(timeout=1))
                clock.wall, clock.mono = 105., 5.
                publisher.poll(owner._telemetry_snapshot)
                self.assertIs(publisher.thread, first)
                self.assertFalse(target.exists())
            finally:
                release.set()
                first.join(timeout=1)
            clock.wall, clock.mono = 110., 10.
            publisher.poll(owner._telemetry_snapshot)
            publisher.thread.join(timeout=1)
        self.assertEqual(writes, [100., 110.])
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        content = target.read_text()
        self.assertNotIn('sensitive-', content)
        published = json.loads(content)
        self.assertEqual((published['version'], published['observed_at']), (1, 110.))
        self.assertEqual(published['attention']['uncertain_slots'], 1)
        self.assertIsNone(published['attention']['oldest_uncertain_seconds'])
