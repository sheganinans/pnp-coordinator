"""Exercise the archive against saved board JSON and an isolated desk ledger."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import desk
import desk_opportunity_store as store
import frontier
from frontier_read import read_grant, read_page
import lifecycle


GAP, OTHER, THIRD, FOURTH = 'L-meta-101', 'L-meta-102', 'L-meta-103', 'L-meta-104'
FIRST, REOFFER, UNPRICED = ('4bbd1a60-2b8b-40fc-9adb-2eed7d8a1501',
                            '4bbd1a60-2b8b-40fc-9adb-2eed7d8a1502',
                            '4bbd1a60-2b8b-40fc-9adb-2eed7d8a1503')
STATEMENT = 'private exact posted Lean statement  \n'
SKETCH = 'private-substantial-sketch'
HOLDER = 'private-holder-name'
SHARD = 'private-shard-constraints'
PIN = 'a' * 40


def stamp(second, suffix='Z'):
    return f'2026-01-01T12:00:{second:02d}{suffix}'


class DeskOpportunityArchive(unittest.TestCase):
    def setUp(self):
        scratch = frontier.WORK / 'verify' / 'desk-opportunities' / 'archive'
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        fixture = TemporaryDirectory(prefix='store-test.', dir=scratch)
        self.addCleanup(fixture.cleanup)
        self.work = Path(fixture.name)
        self.root = self.work / 'frontier'
        self.ledger = self.work / 'desk' / 'state.sqlite3'
        self.board = self.work / 'saved-board.json'

    def add_lease(self, db, token, second, *, closed=None, priced=True):
        lease = {'id': token, 'issued_at': stamp(50), 'expires_at': stamp(55)}
        if priced:
            lease['terms'] = {'points': 17, 'issued_at': stamp(second), 'kind': 'prove', 'level': 'hard'}
        receipt = {'gap': {'id': GAP, 'statement': STATEMENT, 'kind': 'refute', 'level': 'open',
                           'sketch': SKETCH, 'weight': 900, 'shard_spec': SHARD},
                   'lease': lease, 'shard': 9, 'shards': 10}
        db.execute('INSERT INTO lease(id,gap,receipt,expiry,closed) VALUES(?,?,?,?,?)',
                   (token, GAP, json.dumps(receipt).encode(), 5, closed))

    def save_board(self, timestamp, rows, **extra):
        self.board.write_text(json.dumps({'updated_at': timestamp, 'open_gaps': len(rows), 'gaps': rows, **extra}))
        return store.import_board(self.root, self.board)

    def offer(self, gap, points, *, kind='prove', level='hard', offerable=True):
        return {'id': gap, 'points': points, 'kind': kind, 'level': level, 'offerable': offerable,
                'holders': [{'handle': HOLDER, 'token': FIRST}], 'title': SKETCH, 'shards': SHARD}

    def assert_redacted(self, payload):
        journal = (self.root / 'frontier.sqlite3').read_bytes()
        for forbidden in (FIRST, REOFFER, UNPRICED, STATEMENT.strip(), SKETCH, HOLDER, SHARD, str(self.ledger),
                          str(self.board)):
            self.assertNotIn(forbidden.encode(), journal)
            self.assertNotIn(forbidden, json.dumps(payload))

    def test_exact_receipt_prices_preserve_reoffers_without_lease_state(self):
        self.ledger.parent.mkdir()
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.executescript(desk.SCHEMA)
            db.execute(lifecycle.SCHEMA)
            self.add_lease(db, FIRST, 1, closed='gone')
            self.add_lease(db, REOFFER, 2)
            self.add_lease(db, UNPRICED, 3, closed='gone', priced=False)
            db.execute('INSERT INTO lead_job(lease,cap_hash,run,base,phase) VALUES(?,?,?,?,?)',
                       (FIRST, b'private-capability', str(self.ledger.parent / 'private-run'), PIN, 'working'))
        with frontier.journal(self.root, write=True) as db:
            frontier.put(db, 'accepted_tip', PIN)
            frontier.observe(db, 'accepted', 'sample', 'sample', {}, 1)
        raw_ledger = self.ledger.read_bytes()
        self.assertEqual(store.sync_leases(self.work, self.root), 2)
        self.assertEqual(store.sync_leases(self.work, self.root), 0)
        self.assertEqual(self.ledger.read_bytes(), raw_ledger)
        self.assertEqual(store.shortlist(self.root), [])
        newest, oldest = store.history(self.root, GAP)
        self.assertEqual(oldest, {'version': oldest['version'], 'gap': GAP, 'source': 'frozen_lease', 'points': 17,
                                  'observed_at': stamp(1, '.000000Z'), 'kind': 'prove', 'level': 'hard',
                                  'proof_pin': PIN, 'statement_sha256': sha256(STATEMENT.encode()).hexdigest()})
        self.assertEqual(newest, {k: v for k, v in (oldest | {'version': newest['version'],
                                                            'observed_at': stamp(2, '.000000Z')}).items()
                                  if k != 'proof_pin'})
        self.assertRegex(oldest['version'], r'^[0-9a-f]{64}$')
        self.assertRegex(newest['version'], r'^[0-9a-f]{64}$')
        self.assertNotEqual(oldest['version'], newest['version'])
        self.assertEqual(store.history(self.root, GAP, limit=1), [newest])
        self.assertEqual(store.history(self.root, GAP, before=newest['version']), [oldest])
        self.assertEqual(store.history(self.root, OTHER, before=newest['version']), [])
        self.assertEqual(store.observation(self.root, oldest['version']), oldest)
        self.assertIsNone(store.observation(self.root, 'b' * 64))
        with frontier.journal(self.root) as db:
            self.assertEqual(frontier.get(db, 'accepted_tip'), PIN)
            self.assertEqual(db.execute('SELECT seq,kind FROM item').fetchall()[0][:], (1, 'accepted'))
            self.assertEqual(db.execute('SELECT count(*) FROM item').fetchone()[0], 1)
        self.assert_redacted([newest, oldest])

    def test_reoffers_with_identical_safe_terms_have_distinct_versions(self):
        self.ledger.parent.mkdir()
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.executescript(desk.SCHEMA)
            self.add_lease(db, FIRST, 1, closed='gone')
            self.add_lease(db, REOFFER, 1, closed='gone')
        self.assertEqual(store.sync_leases(self.work, self.root), 2)
        self.assertEqual(store.sync_leases(self.work, self.root), 0)
        first, second = store.history(self.root, GAP)
        self.assertEqual(first | {'version': second['version']}, second)
        self.assertGreater(first['version'], second['version'])
        self.assertEqual(store.history(self.root, GAP, before=first['version']), [second])
        self.assert_redacted([first, second])

    def test_complete_capture_controls_price_and_coverage(self):
        older = [self.offer(GAP, 12), self.offer(OTHER, 31, kind='refute'), self.offer(THIRD, 18),
                 self.offer(FOURTH, 17), self.offer('L-meta-777', 900, kind='search')]
        first = self.save_board(stamp(1), older)
        self.assertEqual(first, {'board_sha256': sha256(self.board.read_bytes()).hexdigest(),
                                 'observed_at': stamp(1, '.000000Z'), 'open_gaps': 5, 'recorded': 5, 'inserted': 5})
        self.assertEqual([(row['gap'], row['points']) for row in store.shortlist(self.root)],
                         [(OTHER, 31), (THIRD, 18), (FOURTH, 17), (GAP, 12)])
        self.assertEqual(store.import_board(self.root, self.board), first | {'inserted': 0})
        self.assertEqual(len(store.history(self.root, GAP)), 1)

        newer = [self.offer(GAP, 25, level='open'), self.offer(THIRD, True),
                 self.offer(FOURTH, 99, offerable=False),
                 self.offer('L-meta-888', 900, kind=SKETCH, level=HOLDER) | {'offerable': 'true'}]
        second = self.save_board(stamp(2), newer)
        self.assertEqual((second['open_gaps'], second['recorded'], second['inserted']), (4, 3, 3))
        self.assertNotEqual(second['board_sha256'], first['board_sha256'])
        newest, oldest = store.history(self.root, GAP)
        self.assertEqual(newest, {'version': newest['version'], 'gap': GAP, 'source': 'public_board', 'points': 25,
                                  'observed_at': stamp(2, '.000000Z'), 'kind': 'prove', 'level': 'open',
                                  'offerable': True, 'board_sha256': second['board_sha256']})
        self.assertEqual((oldest['points'], oldest['board_sha256']), (12, first['board_sha256']))
        self.assertEqual(store.shortlist(self.root), [newest])
        self.assertEqual(store.observation(self.root, oldest['version']), oldest)
        invalid_kind, = store.history(self.root, 'L-meta-888')
        self.assertTrue({'kind', 'level', 'offerable'}.isdisjoint(invalid_kind))
        no_longer_offered, = store.history(self.root, FOURTH, limit=1)
        self.assertIs(no_longer_offered['offerable'], False)
        self.save_board(stamp(0), [self.offer(OTHER, 500)])
        self.assertEqual(store.shortlist(self.root), [newest])
        self.assertEqual(self.save_board(stamp(3), [])['open_gaps'], 0)
        self.assertEqual(store.shortlist(self.root), [])
        self.assert_redacted([first, second, newest, oldest, invalid_kind, no_longer_offered])
        page = read_grant(self.root, GAP)
        self.assertIsNone(page['grant'])
        self.assertEqual(page['desk_observations'], store.history(self.root, GAP, limit=3))
        self.assertEqual(read_page(self.root, 'prepared-grant', GAP)['state'], 'unavailable')
        self.assert_redacted(page)

    def test_reject_incomplete_or_ambiguous_coverage(self):
        prior = self.save_board(stamp(1), [self.offer(GAP, 20)])
        for timestamp, rows, extra in (
            (stamp(2, ''), [self.offer(GAP, 99)], {}),
            (stamp(2, '+00:60'), [self.offer(GAP, 99)], {}),
            (stamp(2), [self.offer(GAP, 99)], {'open_gaps': 2}),
            (stamp(2), [self.offer(GAP, 99)], {'open_gaps': True}),
            (stamp(2), [self.offer(GAP, 99), self.offer(GAP, 98)], {}),
            (stamp(2), [self.offer('L_meta_101', 99)], {}),
        ):
            with self.subTest(timestamp=timestamp, rows=len(rows), extra=extra), self.assertRaises(ValueError):
                self.save_board(timestamp, rows, **extra)
        latest, = store.shortlist(self.root)
        self.assertEqual(latest['board_sha256'], prior['board_sha256'])
        self.assertEqual(store.history(self.root, GAP), [latest])
        self.save_board(stamp(1, '+00:00'), [self.offer(GAP, 50)])
        self.assertEqual(store.shortlist(self.root), [])
        self.assertEqual(len(store.history(self.root, GAP)), 2)
        self.save_board(stamp(2), [self.offer(GAP, 60)])
        self.assertEqual(store.shortlist(self.root)[0]['points'], 60)

    def test_empty_archive_and_bounded_exact_history(self):
        self.assertEqual(store.sync_leases(self.work, self.root), 0)
        self.assertEqual(store.history(self.root, GAP), [])
        self.assertEqual(store.shortlist(self.root), [])
        self.assertIsNone(store.observation(self.root, 'c' * 64))
        self.assertFalse(self.root.exists())
        for second in range(store.MAX_ROWS + 1):
            self.save_board(stamp(second), [self.offer(GAP, second)])
        page = store.history(self.root, GAP, limit=1000)
        self.assertEqual(len(page), store.MAX_ROWS)
        remaining, = store.history(self.root, GAP, before=page[-1]['version'])
        self.assertEqual(remaining['points'], 0)
        self.assertEqual(store.history(self.root, GAP, before=remaining['version']), [])


if __name__ == '__main__':
    unittest.main()
