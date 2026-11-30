from contextlib import redirect_stdout
import copy
import json
from io import StringIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import check
import cut_grant
import race
from brief import digest


GAP = 'L-meta-109'
PARENT = 'lean/PEqualNP/Outside/L_meta_109.lean'
CHILD = 'lean/PEqualNP/Outside/R_meta_109_7.lean'
ROW = {'id': GAP, 'file': PARENT, 'module': 'PEqualNP.Outside.L_meta_109',
       'statement': 'True', 'imports': ['PEqualNP.Defs'], 'kind': 'check', 'reductions': True}
LEASE = {'id': '00000000-0000-0000-0000-000000000001', 'expires_at': '2030-01-01T00:00:00Z'}


def raw(value):
    return json.dumps(value).encode()


def receipt(kind='cut', **terms):
    return {'gap': copy.deepcopy(ROW) | {'kind': kind}, 'lease': LEASE | {'terms': terms}}


class CutGrantTest(unittest.TestCase):
    def test_exact_explicit_or_terms(self):
        self.assertTrue(cut_grant.is_cut(receipt()))
        self.assertFalse(cut_grant.is_cut({
            'gap': ROW, 'lease': LEASE | {'terms': {'kind': 'cut'}},
        }))
        self.assertTrue(cut_grant.allowed(receipt()))
        self.assertTrue(cut_grant.allowed(receipt('prove', reductions_open=True)))
        for flag in (False, 1, 'true', None):
            with self.subTest(flag=flag):
                self.assertFalse(cut_grant.allowed(receipt('prove', reductions_open=flag)))
        self.assertFalse(cut_grant.allowed(receipt('prove')))
        for label in ('refute', 'search', 'value'):
            self.assertFalse(cut_grant.allowed(receipt(label, reductions_open=True)))
        for key, value in (('id', 'not-a-generation'), ('expires_at', '2030-01-01T00:00:00')):
            generation = receipt()
            generation['lease'][key] = value
            self.assertFalse(cut_grant.allowed(generation))
        for key, value in (('reductions', 1), ('file', CHILD), ('module', 'PEqualNP.Outside.Other')):
            generation = receipt()
            generation['gap'][key] = value
            self.assertFalse(cut_grant.allowed(generation))
        self.assertFalse(cut_grant.allowed(receipt() | {'shard': 0, 'shards': 4}))

    def test_binding_validates_both_eligible_receipt_shapes(self):
        authority_row = {key: value for key, value in ROW.items() if key != 'kind'}
        for row in (ROW, authority_row):
            with patch('cut_grant._fetch_refute_row', return_value=raw({'gaps': [row]})) as fetch:
                self.assertEqual(cut_grant.bind(raw(receipt())), ROW)
                self.assertEqual(cut_grant.bind(raw(receipt('prove', reductions_open=True))), ROW)
                self.assertEqual([call.args for call in fetch.call_args_list], [(GAP,), (GAP,)])

    def test_binding_fails_closed(self):
        for row in (ROW | {'id': 'L-other-1'}, ROW | {'file': CHILD}, ROW | {'statement': 'False'},
                    ROW | {'imports': []}, ROW | {'kind': 'refute'}, ROW | {'kind': 'cut'}, ROW | {'kind': 'prove'},
                    ROW | {'reductions': False}, ROW | {'reductions': 1}):
            with self.subTest(row=row), patch('cut_grant._fetch_refute_row', return_value=raw({'gaps': [row]})):
                with self.assertRaisesRegex(ValueError, 'authoritative cut row'):
                    cut_grant.bind(raw(receipt()))
        for response in ({'gaps': [ROW], 'withdrawn': {GAP: 'closed'}}, {'gaps': [ROW], 'checked': [ROW]},
                         {'gaps': [ROW, ROW]}, {'gaps': [ROW], 'stopped': True}):
            with self.subTest(response=response), patch('cut_grant._fetch_refute_row', return_value=raw(response)):
                with self.assertRaisesRegex(ValueError, 'not uniquely open'):
                    cut_grant.bind(raw(receipt()))
        with patch('cut_grant._fetch_refute_row') as fetch:
            with self.assertRaisesRegex(ValueError, 'does not authorize'):
                cut_grant.bind(raw(receipt('prove', reductions_open=False)))
            with self.assertRaisesRegex(ValueError, 'invalid cut receipt'):
                cut_grant.bind(b'{"gap": {}, "gap": {}}')
            fetch.assert_not_called()

    def test_cut_number_requires_canonical_parent_and_integer(self):
        self.assertEqual(cut_grant.path(ROW, 7), CHILD)
        self.assertTrue(cut_grant.path(ROW, 1).endswith('_1.lean'))
        self.assertTrue(cut_grant.path(ROW, 999).endswith('_999.lean'))
        for number in (0, 1000, -1, True, 1.0, '1', '01', '../1', None):
            with self.subTest(number=number), self.assertRaisesRegex(ValueError, 'cut number'):
                cut_grant.path(ROW, number)
        with self.assertRaisesRegex(ValueError, 'parent file'):
            cut_grant.path(ROW | {'file': CHILD}, 7)

    def test_race_rebinds_receipt_and_rejects_mismatched_ready_record(self):
        parent = receipt()
        ref = 'a' * 40
        record = {'gap': GAP, 'path': CHILD, 'mode': 'reduce', 'statement_sha256': digest(b'True'),
                  'git_blob': 'b' * 40, 'base': ref, 'cut_receipt_sha256': digest(raw(parent))}
        with tempfile.TemporaryDirectory() as tmp, \
             patch('cut_grant._fetch_refute_row', return_value=raw({'gaps': [ROW]})), \
             patch('race.subprocess.run', return_value=SimpleNamespace(returncode=0)), \
             patch('race.git', return_value=b''):
            receipt_path, ready_path = Path(tmp) / 'receipt', Path(tmp) / 'ready'
            receipt_path.write_bytes(raw(parent))
            args = SimpleNamespace(receipt=receipt_path, ready=ready_path, cut=7, ref=ref)
            ready_path.write_bytes(raw(record))
            self.assertEqual(race.preflight(args), {'gap': GAP, 'path': CHILD, 'upstream': ref,
                                                   'present': False, 'checked_base': ref})
            for key, value in (('gap', 'L-other-1'), ('path', PARENT), ('mode', 'check'),
                               ('cut_receipt_sha256', '0' * 64)):
                with self.subTest(key=key):
                    ready_path.write_bytes(raw(record | {key: value}))
                    with self.assertRaisesRegex(ValueError, 'not for this exact assignment'):
                        race.preflight(args)
            args.cut = None
            with self.assertRaises(ValueError):
                race.preflight(args)

    def test_full_checker_uses_reduce_with_bound_parent_and_child(self):
        pin = 'a' * 40
        commands = []

        def run(command, **_):
            if 'gap' in command:
                inputs = json.loads(command[3].read_bytes())
                self.assertEqual(inputs, {'gaps': [ROW]})
                self.assertEqual(command[4:6], [GAP, CHILD])
            commands.append(command)
            return SimpleNamespace(returncode=1 if 'cat-file' in command else 0)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            tree = work / 'isolated'
            source = tree / CHILD
            source.parent.mkdir(parents=True)
            source.write_bytes(b'theorem ready : True := trivial\n')
            receipt_path = work / 'receipt'
            original = raw(receipt())
            receipt_path.write_bytes(original)

            def git(_, *args):
                return {('rev-parse', '--show-toplevel'): str(tree).encode(),
                        ('rev-parse', 'HEAD'): pin.encode(),
                        ('diff', '--name-only', '-z', pin, '--'): b'',
                        ('ls-files', '--others', '--exclude-standard', '-z'): CHILD.encode() + b'\0',
                        ('status', '--porcelain', '--untracked-files=all'): b''}[args]

            args = SimpleNamespace(tree=tree, receipt=receipt_path, cut=7, value_filename=None, build_only=False)
            out = StringIO()
            with patch('cut_grant._fetch_refute_row', return_value=raw({'gaps': [ROW]})), \
                 patch('check.WORK', work), patch('check.BASE', work / 'proofs'), patch('check.git', git), \
                 patch('check.subprocess.run', side_effect=run), redirect_stdout(out), \
                 tempfile.TemporaryFile() as lock:
                check.verify(args, lock)
                args.build_only = True
                with self.assertRaisesRegex(ValueError, 'full checker'):
                    check.verify(args, lock)
            ready = json.loads(out.getvalue())
            self.assertEqual((ready['gap'], ready['path'], ready['mode']), (GAP, CHILD, 'reduce'))
            self.assertEqual(ready['cut_receipt_sha256'], digest(original))
            self.assertEqual(commands[-1][2:4], ['check', source])
            self.assertEqual(commands[-1][-1], 'reduce')


if __name__ == '__main__':
    unittest.main()
