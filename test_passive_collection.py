"""Exercise each passive source against isolated real journal or Git data."""
from contextlib import closing
import gzip
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import desk_observer
import frontier_collector
from frontier import get, journal
from frontier_catalog import ACCEPTED_REF
import frontier_sources as sources


class PassiveCollection(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.archive = self.work / 'archive'

    def test_desk_late_outcome_updates_only_the_safe_archive(self):
        directory = self.work / 'desk'
        directory.mkdir()
        path = directory / 'state.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            with db:
                db.executescript('''CREATE TABLE request (id TEXT PRIMARY KEY, action TEXT, gap TEXT,
                    lease TEXT, sent REAL, received REAL, status INTEGER, outcome TEXT, body BLOB, evidence TEXT);
                    CREATE TABLE request_intake (request TEXT PRIMARY KEY, mode TEXT);
                    INSERT INTO request VALUES ('private-request','next',NULL,'private-lease',1,NULL,NULL,NULL,
                        'private-body','private-evidence');
                    INSERT INTO request_intake VALUES ('private-request','hard');''')
            before = path.read_bytes()
            first = desk_observer.copy_desk(self.work, self.archive, now=2)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(first['new'], 1)
            with db:
                db.execute("UPDATE request SET received=3,status=200,outcome='grant L-meta-42'")
            before = path.read_bytes()
            replay = desk_observer.copy_desk(self.work, self.archive, now=4)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual((replay['new'], replay['revisited']), (0, 1))
        with journal(self.archive) as archive:
            row, = archive.execute('SELECT * FROM desk_request_observation')
            self.assertEqual(dict(row), dict(source_row=1, action='next', mode='hard', gap='L-meta-42',
                                             sent=1.0, received=3.0, http_status=200, outcome='grant', sampled=4))
        self.assertNotIn(b'private-', (self.archive / 'frontier.sqlite3').read_bytes())

    def test_board_versions_are_deduplicated_and_invalid_sample_is_not_archived(self):
        def sample(day, count=1):
            return json.dumps(dict(updated_at=f'2026-11-{day}T12:00:00Z', open_gaps=count,
                                   gaps=[{'id': 'L-meta-42'}])).encode()

        first = desk_observer.capture_board(self.archive, lambda: sample(20))
        desk_observer.capture_board(self.archive, lambda: sample(20))
        second = desk_observer.capture_board(self.archive, lambda: sample(21))
        with self.assertRaises(ValueError):
            desk_observer.capture_board(self.archive, lambda: sample(22, count=2))
        with journal(self.archive) as archive:
            self.assertEqual(archive.execute('SELECT count(*) FROM desk_board_capture').fetchone()[0], 2)
            self.assertEqual(get(archive, 'desk_board_source', {}).get('sha256'), second['sha256'])
        for result, day in ((first, 20), (second, 21)):
            path = self.archive / 'desk-board' / (result['sha256'] + '.json.gz')
            self.assertEqual(gzip.decompress(path.read_bytes()), sample(day))

    def test_frontier_resumes_exact_accepted_pin_and_persists_changes_once(self):
        self.archive.mkdir()
        repo = self.work / 'public'
        repo.mkdir()
        store = self.archive / 'main.git'

        def git(*argv):
            return subprocess.check_output(['git', '-C', str(repo), '-c', 'user.name=Fixture',
                                            '-c', 'user.email=fixture@example.test', *argv],
                                           stderr=subprocess.PIPE, text=True).strip()

        git('init', '-q', '-b', 'main')
        git('commit', '-qm', 'baseline', '--allow-empty')
        old = git('rev-parse', 'HEAD')
        proof = 'lean/PEqualNP/Outside/L_meta_42.lean'
        (repo / proof).parent.mkdir(parents=True)
        (repo / proof).write_text('theorem fixture : True := trivial\n')
        git('add', proof)
        git('commit', '-qm', 'proof')
        tip = git('rev-parse', 'HEAD')
        sources._prepare_store(store)
        git('push', str(store), 'main:refs/frontier/fetched-main')
        with (patch.object(sources, '_fetch_main', return_value=tip),
              patch.object(sources, 'pr_snapshot', return_value=([], {'status': 'sampled'})),
              patch.object(frontier_collector, 'hub_snapshot', return_value=([], {'status': 'current'}))):
            first = frontier_collector.scan(self.archive, seed=old)
            second = frontier_collector.scan(self.archive, seed=old)
        self.assertEqual((first['tip'], first['changes'], second['changes']), (tip, 1, 0))
        self.assertEqual(sources._git(store, 'rev-parse', ACCEPTED_REF).decode().strip(), tip)
        with journal(self.archive) as archive:
            path, = archive.execute("SELECT path FROM item WHERE kind='accepted'")
            self.assertEqual(path[0], proof)


if __name__ == '__main__':
    unittest.main()
