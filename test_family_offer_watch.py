from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from family_offer_watch import capture, events, writer

STAMP = '2026-12-03T15:52:13.953Z'
NEXT = '2026-12-03T15:54:14.763Z'
POSTED = '2026-12-03T14:47:57.526Z'
A, B, C, D = ('L-meta-101', 'L-meta-102', 'L-meta-103', 'L-meta-104')
FAMILY = 'Increasing seven-input function: each AND/OR/NOT circuit has an AND/OR one no larger'


def row(gap, *, offerable=True, kind='prove', title=FAMILY, **extra):
    return dict(id=gap, offerable=offerable, kind=kind, posted_at=POSTED, title=title, **extra)


def board(*rows, stamp=STAMP):
    return json.dumps({'updated_at': stamp, 'open_gaps': len(rows) + 100, 'gaps': rows}).encode()


def lookup(gap, **overrides):
    stem = gap.replace('-', '_')
    item = dict(id=gap, file=f'lean/PEqualNP/Outside/{stem}.lean', module=f'PEqualNP.Outside.{stem}',
                statement='∀ n : Nat, n = n', imports=['PEqualNP.Defs'], offerable_now=True, posted_at=POSTED)
    item.update(overrides)
    return json.dumps({'updated_at': NEXT, 'gaps': [item], 'checked': [], 'withdrawn': {}}).encode()


class FamilyOffers(unittest.TestCase):
    def test_same_stamp_positive_changes_replay_and_omission(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = board(row(A, offerable=False), row(B))
            second = board(row(A, points=20))
            with writer(root) as db:
                self.assertEqual(capture(db, first)['changes'], 2)
                self.assertEqual(capture(db, second)['changes'], 1)
                self.assertEqual(capture(db, second)['changes'], 0)
            # State survives restart. An older body at the same timestamp cannot undo a positive observation.
            with writer(root) as db:
                self.assertEqual(capture(db, first)['status'], 'replayed-observation')
                self.assertEqual(capture(db, board(row(A, points=99), row(B)))['changes'], 0)
                self.assertEqual(capture(db, board(row(A, offerable=False), stamp=NEXT))['changes'], 1)
                self.assertEqual(capture(db, second)['status'], 'older-observation')
                self.assertEqual(capture(db, board(row(A), stamp=NEXT))['changes'], 1)
            seen = events(root, 0)
            self.assertEqual([(event['id'], event['offerable']) for event in seen],
                             [(A, False), (B, True), (A, True), (A, False), (A, True)])

    def test_one_lookup_per_observation_for_listed_ordinary_shortlist_only(self):
        with TemporaryDirectory() as tmp, writer(Path(tmp)) as db:
            calls = []

            def fetch(gap):
                calls.append(gap)
                return lookup(gap)

            common = [row(C, kind='value'), row(D, title='Unrelated ordinary unit')]
            first = board(row(A), row(B), *common)
            self.assertEqual(capture(db, first, fetch_row=fetch)['lookup'], 'statement-observed')
            self.assertEqual(calls, [A])
            # Do not use the deferred B lookup while B is missing from this projection.
            self.assertNotIn('lookup', capture(db, board(row(A), *common), fetch_row=fetch))
            self.assertEqual(calls, [A])
            fresh = board(row(A), row(B), *common, stamp=NEXT)
            self.assertEqual(capture(db, fresh, fetch_row=fetch)['lookup'], 'statement-observed')
            self.assertNotIn('lookup', capture(db, fresh, fetch_row=fetch))
            self.assertEqual(calls, [A, B])
            exacts = [e for e in events(Path(tmp), 0) if e['type'] == 'statement-observed']
            self.assertEqual([e['id'] for e in exacts], [A, B])
            self.assertEqual(exacts[1]['statement_sha256'], sha256('∀ n : Nat, n = n'.encode()).hexdigest())
            self.assertEqual(exacts[1]['module'], 'PEqualNP.Outside.L_meta_102')
            self.assertEqual(exacts[1]['offer_kind'], 'prove')
            self.assertEqual(events(Path(tmp), exacts[0]['seq'])[-1], exacts[1])

    def test_missing_or_changed_exact_row_never_becomes_a_candidate(self):
        cases = [lookup(B), lookup(A, offerable_now=False), lookup(A, posted_at=STAMP),
                 lookup(A, kind='refute'), json.dumps({'updated_at': NEXT, 'gaps': []}).encode()]
        for raw in cases:
            with self.subTest(raw=raw), TemporaryDirectory() as tmp, writer(Path(tmp)) as db:
                self.assertEqual(capture(db, board(row(A)), fetch_row=lambda _: raw)['lookup'],
                                 'statement-unconfirmed')
                self.assertNotIn('lookup', capture(db, board(row(A)), fetch_row=lambda _: lookup(A)))
                self.assertEqual([event['type'] for event in events(Path(tmp), 0)],
                                 ['offer-observed', 'statement-lookup', 'statement-unconfirmed'])


if __name__ == '__main__':
    unittest.main()
