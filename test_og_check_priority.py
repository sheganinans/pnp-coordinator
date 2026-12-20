import asyncio
import json
import unittest

from test_og_split import (
    _LEAN, _LEAN_DIGEST, _SPLIT, _SPLIT_FILE, _UNTIL, _WAIT,
    _SplitBrokerFixture, _native, _split_ack,
)


def _ids(number):
    return f'proof-{number:04d}', f'{number:032x}', f'{number:064x}'


class CheckPriorityTests(_SplitBrokerFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.queued = {}
        self.finish = {}
        self.outcomes = {}
        self.started = asyncio.Queue()
        event = self.owner._event

        def observe(agent, aid, kind, **data):
            event(agent, aid, kind, **data)
            if kind == 'check-queued':
                self.queued[aid].set()

        self.owner._event = observe
        self.native.side_effect = self.fake_native

    async def asyncTearDown(self):
        pending = [job.future for jobs in self.owner.operations.values() for job in jobs.values()]
        for future in pending:
            future.cancel()
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), _WAIT)

    async def fake_native(self, agent, aid, args, _timeout, job):
        self.started.put_nowait((agent, aid, args))
        await self.finish[aid].wait()
        self.assertFalse(job.cancel.is_set(), 'active checker was cancelled')
        return self.outcomes[aid]

    async def enqueue(self, number, *, split=False, uncertain=False):
        agent, aid, task = _ids(number)
        work = await self.admit(agent, aid, task)
        name, content = (_SPLIT_FILE, _SPLIT) if split else ('answer.lean', _LEAN)
        (work / name).write_bytes(content)
        self.queued[aid] = asyncio.Event()
        self.finish[aid] = asyncio.Event()
        if uncertain:
            self.outcomes[aid] = {'returncode': None, 'payload': None,
                                  'failure': 'timeout', 'uncertain': True}
        elif split:
            self.outcomes[aid] = _split_ack(task)
        else:
            self.outcomes[aid] = _native('check', task, verdict='pass', receipt={'bytes': _LEAN_DIGEST})
        reader, _ = await self.send('submit' if split else 'check', aid=aid, file=name)
        await asyncio.wait_for(self.queued[aid].wait(), _WAIT)
        return reader

    async def expect_start(self, number, *, split=False):
        agent, aid, task = _ids(number)
        actual_agent, actual_aid, args = await asyncio.wait_for(self.started.get(), _WAIT)
        prefix = ['add', task, '--split'] if split else ['check', task]
        self.assertEqual((actual_agent, actual_aid, args[:-1]), (agent, aid, prefix))

    def release(self, number):
        self.finish[_ids(number)[1]].set()

    async def complete(self, number, reader):
        self.release(number)
        result = await self.reply(reader)
        self.assertTrue(result['ok'], result)

    def reload_burst(self, burst):
        self.owner.config_path.write_text(json.dumps({
            'armed': False, 'slots': 1, 'checker_slots': 1,
            'status_seconds': 3600, 'proof_check_burst': burst,
        }))
        self.owner._tick()

    async def test_active_split_is_not_preempted_and_queues_are_fair(self):
        active = await self.enqueue(1, split=True)
        await self.expect_start(1, split=True)
        splits = {2, 4}
        queued = {number: await self.enqueue(number, split=number in splits)
                  for number in range(2, 11)}
        self.assertEqual(self.native.await_count, 1, 'queued work bypassed the active split')
        await self.complete(1, active)

        # Ordinary work overtakes older splits in FIFO order, but each split gets
        # its turn after three checks even with ordinary work still waiting.
        for number in (3, 5, 6, 2, 7, 8, 9, 4, 10):
            await self.expect_start(number, split=number in splits)
            await self.complete(number, queued[number])
        self.assertEqual(self.native.await_count, 10)

    async def test_hotloaded_zero_restores_fifo_for_already_queued_checks(self):
        self.reload_burst(3)
        active = await self.enqueue(1, split=True)
        await self.expect_start(1, split=True)
        splits = {2, 4}
        queued = {number: await self.enqueue(number, split=number in splits)
                  for number in range(2, 5)}

        self.reload_burst(0)
        self.assertEqual(self.native.await_count, 1, 'reloading preempted the active split')
        await self.complete(1, active)
        for number in (2, 3, 4):
            await self.expect_start(number, split=number in splits)
            await self.complete(number, queued[number])

    async def test_nondefault_positive_burst_controls_when_split_gets_its_turn(self):
        self.reload_burst(1)
        active = await self.enqueue(1, split=True)
        await self.expect_start(1, split=True)
        queued = {number: await self.enqueue(number, split=number == 2)
                  for number in range(2, 5)}

        await self.complete(1, active)
        for number in (3, 2, 4):
            await self.expect_start(number, split=number == 2)
            await self.complete(number, queued[number])

    async def test_expired_and_cancelled_heads_do_not_block_the_next_check(self):
        active = await self.enqueue(1, split=True)
        await self.expect_start(1, split=True)
        expired = await self.enqueue(2)
        cancelled = await self.enqueue(3)
        eligible = await self.enqueue(4)

        agent, _, _ = _ids(2)
        self.owner._save(agent, self.owner.rows[agent], 'fixture-expired', until=0)
        refusal = await self.reply(expired)
        self.assertFalse(refusal['ok'], refusal)

        _, aid, _ = _ids(3)
        self.owner.operations[aid]['action'].future.cancel()
        self.assertEqual(await self.read_line(cancelled), b'')
        self.assertEqual(self.native.await_count, 1)
        await self.complete(1, active)
        await self.expect_start(4)
        await self.complete(4, eligible)
        self.assertEqual(self.native.await_count, 2)

    async def test_uncertain_split_reserves_checker_slot_until_exact_readback(self):
        uncertain = await self.enqueue(1, split=True, uncertain=True)
        await self.expect_start(1, split=True)
        self.release(1)
        line = await self.read_line(uncertain)
        if line:  # Fencing can retire the socket before sending a reply.
            failure = json.loads(line)
            self.assertFalse(failure['ok'], failure)
            self.assertTrue(failure['uncertain'], failure)

        split = await self.enqueue(2, split=True)
        proof = await self.enqueue(3)
        self.assertEqual(self.native.await_count, 1, 'queued work used a cleanup-unknown slot')

        agent, _, task = _ids(1)
        row = self.owner.rows[agent]
        operation, = row['unresolved'].values()
        receipt = _split_ack(task)['payload']['receipt'] | {'at': operation['started_ms']}
        status = _native('status', task, takes=[{
            'cause': 'pnp', 'task': task, 'until': _UNTIL,
            'hand_ins': [{'receipt': receipt, 'stage': 'queued'}],
        }], recent=[])
        self.owner._reconcile(agent, row, task, {task: _UNTIL}, status)

        await self.expect_start(3)
        await self.complete(3, proof)
        await self.expect_start(2, split=True)
        await self.complete(2, split)
        self.assertEqual(self.native.await_count, 3)


if __name__ == '__main__':
    unittest.main()
