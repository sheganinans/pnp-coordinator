import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock

from og_runtime.client import OgClient
from og_runtime.supervisor import Journal, Supervisor, _Worker


_AGENT = 'proof-0001'
_ADMISSION = '1' * 32
_TASK = 'a' * 64
_OTHER_AGENT = 'proof-0002'
_OTHER_ADMISSION = '2' * 32
_OTHER_TASK = 'b' * 64
_RECEIPT = 'c' * 64
_UNTIL = 4_000_000_000_000
_WAIT = 5
_SPLIT_FILE = 'cut.json'
# Opaque synthetic input: these tests do not invoke or simulate Lean elaboration.
_SPLIT = b'{"og_split": 1, "children": ["first", "second"], "lean": "fixture"}\n'
_SPLIT_DIGEST = hashlib.sha256(_SPLIT).hexdigest()
_LEAN = b'opaque checker input\n'
_LEAN_DIGEST = hashlib.sha256(_LEAN).hexdigest()


def _native(verb, task=_TASK, **fields):
    return {'returncode': 0, 'failure': None, 'uncertain': False,
            'payload': {'ok': True, 'verb': verb, 'cause': 'pnp', 'task': task, **fields}}


def _split_ack(task=_TASK, /, **receipt_fields):
    return _native('add', task, stage='queued', receipt={
        'kind': 'split', 'id': _RECEIPT, 'bytes': _SPLIT_DIGEST, **receipt_fields,
    })


class _SplitBrokerFixture:
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'owner'
        self.owner = Supervisor(root, root / 'og-home', root / 'config.json')
        self.owner.journal = Journal(root)
        self.addCleanup(self.owner.journal.db.close)
        self.owner.controls = root / 'controls'
        self.owner.controls.mkdir(mode=0o700)
        self.owner.config_values['checker_slots'] = 1
        # More than one write slot: serialization must come from the checker lane.
        self.owner.write_limit = asyncio.Semaphore(2)
        self.owner.renew_limit = asyncio.Semaphore(1)
        self.owner.status_limit = asyncio.Semaphore(1)
        self.native = self.owner._call = AsyncMock(side_effect=AssertionError('unexpected native command'))

    async def admit(self, agent, aid, task):
        self.owner._save(agent, {}, 'fixture-admission', admission=aid,
                         generation='fixture', task=task, state='running',
                         until=_UNTIL, lease_status='held', last_status=time.time(),
                         landed={'pack': {'task': task, 'kind': 'theorem',
                                          'accept': {'verifier': 'certificate'}}})
        base = self.owner._base(aid)
        work, ipc = base / 'work', base / 'ipc'
        work.mkdir(parents=True, mode=0o700)
        ipc.mkdir(mode=0o700)
        (base / 'worker.log').touch()
        await self.owner._broker(agent, aid, ipc)
        self.addAsyncCleanup(self.close_broker, aid, self.owner.servers[aid].server)
        return work

    async def close_broker(self, aid, server):
        self.owner._retire(aid)
        await asyncio.wait_for(server.wait_closed(), _WAIT)

    @staticmethod
    async def close_client(writer):
        writer.close()
        await writer.wait_closed()

    async def send(self, verb, *, aid=_ADMISSION, **fields):
        path = self.owner.servers[aid].path
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(path), _WAIT)
        self.addAsyncCleanup(self.close_client, writer)
        writer.write(json.dumps({'verb': verb, **fields}).encode() + b'\n')
        await asyncio.wait_for(writer.drain(), _WAIT)
        return reader, writer

    async def read_line(self, reader):
        return await asyncio.wait_for(reader.readline(), _WAIT)

    async def reply(self, reader):
        line = await self.read_line(reader)
        self.assertTrue(line.endswith(b'\n'), line)
        return json.loads(line)

    async def request(self, verb, **fields):
        reader, writer = await self.send(verb, **fields)
        try:
            return await self.reply(reader)
        finally:
            await self.close_client(writer)


