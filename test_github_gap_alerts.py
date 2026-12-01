from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import github_discussion_alerts as priority
import github_gap_alerts as gap_alerts


BASE = 'https://github.com/open-goat/pequalnp-proofs/discussions/74051'
AT = '2026-11-29T14:46:31Z'
NOW = int(datetime(2026, 11, 29, 14, 47, tzinfo=timezone.utc).timestamp())
EXPIRES = NOW * 1000


def journal(path, rows=()):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('''CREATE TABLE intake_leases (
            gap TEXT, closed INTEGER, terminal INTEGER, admitted INTEGER, halted INTEGER, expires_at INTEGER
        )''')
        db.executemany('INSERT INTO intake_leases VALUES (?,?,?,?,?,?)', rows)


def scan(db, entries, updated, gaps, active_journal):
    with patch.object(gap_alerts, 'changed_threads', return_value=[(74051, updated)]), \
         patch.object(gap_alerts, 'read_threads', return_value=[(74051, entries)]) as read, \
         patch.object(gap_alerts.time, 'time_ns', return_value=EXPIRES * 1_000_000), \
         patch.object(gap_alerts, '_active_gaps', wraps=gap_alerts._active_gaps) as load, \
         redirect_stdout(StringIO()) as stdout:
        unavailable = gap_alerts.observe(db, gaps, NOW, gap_alerts.emit, active_journal=active_journal)
    return stdout.getvalue().splitlines(), unavailable, load.call_count, read.call_args.args[0] if read.called else ()


