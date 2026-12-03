import copy
import importlib.util
from pathlib import Path
import unittest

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
