"""Exercise each passive source against isolated real journal or Git data."""
from contextlib import closing
from datetime import datetime, timezone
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
import frontier_hub
from frontier import get, journal, put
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
              patch.object(frontier_collector, 'hub_snapshot', return_value=([], {'status': 'current'})),
              patch.object(frontier_hub, '_fetch', side_effect=frontier_hub._Invalid)):
            first = frontier_collector.scan(self.archive, seed=old)
            second = frontier_collector.scan(self.archive, seed=old)
        self.assertEqual((first['tip'], first['changes'], second['changes']), (tip, 1, 0))
        self.assertEqual(sources._git(store, 'rev-parse', ACCEPTED_REF).decode().strip(), tip)
        with journal(self.archive) as archive:
            path, = archive.execute("SELECT path FROM item WHERE kind='accepted'")
            self.assertEqual(path[0], proof)

    def test_live_advisories_match_site_selection_and_fail_closed_without_losing_progress(self):
        clock = 1_795_000_000
        export = self.work / 'live-export.json'

        def at(offset=0):
            return datetime.fromtimestamp(clock + offset, timezone.utc).isoformat().replace('+00:00', 'Z')

        def message(at, sender='seat-lib-1', recipient='seat-meta-1', text='mentions L-meta-123'):
            return {'at': at, 'from': sender, 'to': recipient, 'text': text}

        first_at = at()
        first = [
            message(at(-4), text='do not store this text; L-meta-789 L-meta-789'),
            message(at(-3), sender='seat-intake-1'),
            message(at(-2), recipient='seat-ops-1'),
            message(at(-1), text='script (no agent): stats'),
            {'at': 'bad'},
        ] + [message(at(-i)) for i in range(5, 51)]

        def body(produced, rows, metadata_bytes=384 * 1024):
            return json.dumps({'at': produced, 'messages': rows, 'not_shown_last_hour': 7,
                               'dropped_last_hour': 2, 'checker_runs': [{'accepted': True}],
                               'extra_public_metadata': 'x' * metadata_bytes}).encode()

        frames = iter(('first', 'duplicate', 'next', 'regressed', 'oversized'))

        def fetch(ref, cap, _deadline):
            self.assertEqual(ref, 'live.json')
            kind = next(frames)
            if kind == 'first':
                frame = body(first_at, first)
            elif kind == 'duplicate':
                frame = body(at(), [dict(first[0], text='reworded L-meta-999'), *first[1:]])
            elif kind == 'next':
                frame = body(at(), [message(at(-1), text='new L-meta-456'), *first])
            elif kind == 'regressed':
                frame = body(first_at, [message(first_at, text='never archive L-meta-990')])
            else:
                frame = body(at(), [message(at(), text='oversized L-meta-901')], 1024 * 1024)
            if len(frame) > cap:
                raise frontier_hub._Invalid()
            return frame

        tip = 'a' * 40
        with journal(self.archive, write=True) as db:
            put(db, 'accepted_tip', tip)
            frontier_collector.observe(db, 'accepted', 'fixture.lean', 'fixture.lean', {'tip': tip}, clock)
        with (patch.object(frontier_collector.time, 'time', side_effect=lambda: clock),
              patch.object(frontier_collector, '_collect_accepted', return_value={'tip': tip}),
              patch.object(sources, 'pr_snapshot', return_value=([], {'status': 'sampled'})),
              patch.object(frontier_collector, 'hub_snapshot', return_value=([], {'status': 'current'})),
              patch.object(frontier_hub, '_fetch', side_effect=fetch) as reads):
            def scan():
                frontier_collector.scan(self.archive, export=export)
                return json.loads(export.read_text())

            page = scan()
            self.assertEqual((page['source'], page['status']['coverage']), ('hub-live-advisory', 'filtered'))
            self.assertEqual((len(page['rows']), page['status']['script_filtered'], page['status']['invalid_rows'],
                              page['status']['site_window_omitted'], page['status']['not_shown_last_hour']),
                             (40, 3, 1, 7, 7))
            last = page['rows'][-1]
            self.assertEqual(last['lemma_ids'], ['L-meta-789'])
            self.assertTrue(last['url'].startswith('https://pequalnp.com/pnp/live#m='))
            self.assertTrue(all(row['authority'] == 'advisory' for row in page['rows']))
            self.assertNotIn('do not store', export.read_text())
            self.assertNotIn('checker_runs', export.read_text())
            self.assertEqual(scan(), page)  # No read or rewrite between the existing Hub scans.
            self.assertEqual(reads.call_count, 1)
            clock += frontier_collector.HUB_POLL
            duplicate = scan()
            self.assertEqual(duplicate['rows'], page['rows'])
            clock += frontier_collector.HUB_POLL
            expanded = scan()
            self.assertEqual(expanded['rows'][-1]['lemma_ids'], ['L-meta-456'])
            self.assertEqual(expanded['omitted_through'], page['rows'][0]['seq'])
            clock += frontier_collector.HUB_POLL
            stale = scan()
            self.assertEqual(stale['status']['status'], 'stale')
            self.assertEqual(stale['status']['checkpoint_at'], expanded['status']['producer_at'])
            clock += frontier_collector.HUB_POLL
            missing = scan()
            self.assertEqual(missing['status']['status'], 'unavailable')
            self.assertEqual(missing['rows'], expanded['rows'])
            with journal(self.archive) as db:
                self.assertEqual(get(db, 'accepted_tip'), tip)
                rows = db.execute("SELECT path FROM item WHERE kind='accepted'").fetchall()
                self.assertEqual([row['path'] for row in rows], ['fixture.lean'])
                after = frontier_collector._live_page(db, last['seq'])
                self.assertEqual(after['rows'], [expanded['rows'][-1]])


if __name__ == '__main__':
    unittest.main()
