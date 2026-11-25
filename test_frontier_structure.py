"""Exercise proof-card storage against real local journal and catalog tables."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from frontier_catalog import CATALOG, CatalogError, SCHEMA as CATALOG_SCHEMA
from frontier_sources import OUTSIDE
from frontier_structure import STRUCTURE_SCHEMA, link_card, page


GAP = 'L-meta-101'
GOAL = f'{OUTSIDE}L_meta_101.lean'
SOURCE = f'{OUTSIDE}L_meta_200.lean'
OTHER = f'{OUTSIDE}L_meta_201.lean'
PIN_A, PIN_B = 'a' * 40, 'b' * 40
BLOB_A, BLOB_B = '1' * 40, '2' * 40
STATEMENT = 'b' * 64


def anchor(path=SOURCE, blob=BLOB_A, pin=PIN_A):
    return {'kind': 'accepted', 'tip': pin, 'path': path, 'blob': blob}


class ProofCardStore(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parent / '.workdir' / 'verify' / 'proof-card-store'
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        fixture = TemporaryDirectory(dir=scratch)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.db = sqlite3.connect(self.root / 'journal.sqlite3')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE note (id INTEGER PRIMARY KEY, title TEXT NOT NULL, text TEXT NOT NULL, '
                        'evidence TEXT NOT NULL, created INTEGER NOT NULL)')

    def snapshot(self, pin, files):
        with closing(sqlite3.connect(self.root / CATALOG)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            db.executescript(CATALOG_SCHEMA)
            db.execute('INSERT INTO snapshot VALUES (?, ?)', (pin, '{}'))
            for path, blob in files.items():
                db.execute("INSERT OR IGNORE INTO proof VALUES (?, ?, NULL, NULL, '[]', 'no_declaration')",
                           (path, blob))
                db.execute('INSERT INTO entry VALUES (?, ?, ?)', (pin, path, blob))

    def card(self, evidence, gap=GAP, method='case-split', digest=''):
        with self.db:
            note = self.db.execute('INSERT INTO note (title, text, evidence, created) VALUES (?, ?, ?, ?)',
                                   ('Reviewed title', 'Check the transferred hypothesis.', json.dumps(evidence), 1))
            self.assertIsNotNone(note.lastrowid)
            link_card(self.db, note.lastrowid, gap, method, digest)
            return note.lastrowid

    def test_pinned_freshness_and_global_supersession_across_pages(self):
        self.snapshot(PIN_A, {SOURCE: BLOB_A, OTHER: BLOB_A, GOAL: BLOB_A})
        self.snapshot(PIN_B, {SOURCE: BLOB_B})
        self.db.executescript(STRUCTURE_SCHEMA)
        older = self.card([anchor(), anchor(OTHER)])
        unrelated = self.card([anchor()], gap='L-meta-102')
        independent = self.card([anchor()], method='count')
        newer = self.card([anchor(blob=BLOB_B, pin=PIN_B)], digest=STATEMENT)

        recent = page(self.root, self.db, GAP, PIN_A, 0, 1)
        self.assertEqual((recent['pin'], recent['goal']['blob']), (PIN_A, BLOB_A))
        self.assertEqual(recent['next_before'], newer)
        [current] = recent['cards']
        self.assertEqual((current['id'], current['statement_sha']), (newer, STATEMENT))
        self.assertFalse(current['superseded'])
        self.assertEqual(current['freshness'], 'changed')
        self.assertEqual(current['evidence'], [anchor(blob=BLOB_B, pin=PIN_B)])
        self.assertEqual(current['text'], 'Check the transferred hypothesis.')

        prior = page(self.root, self.db, GAP, recent['pin'], recent['next_before'], 1)
        self.assertEqual(prior['next_before'], independent)
        self.assertEqual([(c['id'], c['superseded']) for c in prior['cards']], [(independent, False)])
        history = page(self.root, self.db, GAP, prior['pin'], prior['next_before'], 1)
        [historical] = history['cards']
        self.assertEqual(historical['id'], older)
        self.assertNotEqual(historical['id'], unrelated)
        self.assertTrue(historical['superseded'])
        self.assertEqual(historical['freshness'], 'matched')
        self.assertEqual(historical['anchor_states'], ['matched', 'matched'])
        self.assertIsNone(history['next_before'])

        at_b = page(self.root, self.db, GAP, PIN_B, 0, 8)
        self.assertEqual(at_b['goal'], {'path': GOAL, 'blob': None})
        self.assertEqual([c['freshness'] for c in at_b['cards']], ['matched', 'changed', 'missing'])
        self.assertEqual(at_b['cards'][-1]['anchor_states'], ['changed', 'missing'])
        self.assertTrue(at_b['cards'][-1]['superseded'])

    def test_only_direct_exact_accepted_anchors_and_atomic_rejection(self):
        self.db.executescript(STRUCTURE_SCHEMA)
        for evidence in ([], [anchor()] * 9, {'accepted': anchor()}, [anchor(), {'kind': 'advisory'}],
                         [dict(anchor(), seq=3)], [anchor(path='../unsafe.lean')], [anchor(pin='0' * 40)],
                         [anchor(blob='malformed')]):
            with self.subTest(evidence=evidence), self.assertRaisesRegex(ValueError, 'exact accepted proof anchors'):
                self.card(evidence)
        for selectors in ({'gap': 'R-meta-101-1'}, {'gap': 'L-meta--101'}, {'method': 'with space'},
                          {'method': 'a' * 49}, {'digest': 'B' * 64}, {'digest': 'b' * 63}):
            with self.subTest(selectors=selectors), self.assertRaises(ValueError):
                self.card([anchor()], **selectors)
        self.assertEqual(self.db.execute('SELECT count(*) FROM note').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM proof_card').fetchone()[0], 0)
        note = self.card([anchor()])
        with self.assertRaisesRegex(ValueError, 'already linked'), self.db:
            link_card(self.db, note, GAP, 'different')

    def test_pre_migration_and_bounded_exact_canonical_reductions(self):
        cuts = (1, 2, 3, 4, 5, 8, 9, 10, 999)
        reductions = {f'{OUTSIDE}R_meta_101_{cut}.lean': BLOB_B for cut in cuts}
        lookalikes = ('0', '01', '1000', '2_1', '3x')
        self.snapshot(PIN_A, {GOAL: BLOB_A, **reductions,
                             **{f'{OUTSIDE}R_meta_101_{cut}.lean': BLOB_A for cut in lookalikes},
                             f'{OUTSIDE}R_meta_1011_11.lean': BLOB_A})
        final_cut = f'{OUTSIDE}R_meta_101_999.lean'
        self.snapshot('c' * 40, {final_cut: BLOB_B,
                                  **{f'{OUTSIDE}R_meta_101_{cut}.lean': BLOB_A for cut in lookalikes}})
        with closing(sqlite3.connect((self.root / 'journal.sqlite3').as_uri() + '?mode=ro', uri=True)) as read:
            result = page(self.root, read, GAP, PIN_A, 0, 2)
        self.assertEqual(result['cards'], [])
        self.assertIsNone(result['next_before'])
        self.assertEqual(result['goal'], {'path': GOAL, 'blob': BLOB_A})
        self.assertTrue(result['more_reductions'])
        self.assertEqual(result['reductions'], [
            {'cut': cut, 'path': f'{OUTSIDE}R_meta_101_{cut}.lean', 'blob': BLOB_B} for cut in cuts[:8]
        ])
        edge = page(self.root, self.db, GAP, 'c' * 40, 0, 2)
        self.assertFalse(edge['more_reductions'])
        self.assertEqual(edge['reductions'], [{'cut': 999, 'path': final_cut, 'blob': BLOB_B}])
        with self.assertRaisesRegex(CatalogError, 'not built for this pin'):
            page(self.root, self.db, GAP, PIN_B, 0, 2)
        with self.assertRaisesRegex(CatalogError, 'exact indexed accepted pin'):
            page(self.root, self.db, GAP, '', 0, 2)
        for cursor, limit in ((-1, 2), ('2', 2), (2**63, 2), (0, 0), (0, 33)):
            with self.subTest(cursor=cursor, limit=limit), self.assertRaises(ValueError):
                page(self.root, self.db, GAP, PIN_A, cursor, limit)