class SplitBrokerTests(_SplitBrokerFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.work = await self.admit(_AGENT, _ADMISSION, _TASK)
        (self.work / _SPLIT_FILE).write_bytes(_SPLIT)
        (self.work / 'answer.lean').write_bytes(_LEAN)

    def row(self):
        return self.owner.journal.rows()[_AGENT]

    def assert_split_invocation(self, agent, aid, args):
        self.assertEqual((agent, aid), (_AGENT, _ADMISSION))
        self.assertEqual(len(args), 4)
        self.assertEqual(args[:3], ['add', _TASK, '--split'])
        frozen = Path(args[3])
        self.assertEqual(frozen.suffix, '.json')
        self.assertEqual(frozen.parent, self.work.parent)
        self.assertEqual(frozen.read_bytes(), _SPLIT)

    def assert_submitted(self):
        row = self.row()
        self.assertEqual((row['state'], row['receipt'], row['stage']),
                         ('submitted', _RECEIPT, 'queued'))
        self.assertIsNone(row.get('checked_sha256'))
        self.assertEqual(row['pending'], {})
        self.assertFalse(row.get('unresolved'))

    async def test_check_redirects_split_without_claiming_a_pass(self):
        result = await self.request('check', file=_SPLIT_FILE)
        self.assertFalse(result['ok'], result)
        self.assertNotEqual(result['returncode'], 0)
        self.assertIn('proofctl submit', result['error'])
        self.native.assert_not_awaited()
        status = await self.request('status')
        self.assertEqual(status['state'], 'running')
        self.assertIsNone(status['checked_sha256'])
        self.assertIsNone(status['receipt'])

    async def test_split_waits_behind_lean_check_and_submits_frozen_bytes(self):
        other = await self.admit(_OTHER_AGENT, _OTHER_ADMISSION, _OTHER_TASK)
        (other / 'answer.lean').write_bytes(_LEAN)
        lean_started, finish_lean, split_started, finish_split = (asyncio.Event() for _ in range(4))

        async def fake_native(agent, aid, args, _timeout, _job):
            if args[0] == 'check':
                self.assertEqual((agent, aid, args[:2]),
                                 (_OTHER_AGENT, _OTHER_ADMISSION, ['check', _OTHER_TASK]))
                lean_started.set()
                await finish_lean.wait()
                return _native('check', _OTHER_TASK, verdict='pass', receipt={'bytes': _LEAN_DIGEST})
            self.assert_split_invocation(agent, aid, args)
            split_started.set()
            await finish_split.wait()
            return _split_ack()

        self.native.side_effect = fake_native
        lean_reader, _ = await self.send('check', aid=_OTHER_ADMISSION, file='answer.lean')
        split_reader = None
        try:
            await asyncio.wait_for(lean_started.wait(), _WAIT)
            split_reader, _ = await self.send('submit', file=_SPLIT_FILE)

            async def wait_queued():
                while (_ADMISSION, True) not in self.owner.check_queue:
                    self.assertFalse(split_started.is_set(), 'split bypassed the occupied checker slot')
                    await asyncio.sleep(0)

            await asyncio.wait_for(wait_queued(), _WAIT)
            status = await self.request('status')
            self.assertTrue(status['ok'], status)
            self.assertEqual((status['task'], status['state']), (_TASK, 'running'))
            self.assertIsNotNone(status['action'])
            self.assertIsNone(status['receipt'])
            for verb, fields in (('submit', {'file': _SPLIT_FILE}),
                                 ('drop', {'reason': 'no-time'})):
                blocked = await self.request(verb, **fields)
                self.assertFalse(blocked['ok'], blocked)
                self.assertEqual(blocked['failure'], 'action-busy')
            self.assertEqual(self.native.await_count, 1)
            (self.work / _SPLIT_FILE).write_bytes(_SPLIT + b' ')
            finish_lean.set()
            self.assertTrue((await self.reply(lean_reader))['ok'])
            await asyncio.wait_for(split_started.wait(), _WAIT)
            self.assertEqual(self.owner.checks_running, 1)
            self.assertEqual(self.row()['state'], 'running')
            self.assertIsNone(self.row().get('receipt'))
        finally:
            finish_lean.set()
            finish_split.set()
            jobs = [job.future for jobs in self.owner.operations.values() for job in jobs.values()]
            if jobs:
                await asyncio.wait_for(asyncio.gather(*jobs), _WAIT)
        result = await self.reply(split_reader)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['payload']['receipt']['kind'], 'split')
        self.assert_submitted()
        self.assertEqual(self.owner.checks_running, 0)
        self.assertEqual(self.native.await_count, 2)

    async def assert_unconfirmed(self, ack):
        async def fake_native(agent, aid, args, _timeout, _job):
            self.assert_split_invocation(agent, aid, args)
            return ack

        self.native.side_effect = fake_native
        reader, _ = await self.send('submit', file=_SPLIT_FILE)
        # Fencing may retire the broker before the refusal can be delivered.
        line = await self.read_line(reader)
        if line:
            result = json.loads(line)
            self.assertFalse(result['ok'], result)
        row = self.row()
        self.assertEqual(row['state'], 'uncertain')
        self.assertIsNone(row.get('receipt'))
        self.assertIsNone(row.get('checked_sha256'))
        self.assertEqual(row['pending'], {})
        self.assertEqual(len(row['unresolved']), 1)
        self.native.assert_awaited_once()

    async def test_wrong_receipt_kind_fences_the_split(self):
        await self.assert_unconfirmed(_split_ack(kind='proof'))

    async def test_wrong_receipt_bytes_fence_the_split(self):
        await self.assert_unconfirmed(_split_ack(bytes=_LEAN_DIGEST))

    async def test_native_split_checker_refusal_is_not_a_hand_in(self):
        async def fake_native(agent, aid, args, _timeout, _job):
            self.assert_split_invocation(agent, aid, args)
            return {'returncode': 2, 'failure': None, 'uncertain': False,
                    'payload': {'ok': False, 'verb': 'add', 'exit': 2,
                                'refused': 'split-does-not-check'}}

        self.native.side_effect = fake_native
        result = await self.request('submit', file=_SPLIT_FILE)
        self.assertFalse(result['ok'], result)
        self.assertFalse(result['uncertain'])
        self.assertEqual(result['payload']['refused'], 'split-does-not-check')
        row = self.row()
        self.assertEqual(row['state'], 'running')
        self.assertIsNone(row.get('checked_sha256'))
        self.assertIsNone(row.get('receipt'))
        self.assertFalse(row.get('unresolved'))
        self.native.assert_awaited_once()

    async def test_split_lease_loss_halts_instead_of_allowing_repair(self):
        async def fake_native(agent, aid, args, _timeout, _job):
            self.assert_split_invocation(agent, aid, args)
            return {'returncode': 2, 'failure': None, 'uncertain': False,
                    'payload': {'ok': False, 'verb': 'add', 'exit': 2,
                                'refused': 'not-holder'}}

        self.native.side_effect = fake_native
        reader, _ = await self.send('submit', file=_SPLIT_FILE)
        reply = await self.read_line(reader)
        if reply:
            self.assertFalse(json.loads(reply)['ok'])
        self.assertEqual(self.row()['state'], 'halted')
        self.assertEqual(self.row()['lease_status'], 'unknown')
        self.assertIsNone(self.row().get('receipt'))

    async def test_uncertain_split_requires_exact_unique_receipt_without_replay(self):
        await self.assert_unconfirmed(_split_ack(bytes=_LEAN_DIGEST))
        row = self.row()
        operation = next(iter(row['unresolved'].values()))
        receipt = _split_ack()['payload']['receipt'] | {'at': operation['started_ms']}

        def readback(receipts, cause='pnp'):
            return _native('status', takes=[{
                'cause': cause, 'task': _TASK, 'until': _UNTIL,
                'hand_ins': [{'receipt': value, 'stage': 'queued'} for value in receipts],
            }], recent=[])

        for result in (
            readback([receipt | {'kind': 'proof'}]),
            readback([receipt | {'bytes': _LEAN_DIGEST}]),
            readback([receipt | {'task': _OTHER_TASK}]),
            readback([receipt | {'at': operation['started_ms'] - 1}]),
            readback([receipt], cause='rd'),
            readback([receipt, receipt | {'id': 'd' * 64}]),
        ):
            with self.assertRaises(ValueError):
                self.owner._reconcile(_AGENT, row, _TASK, {_TASK: _UNTIL}, result)
            self.assertEqual(self.row()['state'], 'uncertain')
            self.assertTrue(self.row()['check_cleanup_unknown'])

        self.owner._reconcile(_AGENT, row, _TASK, {_TASK: _UNTIL}, readback([receipt]))
        self.assert_submitted()
        self.assertEqual(self.row()['receipt_kind'], 'split')
        self.assertFalse(self.row()['check_cleanup_unknown'])
        self.native.assert_awaited_once()

    async def test_disconnected_caller_and_worker_exit_preserve_split_and_renewal(self):
        started, finish = asyncio.Event(), asyncio.Event()
        old_until = time.time_ns() // 1_000_000 + 60_000
        self.owner._save(_AGENT, self.row(), 'fixture-renewal-due', until=old_until)
        worker = Mock()
        worker.poll.return_value = 0

        async def fake_native(agent, aid, args, _timeout, job):
            if args == ['renew', _TASK]:
                self.assertEqual((agent, aid), (_AGENT, _ADMISSION))
                return _native('renew', lease={'until': _UNTIL})
            self.assert_split_invocation(agent, aid, args)
            started.set()
            await finish.wait()
            self.assertFalse(job.cancel.is_set(), 'worker exit cancelled the owned split')
            return _split_ack()

        self.native.side_effect = fake_native
        _, writer = await self.send('submit', file=_SPLIT_FILE)
        try:
            await asyncio.wait_for(started.wait(), _WAIT)
            await self.close_client(writer)
            repeated = await self.request('submit', file=_SPLIT_FILE)
            self.assertEqual(repeated['failure'], 'action-busy')
            self.owner.children[_ADMISSION] = _Worker(0, None, worker)
            self.owner._service(_AGENT, self.owner.rows[_AGENT])
            self.assertNotIn(_ADMISSION, self.owner.children)

            async def wait_renewed():
                while self.row()['until'] != _UNTIL:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_renewed(), _WAIT)
            self.assertIsNone(self.row().get('receipt'))
            self.assertIn('action', self.row()['pending'])
            self.assertEqual(self.native.await_count, 2)
        finally:
            finish.set()
            jobs = [job.future for job in self.owner.operations.get(_ADMISSION, {}).values()]
            if jobs:
                await asyncio.wait_for(asyncio.gather(*jobs), _WAIT)
        self.assert_submitted()
        self.owner._service(_AGENT, self.owner.rows[_AGENT])
        self.assertEqual(self.native.await_count, 2)
        self.assertEqual([call.args[2][0] for call in self.native.await_args_list], ['add', 'renew'])

    async def test_ordinary_lean_still_requires_exact_checked_bytes(self):
        async def fake_native(agent, aid, args, _timeout, _job):
            self.assertEqual((agent, aid, args[1]), (_AGENT, _ADMISSION, _TASK))
            self.assertEqual(Path(args[2]).read_bytes(), _LEAN)
            if args[0] == 'check':
                return _native('check', verdict='pass', receipt={'bytes': _LEAN_DIGEST})
            self.assertEqual(args[0], 'submit')
            return _native('submit', stage='queued', receipt={'kind': 'proof', 'id': _RECEIPT})

        self.native.side_effect = fake_native
        name = 'answer.lean'
        self.assertFalse((await self.request('submit', file=name))['ok'])
        self.native.assert_not_awaited()
        self.assertTrue((await self.request('check', file=name))['ok'])
        self.assertEqual((await self.request('status'))['checked_sha256'], _LEAN_DIGEST)
        (self.work / name).write_bytes(_LEAN + b' ')
        self.assertFalse((await self.request('submit', file=name))['ok'])
        self.native.assert_awaited_once()
        (self.work / name).write_bytes(_LEAN)
        self.assertTrue((await self.request('submit', file=name))['ok'])
        self.assertEqual([call.args[2][0] for call in self.native.await_args_list], ['check', 'submit'])
        self.assertEqual(self.row()['receipt'], _RECEIPT)

    async def test_adoption_remains_a_finding_even_with_json_input(self):
        self.owner._save(_AGENT, self.row(), 'fixture-adoption', landed={'pack': {
            'task': _TASK, 'kind': 'source', 'accept': {'verifier': 'adoption'},
        }})
        refused = await self.request('check', file=_SPLIT_FILE)
        self.assertFalse(refused['ok'], refused)
        self.assertIn('finding', refused['error'])
        self.native.assert_not_awaited()
        self.native.side_effect = [_native('say', event=_RECEIPT,
                                          finding_recorded=True, screen='pass')]
        result = await self.request('submit', file=_SPLIT_FILE)
        self.assertTrue(result['ok'], result)
        self.native.assert_awaited_once()
        self.assertEqual(self.native.await_args_list[0].args[2],
                         ['say', _TASK, _SPLIT.decode(), '--kind', 'finding'])
        self.assertIsNone(self.row().get('receipt'))
        self.assertNotEqual(self.row()['state'], 'submitted')


