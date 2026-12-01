from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import proof_evidence_alerts as alerts
from test_proof_evidence_public import method, pair


class EvidenceDelivery(TestCase):
    def test_evidence_only_enqueues_on_exact_threshold_and_routes_once(self):
        certificate = dict(gap='L-meta-812', candidate_sha256='a' * 64,
                           check_evidence_sha256='b' * 64)
        premise = dict(gap='L-meta-813', statement_sha256='c' * 64, assumptions_sha256='d' * 64,
                       lean_mode='prove', premise='preserves-circuit-size', result='failed', run='one',
                       independence_group='direct', evidence_sha256='e' * 64)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'evidence.sqlite3'
            with alerts.journal(path) as db:
                def add(kind, payload):
                    return alerts.record(db, dict(kind=kind, reviewed=payload))

                self.assertIsNone(add('certificate', certificate | dict(basis='bytes', bytes=524_288)))
                oversize = add('certificate', certificate | dict(basis='bytes', bytes=524_289))
                self.assertIsNone(add('certificate', certificate | dict(basis='cold_dependency', dependency_ms=75_000,
                                                                       build_ms=90_000, full_ms=150_000)))
                cold = add('certificate', certificate | dict(basis='cold_dependency', dependency_ms=75_001,
                                                              build_ms=90_000, full_ms=150_000))
                with self.assertRaises(ValueError):
                    add('certificate', certificate | dict(basis='cold_dependency', dependency_ms=90_001,
                                                          build_ms=90_000, full_ms=150_000))
                self.assertIsNone(add('premise', premise))
                repeated = add('premise', premise | dict(run='two', independence_group='reduction', evidence_sha256='f' * 64))
                proof_pair = add('pair', pair())
                method_id = add('method', method())
                self.assertEqual(len({oversize, cold, repeated, proof_pair, method_id, None}), 6)

            pane, mail = [], []
            emit = lambda topic, text: pane.append((topic, text))

            def fail_mail(_key, _message):
                raise OSError('fixture mailbox temporarily unavailable')

            alerts.deliver(path, emit, send=fail_mail)
            with self.assertRaises(OSError):
                alerts.deliver(path, emit, send=fail_mail)
            for _ in range(3):  # Each call reopens the durable cursor; last call sees the same reviewed events.
                alerts.deliver(path, emit, send=lambda key, message: mail.append((key, message)))
            self.assertEqual(len(pane), 3)
            pane_text = ' '.join(message for _, message in pane)
            self.assertIn('524289 bytes exceeds', pane_text)
            self.assertIn('cold dependency rebuild 75001 ms', pane_text)
            self.assertIn('preserves-circuit-size', pane_text)
            self.assertNotIn('discussions', pane_text)
            self.assertEqual({key for key, _ in mail}, {proof_pair, method_id})
            self.assertEqual(len(mail), 2)
            self.assertTrue(any('regeneration, not proof' in text for _, text in mail))

    def test_cannot_initialize_on_a_foreign_journal(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'foreign.sqlite3'
            with alerts.journal(path) as db:
                db.execute('CREATE TABLE intake_leases (irrelevant TEXT)')
                with self.assertRaisesRegex(ValueError, 'not a reviewed proof evidence database'):
                    alerts.record(db, dict(kind='method', reviewed=method()))
                self.assertFalse(db.execute("SELECT 1 FROM sqlite_schema WHERE name='evidence_outbox'").fetchone())
            with self.assertRaises(ValueError):
                alerts.deliver(path, lambda *_: self.fail('foreign journal emitted evidence'))
