import copy
from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('ops_wakeup_wait', Path(__file__).parent / 'ops/ops-wakeup-wait.py')
assert spec is not None and spec.loader is not None
wake = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wake)


class WakeupClock(unittest.TestCase):
    def state(self):
        return {'version': 1, 'epoch': 1000, 'next': {str(p): 1000 for p in wake.PERIODS},
                'pending': None, 'last_ack': None}

    def handle(self, state, now):
        event = wake.due(state, now)
        state['pending'] = event
        wake.acknowledge(state, event['id'], now)
        return event['tiers_minutes']

    def test_initial_review_and_coincident_fifteen_thirty_checks(self):
        state = self.state()
        self.assertEqual(self.handle(state, 1000), [5, 15, 30])
        self.assertIsNone(wake.due(state, 1299.999))
        self.assertEqual(self.handle(state, 1300), [5])
        self.assertEqual(self.handle(state, 1600), [5])
        self.assertEqual(self.handle(state, 1900), [5, 15])
        self.assertEqual(self.handle(state, 2200), [5])
        self.assertEqual(self.handle(state, 2500), [5])
        self.assertEqual(self.handle(state, 2800), [5, 15, 30])

    def test_missed_ticks_coalesce_without_replaying_every_old_tick(self):
        state = self.state()
        self.handle(state, 1000)
        self.assertEqual(self.handle(state, 4600), [5, 15, 30])
        self.assertIsNone(wake.due(state, 4600))
        self.assertEqual(state['next'], {'5': 4900, '15': 5500, '30': 6400})

    def test_unacknowledged_wake_replays_exactly_and_wrong_ack_preserves_it(self):
        state = self.state()
        event = wake.due(state, 1000)
        state['pending'] = event
        self.assertEqual(wake.due(state, 5000), event)
        before = copy.deepcopy(state)
        with self.assertRaises(ValueError):
            wake.acknowledge(state, 'wrong', 5000)
        self.assertEqual(state, before)

    def test_backward_clock_cannot_repeat_a_handled_slot(self):
        state = self.state()
        event = wake.due(state, 1000)
        state['pending'] = event
        wake.acknowledge(state, event['id'], 900)
        self.assertIsNone(wake.due(state, 950))
        self.assertIsNone(wake.due(state, 1000))
        self.assertEqual(wake.due(state, 1300)['tiers_minutes'], [5])


class IntakeWake(unittest.TestCase):
    def setUp(self):
        self.status = {'authority': 'authorized', 'upstream_stop': None,
                       'intake_armed': True, 'intake_draining': False, 'not_before': 0,
                       'pending': [], 'active': [{}], 'capacity': {'effective': 2},
                       'last_intake': None, 'intake': {'blocker': None, 'reconsider_at': None}}
        self.service = {'MainPID': '123', 'started': '456'}

    def test_no_next_is_distinct_from_empty_floor_stop_disarm_and_unknown_take(self):
        now = 1000
        event = wake.intake_event(self.status, self.service, now, None)
        self.assertEqual(event['kind'], 'eligible-intake-stalled')
        self.assertEqual(event['available_slots'], 1)
        self.assertIsNone(event['last_next_age_s'])
        cases = {
            'fresh empty': {'last_intake': {'sent_at': 994, 'outcome': 'no_offer'}},
            'floor': {'not_before': 1010},
            'backoff': {'intake': {'blocker': 'retry_floor', 'reconsider_at': 1200}},
            'STOP': {'upstream_stop': 'stop'},
            'disarmed': {'intake_armed': False},
            'unknown take with capacity left': {'capacity': {'effective': 3}, 'pending': [{'action': 'next'}]},
            'capacity occupied': {'capacity': {'effective': 1}},
            'renewal due': {'intake': {'blocker': 'renewal_due', 'reconsider_at': None}},
        }
        for name, override in cases.items():
            with self.subTest(name=name):
                self.assertIsNone(wake.intake_event({**self.status, **override}, self.service, now, None))
        old = {'sent_at': 800, 'outcome': 'no_offer'}
        event = wake.intake_event({**self.status, 'last_intake': old}, self.service, now, None)
        self.assertEqual(event['last_next_age_s'], 200)

    def test_missing_pid_and_rollout_attestation_are_distinct(self):
        dead = {'MainPID': '0', 'started': None}
        self.assertEqual(wake.intake_event(self.status, dead, 1000, None)['kind'], 'desk-service-missing')
        draining = {**self.status, 'intake_draining': True}
        self.assertEqual(wake.intake_event(draining, dead, 1000, None)['kind'], 'deliberate-intake-pause')
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'rollout.json'
            desk = Path(directory) / 'desk.py'
            marker.write_text(json.dumps({'desk': str(desk), 'rollout': 'release-1',
                                          'drained_at': 900, 'deadline': 1001}))
            marker.chmod(0o644)
            self.assertIsNone(wake.rollout_owner(marker, desk, 1000))
            marker.chmod(0o600)
            self.assertIsNone(wake.rollout_owner(marker, desk.with_name('different.py'), 1000))
            rollout = wake.rollout_owner(marker, desk, 1000)
            self.assertIsNone(wake.intake_event(draining, dead, 1000, rollout))
            self.assertEqual(wake.intake_event(draining, dead, 1001, rollout)['kind'], 'rollout-drain-overdue')

    def test_finite_wait_persists_exact_page_and_intake_ack_preserves_clock(self):
        now = 1000
        event = wake.intake_event(self.status, self.service, now, None)
        next_ticks = {'5': 1300, '15': 1900, '30': 2800}

        def sleep(seconds):
            nonlocal now
            now += seconds
            self.assertLessEqual(now, 1090)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            wake.save(path, {'version': 1, 'epoch': 1000, 'next': next_ticks, 'pending': None})

            def command(*args):
                output = io.StringIO()
                with patch.object(wake.sys, 'argv', ['waiter', '--state', str(path), *args]), redirect_stdout(output):
                    wake.main()
                return json.loads(output.getvalue())

            with (patch.object(wake.time, 'time', side_effect=lambda: now),
                  patch.object(wake.time, 'monotonic', side_effect=lambda: now),
                  patch.object(wake.time, 'sleep', side_effect=sleep),
                  patch.object(wake, 'sample_intake', return_value=event) as sample):
                page = command('--desk', '/exact/desk.py', 'wait')
                self.assertEqual(now, 1090)
                self.assertEqual(sample.call_count, 7)
                self.assertEqual(page['tiers_minutes'], [])
                self.assertEqual(page['intake']['kind'], 'eligible-intake-stalled')
                self.assertEqual(command('pending'), page)
                self.assertEqual(command('wait'), page)
                command('ack', page['id'])
            state = wake.load(path)
            self.assertEqual(state['next'], next_ticks)
            self.assertEqual(wake.observe_intake(state, event, now), (None, False))
            self.assertEqual(wake.observe_intake(state, None, now + 15), (None, True))
            self.assertEqual(wake.observe_intake(state, event, now + 30), (None, False))
