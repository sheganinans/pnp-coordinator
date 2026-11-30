"""Offline scheduler fixtures for future-only alternate intake policy."""
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import desk
from test_desk import StopSchedule, receipt, reply


class StreamIntakePolicy(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.now = 1_700_000_000.0
        self.policy_path = self.work / 'intake-policy.json'
        self.file('authority.json', {'handle': desk.HANDLE, 'not_before': 0,
                                     'retired': [], 'handoff': 'offline fixture'})
        with desk.writer(self.work) as db, db:
            db.execute('UPDATE intake SET armed=1')

    def file(self, name, data):
        path = self.work / name
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        return path

    def policy(self, *kinds):
        path = self.file('policy.new', {'fallback': list(kinds)})
        path.replace(self.policy_path)

    def schedule(self, steps, *, ordinary_only=False, end=None):
        """Each entry is (selector, hard, exact gap or None; response)."""
        calls = []
        steps = iter(steps)
        output = io.StringIO()

        def transport(action, params):
            self.assertEqual(action, 'next')
            try:
                expected, response = next(steps)
            except StopIteration:
                self.fail('untracked intake call')
            actual = params.get('gap') or ('hard' if 'hard' in params else params.get('kind'))
            self.assertEqual(expected, actual)
            named = isinstance(expected, str) and expected.startswith('L-')
            state = desk.status(self.work, self.now, _read_ref=False)
            wire = {'handle': desk.HANDLE}
            wire.update({'gap': expected} if named else {'value': '1'})
            if state['active'] or state.get('quarantined_intake') or state.get('fenced_intake'):
                wire['another'] = '1'
            if expected == 'hard':
                wire['hard'] = '1'
            elif expected is not None and not named:
                wire['kind'] = expected
            self.assertEqual(params, wire)
            with contextlib.closing(sqlite3.connect(self.work / 'desk/state.sqlite3')) as db:
                rid, outcome = db.execute('SELECT id,outcome FROM request ORDER BY rowid DESC LIMIT 1').fetchone()
                self.assertIsNone(outcome)
                reservation = db.execute('SELECT selector,granted_lease FROM request_selector WHERE request=?',
                                         (rid,)).fetchone()
                expected_reservation = (expected, None) if expected in ('search', 'cut') else None
                self.assertEqual(reservation, expected_reservation)
                mode = db.execute('SELECT mode FROM request_intake WHERE request=?', (rid,)).fetchone()
                expected_mode = 'named' if named else 'hard' if expected == 'hard' else 'ordinary'
                self.assertEqual(mode, None if reservation else (expected_mode,))
            calls.append(self.now)
            if isinstance(response, BaseException):
                raise response
            return response() if callable(response) else response

        def sleep(delay):
            if end is None:
                raise StopSchedule
            if self.now >= end:
                raise StopSchedule
            self.now = min(end, self.now + max(delay, 0.25))

        with (patch.object(desk.upstream, 'available', return_value=False),
              patch.object(desk.upstream, 'accepted', return_value=None),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(output),
              self.assertRaises(StopSchedule)):
            desk.main(['schedule'] + (['--ordinary-only'] if ordinary_only else []), work=self.work,
                      clock=lambda: self.now, transport=transport, sleep=sleep)
        self.assertEqual(list(steps), [])
        return calls, output.getvalue()

    def test_a_b_rollback_only_changes_future_reservations(self):
        start = self.now
        empty = reply({'gap': None})
        self.policy('search')

        def search_grant():
            self.policy('cut')  # The committed in-flight reservation must still be search.
            return reply(receipt(1))

        def cut_grant():
            self.policy_path.unlink()
            return reply(receipt(2))

        calls, output = self.schedule([
            (None, empty), ('search', search_grant), (None, empty), ('cut', cut_grant),
            (None, empty), ('hard', reply(receipt(3))),
        ], end=start + 75)
        self.assertEqual(calls, [start + 15 * i for i in range(6)])
        with desk.writer(self.work) as db:
            for n, expected in ((1, 'search'), (2, 'cut'), (3, None)):
                original = receipt(n)
                token = original['lease']['id']
                self.assertNotIn(token, output)
                self.assertEqual(desk.grant_selector(db, original['gap']['id'], token), expected)
                self.assertIsNone(desk.grant_selector(db, 'L-meta-99', token))

    def test_both_alternate_on_one_companion_per_ordinary_empty(self):
        self.policy('cut', 'search')
        start = self.now
        empty = reply({'gap': None})
        calls, _ = self.schedule([
            (None, empty), ('cut', empty), (None, empty), ('search', empty), (None, empty), ('cut', empty),
        ], end=start + 75)
        self.assertEqual(calls, [start + 15 * i for i in range(6)])

    def test_bad_policy_and_ambiguous_ordinary_empty_leave_hard_turn_unchanged(self):
        start = self.now
        self.policy_path.write_text('{"fallback":["search"],"fallback":["cut"]}')
        empty = reply({'gap': None})

        def ambiguous_empty():
            self.policy('search')
            return desk.Reply(200, None, b'{"gap":{"id":"L-meta-1"},"gap":null}')

        calls, _ = self.schedule([(None, empty), ('hard', empty), (None, ambiguous_empty), ('hard', empty)],
                                 end=start + 45)
        self.assertEqual(calls, [start + 15 * i for i in range(4)])

    def test_unknown_selector_is_never_isolated_or_replayed(self):
        start = self.now
        self.policy('search')

        def unknown():
            self.policy('cut')
            raise TimeoutError

        self.schedule([(None, reply({'gap': None})), ('search', unknown)], end=start + 30)
        state = desk.status(self.work, self.now, _read_ref=False)
        item, = state['pending']
        rid = item['id']
        self.assertFalse(desk._isolated_ids(state))
        self.schedule([], end=start + 35)  # Restart with B while A is unresolved.
        self.now = max(self.now, start + 15 + desk.REQUEST_TIMEOUT)
        evidence = self.file('recovery.json', {'request': rid, 'action': 'next', 'gap': None, 'lease': None,
                                               'handle': desk.HANDLE, 'source': 'fixture',
                                               'observed_at': self.now, 'outcome': 'not_applied'})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(desk.main(['quarantine-next', rid], work=self.work, clock=lambda: self.now), 2)
            self.assertEqual(desk.main(['recover', rid, '--evidence', str(evidence)], work=self.work,
                                       clock=lambda: self.now), 0)
        self.schedule([(None, reply({'gap': None}))])  # not_applied does not authorize B.
        with desk.writer(self.work) as db:
            self.assertEqual(db.execute('SELECT selector FROM request_selector').fetchone()[0], 'search')

    def test_selector_500_is_not_an_ordinary_continuity_fence(self):
        self.policy('cut')
        start = self.now
        self.schedule([(None, reply({'gap': None})), ('cut', reply({'error': 'fixture'}, status=500))],
                      end=start + 45)
        state = desk.status(self.work, self.now, _read_ref=False)
        self.assertEqual(len(state['pending']), 1)
        self.assertFalse(desk._isolated_ids(state))
        self.assertEqual(desk._schedule_plan(state, self.now).blocker, 'pending_request')

    def test_stop_latched_between_empty_and_companion(self):
        self.policy('cut')
        start = self.now

        def empty_then_stop():
            with desk._local_writer(self.work) as db:
                desk._latch_stop(db, 'f' * 40)
            return reply({'gap': None})

        self.schedule([(None, empty_then_stop)], end=start + 30)
        state = desk.status(self.work, self.now, _read_ref=False)
        self.assertEqual(desk._schedule_plan(state, self.now).blocker, 'upstream_stop')

    def test_named_turn_takes_priority_over_eligible_companion(self):
        self.policy('search')
        start = self.now
        gap = 'L-meta-1'

        def empty_then_queue():
            self.assertEqual(desk.main(['queue-unit', gap], work=self.work, clock=lambda: self.now), 0)
            return reply({'gap': None})

        calls, _ = self.schedule([(None, empty_then_queue), (gap, reply(receipt(1)))], end=start + 15)
        self.assertEqual(calls, [start, start + 15])

    def test_restart_does_not_recreate_companion_from_saved_empty(self):
        self.policy('search', 'cut')
        empty = reply({'gap': None})
        self.schedule([(None, empty)])
        self.now += 15
        self.schedule([(None, empty)])
        with desk.writer(self.work) as db:
            self.assertIsNone(db.execute('SELECT 1 FROM request_selector').fetchone())

    def test_policy_does_not_change_ordinary_only_or_fill_order(self):
        self.policy('search', 'cut')
        start = self.now
        empty = reply({'gap': None})
        calls, _ = self.schedule([(None, empty), (None, empty)], ordinary_only=True, end=start + 5)
        self.assertEqual(calls, [start, start + 5])
        self.now += 15
        start = self.now
        calls, _ = self.schedule([(None, reply(receipt(n))) for n in range(1, 6)],
                                 ordinary_only=True, end=start + 40)
        self.assertEqual(calls, [start + 5 * i for i in range(5)])
        state = desk.status(self.work, self.now, _read_ref=False)
        self.assertEqual(desk._schedule_plan(state, self.now).blocker, 'at_capacity')
        self.schedule([], end=self.now + 15)
