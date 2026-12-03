"""Offline exact restart-503 release recovery; no real desk calls."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import desk
from test_desk import receipt, reply

RESTART = {"error": "the desk could not answer (it restarted while answering). Ask /desk/lease before taking again if you asked for a lease; otherwise try again in a moment.", "retry_after_s": 2}


class RestartRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.now = 1700000100.0
        self.a = dict(handle=desk.HANDLE, not_before=0, retired=[], worker_slots=5)
        self.grant = receipt(1)
        self.token = self.grant['lease']['id']
        with desk.writer(self.work) as db, db:
            db.execute('INSERT INTO lease(id,gap,receipt,expiry) VALUES(?,?,?,?)',
                       (self.token, 'L-meta-1', json.dumps(self.grant).encode(), self.now + 1000))
            db.execute('INSERT INTO release_queue VALUES(?,?,?,?)', (self.token, 'other', None, self.now - 20))
            db.execute('INSERT INTO request(id,action,gap,lease,reason,sent,floor,received,status,body) VALUES(?,?,?,?,?,?,?,?,?,?)',
                       ('original', 'release', 'L-meta-1', self.token, 'other', self.now - 10, 0, self.now - 9, 503, json.dumps(RESTART).encode()))
        self.calls = []
        self.stop = patch.object(desk.upstream, 'accepted', return_value=None)
        self.stop.start()
        self.addCleanup(self.stop.stop)

    def observation(self, **changes):
        return dict(lease=self.token, gap='L-meta-1', handle=desk.HANDLE, live=True,
                    terms=self.grant['lease']['terms']) | changes

    def step(self, response):
        def transport(action, params):
            self.calls.append((action, params))
            if isinstance(response, Exception):
                raise response
            return response
        with desk.writer(self.work) as db:
            return desk._recover_restart_release(db, self.work, self.a, lambda: self.now, transport)

    def rows(self):
        with desk.writer(self.work) as db:
            return [dict(r) for r in db.execute('SELECT * FROM request ORDER BY rowid')]

    def test_live_repeat_ack_restores_admission_preserves_original(self):
        self.assertTrue(self.step(reply(self.observation())))
        self.assertFalse(self.step(reply({'released': 'L-meta-1', 'reason': 'other'})))
        self.now += 5
        self.assertTrue(self.step(reply({'released': 'L-meta-1', 'reason': 'other'})))
        self.assertEqual([c[0] for c in self.calls], ['lease', 'release'])
        rows = self.rows()
        self.assertEqual(rows[0]['outcome'], 'inactive')
        self.assertEqual(json.loads(rows[0]['body']), RESTART)
        self.assertEqual(rows[-1]['outcome'], 'released')
        with desk.writer(self.work) as db:
            self.assertFalse(desk._blocking_pending(db))
            self.assertEqual(len(desk.held(db)), 0)

    def test_ended_readback_does_not_repeat(self):
        self.step(reply(self.observation(live=False)))
        self.now += 5
        self.step(OSError('must not send'))
        self.assertEqual([c[0] for c in self.calls], ['lease'])
        self.assertEqual(self.rows()[0]['outcome'], 'inactive')

    def test_410_repeat_confirms_ended_custody(self):
        self.step(reply(self.observation()))
        self.now += 5
        self.step(reply({}, 410))
        self.assertEqual(self.rows()[0]['outcome'], 'inactive')
        self.assertEqual(self.rows()[-1]['outcome'], 'gone')

    def test_identity_and_terms_mismatches_never_release(self):
        for change in ({'lease': receipt(2)['lease']['id']}, {'gap': 'L-meta-2'},
                       {'handle': 'someone-else'}, {'terms': {}}, {'live': 'false'}):
            with self.subTest(change=change):
                self.now += 40
                self.step(reply(self.observation(**change)))
                self.now += 5
                self.assertFalse(self.step(OSError('must not send')))
                self.assertIsNone(self.rows()[0]['outcome'])
        self.assertTrue(all(c[0] == 'lease' for c in self.calls))

    def test_second_503_requires_new_readback(self):
        self.step(reply(self.observation()))
        self.now += 5
        self.step(reply(RESTART, 503))
        self.now += 5
        self.step(reply(self.observation(live=False)))
        self.now += 5
        self.step(OSError('must not send'))
        self.assertEqual([c[0] for c in self.calls], ['lease', 'release', 'lease'])
        self.assertTrue(all(r['outcome'] is not None for r in self.rows()))

    def test_unknown_repeat_transport_stays_fenced(self):
        self.step(reply(self.observation()))
        self.now += 5
        self.step(OSError('lost response'))
        self.now += 5
        self.assertFalse(self.step(reply(self.observation())))
        self.assertEqual([c[0] for c in self.calls], ['lease', 'release'])
        self.assertIsNone(self.rows()[0]['outcome'])
        self.assertIsNone(self.rows()[-1]['outcome'])

    def test_crash_after_confirmed_repeat_reconciles_original(self):
        # Simulate restart after the repeat ACK was durably applied, before its
        # original ambiguous request's local settlement transaction committed.
        with desk.writer(self.work) as db, db:
            db.execute("INSERT INTO request(id,action,gap,lease,reason,sent,floor,received,status,body,outcome) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       ('repeat', 'release', 'L-meta-1', self.token, 'other', self.now - 5,
                        self.now, self.now - 4, 200,
                        json.dumps({'released': 'L-meta-1', 'reason': 'other'}).encode(), 'released'))
            db.execute("UPDATE lease SET closed='other' WHERE id=?", (self.token,))
            db.execute('DELETE FROM release_queue WHERE lease=?', (self.token,))
        self.now += desk.SPACING
        self.assertTrue(self.step(OSError('must not replay')))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.rows()[0]['outcome'], 'inactive')

    def test_scheduler_recovers_then_resumes_intake_without_worker_drain(self):
        from test_desk import StopSchedule
        path = self.work / 'authority.json'
        path.write_text(json.dumps(self.a | {'handoff': 'offline fixture'}))
        path.chmod(0o600)
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE intake SET armed=1')
        def transport(action, params):
            self.calls.append((action, params))
            if action == 'lease':
                return reply(self.observation())
            if action == 'release':
                return reply({'released': 'L-meta-1', 'reason': 'other'})
            if action == 'next':
                raise StopSchedule
            self.fail('unexpected mutation')
        def advance(delay):
            self.now += max(delay, 0.25)
            if self.now > 1700000130:
                self.fail('scheduler failed to resume intake')
        with patch.object(desk.upstream, 'available', return_value=False):
            with self.assertRaises(StopSchedule):
                desk._schedule(self.work, lambda: self.now, transport, advance,
                               with_hard=False, level='solid', proof_default=True)
        self.assertEqual([c[0] for c in self.calls], ['lease', 'release', 'next'])
        self.assertEqual(self.rows()[0]['outcome'], 'inactive')

    def test_other_503_is_not_retried(self):
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE request SET body=? WHERE id=?', (b'{"error":"other failure"}', 'original'))
        self.assertFalse(self.step(OSError('must not send')))
        self.assertEqual(self.calls, [])
