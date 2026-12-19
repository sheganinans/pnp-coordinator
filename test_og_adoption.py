import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from og_runtime.supervisor import Journal, Supervisor


_AGENT = 'proof-0001'
_ADMISSION = '1' * 32
_TASK = 'a' * 64
_OTHER_TASK = 'b' * 64
_FINDING = 'c' * 64
_RECEIPT = 'e' * 64
_UNTIL = 4_000_000_000_000
_FILE = 'finding.txt'
_TEXT = 'The café directory is missing from the index.\nThe other entries are present.'


def _native(verb, *, returncode=0, **fields):
    return {'returncode': returncode, 'failure': None, 'uncertain': False,
            'payload': {'ok': returncode == 0, 'verb': verb, **fields}}




def _finding(**fields):
    return _native('say', cause='pnp', task=_TASK, event=_FINDING,
                   **({'screen': 'pass', 'finding_recorded': True} | fields))


class AdoptionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        root = self.root / 'owner'
        self.owner = Supervisor(root, self.root / 'og-home', self.root / 'config.json')
        self.owner.journal = Journal(root)
        self.addCleanup(self.owner.journal.db.close)
        self.owner.write_limit = asyncio.Semaphore(1)
        self.owner.status_limit = asyncio.Semaphore(1)
        self.native = AsyncMock(side_effect=AssertionError('unexpected native command'))
        self.owner._call = self.native

        admissions = root / 'admissions'
        admissions.mkdir(mode=0o700)
        self.base = admissions / _ADMISSION
        self.base.mkdir(mode=0o700)
        self.work = self.base / 'work'
        self.work.mkdir(mode=0o700)
        self.broker = SimpleNamespace(path=self.base / 'owner.sock',
                                      server=Mock(spec=asyncio.AbstractServer), connection=None)
        self.owner.servers[_ADMISSION] = self.broker
        self.make_admission('adoption', 'source')
        (self.work / _FILE).write_text(_TEXT, encoding='utf-8')

    def make_admission(self, verifier, kind):
        self.owner._save(_AGENT, {}, 'fixture-admission', admission=_ADMISSION,
                         generation='fixture', task=_TASK, state='running',
                         lease_status='held', until=_UNTIL,
                         landed={'pack': {'task': _TASK, 'kind': kind,
                                          'accept': {'verifier': verifier}}})

    async def request(self, verb, file=_FILE, **fields):
        # Same request shape as proofctl, without a real socket or child process.
        data = {'verb': verb, 'file': file, 'reason': None, 'text': None} | fields
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(data).encode() + b'\n')
        reader.feed_eof()
        writer = Mock(spec=asyncio.StreamWriter)
        self.broker.connection = writer
        await self.owner._request(_AGENT, _ADMISSION, self.broker, reader, writer)
        return json.loads(writer.write.call_args.args[0])

    def commands(self):
        return [invocation.args[2] for invocation in self.native.await_args_list]

    def row(self):
        return self.owner.journal.rows()[_AGENT]

    def events(self):
        return [kind for (kind,) in self.owner.journal.db.execute(
            'SELECT kind FROM events WHERE agent = ? ORDER BY seq', (_AGENT,))]

    def assert_no_proof(self, row):
        self.assertIsNone(row.get('checked_sha256'))
        self.assertIsNone(row.get('judge_bytes'))
        self.assertIsNone(row.get('receipt'))
        self.assertIsNone(row.get('stage'))
        self.assertNotEqual(row['state'], 'submitted')
        self.assertTrue({'candidate-checked', 'handed-in', 'verdict'}.isdisjoint(self.events()))

    def assert_closed_without_proof(self):
        row = self.row()
        self.assertTrue(row.get('lease_gone'))
        self.assertEqual(row['lease_status'], 'gone')
        self.assert_no_proof(row)
        self.owner._service(_AGENT, row)
        self.assertEqual(self.row()['state'], 'closed')
        self.assertNotIn(_ADMISSION, self.owner.servers)

    async def test_adoption_check_directs_worker_to_submit_file_without_a_receipt(self):
        result = await self.request('check')

        self.assertFalse(result['ok'])
        self.assertNotEqual(result['returncode'], 0)
        self.assertIn('submit', result['error'])
        self.native.assert_not_awaited()
        self.assert_no_proof(self.row())

    async def test_submit_records_source_text_and_honors_native_release(self):
        self.native.side_effect = [_finding(released=True)]

        result = await self.request('submit')

        self.assertTrue(result['ok'], result)
        self.assertTrue(result['finding']['recorded'])
        self.assertEqual(result['payload']['event'], _FINDING)
        self.assertNotIn('receipt', result['payload'])
        self.assertEqual(self.commands(), [['say', _TASK, _TEXT, '--kind', 'finding']])
        self.assertIn('finding-recorded', self.events())
        self.assert_closed_without_proof()

    async def test_screen_held_event_is_not_a_public_or_kernel_verdict(self):
        self.native.side_effect = [_finding(screen='held')]
        result = await self.request('submit')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['finding']['screen'], 'held')
        self.assertEqual(self.commands(), [['say', _TASK, _TEXT, '--kind', 'finding']])
        row = self.row()
        self.assertFalse(row.get('lease_gone'))
        self.assertEqual(row['state'], 'finding-screening')
        self.assertIn('finding-screening', self.events())
        self.assert_no_proof(row)
        repeated = await self.request('submit')
        self.assertFalse(repeated['ok'])
        self.assertEqual(len(self.commands()), 1)

    async def test_recorded_finding_waits_for_upstream_without_forced_drop(self):
        self.native.side_effect = [_finding()]
        result = await self.request('submit')
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['finding']['recorded'])
        self.assertEqual(self.commands(), [['say', _TASK, _TEXT, '--kind', 'finding']])
        self.assertFalse(self.row().get('lease_gone'))
        self.assertEqual(self.row()['state'], 'finding-recorded')
        self.assert_no_proof(self.row())

    async def test_native_recorded_ack_does_not_depend_on_local_screen_label_whitelist(self):
        self.native.side_effect = [_finding(screen='published', released=True)]
        result = await self.request('submit')
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['finding']['recorded'])
        self.assertEqual(self.commands(), [['say', _TASK, _TEXT, '--kind', 'finding']])
        self.assert_closed_without_proof()

    async def test_finding_text_cannot_become_client_options_or_select_another_task(self):
        (self.work / _FILE).write_text('--help', encoding='utf-8')
        self.native.side_effect = [_finding(released=True)]

        injected = await self.request('submit', task=_OTHER_TASK)
        self.assertFalse(injected['ok'])
        self.native.assert_not_awaited()
        result = await self.request('submit')

        self.assertTrue(result['ok'], result)
        # Pinned og scans all argv for exact help tokens before per-verb parsing.
        self.assertEqual(self.commands(), [
            ['say', _TASK, 'Finding:\n--help', '--kind', 'finding'],
        ])

    async def test_submit_rejects_symlinks_instead_of_reading_outside_workspace(self):
        outside = self.root / 'outside.txt'
        outside.write_text('not workspace data', encoding='utf-8')
        (self.work / 'linked.txt').symlink_to(outside)
        (self.work / 'linked-dir').symlink_to(self.root, target_is_directory=True)
        for file in ('linked.txt', 'linked-dir/outside.txt'):
            with self.subTest(file=file):
                result = await self.request('submit', file)
                self.assertFalse(result['ok'], result)
                self.assertNotIn('not workspace data', json.dumps(result))
        self.native.assert_not_awaited()
        self.assertIn(_ADMISSION, self.owner.servers)
        self.assert_no_proof(self.row())

    async def test_formal_submit_still_requires_successful_check_of_exact_bytes(self):
        self.make_admission('lean', 'formal')
        candidate = self.work / 'answer.lean'
        original = b'opaque checker input\n'
        candidate.write_bytes(original)
        digest = hashlib.sha256(original).hexdigest()
        sent = []

        async def checker(_agent, _admission, args, _timeout, _job):
            verb, task, path = args
            sent.append((verb, task, Path(path).read_bytes()))
            if verb == 'check':
                return _native('check', cause='pnp', verdict='pass', receipt={'bytes': digest})
            return _native('submit', cause='pnp', task=_TASK, stage='queued', receipt={'id': _RECEIPT})

        self.native.side_effect = checker
        unchecked = await self.request('submit', candidate.name)
        self.assertFalse(unchecked['ok'])
        self.assertIn('exact candidate bytes', unchecked['error'])
        self.native.assert_not_awaited()

        checked = await self.request('check', candidate.name)
        self.assertTrue(checked['ok'], checked)
        self.assertEqual(self.row()['checked_sha256'], digest)
        candidate.write_bytes(original + b' ')
        edited = await self.request('submit', candidate.name)
        self.assertFalse(edited['ok'])
        self.assertIn('exact candidate bytes', edited['error'])
        self.assertEqual(sent, [('check', _TASK, original)])

        candidate.write_bytes(original)
        submitted = await self.request('submit', candidate.name)
        self.assertTrue(submitted['ok'], submitted)
        self.assertEqual(sent, [('check', _TASK, original), ('submit', _TASK, original)])
        self.assertEqual(self.row()['receipt'], _RECEIPT)
        self.assertEqual(self.row()['state'], 'submitted')
        self.assertIn('handed-in', self.events())
        self.assertNotIn('finding-recorded', self.events())


if __name__ == '__main__':
    unittest.main()
