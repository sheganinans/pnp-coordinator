"""Exercise public opportunity observations with injected HTTP payloads only."""
from contextlib import contextmanager
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import desk_opportunity_store as archive
import opportunity_source as source


GAP, OTHER = 'L-meta-140', 'L-meta-141'
STAMP = '2026-11-26T19:22:30.323Z'
NORMALIZED = '2026-11-26T19:22:30.323000Z'
SECRET = '4bbd1a60-2b8b-40fc-9adb-2eed7d8a1501'
SCRATCH = Path(__file__).resolve().parent / '.workdir/verify/opportunity-loop/source'


def wire(value):
    return json.dumps(value, indent=2, ensure_ascii=False).encode('utf-8')


def board_offer(gap, points, **options):
    return {'id': gap, 'points': points, 'kind': 'prove', 'level': 'hard', 'offerable': True,
            'sketch': 'unprojected-sketch', 'holders': [{'handle': 'unprojected-holder', 'token': SECRET}],
            **options}


def board(rows):
    return wire({'gaps': rows, 'open_gaps': len(rows), 'updated_at': STAMP})


def row(gap=GAP, **options):
    stem = gap.replace('-', '_')
    return {'id': gap, 'module': f'PEqualNP.Outside.{stem}', 'file': f'lean/PEqualNP/Outside/{stem}.lean',
            'statement': '¬ (∃ π : List Nat, π.length ≤ 1)  \n', 'imports': ['PEqualNP.Defs'],
            'offerable_now': True, 'level': 'open', 'receipt': SECRET, 'sketch': 'unprojected-sketch', **options}


def document(*rows, **options):
    return {'gaps': list(rows), 'updated_at': STAMP, 'checked': [], 'withdrawn': {}, **options}


