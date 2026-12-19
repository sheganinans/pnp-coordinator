import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from og_runtime.supervisor import Journal, Supervisor, atomic


_TASK = 'a' * 64
_UNTIL = 4_000_000_000_000
_WAIT = ['wait', '--timeout', '60']


def _success(**fields):
    return {'returncode': 0, 'failure': None, 'uncertain': False, 'payload': fields}


def _landed():
    return _success(cause='pnp', task=_TASK, lease={'until': _UNTIL}, pack={},
                    file='draft', closure_dir='closure')


class IntakeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config_path = root / 'config.json'
        self.owner = Supervisor(root / 'owner', root / 'og-home', self.config_path)
        self.owner.journal = Journal(self.owner.root)
        self.addCleanup(self.owner.journal.db.close)
        self.owner.controls = self.owner.root / 'controls'
        self.owner.controls.mkdir(mode=0o700)
        self.generation = self.enterContext(patch.object(self.owner.store, 'active',
                                                        return_value=SimpleNamespace(id='original')))
        self.enterContext(patch.object(self.owner, '_call', self.wait_command))
        self.calls = []
        self.waits = {}
        self.addAsyncCleanup(self.cancel_jobs)

    async def cancel_jobs(self):
        futures = [job.future for jobs in self.owner.operations.values() for job in jobs.values()]
        for future in futures:
            future.cancel()
        await asyncio.gather(*futures, return_exceptions=True)

    async def wait_command(self, agent, aid, args, timeout, job):
        self.assertEqual(args, _WAIT)
        self.assertEqual(timeout, 150)
        self.assertEqual(job.kind, 'wait')
        row = self.owner.journal.rows()[agent]
        self.assertEqual(row['admission'], aid)
        self.assertEqual(row['pending']['admission']['args'], _WAIT)
        self.assertNotIn(agent, self.live_waits())
        self.calls.append((agent, aid))
        self.waits[agent] = asyncio.get_running_loop().create_future()
        return await self.waits[agent]

    def configure(self, slots, **limits):
        atomic(self.config_path, {'armed': True, 'slots': slots, **limits})

    async def tick(self):
        self.owner._tick()
        # Let scheduled jobs reach the fake native boundary without wall-clock sleeps.
        await asyncio.sleep(0)

    def live_waits(self):
        return {agent for agent, response in self.waits.items() if not response.done()}

    async def finish(self, agent, result):
        aid = self.owner.rows[agent]['admission']
        future = self.owner.operations[aid]['admission'].future
        self.waits[agent].set_result(result)
        await future

    def reserve(self, agent, aid, **fields):
        return self.owner._save(agent, {}, 'fixture-admission', admission=aid, generation='original',
                                started_ns=1,
                                **({'state': 'taking'} | fields))

    async def test_default_allows_eight_simultaneous_distinct_waits(self):
        self.configure(10)
        await self.tick()
        self.assertEqual(self.live_waits(), {f'proof-{i:04d}' for i in range(1, 9)})
        self.assertEqual(len({aid for _, aid in self.calls}), 8)
        await self.tick()
        self.assertEqual(len(self.calls), 8)

    async def test_one_completion_releases_only_its_lane_and_services_its_lease(self):
        first, second, third = (f'proof-{i:04d}' for i in range(1, 4))
        self.configure(4, admission_slots=2)
        await self.tick()
        self.assertEqual(self.live_waits(), {first, second})
        second_before = self.owner.journal.rows()[second]
        await self.finish(first, _landed())
        self.assertEqual(self.live_waits(), {second})
        self.assertEqual(self.owner.journal.rows()[second], second_before)
        first_after = self.owner.journal.rows()[first]
        self.assertEqual((first_after['state'], first_after['task']), ('ready', _TASK))
        self.assertFalse(first_after['pending'])

        self.generation.return_value = SimpleNamespace(id='promoted')
        with patch.object(self.owner, '_launch', return_value=None) as launch:
            await self.tick()
            launch.assert_awaited_once_with(first, first_after['admission'])
        self.assertEqual(self.live_waits(), {second, third})
        self.assertEqual(self.owner.journal.rows()[second], second_before)
        self.assertEqual(self.owner.journal.rows()[third]['generation'], 'promoted')

    async def test_limits_respect_worker_capacity_and_reductions_only_gate_starts(self):
        first, second, third, fourth = (f'proof-{i:04d}' for i in range(1, 5))
        # An existing lease beyond a reduced identity range still consumes capacity.
        self.reserve('proof-0006', '6' * 32, state='halted', until=_UNTIL)
        self.configure(4, admission_slots=8)
        await self.tick()
        self.assertEqual(self.live_waits(), {first, second, third})

        self.configure(6, admission_slots=1)
        await self.tick()
        self.assertEqual(self.live_waits(), {first, second, third})
        self.assertFalse(any(self.owner.operations[aid]['admission'].cancel.is_set() for _, aid in self.calls))
        await self.finish(first, _success(woke='verdict'))
        refusal = {'returncode': 4, 'failure': None, 'uncertain': False,
                   'payload': {'refused': 'nothing-to-do', 'retry_after_s': 120}}
        await self.finish(second, refusal)
        await self.tick()
        self.assertEqual(self.live_waits(), {third})
        self.assertEqual(len(self.calls), 3)
        await self.finish(third, refusal)
        await self.tick()
        self.assertEqual(self.live_waits(), {fourth})

        self.configure(1, admission_slots=8)
        await self.tick()
        self.assertEqual(self.live_waits(), {fourth})
        fourth_aid = self.owner.rows[fourth]['admission']
        self.assertFalse(self.owner.operations[fourth_aid]['admission'].cancel.is_set())
        await self.finish(fourth, refusal)
        await self.tick()
        self.assertEqual(len(self.calls), 4)  # the old lease still occupies the only slot

    async def test_fenced_wait_does_not_block_unrelated_admissions(self):
        first, second, third = (f'proof-{i:04d}' for i in range(1, 4))
        self.configure(4, admission_slots=2)
        await self.tick()
        self.assertEqual(self.live_waits(), {first, second})
        intent = self.owner.journal.rows()[first]['pending']['admission']
        unknown = {'returncode': None, 'failure': 'timeout', 'uncertain': True, 'payload': None}
        await self.finish(first, unknown)
        fenced = self.owner.journal.rows()[first]
        self.assertEqual(fenced['state'], 'uncertain')
        self.assertEqual(fenced['unresolved'], {intent['id']: {**intent, 'result': unknown}})

        await self.tick()
        self.assertEqual(self.live_waits(), {second, third})
        self.assertEqual(self.owner.journal.rows()[first], fenced)

    async def test_restart_fences_each_durable_wait_but_reuses_never_started_slot(self):
        first, second, third, fourth = (f'proof-{i:04d}' for i in range(1, 5))
        waits = {}
        for agent, aid in ((first, '1' * 32), (second, '2' * 32)):
            row = self.owner._intent(agent, self.reserve(agent, aid), 'admission', _WAIT)
            waits[agent] = row['pending']['admission']
        self.reserve(third, '3' * 32)
        with_evidence = self.reserve('proof-0005', '5' * 32, task=_TASK, until=_UNTIL)
        self.owner.rows = self.owner.journal.rows()
        self.owner._recover()

        for agent, intent in waits.items():
            row = self.owner.journal.rows()[agent]
            self.assertEqual(row['state'], 'uncertain')
            self.assertEqual(row['unresolved'], {intent['id']: intent})
        self.assertEqual(self.owner.journal.rows()[third]['state'], 'idle')
        self.assertEqual(self.owner.journal.rows()['proof-0005'], with_evidence)
        self.configure(5, admission_slots=2)
        await self.tick()
        self.assertEqual(self.live_waits(), {third, fourth})
        self.assertNotEqual(self.owner.rows[third]['admission'], '3' * 32)