class SplitClientTests(unittest.TestCase):
    def test_add_rejects_non_acknowledgments_and_foreign_receipts(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = root / 'candidate.json'
        source.write_bytes(_SPLIT)
        script = root / 'fake-native.py'
        payload = root / 'response.json'
        # Exercise OgClient's real process and JSON boundary; no official binary is run.
        script.write_text('from pathlib import Path\nimport sys\n'
                          'print(Path(sys.argv[-1]).with_name("response.json").read_text())\n',
                          encoding='utf-8')
        client = OgClient(script, root / 'home', root / 'raw')
        good = _split_ack()['payload']
        variants = {
            'accepted': good,
            'help': {'ok': True, 'verb': 'add', 'help': 'og add TASK --split FILE'},
            'missing receipt': {key: value for key, value in good.items() if key != 'receipt'},
            'missing receipt id': good | {'receipt': {'kind': 'split', 'bytes': _SPLIT_DIGEST}},
            'foreign task': good | {'task': _OTHER_TASK},
            'foreign receipt': good | {'receipt': good['receipt'] | {'task': _OTHER_TASK}},
        }
        for label, response in variants.items():
            with self.subTest(label=label):
                payload.write_text(json.dumps(response), encoding='utf-8')
                result = client.run(_AGENT, ['add', _TASK, '--split', str(source)], timeout=_WAIT)
                self.assertEqual(result.returncode, 0, result.stderr_preview)
                self.assertTrue(result.mutation_possible)
                if label == 'accepted':
                    self.assertIsNone(result.failure)
                    self.assertFalse(result.uncertain)
                    self.assertEqual(result.payload, good)
                else:
                    self.assertEqual(result.failure, 'invalid-output')
                    self.assertTrue(result.uncertain)
                    self.assertIsNone(result.payload)


if __name__ == '__main__':
    unittest.main()
