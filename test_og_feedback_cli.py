import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from og_runtime.__main__ import metrics


class HistoricalFeedbackMetricsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = sqlite3.connect(self.root / 'runtime.sqlite')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE events(seq INTEGER PRIMARY KEY, at REAL, kind TEXT, data TEXT)')
        self.receipt = 'a' * 64
        self.task = 'b' * 64

    def observe_owner(self, stage, at):
        payload = {'takes': [], 'recent': [{'task': self.task, 'hand_ins': [{
            'stage': stage, 'receipt': {'id': self.receipt, 'kind': 'proof'},
        }]}]}
        self.db.execute('INSERT INTO events(at,kind,data) VALUES(?,?,?)',
                        (at, 'status-result', json.dumps({'payload': payload})))
        self.db.commit()

    def test_terminal_feedback_survives_stale_queue_and_splits_are_not_full_proofs(self):
        self.observe_owner('queued', 9000)
        receipts = {
            self.receipt: {'task': self.task, 'stage': 'accepted', 'kind': 'proof',
                           'observed': 8000, 'first_observed_accepted_at': 10},
            'c' * 64: {'task': 'd' * 64, 'stage': 'accepted', 'kind': 'split',
                       'observed': 9999, 'first_observed_accepted_at': 9999},
            'e' * 64: {'task': 'f' * 64, 'stage': 'rejected', 'kind': 'proof',
                       'observed': 9999, 'first_observed_accepted_at': None},
        }
        with patch('og_runtime.__main__.feedback_snapshot', return_value={'receipts': receipts}), \
             patch('og_runtime.__main__.time.time', return_value=10000):
            result = metrics(self.root)
        self.assertEqual(result['accepted_answers_observed'], 1)
        self.assertEqual(result['accepted_first_observed_last_hour'], 0)
        self.assertEqual(result['receipts'][self.receipt]['stage'], 'accepted')
        self.assertEqual(result['receipts'][self.receipt]['first_observed_accepted_at'], 10)
        self.assertEqual(result['receipts']['c' * 64]['kind'], 'split')

    def test_queued_feedback_cannot_erase_owner_acceptance_or_rebase_its_time(self):
        self.observe_owner('accepted', 10)
        self.observe_owner('accepted', 9500)
        observation = {'task': self.task, 'stage': 'queued', 'kind': 'proof',
                       'observed': 9999, 'first_observed_accepted_at': None}
        with patch('og_runtime.__main__.feedback_snapshot',
                   return_value={'receipts': {self.receipt: observation}}), \
             patch('og_runtime.__main__.time.time', return_value=10000):
            result = metrics(self.root)
        self.assertEqual(result['accepted_answers_observed'], 1)
        self.assertEqual(result['accepted_first_observed_last_hour'], 0)
        self.assertEqual(result['receipts'][self.receipt]['stage'], 'accepted')
        self.assertEqual(result['receipts'][self.receipt]['first_observed_accepted_at'], 10)

    def test_unobserved_registration_cannot_replace_native_queue_observation(self):
        self.observe_owner('queued', 9500)
        provisional = {'task': self.task, 'stage': None, 'kind': 'proof',
                       'observed': None, 'first_observed_accepted_at': None}
        with patch('og_runtime.__main__.feedback_snapshot',
                   return_value={'receipts': {self.receipt: provisional}}):
            result = metrics(self.root)
        self.assertEqual(result['receipts'][self.receipt]['stage'], 'queued')
        self.assertEqual(result['accepted_answers_observed'], 0)



if __name__ == '__main__':
    unittest.main()
