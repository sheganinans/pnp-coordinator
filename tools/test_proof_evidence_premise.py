import sqlite3
from unittest import TestCase

from proof_evidence_premise import review_premise


def check(n, **changes):
    return dict({
        'gap': 'L-meta-100',
        'statement_sha256': 'a' * 64,
        'assumptions_sha256': 'b' * 64,
        'lean_mode': 'kernel',
        'premise': 'strict-bound',
        'run': f'private-run-{n}',
        'evidence_sha256': f'{n:064x}',
        'independence_group': f'private-group-{n}',
        'result': 'failed',
    }, **changes)


class PremiseEvidenceTests(TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)

    def review(self, n, **changes):
        return review_premise(self.db, check(n, **changes))

    def review_alert(self, n, **changes):
        alert = self.review(n, **changes)
        assert alert is not None, 'expected an independent failed premise alert'
        return alert

    def test_second_and_third_independent_failures_use_same_redacted_ops_cohort(self):
        self.assertIsNone(self.review(1))
        cohort, audience, message = self.review_alert(2)
        self.assertRegex(cohort, r'^premise:[0-9a-f]{64}$')
        self.assertEqual(audience, 'ops')
        self.assertEqual(message, 'Repeated failed premise: L-meta-100 / strict-bound')
        self.assertEqual(self.review(3), (cohort, audience, message))
        self.assertIsNone(self.review(4, independence_group=check(2)['independence_group']))

    def test_same_run_source_or_group_never_adds_an_independent_alert(self):
        first = check(1)
        self.assertIsNone(review_premise(self.db, first))
        self.assertIsNone(self.review(2, run=first['run']))
        self.assertIsNone(self.review(3, evidence_sha256=first['evidence_sha256']))
        self.assertIsNone(self.review(4, independence_group=first['independence_group']))
        # Novel identities observed in the non-independent checks cannot be recycled.
        self.assertIsNone(self.review(5, evidence_sha256=check(2)['evidence_sha256']))
        self.assertIsNone(self.review(6, run=check(3)['run']))
        self.assertIsNone(self.review(7, run=check(4)['run']))
        self.assertIsNone(self.review(8, evidence_sha256=check(4)['evidence_sha256']))
        # A group attached only to a repeated run can later submit a fresh check.
        self.assertIsNotNone(self.review(9, independence_group=check(2)['independence_group']))

    def test_each_context_dimension_splits_the_cohort(self):
        self.assertIsNone(self.review(1))
        variations = {
            'gap': 'L-meta-101',
            'statement_sha256': 'c' * 64,
            'assumptions_sha256': 'd' * 64,
            'lean_mode': 'elaborator',
            'premise': 'weak-bound',
        }
        keys = set()
        for field, other in variations.items():
            with self.subTest(field=field):
                changes = {field: other}
                self.assertIsNone(self.review(2, **changes))
                keys.add(self.review_alert(3, **changes)[0])
        keys.add(self.review_alert(2)[0])
        self.assertEqual(len(keys), len(variations) + 1)

    def test_replayed_records_do_not_alert(self):
        self.assertIsNone(self.review(1))
        self.assertIsNone(self.review(1))
        self.assertIsNotNone(self.review(2))
        self.assertIsNone(self.review(1))
        self.assertIsNone(self.review(2))

    def test_nonfailures_do_not_count_or_consume_identities(self):
        for n, result in enumerate(('passed', 'timeout', 'inconclusive'), 1):
            self.assertIsNone(self.review(n, result=result))
        self.assertIsNone(self.review(1))
        self.assertIsNotNone(self.review(2))

    def test_rejects_invalid_records_without_echoing_input(self):
        for field, value in (
            ('gap', ''), ('gap', 'x' * 65), ('premise', 'a\nprivate'), ('premise', 'é'),
            ('lean_mode', 'two words'), ('run', 3), ('independence_group', 'x' * 129),
            ('statement_sha256', 'A' * 64), ('assumptions_sha256', True),
            ('evidence_sha256', '0' * 63), ('result', 'unknown'), ('result', []),
        ):
            with self.subTest(field=field, value=value), self.assertRaisesRegex(
                ValueError, f'invalid premise check {field}$'
            ):
                self.review(1, **{field: value})
        missing = check(1)
        del missing['premise']
        for record in (missing, check(1, unexpected=True), None):
            with self.assertRaisesRegex(ValueError, 'invalid premise check fields'):
                review_premise(self.db, record)

    def test_initializer_and_evidence_respect_caller_transaction(self):
        self.db.execute('CREATE TABLE caller_write (id INTEGER)')
        self.db.execute('BEGIN')
        self.db.execute('INSERT INTO caller_write VALUES (1)')
        self.assertIsNone(self.review(1))
        self.db.rollback()
        self.assertIsNone(self.db.execute('SELECT id FROM caller_write').fetchone())
        self.assertIsNone(self.db.execute("SELECT name FROM sqlite_master WHERE name = 'proof_evidence_premise_checks'").fetchone())
        self.assertIsNone(self.review(2))
        self.db.commit()
        self.assertIsNotNone(self.review(1))
        self.db.rollback()
        self.assertIsNotNone(self.review(1))
