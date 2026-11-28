"""Replay Lead nomination admission and natural slot ordering without desk or models."""
from concurrent.futures import Future
from datetime import datetime, timezone
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import opportunity_feed as feed
import proof_recovery as recovery
import recovery_nomination as nomination
from opportunity_worker import ResearchError, _prepare


class StudyQueue(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = int(time.time())
        self.tree = self.root / 'accepted'
        subprocess.run(['git', 'init', '-q', str(self.tree)], check=True)
        (self.root / 'main.git').symlink_to(self.tree / '.git')
        self.donor = 'lean/PEqualNP/Outside/L_meta_221.lean'
        path = self.tree / self.donor
        path.parent.mkdir(parents=True)
        path.write_text('theorem PEqualNP.Outside.L_meta_221 : True := by trivial\n')
        self.git('add', self.donor)
        self.git('commit', '-qm', 'accepted donor')
        self.pin = self.git('rev-parse', 'HEAD')
        self.git('update-ref', feed.ACCEPTED_REF, self.pin)
        self.database = self.root / 'research.sqlite3'
        self.db = self.enterContext(recovery.connect(self.database))
        self.db.executescript(recovery.SCHEMA)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.tree, '-c', 'user.name=Fixture', '-c',
                                        'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
                                        '-c', 'core.hooksPath=/dev/null', *args], text=True).strip()

    def stamp(self, shift):
        return datetime.fromtimestamp(self.now + shift, timezone.utc).isoformat()

    def record(self, ident, **updates):
        return dict(id=ident, sender='lead', kind='priority', action=nomination.ACTION, at=self.stamp(-1),
                    ref=f'{self.pin}:{self.donor}', summary=json.dumps(dict(
                        premise='Boundary footprints may determine compatibility.',
                        decision='Reuse only if exact compatibility is preserved.',
                        check='Compare eight independent examples with direct enumeration.',
                        stop='Stop on the first disagreement.',
                        expires_at=self.stamp(100), budget=nomination.BUDGET) | updates))

    def enqueue(self, ident, **updates):
        return nomination.enqueue(self.db, self.root, self.record(ident, **updates), ident, self.now)

    def controller(self):
        executor = Mock()
        executor.submit.side_effect = lambda *_a, **_k: Future()
        wake = Mock()
        args = (self.db, self.database, self.root, self.root, self.root, executor, wake)
        return recovery.Controller(*args)

    def test_next_eligible_slot_without_preempting_and_fairness_before_second(self):
        ctl = self.controller()
        self.assertEqual(self.enqueue('study-a'), 'queued')
        for n in range(recovery.SLOTS):
            ctl.active[Future()] = ('model', f'active-{n}', f'L-meta-{n}', None)
        ctl._fill()
        self.assertEqual(nomination.status(self.db)['phase'], 'new')
        self.assertEqual(self.enqueue('study-b', check='Check all ten alternative examples.'), 'busy')
        active = set(ctl.active)
        ctl.active.pop(active.pop())
        ctl._fill()
        self.assertEqual(nomination.status(self.db)['phase'], 'model')
        self.assertTrue(active.issubset(ctl.active))
        route = next(j for j in ctl.active if j not in active)
        model_capsule = ctl.executor.submit.call_args.args[1]
        _prepare(model_capsule)
        self.assertTrue(model_capsule['gap'].startswith('L-study-'))
        self.assertIn('independent examples', model_capsule['statement'])
        with self.assertRaises(ResearchError):
            _prepare(model_capsule | {'gap': 'L-meta-224'})
        with self.assertRaises(ResearchError):
            _prepare(model_capsule | {'evidence': model_capsule['evidence'] | {'kind': 'accepted-transfer'}})
        route.set_result({'decision':'skip'})
        ctl._collect(True)
        self.assertEqual(self.enqueue('study-b', check='Check all ten alternative examples.'), 'queued')
        with self.db:
            feed._offer(self.db, 'L-meta-224', 'accepted-transfer', 'changed', self.pin, {})
        with patch.object(ctl, 'viewing', return_value=True):
            ctl._fill()
            self.assertEqual(nomination.status(self.db)['phase'], 'new')
            routine = next(j for j, job in ctl.active.items() if job[0] == 'screening')
            routine.set_result(model_capsule | {
                'gap': 'L-meta-224', 'evidence': model_capsule['evidence'] | {'kind': 'accepted-transfer'},
            })
            ctl._collect(True)
            self.assertEqual(feed.setting(self.db, 'last_research_lane'), 'routine')
        self.assertIsNotNone(next(j for j, job in ctl.active.items() if job[2] == 'L-meta-224'))
        self.assertFalse((self.root / 'desk').exists())

    def test_restart_preserves_expiry_fairness_and_no_replay_of_ambiguous_launch(self):
        self.assertEqual(self.enqueue('expired', expires_at=self.stamp(1)), 'queued')
        with self.db:
            nomination.expire(self.db, self.now + 2)
        self.assertEqual(nomination.status(self.db)['phase'], 'expired')
        self.assertEqual(self.enqueue('renamed'), 'duplicate')
        self.assertEqual(self.enqueue('study-b', check='Check all ten alternative examples.'), 'queued')
        first = self.controller()
        first._fill()
        self.assertEqual(nomination.status(self.db)['phase'], 'model')
        restarted = self.controller()
        restarted.recover()
        restarted._fill()
        self.assertEqual(nomination.status(self.db)['phase'], 'interrupted')
        self.assertFalse(restarted.active)
        self.assertEqual(feed.setting(self.db, 'last_research_lane'), 'lead')

    def test_only_current_single_use_mail_with_pinned_public_source_can_admit(self):
        record = self.record('legit')
        for invalid in (record | {'sender':'ops'}, record | {'action':'high priority'},
                        record | {'at':'2000-01-01T00:00:00Z'},
                        self.record('legit', premise='Work on exact posted L-meta-555 now.'),
                        self.record('legit', budget='unlimited')):
            with self.assertRaises(ValueError):
                nomination.enqueue(self.db, self.root, invalid, 'legit', self.now)
        with self.assertRaises(subprocess.CalledProcessError):
            nomination.enqueue(self.db, self.root, record | {'ref':f'{"a" * 40}:{self.donor}'}, 'legit', self.now)
        self.assertIsNone(nomination.status(self.db))
