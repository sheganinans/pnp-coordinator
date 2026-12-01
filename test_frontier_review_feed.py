"""Exercise the local review feed with synthetic SQLite and independent bare Git stores."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from frontier import encode, get, journal, pinned_source, put
from frontier_catalog import ACCEPTED_REF
from frontier_collector import observe
import frontier_review_feed as feed
import frontier_sources as sources

PROOF = 'lean/PEqualNP/Outside/L_feed_fixture.lean'
PR_KEY = f'42:{PROOF}'


class ReviewFeed(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.collection = Path(temporary.name) / 'collection'
        self.archive = Path(temporary.name) / 'archive'
        self.source_git = self.collection / 'main.git'
        self.archive_git = self.archive / 'main.git'
        for root in (self.collection, self.archive):
            with journal(root, write=True):
                pass
            sources._prepare_store(root / 'main.git')

    def commit(self, text, *, parent=None):
        tree = sources._git(self.source_git, 'mktree', stdin=b'').strip()
        blob = None
        if text is not None:
            blob = sources._git(self.source_git, 'hash-object', '-w', '--stdin', stdin=text).strip()
            mode, oid = b'100644 blob', blob
            for component in reversed(PROOF.encode().split(b'/')):
                tree = sources._git(self.source_git, 'mktree', stdin=mode + b' ' + oid + b'\t' + component + b'\n').strip()
                mode, oid = b'040000 tree', tree
        args = ['-p', parent] if parent else []
        tip = sources._git(self.source_git, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                           'commit-tree', tree.decode(), *args, '-m', 'Feed fixture').strip().decode()
        return tip, blob.decode() if blob else None

    def source_ref(self, pin):
        sources._git(self.source_git, 'update-ref', ACCEPTED_REF, pin)

    def accepted(self, tip, blob, observed, change='added'):
        self.source_ref(tip)
        with journal(self.collection, write=True) as db:
            put(db, 'accepted_tip', tip)
            observe(db, 'accepted', PROOF, PROOF, dict(path=PROOF, blob=blob, tip=tip, change=change, baseline=False),
                    observed)

    def advisory(self, db, state, observed):
        row = dict(number=42, path=PROOF, state=state, head='1' * 40, blob='2' * 40, attribution='unknown')
        observe(db, 'advisory', PR_KEY, PROOF, row, observed)
        return encode(row)

    def state(self):
        with journal(self.archive) as db:
            return get(db, 'accepted_tip'), get(db, feed.MARK), db.execute('SELECT count(*) FROM item').fetchone()[0]

    def test_exact_local_transfer_leaves_refs_journal_and_fetch_head_unchanged(self):
        pin, _ = self.commit(b'local transfer fixture\n')
        self.source_ref(pin)
        fetch_head = self.archive_git / 'FETCH_HEAD'
        fetch_head.write_text('retained fixture\n')
        state = self.state()
        feed._local_fetch(self.source_git, self.archive_git, pin)
        self.assertEqual(sources._git(self.archive_git, 'cat-file', '-t', pin), b'commit\n')
        self.assertEqual(sources._git(self.archive_git, 'for-each-ref'), b'')
        self.assertEqual(fetch_head.read_text(), 'retained fixture\n')
        self.assertEqual(self.state(), state)

    def test_transfer_deadline_reaps_the_owned_group_and_is_not_child_exit_124(self):
        shim = self.archive / 'git'
        fifo = self.archive / 'stop-child'
        held = self.archive / 'child.lock'
        os.mkfifo(fifo)
        gate = os.open(fifo, os.O_RDWR)
        self.addCleanup(os.close, gate)
        child = ('import fcntl, sys; gate=open(sys.argv[1]); lock=open(sys.argv[2],"w"); '
                 'fcntl.flock(lock, fcntl.LOCK_EX); gate.readline()')
        shim.write_text(f'#!{sys.executable}\nimport subprocess, sys\n'
                        f'p = subprocess.Popen([sys.executable, "-c", {child!r}, {str(fifo)!r}, {str(held)!r}])\n'
                        'raise SystemExit(p.wait())\n')
        shim.chmod(0o700)
        try:
            with (patch.dict(os.environ, {'PATH': f'{self.archive}:{os.environ["PATH"]}'}),
                  patch.object(feed, 'LOCAL_TRANSFER_TIMEOUT', 1)):
                with self.assertRaisesRegex(feed.FeedError, r'local accepted object transfer: timed out after 1s'):
                    feed._local_fetch(self.source_git, self.archive_git, 'a' * 40)
                self.assertTrue(held.is_file(), 'transfer helper actually ran')
                subprocess.run(['flock', '-w', '2', held, 'true'], check=True, timeout=3)
                shim.write_text(f'#!{sys.executable}\nraise SystemExit(124)\n')
                with self.assertRaisesRegex(feed.FeedError, r'local accepted object transfer: command failed \(exit 124\)'):
                    feed._local_fetch(self.source_git, self.archive_git, 'a' * 40)
        finally:
            os.write(gate, b'stop\n')

    def test_replay_maps_overlap_and_superseded_pins_without_touching_other_data(self):
        with journal(self.archive, write=True) as db:
            old_advice = self.advisory(db, 'open', 8)
            db.execute("UPDATE item SET disposition='retained' WHERE seq=1")
            put(db, 'bootstrap', {'phase': 'incremental', 'pin': 'unchanged'})
        cursor = self.archive / 'analysis-cursor.json'
        cursor.write_text('independent reviewer cursor', encoding='ascii')
        self.assertIsNone(feed.status(self.collection, self.archive)['mirrored_through'])
        first, blob1 = self.commit(b'first accepted bytes\n')
        self.accepted(first, blob1, 9)
        with journal(self.collection, write=True) as db:
            observe(db, 'hub', 'private-marker', 'not-public', {'body': 'unrelated data'}, 10)
            self.advisory(db, 'open', 11)
        second, blob2 = self.commit(b'changed accepted bytes\n', parent=first)
        self.accepted(second, blob2, 12, 'modified')
        with journal(self.collection, write=True) as db:
            final_advice = self.advisory(db, 'closed', 13)
        result = feed.sync(self.collection, self.archive)
        self.assertEqual((result['inserted'], result['reused'], result['source_seq']), (3, 1, 5))
        self.assertEqual(result['archive_tip'], second)
        retry = feed.sync(self.collection, self.archive)
        self.assertEqual((retry['inserted'], retry['reused'], retry['advanced']), (0, 0, False))
        self.assertEqual(feed.status(self.collection, self.archive)['mirrored_through'], 5)
        with journal(self.archive) as archive_db, journal(self.collection) as source_db:
            matches = archive_db.execute('''SELECT o.source_seq, o.source_observed, i.* FROM review_feed_origin o
                JOIN item i ON i.seq=o.archive_seq ORDER BY o.source_seq''').fetchall()
            self.assertEqual([row['source_seq'] for row in matches], [1, 3, 4, 5])
            for row in matches:
                original = source_db.execute('SELECT * FROM item WHERE seq=?', (row['source_seq'],)).fetchone()
                for field in ('kind', 'item_key', 'path', 'data', 'current'):
                    self.assertEqual(row[field], original[field])
                self.assertEqual(row['source_observed'], original['observed'])
            overlap = matches[1]
            self.assertEqual((overlap['seq'], overlap['observed'], overlap['data'], overlap['disposition']),
                             (1, 8, old_advice, 'retained'))
            self.assertEqual(matches[-1]['data'], final_advice)
            self.assertIsNone(matches[-1]['disposition'])
            self.assertEqual(archive_db.execute('SELECT count(*) FROM item').fetchone()[0], 4)
            self.assertEqual(get(archive_db, 'bootstrap'), {'phase': 'incremental', 'pin': 'unchanged'})
        self.assertEqual(cursor.read_text(encoding='ascii'), 'independent reviewer cursor')
        for pin, blob in ((first, blob1), (second, blob2)):
            self.assertEqual(pinned_source(self.archive, f'{pin}:{PROOF}')['blob'], blob)
        self.assertFalse((self.archive_git / 'FETCH_HEAD').exists())
        self.assertEqual(sources._git(self.archive_git, 'for-each-ref', '--format=%(refname)'),
                         (ACCEPTED_REF + '\n').encode())

    def test_current_versions_follow_source_seq_and_keep_newer_legacy_advice(self):
        with journal(self.archive, write=True) as db:
            self.advisory(db, 'closed', 50)
        with journal(self.collection, write=True) as db:
            self.advisory(db, 'open', 30)
        feed.sync(self.collection, self.archive)
        with journal(self.archive) as db:
            row = db.execute("SELECT data FROM item WHERE kind='advisory' AND current=1").fetchone()
            self.assertIn('"state":"closed"', row[0])
        with journal(self.collection, write=True) as db:
            self.advisory(db, 'open', 60)  # unchanged source evidence does not advance a version
            self.advisory(db, 'merged', 61)
        feed.sync(self.collection, self.archive)
        with journal(self.collection, write=True) as db:
            self.advisory(db, 'open', 55)  # clock regression is not sampling-order regression
        feed.sync(self.collection, self.archive)
        with journal(self.archive) as db:
            rows = db.execute('SELECT observed,current FROM item ORDER BY seq').fetchall()
            self.assertEqual([tuple(row) for row in rows], [(50, 0), (30, 0), (61, 0), (55, 1)])

    def test_bad_exact_blob_and_private_advisory_fields_are_rejected_before_ref_publication(self):
        tip, blob = self.commit(b'public bytes\n')
        self.accepted(tip, 'f' * 40, 10)
        with self.assertRaisesRegex(feed.FeedError, 'exact public tree pin'):
            feed.sync(self.collection, self.archive)
        self.assertIsNone(feed._ref(self.archive_git))
        self.assertEqual(self.state(), (None, None, 0))
        with journal(self.collection, write=True) as db:
            db.execute("UPDATE item SET data=json_set(data,'$.blob',?)", (blob,))
            self.advisory(db, 'open', 11)
            db.execute("UPDATE item SET data=json_set(data,'$.body','never mirror') WHERE kind='advisory'")
        with self.assertRaisesRegex(feed.FeedError, 'invalid sampled advisory'):
            feed.sync(self.collection, self.archive)
        self.assertIsNone(feed._ref(self.archive_git))
        self.assertEqual(self.state(), (None, None, 0))

    def test_ref_first_failure_replays_without_advancing_the_review_cursor(self):
        tip, blob = self.commit(b'public bytes\n')
        self.accepted(tip, blob, 10)

        def crash(db, key, value):
            if key == feed.MARK:
                self.assertEqual(feed._ref(self.archive_git), tip)
                self.assertEqual(self.state(), (None, None, 0))
                raise RuntimeError('simulated process interruption before commit')
            put(db, key, value)

        with patch.object(feed, 'put', side_effect=crash), self.assertRaisesRegex(RuntimeError, 'simulated'):
            feed.sync(self.collection, self.archive)
        self.assertEqual(feed._ref(self.archive_git), tip)
        self.assertEqual(self.state(), (None, None, 0))
        progress = feed.sync(self.collection, self.archive)
        self.assertEqual((progress['inserted'], progress['archive_tip']), (1, tip))
        self.assertEqual(self.state()[2], 1)
        self.assertFalse((self.archive / 'analysis-cursor.json').exists())

    def test_checkpoint_and_rows_come_from_same_sqlite_read_transaction(self):
        first, blob1 = self.commit(b'first bytes\n')
        self.accepted(first, blob1, 10)
        with journal(self.collection, write=True) as db:
            db.execute('PRAGMA journal_mode=WAL').fetchone()
        second, blob2 = self.commit(b'new bytes\n', parent=first)
        original_tip = feed._tip
        advanced_source = False

        def commit_during_read(db):
            nonlocal advanced_source
            db_file = Path(db.execute('PRAGMA database_list').fetchone()['file'])
            if not advanced_source and db_file.parent == self.collection:
                advanced_source = True
                self.accepted(second, blob2, 11, 'modified')
            return original_tip(db)

        with patch.object(feed, '_tip', side_effect=commit_during_read):
            result = feed.sync(self.collection, self.archive)
        self.assertTrue(advanced_source)
        self.assertEqual((result['source_tip'], result['source_seq']), (first, 1))
        self.assertEqual(feed._ref(self.archive_git), first)
        result = feed.sync(self.collection, self.archive)
        self.assertEqual((result['source_tip'], result['source_seq']), (second, 2))
        self.assertEqual(feed._ref(self.archive_git), second)

    def test_missing_ref_and_regressed_source_checkpoint_fail_closed(self):
        first, blob1 = self.commit(b'first bytes\n')
        self.accepted(first, blob1, 10)
        sources._git(self.source_git, 'update-ref', '-d', ACCEPTED_REF)
        with self.assertRaisesRegex(feed.FeedError, 'passive accepted ref is missing'):
            feed.sync(self.collection, self.archive)
        self.assertEqual(self.state(), (None, None, 0))
        second, blob2 = self.commit(b'new bytes\n', parent=first)
        self.accepted(second, blob2, 11, 'modified')
        feed.sync(self.collection, self.archive)
        old_state = self.state()
        with journal(self.collection, write=True) as db:
            put(db, 'accepted_tip', first)
        with self.assertRaises(sources.SourceError):
            feed.sync(self.collection, self.archive)
        self.assertEqual(self.state(), old_state)
        self.assertEqual(feed._ref(self.archive_git), second)

    def test_older_collection_never_rewinds_historical_accepted_current(self):
        first, blob1 = self.commit(b'first bytes\n')
        second, blob2 = self.commit(b'new bytes\n', parent=first)
        shutil.copytree(self.source_git / 'objects', self.archive_git / 'objects', dirs_exist_ok=True)
        sources._git(self.archive_git, 'update-ref', ACCEPTED_REF, second)
        with journal(self.archive, write=True) as db:
            put(db, 'accepted_tip', second)
            observe(db, 'accepted', PROOF, PROOF, dict(path=PROOF, blob=blob2, tip=second, change='modified',
                                                     baseline=False), 5)
        self.accepted(first, blob1, 10)
        progress = feed.sync(self.collection, self.archive)
        self.assertEqual((progress['archive_tip'], progress['source_tip']), (second, first))
        self.assertEqual(feed._ref(self.archive_git), second)
        with journal(self.archive) as db:
            rows = db.execute('SELECT current FROM item ORDER BY seq').fetchall()
            self.assertEqual([row[0] for row in rows], [1, 0])

    def test_commit_without_local_blob_is_not_published(self):
        tip, blob = self.commit(b'public bytes\n')
        self.accepted(tip, blob, 10)
        shutil.copytree(self.source_git / 'objects', self.archive_git / 'objects', dirs_exist_ok=True)
        (self.archive_git / 'objects' / blob[:2] / blob[2:]).unlink()
        with self.assertRaisesRegex(feed.FeedError, 'missing or invalid accepted blob'):
            feed.sync(self.collection, self.archive)
        self.assertIsNone(feed._ref(self.archive_git))
        self.assertEqual(self.state(), (None, None, 0))

    def test_deleted_or_replaced_source_journal_fails_closed(self):
        with journal(self.collection, write=True) as db:
            self.advisory(db, 'open', 10)
        feed.sync(self.collection, self.archive)
        original = self.collection / 'frontier.sqlite3'
        replacement = self.collection / 'replacement.sqlite3'
        shutil.copyfile(original, replacement)
        with journal(self.collection, write=True) as db:
            db.execute('DELETE FROM item')
        with self.assertRaisesRegex(feed.FeedError, 'regressed'):
            feed.sync(self.collection, self.archive)
        replacement.replace(original)
        with self.assertRaisesRegex(feed.FeedError, 'replaced'):
            feed.sync(self.collection, self.archive)
        self.assertEqual(self.state()[2], 1)

    def test_ignored_collector_duplicates_can_advance_sqlite_sequence_without_rows(self):
        tip, blob = self.commit(b'public bytes\n')
        self.accepted(tip, blob, 10)
        feed.sync(self.collection, self.archive)
        with journal(self.collection, write=True) as db:
            db.execute('''INSERT OR IGNORE INTO item(kind,item_key,path,data,observed)
                        SELECT kind,item_key,path,data,observed FROM item WHERE seq=1''')
        self.assertEqual(feed.sync(self.collection, self.archive)['source_seq'], 1)
        self.assertEqual(self.state()[2], 1)

    def test_archive_must_be_independent(self):
        tip, blob = self.commit(b'public bytes\n')
        self.accepted(tip, blob, 10)
        alternates = self.archive_git / 'objects' / 'info' / 'alternates'
        alternates.write_text(str(self.source_git / 'objects') + '\n', encoding='ascii')
        with self.assertRaisesRegex(sources.SourceError, 'not isolated'):
            feed.sync(self.collection, self.archive)
        self.assertEqual(self.state(), (None, None, 0))


if __name__ == '__main__':
    unittest.main()