class GapMentions(TestCase):
    def test_mentions_use_exact_ids_and_do_not_repeat_on_edits(self):
        gaps = {'L-meta-501', 'L-clb-42'}
        def row(suffix, text, **other):
            return dict(url=BASE+suffix, createdAt=AT, bodyText=text, **other)
        nested = '#discussioncomment-20001916'
        first = [row('', 'not L-meta-5010 or other-L-meta-501'), row(nested, 'L_meta_501')]
        second = [row(nested, 'L-meta-501 and L-clb-42', lastEditedAt='2026-11-29T14:47:00Z')]
        found = []
        with TemporaryDirectory() as tmp:
            dbpath = Path(tmp)/'alerts.sqlite3'
            with closing(gap_alerts.open_state(dbpath)) as db:
                gap_alerts.setup(db)
                with patch.object(gap_alerts, 'changed_threads', return_value=[(74051,AT)]), \
                     patch.object(gap_alerts, 'read_threads', return_value=[(74051,first)]):
                    gap_alerts.observe(db,gaps,NOW,lambda *args:found.append(args))
            with closing(gap_alerts.open_state(dbpath)) as db:
                with patch.object(gap_alerts, 'changed_threads', return_value=[(74051,'2026-11-29T14:47:00Z')]), \
                     patch.object(gap_alerts, 'read_threads', return_value=[(74051,second)]):
                    gap_alerts.observe(db,gaps,NOW+30,lambda *args:found.append(args))
        self.assertEqual([(entry[2],entry[3]) for entry in found], [('L-meta-501',BASE+nested),('L-clb-42',BASE+nested)])

    def test_comment_batches_prioritize_exact_native_active_gaps_and_keep_outbox_identity(self):
        corpus = [f'L-missing-{i:02}' for i in range(74)]
        gaps = set(corpus) | {'L-meta-single'}
        one, two, single = (BASE+f'#discussioncomment-{i}' for i in (101, 102, 103))
        edit = '2026-11-29T14:47:00Z'
        edit2 = '2026-11-29T14:47:15Z'

        def row(url, ids, **other):
            return dict(url=url, createdAt=AT, bodyText=' '.join(ids), **other)

        entries = [
            row(one, corpus[:51]),
            row(two, corpus[:72] + ['L_native_active']),
            row(single, ['L-meta-single']),
        ]
        with TemporaryDirectory() as tmp:
            state = Path(tmp)/'alerts.sqlite3'
            native = Path(tmp)/'intake.sqlite3'
            journal(native, [
                ('L-native-active', 0, 0, 1, 0, EXPIRES+1),
                (corpus[0], 1, 0, 1, 0, EXPIRES+1),
                (corpus[1], 0, 1, 1, 0, EXPIRES+1),
                (corpus[2], 0, 0, 0, 0, EXPIRES+1),
                (corpus[3], 0, 0, 1, 1, EXPIRES+1),
                (corpus[4], 0, 0, 1, 0, EXPIRES),
            ])
            with closing(gap_alerts.open_state(state)) as db:
                gap_alerts.setup(db)
                lines, unavailable, reads, threads = scan(db, entries, AT, gaps, native)
                self.assertFalse(unavailable)
                self.assertEqual((reads, threads), (1, (74051,)))
                self.assertEqual(lines, [
                    f'github gap alert #124 {AT} L-native-active: {two}',
                    f'github gap alert outbox #1..#51: 51 ordinary gaps (51 total): {one}',
                    f'github gap alert outbox #52..#124: 72 ordinary gaps (73 total): {two}',
                    f'github gap alert #125 {AT} L-meta-single: {single}',
                ])
                before = db.execute('SELECT seq,at,url,revision,signal FROM event ORDER BY seq').fetchall()
                self.assertEqual([(url, revision) for _, _, url, revision, _ in before],
                                 [(one, gap) for gap in corpus[:51]] +
                                 [(two, gap) for gap in corpus[:72]+['L-native-active']] +
                                 [(single, 'L-meta-single')])
            with closing(gap_alerts.open_state(state)) as db:
                self.assertEqual(scan(db, entries, AT, gaps, native), ([], None, 0, ()))
                no_change = row(one, corpus[:51]+['L_missing_00'], lastEditedAt=edit)
                self.assertEqual(scan(db, [no_change], edit, gaps, native), ([], False, 1, (74051,)))
                added = row(one, corpus[:51]+corpus[72:], lastEditedAt=edit2)
                self.assertEqual(scan(db, [added], edit2, gaps, native), ([
                    f'github gap alert outbox #126..#127: 2 ordinary gaps (2 total): {one}',
                ], False, 1, (74051,)))
                drilldown = db.execute(
                    'SELECT seq,revision FROM event WHERE url=? AND seq BETWEEN ? AND ? ORDER BY seq',
                    (one, 126, 127)).fetchall()
                self.assertEqual(drilldown, [(126, corpus[72]), (127, corpus[73])])
                self.assertEqual(db.execute('SELECT * FROM scanned').fetchall(), [(74051, edit2)])
            with closing(gap_alerts.open_state(state)) as db:
                self.assertEqual(scan(db, [added], edit2, gaps, native), ([], None, 0, ()))

    def test_missing_native_journal_reports_fault_and_keeps_individual_delivery(self):
        url = BASE+'#discussioncomment-101'
        gaps = {'L-first-gap', 'L-second-gap'}
        entry = dict(url=url, createdAt=AT, bodyText=' '.join(gaps))
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            native = path/'missing.sqlite3'
            with closing(gap_alerts.open_state(path/'alerts.sqlite3')) as db:
                gap_alerts.setup(db)
                with patch.object(gap_alerts, 'held_gaps', return_value=gaps), \
                     patch.object(gap_alerts, 'changed_threads', return_value=[(74051, AT)]), \
                     patch.object(gap_alerts, 'read_threads', return_value=[(74051, [entry])]), \
                     patch.object(gap_alerts.time, 'time', return_value=NOW), \
                     patch.object(gap_alerts.time, 'sleep', side_effect=[None, None, StopIteration]) as sleep, \
                     redirect_stdout(StringIO()) as stdout, self.assertRaises(StopIteration):
                    gap_alerts.watch(db, path, active_journal=native)
                self.assertEqual(stdout.getvalue().splitlines(), [
                    f'github gap alert #1 {AT} L-first-gap: {url}',
                    f'github gap alert #2 {AT} L-second-gap: {url}',
                    'github gap fault: active intake journal unavailable; delivering individual gap alerts',
                ])
                self.assertEqual([call.args for call in sleep.call_args_list], [(gap_alerts.POLL,)]*3)
                self.assertFalse(native.exists())

    def test_non_comment_sources_keep_individual_notices(self):
        gaps = {'L-first-gap', 'L-second-gap'}
        entry = dict(url=BASE, createdAt=AT, bodyText=' '.join(gaps))
        with TemporaryDirectory() as tmp:
            state = Path(tmp)/'alerts.sqlite3'
            native = Path(tmp)/'intake.sqlite3'
            journal(native)
            with closing(gap_alerts.open_state(state)) as db:
                gap_alerts.setup(db)
                lines, unavailable, _, _ = scan(db, [entry], AT, gaps, native)
        self.assertFalse(unavailable)
        self.assertEqual(lines, [
            f'github gap alert #1 {AT} L-first-gap: {BASE}',
            f'github gap alert #2 {AT} L-second-gap: {BASE}',
        ])

    def test_opt_in_nested_permalink_resolves_to_its_parent_and_dedups_overlap(self):
        reply = dict(id='reply',url=BASE+'#discussioncomment-2',createdAt=AT,author={'login':'someone'})
        def page(*nodes):
            return dict(nodes=nodes,pageInfo=dict(hasNextPage=False,endCursor=None))
        anchor = dict(id='parent',url=BASE+'#discussioncomment-1',createdAt=AT,author={'login':'someone'},replies=page(reply))
        with patch.object(priority, 'query', return_value={'repository':{'discussion':dict(
            id='thread',number=74051,url=BASE,comments=page(anchor))}}):
            self.assertEqual(priority.comment_anchor(reply['url']), ('parent', anchor['url']))
        with TemporaryDirectory() as tmp, closing(gap_alerts.open_state(Path(tmp)/'priority.sqlite3')) as db:
            first = priority.record_replies(db, [(BASE,AT,reply)])
            with patch.object(priority,'query',return_value={'nodes':[dict(
                id='parent',discussion={'url':BASE},replies=page(reply))]}):
                second = priority.record_replies(db,priority.comment_replies([(reply['url'],'parent',AT)]))
            self.assertEqual([(row[1],row[2]) for row in first], [(AT,reply['url'])])
            self.assertEqual(second, [])
