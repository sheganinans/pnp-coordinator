"""Offline exact restart-503 release recovery; no real desk calls."""
from argparse import Namespace
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import desk
from test_desk import StopSchedule, receipt, reply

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

    def arm(self, **authority):
        path = self.work / 'authority.json'
        path.write_text(json.dumps(self.a | {'handoff': 'offline fixture'} | authority))
        path.chmod(0o600)
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE intake SET armed=1')

    def rows(self):
        with desk.writer(self.work) as db:
            return [dict(r) for r in db.execute('SELECT * FROM request ORDER BY rowid')]

    def test_live_repeat_ack_restores_admission_preserves_original(self):
        program = 'a' * 64
        raw = json.dumps(RESTART, indent=2).encode() + b'\n'
        with desk.writer(self.work) as db, db:
            db.execute("UPDATE request SET reason='exhausted',body=? WHERE id='original'", (raw,))
            db.execute("UPDATE release_queue SET reason='exhausted',program=?", (program,))
        ack = reply({'released': 'L-meta-1', 'reason': 'exhausted'})
        self.assertTrue(self.step(reply(self.observation())))
        self.assertFalse(self.step(ack))
        self.now += 5
        self.assertTrue(self.step(ack))
        self.assertEqual(self.calls, [
            ('lease', {'id': self.token}),
            ('release', {'lease': self.token, 'reason': 'exhausted', 'program': program}),
        ])
        rows = self.rows()
        self.assertEqual(rows[0]['outcome'], 'inactive')
        self.assertEqual(rows[0]['body'], raw)
        self.assertEqual(json.loads(rows[0]['evidence'])['original_outcome'], 'unknown')
        self.assertEqual(rows[-1]['body'], ack.body)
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

    def test_contended_repeat_410_is_saved_before_apply_and_never_reposted(self):
        self.arm()
        self.assertTrue(self.step(reply(self.observation())))
        self.now += desk.SPACING
        body = b'{"error":"lease is no longer live"}\n'
        blocked = 0
        path = self.work / 'desk' / 'state.sqlite3'
        with closing(sqlite3.connect(path)) as reader, desk.writer(self.work) as db:
            db.execute('PRAGMA busy_timeout=0')

            def transport(action, params):
                self.calls.append((action, params))
                self.assertEqual((action, params), ('release', {'lease': self.token, 'reason': 'other'}))
                reader.execute('BEGIN')
                reader.execute('SELECT count(*) FROM lease').fetchone()
                return desk.Reply(410, None, body)

            def unblock(delay):
                nonlocal blocked
                blocked += 1
                self.assertEqual(delay, desk._SQLITE_RETRY_DELAY)
                self.assertTrue(reader.in_transaction)
                reader.rollback()

            with patch.object(desk, '_settle_restart_releases', side_effect=StopSchedule), \
                    self.assertRaises(StopSchedule):
                desk._recover_restart_release(db, self.work, self.a, lambda: self.now, transport,
                                              reply_sleep=unblock)

        self.assertEqual(blocked, 1)
        original, _, repeat = self.rows()
        self.assertIsNone(original['outcome'])
        self.assertEqual((repeat['status'], repeat['body'], repeat['outcome']), (410, body, None))
        self.now += desk.SPACING
        self.assertTrue(self.step(OSError('must not repost the captured release')))
        self.assertEqual([call[0] for call in self.calls], ['lease', 'release'])
        original, _, repeat = self.rows()
        self.assertEqual((original['outcome'], repeat['outcome']), ('inactive', 'gone'))

    def test_identity_and_terms_mismatches_never_release(self):
        for change in ({'lease': receipt(2)['lease']['id']}, {'gap': 'L-meta-2'},
                       {'handle': 'someone-else'}, {'terms': {}}, {'live': 'false'}):
            with self.subTest(change=change):
                self.now += 40
                self.step(reply(self.observation(**change)))
                self.now += 5
                self.assertFalse(self.step(OSError('must not send')))
                self.assertIsNone(self.rows()[0]['outcome'])
        self.assertEqual([c[0] for c in self.calls], ['lease'] * 5)

    def test_second_503_requires_new_readback(self):
        self.arm()
        start = self.now
        self.step(reply(self.observation()))
        self.now += 5
        repeated = reply(RESTART | {'retry_after_s': 3}, 503)
        self.step(repeated)
        self.now += 5
        self.assertFalse(self.step(OSError('must not reuse old observation')))
        state = desk.status(self.work, self.now)
        self.assertEqual(len(state['fenced_releases']), 2)
        self.assertEqual(desk._schedule_plan(state, self.now).action.command, 'next')
        self.now = start + desk.RESTART_READBACK_INTERVAL
        self.step(reply(self.observation(live=False)))
        self.now += 5
        self.step(OSError('must not send'))
        self.assertEqual([c[0] for c in self.calls], ['lease', 'release', 'lease'])
        self.assertTrue(all(r['outcome'] is not None for r in self.rows()))
        self.assertEqual(self.rows()[2]['body'], repeated.body)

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

    def test_captured_repeat_410_is_settled_atomically_after_restart(self):
        self.arm()
        self.step(reply(self.observation()))
        original, readback = self.rows()
        sent = self.now + desk.SPACING
        evidence = json.dumps({'lease_readback': readback['id'], 'original_outcome': 'unknown',
                               'authority': 'https://pequalnp.com/join.txt'})
        gone_body = b'{"error": "lease is no longer live"}\n'
        with desk.writer(self.work) as db, db:
            db.execute("""INSERT INTO request(id,action,gap,lease,reason,sent,floor,received,status,body,evidence)
                          VALUES('repeat','release','L-meta-1',?,'other',?,?,?,410,?,?)""",
                       (self.token, sent, sent, sent + 1, gone_body, evidence))
            db.execute('UPDATE request SET body=? WHERE id=?',
                       (reply(self.observation(handle='someone-else')).body, readback['id']))
        self.now = sent + 60
        self.assertFalse(self.step(OSError('uncorrelated response must stay fenced')))
        self.assertIsNone(self.rows()[-1]['outcome'])
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE request SET body=? WHERE id=?', (readback['body'], readback['id']))

        with patch.object(desk, '_settle_restart_releases', side_effect=RuntimeError('interrupted')):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                self.step(OSError('must not resend'))
        self.assertIsNone(self.rows()[-1]['outcome'])
        self.assertEqual(len(desk.status(self.work, self.now)['active']), 1)

        self.assertTrue(self.step(OSError('must not resend')))
        self.assertEqual([c[0] for c in self.calls], ['lease'])
        first, _, repeat = self.rows()
        self.assertEqual((first['outcome'], first['body']), ('inactive', original['body']))
        self.assertEqual(json.loads(first['evidence']), {'confirmed_release': 'repeat', 'original_outcome': 'unknown'})
        self.assertEqual((repeat['outcome'], repeat['body'], repeat['evidence']), ('gone', gone_body, evidence))
        state = desk.status(self.work, self.now)
        self.assertEqual((state['active'], state['pending']), ([], []))
        self.assertEqual(desk._schedule_plan(state, self.now).action.command, 'next')

    def test_scheduler_recovers_then_resumes_intake_without_worker_drain(self):
        self.arm()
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

    def test_repeated_readback_failures_leave_turns_for_unrelated_work_across_restart(self):
        self.arm(worker_slots=3)
        start = self.now
        held, handing_back = receipt(2), receipt(3)
        held_id, release_id = held['lease']['id'], handing_back['lease']['id']
        with desk.writer(self.work) as db, db:
            for grant in (held, handing_back):
                db.execute('INSERT INTO lease(id,gap,receipt,expiry,beat) VALUES(?,?,?,?,?)',
                           (grant['lease']['id'], grant['gap']['id'], reply(grant).body,
                            start + 1000, start - desk.BEAT_INTERVAL))
            db.execute('INSERT INTO release_queue VALUES(?,?,?,?)', (release_id, 'other', None, start))
        events = []
        probes = 0

        def transport(action, params):
            nonlocal probes
            events.append((self.now - start, action))
            if action == 'lease':
                self.assertEqual(params, {'id': self.token})
                probes += 1
                if probes == 1:
                    self.now += 7  # A completed timeout also sets the transport floor.
                    raise TimeoutError
                if probes == 2:
                    return reply({}, 502)
                if probes == 3:
                    return reply({'retry_after_s': 40}, 429)
                raise StopSchedule
            if action == 'release':
                self.assertEqual(params, {'lease': release_id, 'reason': 'other'})
                return reply({'released': 'L-meta-3', 'reason': 'other'})
            if action == 'beat':
                self.assertEqual(params, {'lease': held_id})
                return reply({'lease': held['lease']})
            self.assertEqual(action, 'next')
            self.assertEqual(params, {'handle': desk.HANDLE, 'another': '1', 'kind': 'prove', 'level': 'solid'})
            return reply({'gap': None})

        def advance(delay):
            self.now += max(delay, 0.25)
            self.assertLess(self.now, start + 130, 'scheduler starved recovery or normal work')

        def stop_after_failure(delay):
            if probes:
                with desk.writer(self.work):  # No transport lock held while waiting.
                    raise StopSchedule
            advance(delay)

        with patch.object(desk.upstream, 'available', return_value=False):
            for sleep in (stop_after_failure, advance):  # Restart from the same durable journal.
                with self.assertRaises(StopSchedule):
                    desk._schedule(self.work, lambda: self.now, transport, sleep,
                                   with_hard=True, level='solid', proof_default=False)
        self.assertEqual(events[:4], [(0, 'release'), (2, 'beat'), (4, 'lease'), (13, 'next')])
        self.assertEqual([at for at, action in events if action == 'lease'], [4, 41, 71, 113])
        self.assertEqual(events[-2:], [(111, 'next'), (113, 'lease')])
        self.assertIn((43, 'next'), events)
        self.assertIsNone(self.rows()[0]['outcome'])

        self.now += desk.SPACING
        self.arm(worker_slots=2)
        state = desk.status(self.work, self.now)
        self.assertEqual(state['fenced_releases'], ['original'])
        self.assertEqual(desk._schedule_plan(state, self.now).blocker, 'at_capacity')
        with desk.writer(self.work) as db:
            for command in ('beat', 'release'):
                with self.assertRaisesRegex(desk.DeskError, 'target has an unresolved request'):
                    desk.dispatch(db, Namespace(command=command, gap='L-meta-1'), self.a,
                                  lambda: self.now, transport)

    def test_interrupted_readback_reserves_the_retry_interval(self):
        with desk.writer(self.work) as db, self.assertRaises(StopSchedule):
            def interrupted(*_):
                raise StopSchedule
            desk._recover_restart_release(db, self.work, self.a, lambda: self.now, interrupted)
        self.assertIsNone(self.rows()[-1]['received'])
        self.now += desk.SPACING
        self.assertFalse(self.step(OSError('too early after crash')))
        self.now += desk.RESTART_READBACK_INTERVAL - desk.SPACING
        self.assertTrue(self.step(reply(self.observation(live=False))))
        self.assertEqual([r['action'] for r in self.rows()], ['release', 'lease', 'lease'])

    def test_ended_readback_reconciles_only_the_superseded_generation(self):
        self.arm()
        newer = self.grant | {'lease': receipt(2)['lease']}
        with desk.writer(self.work) as db:
            code, _ = desk.dispatch(db, Namespace(command='next', hard=False), self.a, lambda: self.now,
                                    lambda *_: reply(newer), schedule_work=self.work)
        self.assertEqual(code, 0)
        self.now += desk.SPACING
        self.assertTrue(self.step(reply(self.observation(live=False))))
        self.now += desk.SPACING
        self.assertTrue(self.step(OSError('must not send')))
        self.assertEqual([c[0] for c in self.calls], ['lease'])
        self.assertEqual(self.rows()[0]['outcome'], 'inactive')
        with desk.writer(self.work) as db:
            self.assertEqual([r['id'] for r in desk.held(db)], [newer['lease']['id']])

    def test_wrong_journal_generation_and_unknown_writes_are_not_isolated(self):
        self.arm()
        with desk.writer(self.work) as db, db:
            db.execute("UPDATE request SET gap='L-meta-2' WHERE id='original'")
        self.assertFalse(self.step(OSError('must not read another generation')))
        for action in ('release', 'beat', 'next'):
            with self.subTest(action=action):
                if action != 'release':
                    with desk.writer(self.work) as db, db:
                        db.execute("DELETE FROM release_queue")
                        gap, lease = ('L-meta-1', self.token) if action == 'beat' else (None, None)
                        db.execute("UPDATE request SET action=?,gap=?,lease=?,status=NULL,received=NULL,body=NULL",
                                   (action, gap, lease))
                state = desk.status(self.work, self.now)
                self.assertNotIn('fenced_releases', state)
                self.assertEqual(desk._schedule_plan(state, self.now).blocker, 'pending_request')

    def test_other_503_is_not_retried(self):
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE request SET body=? WHERE id=?', (b'{"error":"other failure"}', 'original'))
        self.assertFalse(self.step(OSError('must not send')))
        self.assertEqual(self.calls, [])
