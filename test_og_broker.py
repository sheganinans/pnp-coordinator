import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

from og_runtime.supervisor import Journal, Supervisor, _BROKER_LIMIT, _Worker


_AGENT = 'proof-0001'
_ADMISSION = '1' * 32
_TASK = 'a' * 64
_CANDIDATE = b'opaque checker input\n'
_DIGEST = hashlib.sha256(_CANDIDATE).hexdigest()
_WAIT = 2


class BrokerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / 'owner'
        self.owner = Supervisor(root, root / 'og-home', root / 'config.json')
        self.owner.journal = Journal(root)
        self.addCleanup(self.owner.journal.db.close)
        self.native = AsyncMock(side_effect=AssertionError('unexpected native command'))
        self.owner._call = self.native
        self.owner._save(_AGENT, {}, 'fixture-admission', admission=_ADMISSION,
                         generation='fixture', task=_TASK, state='running',
                         until=4_000_000_000_000, lease_status='held')
        base = self.owner._base(_ADMISSION)
        work = base / 'work'
        work.mkdir(parents=True, mode=0o700)
        (work / 'answer.lean').write_bytes(_CANDIDATE)
        ipc = base / 'ipc'
        ipc.mkdir(mode=0o700)
        await self.owner._broker(_AGENT, _ADMISSION, ipc)
        self.broker = self.owner.servers[_ADMISSION]
        self.addAsyncCleanup(self.close_broker)

    async def close_broker(self):
        self.owner._retire(_ADMISSION)
        await asyncio.wait_for(self.broker.server.wait_closed(), _WAIT)

    @staticmethod
    async def close_client(writer):
        writer.close()
        await writer.wait_closed()

    async def connect(self):
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(self.broker.path), _WAIT)
        self.addAsyncCleanup(self.close_client, writer)
        return reader, writer

    @staticmethod
    async def send(writer, verb, **fields):
        writer.write(json.dumps({'verb': verb, **fields}).encode() + b'\n')
        await asyncio.wait_for(writer.drain(), _WAIT)

    async def reply(self, reader):
        line = await asyncio.wait_for(reader.readline(), _WAIT)
        self.assertTrue(line.endswith(b'\n'), line)
        return json.loads(line)

    async def request(self, verb, **fields):
        reader, writer = await self.connect()
        try:
            await self.send(writer, verb, **fields)
            return await self.reply(reader)
        finally:
            await self.close_client(writer)

    @asynccontextmanager
    async def pending_check(self, *, returncode=0):
        started, finish = asyncio.Event(), asyncio.Event()
        payload = {'cause': 'pnp'}
        if returncode == 0:
            payload['receipt'] = {'bytes': _DIGEST}

        async def check(agent, admission, args, _timeout, _job):
            self.assertEqual((agent, admission, args[:2]), (_AGENT, _ADMISSION, ['check', _TASK]))
            self.assertEqual(Path(args[2]).read_bytes(), _CANDIDATE)
            started.set()
            await finish.wait()
            return {'returncode': returncode, 'failure': None, 'uncertain': False, 'payload': payload}

        self.native.side_effect = check
        reader, writer = await self.connect()
        await self.send(writer, 'check')
        try:
            await asyncio.wait_for(started.wait(), _WAIT)
            yield reader, writer, self.owner.operations[_ADMISSION]['action']
        finally:
            finish.set()
            action = self.owner.operations.get(_ADMISSION, {}).get('action')
            if action is not None:
                await asyncio.wait_for(asyncio.shield(action.future), _WAIT)

    def simulate_worker_exit(self):
        process = Mock()
        process.poll.return_value = 0
        self.owner.children[_ADMISSION] = _Worker(0, None, process)
        self.owner._reap(_AGENT, self.owner.rows[_AGENT])

    def assert_check_committed(self, digest):
        row = self.owner.journal.rows()[_AGENT]
        self.assertEqual(row.get('checked_sha256'), digest)
        self.assertEqual(row['pending'], {})
        self.assertEqual(self.owner.checks_running, 0)
        self.native.assert_awaited_once()
        return row

    async def test_pending_check_allows_status_and_refuses_duplicate_mutation(self):
        async with self.pending_check() as (_, original, job):
            row = self.owner.journal.rows()[_AGENT]
            self.assertEqual(row['pending']['action']['args'][0], 'check')
            status = await self.request('status')
            self.assertTrue(status['ok'])
            self.assertEqual((status['admission'], status['task'], status['state']),
                             (_ADMISSION, _TASK, 'running'))
            self.assertEqual(status['action'], 'check')
            self.assertIsNone(status['checked_sha256'])
            injected = await self.request('status', task='b' * 64)
            self.assertFalse(injected['ok'])
            self.assertIn('may not name a task', injected['error'])

            await self.close_client(original)  # The calling tool lost its wait.
            for verb, fields in (('check', {}), ('drop', {'reason': 'files-missing'})):
                with self.subTest(verb=verb):
                    refused = await self.request(verb, **fields)
                    self.assertFalse(refused['ok'])
                    self.assertEqual(refused['failure'], 'action-busy')
            self.assertTrue((await self.request('status'))['ok'])
            self.assertFalse(job.cancel.is_set())
            self.assertFalse(job.future.done())
        self.assert_check_committed(_DIGEST)
        completed = await self.request('status')
        self.assertIsNone(completed['action'])
        self.assertEqual(completed['checked_sha256'], _DIGEST)

    async def test_successful_check_is_retained_after_worker_exits(self):
        async with self.pending_check() as (reader, _, job):
            self.simulate_worker_exit()
            self.assertEqual(await asyncio.wait_for(reader.read(), _WAIT), b'')
            self.assertFalse(job.cancel.is_set())
        row = self.assert_check_committed(_DIGEST)
        self.assertEqual(row['judge_bytes'], _DIGEST)
        self.assertEqual(row['state'], 'halted')
        self.assertIsNone(row.get('receipt'))

    async def test_failed_check_is_not_retained_after_worker_exits(self):
        async with self.pending_check(returncode=1):
            self.simulate_worker_exit()
        self.assert_check_committed(None)

    async def test_check_on_expired_lease_is_not_retained_after_worker_exits(self):
        async with self.pending_check():
            self.simulate_worker_exit()
            self.owner._save(_AGENT, self.owner.rows[_AGENT], 'fixture-expired', until=0)
        self.assert_check_committed(None)

    async def test_saturation_reports_busy_and_retirement_closes_idle_connections(self):
        idle = [await self.connect() for _ in range(_BROKER_LIMIT)]
        rejected, _ = await self.connect()
        busy = await self.reply(rejected)
        self.assertFalse(busy['ok'])
        self.assertEqual(busy['failure'], 'broker-busy')
        self.assertEqual(len(self.broker.connections), _BROKER_LIMIT)

        row = self.owner._save(_AGENT, self.owner.rows[_AGENT], 'fixture-closeout',
                               state='closing', lease_gone=True)
        self.owner._service(_AGENT, row)
        self.assertNotIn(_ADMISSION, self.owner.servers)
        self.assertFalse(self.broker.path.exists())
        self.assertFalse(self.broker.server.is_serving())
        for reader, _ in idle:
            self.assertEqual(await asyncio.wait_for(reader.read(), _WAIT), b'')
        self.native.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
