"""Producer handoff and archived-board replay, with no transport or model calls."""
from concurrent.futures import Future
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from desk_observer import capture_board
from frontier import journal, put
import proof_recovery as controller
import opportunity_feed as feed


class CheckedPoolProducer(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = self.root / 'research.sqlite3'
        self.db = self.enterContext(controller.connect(self.database))
        self.db.executescript(controller.SCHEMA)
        self.pin = 'a' * 40

    def test_board_retries_durable_notification_with_only_exact_offerability(self):
        with journal(self.root, write=True) as source:
            put(source, 'accepted_tip', self.pin)
        accepted = self.enterContext(patch.object(feed, 'git', return_value=self.pin.encode()))
        self.enterContext(patch.object(feed, 'on_pin', return_value=b''))
        observe = Mock()

        def capture(timestamp, availability):
            gaps = [{'id': f'L-meta-{n:03d}', 'title': 'A bound', 'kind': 'prove', 'level': 'hard',
                     'points': n, 'held': n != 1} for n in (1, 2)]
            for gap, flag in zip(gaps, availability):
                gap['offerable'] = flag
            body = {'updated_at': timestamp, 'open_gaps': len(gaps), 'gaps': gaps}
            return capture_board(self.root, lambda: json.dumps(body).encode())

        legacy = capture('2026-01-01T12:00:00Z', (False, 1))
        self.assertTrue(feed.sync(self.db, self.root, observe=observe))
        observe.assert_not_called()
        self.assertEqual(feed.setting(self.db, 'board'), legacy['sha256'])
        self.assertIsNone(feed.setting(self.db, 'checked_board'))

        stamp = '2026-01-01T12:01:00+00:00'
        current = capture(stamp, (False, True))
        observe.side_effect = sqlite3.OperationalError('busy')
        self.assertFalse(feed.sync(self.db, self.root, observe=observe))
        self.assertEqual(feed.setting(self.db, 'board'), legacy['sha256'])
        self.assertIsNone(feed.setting(self.db, 'checked_board'))

        observe.reset_mock(side_effect=True)
        self.assertTrue(feed.sync(self.db, self.root, observe=observe))
        observe.assert_called_once_with({'L-meta-001': False, 'L-meta-002': True},
                                        datetime.fromisoformat(stamp).timestamp())
        self.assertEqual(feed.setting(self.db, 'checked_board'), current['sha256'])
        self.assertTrue(feed.sync(self.db, self.root, observe=observe))
        accepted.return_value = b'b' * 40
        with journal(self.root, write=True) as source:
            put(source, 'accepted_tip', 'b' * 40)
        self.assertTrue(feed.sync(self.db, self.root, observe=observe))
        self.assertEqual(observe.call_count, 1)

    def test_checked_offers_bypass_saturated_slots(self):
        statement = sha256(b'True').hexdigest()
        source = b'checked source'
        digest = sha256(source).hexdigest()
        gap = 'L-meta-001'
        stage = self.root / 'verified'
        capsule = {'gap': gap, 'statement_sha256': statement,
                   'evidence': {'kind': 'checked', 'source_sha256': digest}}
        with self.db:
            feed.mark(self.db, 'pin', self.pin)
            self.db.execute('INSERT INTO board VALUES(?,?)', (gap, 'bound'))

        ctl = controller.Controller(self.db, self.database, self.root, self.root, self.root, None, None)
        for n in range(controller.SLOTS):
            ctl.active[Future()] = ('model', str(n), f'L-meta-{10+n:03d}', None)
        with (patch.object(feed, 'sync', return_value=True), patch.object(controller.desk, '_guard_stop'),
              patch.object(ctl, 'viewing', return_value=True),
              patch.object(controller.named_intent, 'checked_stages', return_value=[(gap, digest, stage)]),
              patch.object(controller.desk, '_checked_intake_stage', return_value=(stage, {'statement': 'True'}, source)),
              patch.object(controller.evidence, 'statement', return_value={'statement': 'True', 'statement_sha256': statement}),
              patch.object(controller.checked_pool, 'offer') as offer,
              patch.object(controller.checked_pool, 'retire_accepted', return_value=True)):
            self.assertEqual(ctl.step(), 'current')
            self.assertEqual(ctl.step(), 'current')
        self.assertEqual(len(ctl.active), controller.SLOTS)
        offer.assert_called_once_with(self.root, controller.key_for(capsule), gap, statement, stage, digest)
        self.assertEqual(dict(self.db.execute('SELECT gap,phase FROM observation')), {gap: 'pooled'})
