"""Exercise reuse against real local accepted objects and the preparation cache."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest

import brief
from opportunity_transfer import find_route

SOURCE = 'L-meta-101'
TARGET = 'L-meta-102'
LATER = 'L-meta-103'


def _module(gap):
    return 'PEqualNP.Outside.' + gap.replace('-', '_')


def _path(gap):
    return 'lean/' + _module(gap).replace('.', '/') + '.lean'


def _target(statement, **fields):
    return {'id': TARGET, 'statement': statement, 'module': _module(TARGET),
            'file': _path(TARGET), 'imports': [], 'kind': 'check', **fields}


@unittest.skipUnless(shutil.which('git'), 'local Git required')
class OpportunityTransfer(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).parent / '.workdir' / 'verify' / 'opportunity-loop' / 'route'
        scratch.mkdir(parents=True, exist_ok=True)
        temp = TemporaryDirectory(dir=scratch)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.base = self.work / 'proofs'
        self.base.mkdir()
        self.cache = self.work / 'brief-declarations.sqlite3'
        self.git('init', '-q', '--object-format=sha1')

    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.base, '-c', 'user.name=Fixture',
                                        '-c', 'user.email=fixture@example.net', *args]).decode().strip()

    def source(self, statement, *, gap=SOURCE, prefix='', proof='trivial', parameters='', accepted=True):
        path = self.base / _path(gap)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'{prefix}theorem {_module(gap)}{parameters} : {statement} := by\n  {proof}\n',
                        encoding='utf-8')
        self.git('add', '--', _path(gap))
        self.git('commit', '-qm', 'local proof fixture')
        pin = self.git('rev-parse', 'HEAD')
        if accepted:
            self.git('update-ref', 'refs/remotes/upstream/main', pin)
        return pin

    def index(self, pin, target):
        brief.snapshot(self.base, pin, target, declaration_cache=self.cache)

    def test_exact_uses_pinned_header_and_normalized_layout(self):
        target = _target('∀ n : Nat,   n = n', imports=['PEqualNP.Defs'],
                         sketch='private-sketch', holder='private-holder', receipt='private-receipt')
        first = self.source('∀ n : Nat,\n    n = n', prefix='import PEqualNP.Defs\n\n-- Example proof.\n',
                            proof='intro n; rfl')
        self.index(first, target)
        blob = self.git('rev-parse', f'{first}:{_path(SOURCE)}')
        route = find_route(self.work, first, target)
        self.assertEqual(route, {'path': _path(SOURCE), 'blob': blob, 'rule': 'exact',
                                 'premise': 'Check that the accepted theorem elaborates to the exact posted proposition.'})
        advanced = self.source('True', gap=LATER)
        self.assertEqual(find_route(self.work, first, target), route)
        self.assertEqual(find_route(self.work, advanced, target), route)

    def test_target_already_on_pin_blocks_route(self):
        target = _target('True')
        earlier = self.source('True')
        self.index(earlier, target)
        self.assertIsNotNone(find_route(self.work, earlier, target))
        present = self.source('True', gap=TARGET)
        self.assertIsNone(find_route(self.work, present, target))

    def test_cache_miss_stale_blob_and_unaccepted_worktree(self):
        target = _target('True')
        old = self.source('True')
        self.assertIsNone(find_route(self.work, old, target))
        self.assertFalse(self.cache.exists())
        self.index(old, target)
        file = self.base / _path(SOURCE)
        file.write_text('dirty worktree, not an accepted proof', encoding='utf-8')
        self.assertIsNotNone(find_route(self.work, old, target))
        new = self.source('True', proof='exact True.intro')
        self.assertIsNone(find_route(self.work, new, target))
        self.assertIsNone(find_route(self.work, 'f' * 40, target))

    def test_cache_only_match_off_accepted_pin_is_not_a_route(self):
        target = _target('True')
        pin = self.source('2 = 2', gap=LATER, proof='rfl')
        other = self.source('True', accepted=False)
        self.index(other, target)
        self.assertEqual(pin, self.git('rev-parse', 'refs/remotes/upstream/main'))
        self.assertIsNone(find_route(self.work, pin, target))

    def test_cache_signature_cannot_override_actual_header(self):
        target = _target('True')
        pin = self.source('2 = 2', proof='rfl')
        self.index(pin, target)
        with closing(sqlite3.connect(self.cache)) as db, db:
            db.execute('UPDATE declaration_v1 SET signature = ? WHERE path = ?', ('True', _path(SOURCE)))
        self.assertIsNone(find_route(self.work, pin, target))

    def test_requires_same_core_imports_and_canonical_check_target(self):
        target = _target('True', imports=['PEqualNP.Defs', 'Mathlib'])
        pin = self.source('True', prefix='import PEqualNP.Defs\nimport Mathlib\n')
        self.index(pin, target)
        self.assertIsNotNone(find_route(self.work, pin, target))
        for fields in ({'kind': 'refute'}, {'kind': 'reduce'}, {'kind': None},
                       {'imports': []}, {'imports': ['Mathlib', 'PEqualNP.Defs']},
                       {'imports': ['Mathlib -- fixture']}, {'imports': ['PEqualNP.Outside.L_meta_12']},
                       {'file': _path(SOURCE)}, {'module': _module(SOURCE)}, {'id': 'not-a-gap'}):
            with self.subTest(fields=fields):
                self.assertIsNone(find_route(self.work, pin, {**target, **fields}))

    def test_ignores_apparent_headers_and_nonclosed_source_forms(self):
        target = _target('True')
        comment = f'/-\ntheorem {_module(SOURCE)} : True := by trivial\n-/\n'
        for statement, fields in (('2 = 2', {'prefix': comment, 'proof': 'rfl'}),
                                  ('True', {'prefix': 'set_option autoImplicit false\n'}),
                                  ('True', {'parameters': ' (_ : Nat)'})):
            with self.subTest(fields=fields):
                pin = self.source(statement, **fields)
                self.index(pin, target)
                self.assertIsNone(find_route(self.work, pin, target))
        implicit = _target('List.reverse ([] : List α) = []')
        pin = self.source(implicit['statement'], proof='rfl')
        self.index(pin, implicit)
        self.assertIsNone(find_route(self.work, pin, implicit))
        self.assertIsNone(find_route(self.work, pin, _target('∀ n : Nat, (n = n')))

    def test_witness_only_weakens_bound_and_keeps_promise(self):
        statement = '∃ π : List Nat, π = [] ∧ π.length ≤ '
        pin = self.source(statement + '2', proof='exact ⟨[], rfl, by decide⟩')
        target = _target(statement + '5')
        self.index(pin, target)
        route = find_route(self.work, pin, target)
        self.assertIsNotNone(route)
        self.assertEqual(route and (route['rule'], route['source_bound']), ('monotone-list-length', 2))
        self.assertIsNone(find_route(self.work, pin, _target(statement + '1')))
        self.assertIsNone(find_route(self.work, pin, _target(statement.replace('[]', '[0]') + '5')))
        self.assertIsNone(find_route(self.work, pin, _target('¬ (' + statement + '5)')))
        exact = self.source(target['statement'], gap=LATER, proof='exact ⟨[], rfl, by decide⟩')
        self.index(exact, target)
        route = find_route(self.work, exact, target)
        self.assertEqual(route and (route['path'], route['rule']), (_path(LATER), 'exact'))
        self.assertNotIn('source_bound', route or {})

    def test_exclusion_only_strengthens_source_and_keeps_promise(self):
        statement = '¬ (∃ π : List Nat, π.length ≤ {n} ∧ π = [0, 1, 2])'
        pin = self.source(statement.format(n=2), proof='rintro ⟨π, h, rfl⟩; simp at h')
        target = _target(statement.format(n=1))
        self.index(pin, target)
        route = find_route(self.work, pin, target)
        self.assertEqual(route and (route['rule'], route['source_bound']), ('monotone-list-length', 2))
        self.assertIsNone(find_route(self.work, pin, _target(statement.format(n=4))))
        self.assertIsNone(find_route(self.work, pin, _target(statement.format(n=1).replace('[0, 1, 2]', '[0, 1]'))))

    def test_no_transfer_when_bound_is_in_antecedent_or_other_scope(self):
        for statement, proof in (
                ('∃ π : List Nat, π.length ≤ {n} ∧ True → True', 'exact ⟨[], fun _ => True.intro⟩'),
                ('∃ π : List Nat, True ∨ True ∧ π.length ≤ {n}', 'exact ⟨[], Or.inl True.intro⟩'),
                ('∃ π : List Nat, ∀ l : List Nat, True ∧ π.length ≤ {n}',
                 'exact ⟨[], fun _ => ⟨True.intro, by decide⟩⟩')):
            with self.subTest(statement=statement):
                pin = self.source(statement.format(n=2), proof=proof)
                target = _target(statement.format(n=4))
                self.index(pin, target)
                self.assertIsNone(find_route(self.work, pin, target))


if __name__ == '__main__':
    unittest.main()
