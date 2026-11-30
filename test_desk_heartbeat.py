import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from email.utils import formatdate
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import desk
import desk_heartbeat as heartbeat
from test_desk import receipt, reply, StopSchedule


class Crash(BaseException):
    pass


class BeatRecovery(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.now = 1_700_000_000.0
        self.a = {'handle': desk.HANDLE, 'not_before': 0, 'retired': [], 'handoff': 'offline fixture'}
        auth = self.work / 'authority.json'
        auth.write_text(json.dumps(self.a))
        auth.chmod(0o600)
        self.grant = receipt(1)
        self.gap, self.token = self.grant['gap']['id'], self.grant['lease']['id']
        self.call('next', lambda *_: reply(self.grant))
        self.now += desk.BEAT_INTERVAL

    def clock(self):
        return self.now

    def call(self, action, transport, *, scheduled=False, **values):
        with desk.writer(self.work) as db:
            return desk.dispatch(db, argparse.Namespace(command=action, hard=False, gap=self.gap, **values),
                                 self.a, self.clock, transport, schedule_work=self.work if scheduled else None)

    def restart_reply(self):
        return reply({'error': heartbeat.RESTARTED, 'retry_after_s': 9}, status=503, retry='11')

    def fail_beat(self, *, scheduled=True):
        with self.assertRaises(desk._UncertainRequest):
            self.call('beat', lambda *_: self.restart_reply(), scheduled=scheduled)
        return desk.status(self.work, self.now)['fenced_beats'][0]

    def read_reply(self, body, *, date=None, cache='no-store', age=None):
        return desk.Reply(200, None, json.dumps(body).encode(), formatdate(self.now if date is None else date,
                                                                         usegmt=True), cache, age)

    def lease_read(self, **overrides):
        return self.read_reply({'lease': self.token, 'gap': self.gap, 'handle': desk.HANDLE,
                                'live': True, 'expires_at': self.grant['lease']['expires_at']} | overrides)

    def step(self):
        return self.read_reply({'gap': self.gap, 'state': 'leased'})

    def recover(self, original, transport):
        with desk.writer(self.work) as db:
            return desk._recover_beat(db, original, self.work, self.clock, transport)

    def valid_read(self):
        original = self.fail_beat()
        self.now += 11
        self.recover(original, lambda action, params: self.lease_read() if (action, params) == (
            'lease', {'id': self.token}) else self.fail('unexpected transport'))
        self.now += desk.SPACING
        return original

    def test_scheduler_paces_and_journals_one_successor_without_clearing_original(self):
        sent = self.now
        calls = []

        def transport(action, params):
            calls.append((self.now, action, params))
            if len(calls) == 1:
                return self.restart_reply()
            if action == 'lease':
                return self.lease_read()
            if action == 'step':
                return self.step()
            if len(calls) == 4 and action == 'beat':
                return reply({'lease': self.grant['lease']})
            self.fail('unexpected second successor')

        def sleep(delay):
            if len(calls) == 4:
                raise StopSchedule
            self.now += delay

        with self.assertRaises(StopSchedule), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            desk.main(['schedule'], work=self.work, clock=self.clock, transport=transport, sleep=sleep)
        self.assertEqual(calls, [(sent, 'beat', {'lease': self.token}), (sent+11, 'lease', {'id': self.token}),
                                 (sent+16, 'step', {'gap': self.gap}), (sent+16, 'beat', {'lease': self.token})])
        with desk.writer(self.work) as db:
            old, fresh, completed, retained = db.execute(
                'SELECT b.original,b.fresh,b.renewed,r.outcome FROM beat_recovery b JOIN request r ON r.id=b.original'
            ).fetchone()
            self.assertNotEqual(old, fresh)
            self.assertEqual((completed, retained), (1, None))
        state = desk.status(self.work, self.now)
        self.assertEqual(state['pending_on_active'], [self.gap])
        self.assertTrue(state['active'][0]['heartbeat_restored'])
        with self.assertRaises(desk.DeskError):
            self.call('release', self.fail, reason='other', program=None)
        self.now += desk.BEAT_INTERVAL
        self.call('beat', lambda *_: reply({'lease': self.grant['lease']}), scheduled=True)
        self.now += desk.BEAT_INTERVAL
        with self.assertRaises(desk._UncertainRequest):
            self.call('beat', lambda *_: self.restart_reply(), scheduled=True)
        self.now += 15
        self.assertNotIn('beat_recovery', desk.status(self.work, self.now))

    def test_pre_rollout_equivalent_response_is_not_enrolled_and_unrelated_beat_continues(self):
        original = self.fail_beat(scheduled=False)
        self.now += 15
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE intake SET armed=1')
        self.call('next', lambda *_: reply(receipt(2)), scheduled=True)
        self.now += desk.BEAT_INTERVAL
        with desk.writer(self.work) as db:
            desk.dispatch(db, argparse.Namespace(command='beat', gap='L-meta-2'), self.a, self.clock,
                          lambda *_: reply({'lease': receipt(2)['lease']}), schedule_work=self.work)
        state = desk.status(self.work, self.now)
        self.assertNotIn('beat_recovery', state)
        self.assertEqual(state['fenced_beats'], [original])
        self.assertEqual(state['active'][1]['beat'], self.now)

    def test_live_read_must_be_exact_non_cached_and_unexpired(self):
        variants = ('wrong_id', 'wrong_handle', 'wrong_gap', 'gone', 'withdrawn', 'short_expiry', 'cache', 'stale')
        for variant in variants:
            with self.subTest(variant=variant):
                # Each trial gets a distinct exact lease and isolated ledger.
                self.setUp()
                original = self.fail_beat()
                self.now += 11
                responses = {
                    'wrong_id': self.lease_read(lease=receipt(2)['lease']['id']),
                    'wrong_handle': self.lease_read(handle='other'), 'wrong_gap': self.lease_read(gap='L-meta-2'),
                    'gone': self.lease_read(live=False), 'withdrawn': self.lease_read(withdrawn=True),
                    'short_expiry': self.lease_read(expires_at=datetime.fromtimestamp(self.now+1, timezone.utc).isoformat()),
                }
                raw = self.lease_read()
                responses['cache'] = desk.Reply(200, None, raw.body, raw.date, 'max-age=15')
                responses['stale'] = desk.Reply(200, None, raw.body, formatdate(self.now-2, usegmt=True), 'no-store')
                self.assertEqual(self.recover(original, lambda *_: responses[variant])[0], 1)
                self.now += 10
                with self.assertRaises(desk._ScheduleChanged):
                    self.recover(original, self.fail)
                self.assertEqual(desk.status(self.work, self.now)['fenced_beats'], [original])

    def test_recheck_after_read_respects_stop_release_expiry_reoffer_and_staleness(self):
        denied = ('withdrawal', 'pr_open', 'unknown_step', 'wrong_step', 'stale_step')
        for variant in ('stop', 'release_during_step_read', 'local_expiry', 'reoffer', 'stale', *denied):
            with self.subTest(variant=variant):
                self.setUp()
                original = self.valid_read()
                if variant == 'stop':
                    with desk.writer(self.work) as db, db:
                        desk._latch_stop(db, 'f' * 40)
                elif variant in ('local_expiry', 'reoffer'):
                    with desk.writer(self.work) as db, db:
                        db.execute('UPDATE lease SET expiry=? WHERE id=?', (self.now-1, self.token))
                        if variant == 'reoffer':
                            db.execute('UPDATE intake SET armed=1')
                    if variant == 'reoffer':
                        grant = self.grant | {'lease': receipt(2)['lease']}
                        self.call('next', lambda *_: reply(grant), scheduled=True)
                        self.now += desk.SPACING
                elif variant == 'stale':
                    self.now += heartbeat.MAX_AGE

                def transport(action, params):
                    self.assertEqual((action, params), ('step', {'gap': self.gap}))
                    if variant in ('withdrawal', 'pr_open', 'unknown_step'):
                        state = {'withdrawal': 'not_open', 'pr_open': 'pr_open', 'unknown_step': 'unrecognized'}[variant]
                        return self.read_reply({'gap': self.gap, 'state': state})
                    if variant == 'wrong_step':
                        return self.read_reply({'gap': 'L-meta-2', 'state': 'leased'})
                    if variant == 'stale_step':
                        return self.read_reply({'gap': self.gap, 'state': 'leased'}, date=self.now - 2)
                    self.assertEqual(variant, 'release_during_step_read')
                    with desk._local_writer(self.work) as db:
                        desk._queue_release(db, self.gap, 'other', None, self.now)
                    return self.step()

                if variant in denied:
                    self.assertEqual(self.recover(original, transport)[0], 1)
                else:
                    with self.assertRaises((desk._ScheduleChanged, desk._UpstreamStopped)):
                        self.recover(original, transport)
                with desk.writer(self.work) as db:
                    self.assertIsNone(db.execute('SELECT fresh FROM beat_recovery WHERE original=?', (original,)).fetchone()[0])

    def test_restart_after_fresh_reservation_or_capture_never_resends(self):
        for captured in (False, True):
            with self.subTest(captured=captured):
                self.setUp()
                original = self.valid_read()

                def transport(action, _):
                    if action == 'step':
                        return self.step()
                    self.assertEqual(action, 'beat')
                    if captured:
                        return reply({'lease': self.grant['lease']})
                    raise Crash

                with self.assertRaises(Crash):
                    if captured:
                        with patch.object(desk, 'finish', side_effect=Crash()):
                            self.recover(original, transport)
                    else:
                        self.recover(original, transport)
                fresh = next(r['id'] for r in desk.status(self.work, self.now)['pending'] if r['id'] != original)
                self.now += 15
                with self.assertRaises(desk._ScheduleChanged):
                    self.recover(original, self.fail)
                if captured:
                    with desk.writer(self.work) as db:
                        code, _ = desk.recover(db, argparse.Namespace(request=fresh, evidence=None, board=None),
                                               self.a, self.now)
                    self.assertEqual(code, 0)
                state = desk.status(self.work, self.now)
                self.assertEqual(bool(state['active'][0].get('heartbeat_restored')), captured)
                self.assertIn(original, state['fenced_beats'])


if __name__ == '__main__':
    unittest.main()
