import copy
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('recovery_wake', Path(__file__).parent / 'ops/ops-wakeup-wait.py')
assert spec is not None and spec.loader is not None
wake = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wake)


class RecoveryAlert(unittest.TestCase):
    def status(self, blocker: str | None = 'pending_request'):
        return dict(authority='authorized', upstream_stop=None, intake_armed=True,
                    intake_draining=False, active=[], pending=[dict(action='next')],
                    capacity=dict(effective=64), not_before=0,
                    last_intake=dict(sent_at=100, outcome='unresolved'),
                    intake=dict(blocker=blocker, reconsider_at=None))

    def event(self, status, now):
        return wake.intake_event(status, dict(started='1', MainPID='10'), now, None)

    def test_pending_recovery_alerts_after_continuous_ninety_seconds(self):
        state = {}
        for now in range(200, 290, 15):
            page, _ = wake.observe_intake(state, self.event(self.status(), now), now)
            self.assertIsNone(page)
        page, _ = wake.observe_intake(state, self.event(self.status(), 290), 290)
        self.assertEqual(page['kind'], 'intake-recovery-blocked')
        self.assertEqual(page['blocker'], 'pending_request')
        state['intake_ack'] = page['episode']
        self.assertIsNone(wake.observe_intake(state, self.event(self.status(), 305), 305)[0])

    def test_isolated_unknown_take_does_not_hide_eligible_stall(self):
        self.assertEqual(self.event(self.status(None), 200)['kind'], 'eligible-intake-stalled')

    def test_owner_pause_stop_capacity_and_backpressure_do_not_page_as_recovery(self):
        original = self.status()
        for change in (dict(intake_armed=False), dict(upstream_stop='accepted'),
                       dict(capacity=dict(effective=1)),
                       dict(intake=dict(blocker='retry_floor', reconsider_at=300))):
            status = copy.deepcopy(original)
            status.update(change)
            self.assertIsNone(self.event(status, 200))

    def test_completed_recovery_ends_episode(self):
        state = {}
        wake.observe_intake(state, self.event(self.status(), 200), 200)
        status = self.status(None)
        status['last_intake'] = dict(sent_at=210, outcome='grant')
        self.assertIsNone(self.event(status, 220))
        wake.observe_intake(state, None, 220)
        self.assertNotIn('intake_sample', state)