class PublicBoard(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.root = self.work / 'frontier'

    def capture(self, raw):
        with patch.object(source, '_get', return_value=raw) as get:
            result = source.capture_board(self.root)
        get.assert_called_once_with('/desk/board', 40, 4 * 1024 * 1024)
        return result

    def retained(self, raw):
        return self.root / 'desk-board' / f'{sha256(raw).hexdigest()}.json.gz'

    def test_full_provenance_once_with_deterministic_bounded_projection(self):
        eligible = [board_offer(f'L-meta-{number:04}', number // 2, kind='refute' if number % 2 else 'prove')
                    for number in range(35)]
        other = [board_offer('L-meta-900', 999, offerable=False), board_offer('L-meta-901', 999, kind='cut'),
                 board_offer('L-meta-902', 999, level='unknown'), board_offer('L-meta-903', 999, kind='search'),
                 board_offer('L-meta-904', 999, kind='value'), board_offer('L-meta-905', 999, offerable='true'),
                 board_offer('L-meta-906', True)]
        rows = other + list(reversed(eligible))
        raw = board(rows)
        with patch.object(source.gzip, 'GzipFile', wraps=gzip.GzipFile) as compress:
            captured = self.capture(raw)
            self.assertEqual(self.capture(raw), captured | {'inserted': 0})
        compress.assert_called_once()
        self.assertEqual(captured, {'board_sha256': sha256(raw).hexdigest(), 'observed_at': NORMALIZED,
                                    'open_gaps': len(rows), 'recorded': 32, 'inserted': 32})
        expected = sorted(eligible, key=lambda item: (-item['points'], item['id']))[:32]
        shortlist = archive.shortlist(self.root, limit=32)
        self.assertEqual([(r['gap'], r['points'], r['kind']) for r in shortlist],
                         [(r['id'], r['points'], r['kind']) for r in expected])
        self.assertEqual(archive.history(self.root, 'L-meta-900'), [])
        for private in ('unprojected-holder', 'unprojected-sketch', SECRET):
            self.assertNotIn(private, json.dumps([captured, shortlist]))
        retained = self.retained(raw)
        self.assertEqual(list(retained.parent.iterdir()), [retained])
        self.assertEqual(retained.stat().st_mode & 0o777, 0o600)
        self.assertEqual(gzip.decompress(retained.read_bytes()), raw)

        explicit = self.work / 'saved-board.json'
        explicit.write_bytes(raw)
        expanded = archive.import_board(self.root, explicit)
        self.assertEqual(expanded['recorded'], len(rows) - 1)
        self.assertEqual(expanded['inserted'], len(rows) - 1 - 32)
        self.assertEqual(archive.import_board(self.root, explicit)['inserted'], 0)
        self.assertIs(archive.history(self.root, 'L-meta-900')[0]['offerable'], False)

    def test_validate_every_row_before_persisting_even_after_the_limit(self):
        valid = [board_offer(f'L-meta-{i}', i) for i in range(40)]
        malformed = (board(valid + [{'id': 'not-a-gap'}]), board(valid + [valid[0]]),
                     wire({'gaps': valid, 'open_gaps': len(valid) + 1, 'updated_at': STAMP}),
                     board(valid)[:-1], board(valid).replace(b'"open_gaps":', b'"open_gaps": 100, "open_gaps":'))
        for raw in malformed:
            with self.subTest(length=len(raw)), self.assertRaises(ValueError):
                self.capture(raw)
        self.assertFalse((self.root / 'desk-board').exists())
        self.assertFalse((self.root / 'frontier.sqlite3').exists())

    def test_archive_survives_database_failure_and_publication_failure_is_clean(self):
        raw = board([board_offer(GAP, 40)])
        with patch.object(source.os, 'replace', side_effect=OSError('publication refused')):
            with self.assertRaises(OSError):
                self.capture(raw)
        self.assertEqual(list(self.retained(raw).parent.iterdir()), [])
        self.assertFalse((self.root / 'frontier.sqlite3').exists())
        with patch.object(archive, '_writer', side_effect=sqlite3.OperationalError('archive unavailable')):
            with self.assertRaises(sqlite3.OperationalError):
                self.capture(raw)
        self.assertEqual(gzip.decompress(self.retained(raw).read_bytes()), raw)
        self.assertEqual(self.capture(raw)['inserted'], 1)


class ExactPublicRow(unittest.TestCase):
    def fetch(self, value):
        raw = value if isinstance(value, bytes) else wire(value)
        with patch.object(source, '_get', return_value=raw) as get:
            result = source.fetch_target(GAP)
        get.assert_called_once_with(f'/desk/row?gap={GAP}', 12, 1024 * 1024)
        return result

    def test_exact_projection_and_version_preserve_posted_text_and_event(self):
        posted = row()
        observed = self.fetch(document(posted))
        assert observed is not None
        self.assertEqual(observed, {
            'id': GAP, 'module': posted['module'], 'file': posted['file'], 'imports': posted['imports'],
            'statement': posted['statement'], 'kind': 'check', 'level': 'open', 'observed_at': NORMALIZED,
            'offerable': True, 'settled': False, 'version': observed['version']})
        self.assertRegex(observed['version'], r'^[a-f0-9]{64}$')
        self.assertEqual(self.fetch(document(row(sketch='changed', holders_now=2, kind='check'))), observed)
        self.assertEqual(self.fetch(json.dumps(document(posted), sort_keys=True).encode()), observed)
        self.assertEqual(self.fetch(document(posted, updated_at='2026-11-26T20:22:30.323+01:00')), observed)
        for changed in (document(row(statement=posted['statement'].rstrip())),
                        document(row(imports=['PEqualNP.Defs', 'PEqualNP.Outside.L_meta_141'])),
                        document(row(level='hard')), document(row(offerable_now=False)),
                        document(posted, updated_at='2026-11-26T19:22:31Z')):
            with self.subTest(changed=changed):
                new = self.fetch(changed)
                assert new is not None
                self.assertNotEqual(new['version'], observed['version'])
        unavailable = self.fetch(document(row(offerable_now=False)))
        assert unavailable is not None
        self.assertIs(unavailable['offerable'], False)
        self.assertNotIn(SECRET, json.dumps(observed))

    def test_wrong_id_paths_modes_or_unsafe_content_fail_closed(self):
        wrong = [document(row(OTHER)), document(row(), row(OTHER)), document(row(), row()), document(None),
                 document(row(file='lean/PEqualNP/Outside/../Outside/L_meta_140.lean')),
                 document(row(file=row(OTHER)['file'])), document(row(module=row(OTHER)['module'])),
                 document(row(imports=['PEqualNP.Defs\nopen Foo'])), document(row(imports=['../Defs'])),
                 document(row(imports='PEqualNP.Defs')), document(row(statement=f'True -- {SECRET}')),
                 document(row(statement=f'True {SECRET}')), document(row(statement='True\u202e')),
                 document(row(statement='T' * 6001)), document(row(statement='True\0')),
                 document(row(offerable_now=1)), document(row(offerable_now='true')),
                 document(row(), updated_at='invalid'), {'gaps': [row()]}, document(),
                 b'{"gaps":[], "gaps":[]}', b'\xff', b'[1]', b'{"gaps": [NaN]}']
        wrong.extend(document(row(kind=kind)) for kind in ('refute', 'prove', 'search', 'cut', 'value', None))
        for candidate in wrong:
            with self.subTest(candidate=candidate):
                self.assertIsNone(self.fetch(candidate))
        with patch.object(source, '_get') as get, self.assertRaises(ValueError):
            source.fetch_target(GAP + '&other=true')
        get.assert_not_called()

    def test_only_explicit_unambiguous_same_gap_settlement(self):
        checked = {'id': GAP, 'file': row()['file'], 'holder': 'unprojected-holder'}
        terminal = {'id': GAP, 'observed_at': NORMALIZED, 'settled': True}
        done = self.fetch(document(checked=[checked]))
        pulled = self.fetch(document(withdrawn={GAP: f'private reason with {SECRET}'}))
        assert done is not None and pulled is not None
        self.assertEqual(done, terminal | {'version': done['version']})
        self.assertEqual(pulled, terminal | {'version': pulled['version']})
        self.assertNotEqual(done['version'], pulled['version'])
        self.assertIsNone(self.fetch(document()))
        self.assertIsNone(self.fetch(document(row(), checked=[checked])))
        self.assertIsNone(self.fetch(document(row(), withdrawn={GAP: 'withdrew'})))
        for ambiguous in (document(checked=[checked, checked]), document(checked=[row(OTHER)]),
                          document(checked=[checked | {'file': row(OTHER)['file']}]),
                          document(checked=[{'id': GAP}]), document(checked={'id': GAP}),
                          document(withdrawn={OTHER: 'wrong gap'}), document(withdrawn={GAP: True}),
                          document(withdrawn={GAP: ''}), document(checked=[checked], withdrawn={GAP: 'conflict'})):
            with self.subTest(ambiguous=ambiguous), self.assertRaises(ValueError):
                self.fetch(ambiguous)


class BoundedCurl(unittest.TestCase):
    @contextmanager
    def child(self, reply, *, exit_code=0, running=False):
        read_fd, write_fd = os.pipe()
        with os.fdopen(write_fd, 'wb') as writer:
            writer.write(reply)
        with os.fdopen(read_fd, 'rb') as pipe, patch.object(source.subprocess, 'Popen') as spawn:
            child = Mock(stdout=pipe)
            child.wait.return_value = exit_code
            child.poll.return_value = None if running else exit_code
            spawn.return_value.__enter__.return_value = child
            yield child, spawn

    def call(self, reply, *, exit_code=0, cap=20):
        with self.child(reply, exit_code=exit_code) as (_, spawn):
            payload = source._get('/desk/board', 12, cap)
        return payload, spawn.call_args.args[0], spawn.call_args.kwargs

    def test_exact_http_status_and_fixed_safe_curl_invocation(self):
        payload, args, options = self.call(b'{}\n200', cap=2)
        self.assertEqual(payload, b'{}')
        self.assertEqual(args[:6], ['curl', '-q', '--proto', '=https', '--noproxy', '*'])
        self.assertEqual(args[-1], 'https://pequalnp.com/desk/board')
        self.assertEqual({flag: args[args.index(flag) + 1]
                          for flag in ('--retry', '--max-redirs', '--max-time', '--max-filesize')},
                         {'--retry': '0', '--max-redirs': '0', '--max-time': '12', '--max-filesize': '2'})
        self.assertIn('Accept-Encoding: identity', args)
        self.assertNotIn('--location', args)
        self.assertEqual(set(options['env']), {'PATH', 'LC_ALL'})
        for code in (b'204', b'301', b'302', b'304', b'400', b'500'):
            with self.subTest(status=code), self.assertRaises(ValueError):
                self.call(b'{}\n200\n' + code)
        with self.assertRaises(ValueError):
            self.call(b'{}\n200', exit_code=18)

    def test_pipe_rejects_overflow_independently_of_curl(self):
        with self.child(b'abc\n200', running=True) as (child, _):
            with self.assertRaisesRegex(ValueError, 'exceeded byte limit'):
                source._get('/desk/board', 12, 2)
        child.kill.assert_called_once()

    def test_wall_deadline_aborts_a_stalled_curl(self):
        with self.child(b'', running=True) as (child, _), patch.object(source, 'DefaultSelector') as ready:
            selector = ready.return_value.__enter__.return_value
            selector.select.return_value = []
            with self.assertRaisesRegex(ValueError, 'timed out'):
                source._get('/desk/board', 12, 20)
        self.assertTrue(0 < selector.select.call_args.args[0] <= 12)
        child.kill.assert_called_once()


if __name__ == '__main__':
    unittest.main()
