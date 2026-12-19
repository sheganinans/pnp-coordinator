import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock

from og_runtime.supervisor import Journal, Supervisor


_AGENT = 'proof-0001'
_ADMISSION = '1' * 32
_TASK = 'a' * 64
_RECEIPT = 'b' * 64
_UNTIL = 4_000_000_000_000


def result(payload, *, code: int | None = 0, uncertain=False):
    return {'returncode': code, 'failure': 'timeout' if uncertain else None,
            'uncertain': uncertain, 'payload': payload}


class SubmittedReleaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.owner = Supervisor(root / 'owner', root / 'home', root / 'config.json')
        self.owner.journal = Journal(self.owner.root)
        self.addCleanup(self.owner.journal.db.close)
        self.owner.controls = self.owner.root / 'controls'
        self.owner.controls.mkdir(mode=0o700)
        self.owner.status_limit = asyncio.Semaphore(8)
        self.owner.write_limit = asyncio.Semaphore(8)
        self.native = self.owner._call = AsyncMock()
        self.owner._save(_AGENT, {}, 'fixture-submitted', admission=_ADMISSION,
                         generation='fixture', started_ns=1, task=_TASK, state='submitted',
                         until=_UNTIL, lease_status='held', receipt=_RECEIPT,
                         stage='queued', last_status=time.time())

    def service(self):
        self.owner._service(_AGENT, self.owner.rows[_AGENT])

    async def run_control(self):
        self.owner._controls()
        await self.owner.operations[_ADMISSION]['control'].future

    def held(self):
        return result({'account': {'account': 'fixture'},
                       'takes': [{'cause': 'pnp', 'task': _TASK, 'until': _UNTIL}]})

    async def test_queued_hand_in_frees_worker_only_after_guarded_lease_release(self):
        self.native.side_effect = [self.held(), result({'cause': 'pnp', 'task': _TASK,
                                                      'event': 'c' * 64, 'hand_in_kept': True})]
        self.service()
        self.assertEqual(self.owner._admission_usage(), (1, 0))
        self.assertEqual(self.owner.rows[_AGENT]['state'], 'submitted')
        await self.run_control()
        self.service()
        row = self.owner.journal.rows()[_AGENT]
        self.assertEqual((row['state'], row['lease_status']), ('closed', 'gone'))
        self.assertEqual((row['receipt'], row['stage']), (_RECEIPT, 'queued'))
        self.assertEqual(self.owner._admission_usage(), (0, 0))
        archived = json.loads(self.owner.journal.db.execute(
            'SELECT data FROM admissions WHERE admission=?', (_ADMISSION,)).fetchone()[0])
        self.assertEqual(archived['receipt'], _RECEIPT)
        self.assertEqual(self.native.await_args_list[0].args[2], ['status'])
        self.assertEqual(self.native.await_args_list[1].args[2][:2], ['drop', _TASK])
        self.service()
        self.assertEqual(self.native.await_count, 2)

    async def test_failed_readback_never_drops_or_claims_release(self):
        self.native.return_value = result({'account': {'account': 'fixture'}, 'takes': []})
        self.service()
        await self.run_control()
        self.service()
        row = self.owner.journal.rows()[_AGENT]
        self.assertEqual(row['state'], 'submitted')
        self.assertFalse(row.get('lease_gone'))
        self.assertEqual(row['receipt'], _RECEIPT)
        self.assertEqual(self.native.await_count, 1)
        self.assertFalse(list(self.owner.controls.glob('*.json')))
        self.assertEqual(self.owner._admission_usage(), (1, 0))

    async def test_uncertain_drop_preserves_hand_in_and_fences_only_its_admission(self):
        self.native.side_effect = [self.held(), result(None, code=None, uncertain=True)]
        self.service()
        await self.run_control()
        self.service()
        row = self.owner.journal.rows()[_AGENT]
        self.assertEqual(row['state'], 'uncertain')
        self.assertEqual(row['receipt'], _RECEIPT)
        self.assertFalse(row.get('lease_gone'))
        self.assertEqual(len(row['unresolved']), 1)
        self.assertEqual(self.native.await_count, 2)
        self.assertFalse(list(self.owner.controls.glob('*.json')))
        self.assertEqual(self.owner._admission_usage(), (1, 0))


if __name__ == '__main__':
    unittest.main()
