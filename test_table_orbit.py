import argparse
from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import brief
import table_orbit


DONOR = 0x1258901120f7a89e
HEADER = '## Exact accepted Table 2 donor: inspect before synthesis'


def statement(word, *, split=False):
    term = f'({word >> 32} * 2 ^ 32 + {word & 0xffffffff})' if split else str(word)
    return (
        f'∀ s : ℕ, PEqualNP.MetaComplexity.HasCircuitSize 6 (fun x : Fin 6 → Bool => Nat.testBit {term}'
        ' (∑ i : Fin 6, if x i then 2 ^ (i : ℕ) else 0)) s →\n'
        ' ∃ C : PEqualNP.CircuitLowerBounds.Circuit, PEqualNP.MetaComplexity.Monotone2 C ∧ C.size ≤ s ∧\n'
        f' ∀ x : Fin 6 → Bool, C.eval (List.ofFn x) = Nat.testBit {term}'
        ' (∑ i : Fin 6, if x i then 2 ^ (i : ℕ) else 0)'
    )


def permute_index(bits, permutation):
    return sum(((bits >> i) & 1) << j for i, j in enumerate(permutation))


def transform_word(donor, *, dual):
    permutation = (2, 0, 1, 5, 3, 4)
    return sum((dual ^ ((donor >> permute_index(row ^ (63 if dual else 0), permutation)) & 1)) << row
               for row in range(64))


class OrbitReplay(unittest.TestCase):
    def test_distinct_permutations_and_dual_replay_both_directions(self):
        for dual in (False, True):
            with self.subTest(dual=dual):
                target = transform_word(DONOR, dual=dual)
                self.assertNotEqual(target, DONOR)
                mapping = table_orbit._orbit(target, {DONOR})[DONOR]
                self.assertEqual(mapping.dual, dual)
                self.assertNotEqual(mapping.target_to_donor, tuple(range(6)))
                for row in range(64):
                    edited = row ^ (63 if dual else 0)
                    p = permute_index(edited, mapping.target_to_donor)
                    q = permute_index(edited, mapping.donor_to_target)
                    self.assertEqual((target >> row) & 1, dual ^ ((DONOR >> p) & 1))
                    self.assertEqual((DONOR >> row) & 1, dual ^ ((target >> q) & 1))
                self.assertTrue(table_orbit._replay(target, DONOR, mapping))
                self.assertFalse(table_orbit._replay(target, DONOR, replace(mapping, dual=not dual)))
                inverse = mapping.donor_to_target
                self.assertFalse(table_orbit._replay(target, DONOR,
                    replace(mapping, donor_to_target=inverse[1:] + inverse[:1])))

    def test_unsupported_budget_direction_and_miss_need_no_git(self):
        target = statement(DONOR)
        # Same population count but a different endpoint pair, so not even a dual permutation.
        miss = statement((1 << DONOR.bit_count()) - 1)
        for claim in (target.replace('HasCircuitSize 6', 'HasCircuitSize 5'),
                      target.replace('C.size ≤ s', 'C.size ≤ s + 1'),
                      target.replace('C.size ≤ s', 'C.size ≤ 13'),
                      target.replace(' s →', ' s ←'),
                      '¬ (' + target + ')',
                      target.replace(f'= Nat.testBit {DONOR}', '= Nat.testBit 0'),
                      miss):
            with self.subTest(claim=claim), mock.patch.object(table_orbit, '_DONORS', (
                replace(table_orbit._DONORS[0], word=DONOR),
            )), mock.patch.object(table_orbit, '_checked_sources') as checked_sources:
                self.assertEqual(table_orbit.brief_advice('.', 'a' * 40, claim, declaration=brief._declaration), [])
                checked_sources.assert_not_called()


@unittest.skipUnless(shutil.which('git'), 'local Git required')
class AcceptedDonor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git('init', '-q', '--object-format=sha1')
        self.donor = table_orbit._DONORS[0]
        self.other = table_orbit.OUTSIDE + 'L_meta_7.lean'
        self.anchor_path = next(iter(table_orbit.ANCHORS))
        self.write(self.anchor_path, '-- fixture definitions\n')
        self.initial = self.commit()
        self.anchors = {self.anchor_path: self.blob(self.initial, self.anchor_path)}
        self.write(self.donor.path, self.source(self.donor.path, '( ' + statement(DONOR, split=True) + ' )'))
        self.accepted = self.commit()
        self.good = replace(self.donor, blob=self.blob(self.accepted, self.donor.path), line=3, word=DONOR,
                            route='Fixture source route.')
        patch = mock.patch.multiple(table_orbit, _DONORS=(self.good,), ANCHORS=self.anchors)
        patch.start()
        self.addCleanup(patch.stop)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), '-c', 'user.name=Fixture',
                                        '-c', 'user.email=fixture@example.invalid', *args]).decode().strip()

    def commit(self):
        self.git('add', '--', 'lean')
        self.git('commit', '-qm', 'accepted fixture')
        return self.git('rev-parse', 'HEAD')

    def blob(self, pin, path):
        return self.git('rev-parse', f'{pin}:{path}')

    def write(self, path, text):
        dest = self.repo / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding='utf-8')

    @staticmethod
    def source(path, claim):
        module = path.removeprefix('lean/').removesuffix('.lean').replace('/', '.')
        return f'import PEqualNP.Defs\n\ntheorem {module} : {claim} := by trivial\n'

    def render(self, pin, claim, *, shard=False, **overrides):
        gap = dict(id='L-meta-999', module='PEqualNP.Outside.L_meta_999', kind='check',
                   file=table_orbit.OUTSIDE + 'L_meta_999.lean', statement=claim, imports=['PEqualNP.Defs'])
        gap.update(overrides)
        receipt = self.repo / 'receipt.json'
        body = {'gap': gap, 'lease': {'id': 'fixture-only-secret-receipt'}}
        if shard:
            body.update(shard=0, shards=2)
        receipt.write_text(json.dumps(body), encoding='utf-8')
        args = argparse.Namespace(checkout=self.repo, ref=pin, receipt=receipt, frontier_note=(), evidence=None)
        with mock.patch.object(brief, '_reviewed_notes', return_value=({}, (), None)):
            return brief.brief(args)

    def advice(self, pin, claim):
        return '\n'.join(table_orbit.brief_advice(self.repo, pin, claim, declaration=brief._declaration))

    def test_exact_pinned_match_is_rendered_before_synthesis(self):
        result = self.render(self.accepted, statement(DONOR))
        self.assertLess(result.index(HEADER), result.index('## Optional local search tools'))
        self.assertIn(f'{self.accepted}:{self.good.path}', result)
        self.assertIn(self.good.blob, result)
        self.assertIn('64 rows checked in both directions', result)
        self.assertIn('`dual=false`', result)
        self.assertIn('no relabel is needed', result)
        self.assertIn('gate operations and fan-in, not wire validity', result)
        dual = self.advice(self.accepted, statement(transform_word(DONOR, dual=True)))
        self.assertIn('`dual=true`', dual)
        self.assertIn('First changed premise: transport `HasCircuitSize` from target to donor', dual)

    def test_wrong_pin_or_missing_objects_skip_only_donor_advice(self):
        result = self.render(self.initial, statement(DONOR))
        self.assertNotIn(HEADER, result)
        self.assertIn('## Optional local search tools', result)
        with mock.patch.object(table_orbit.subprocess, 'run', side_effect=subprocess.TimeoutExpired('git', 0)):
            self.assertEqual(self.advice(self.accepted, statement(DONOR)), '')
        self.write(self.anchor_path, '-- changed definitions\n')
        self.assertEqual(self.advice(self.commit(), statement(DONOR)), '')

    def test_merged_lexical_lead_cannot_become_an_exact_donor(self):
        target = statement(DONOR)
        bad_budget = target.replace('C.size ≤ s', 'C.size ≤ s + 1')
        self.write(self.good.path, self.source(self.good.path, bad_budget))
        self.write(self.other, self.source(self.other, target))
        pin = self.commit()
        result = self.render(pin, target)
        self.assertIn(self.other + ':3` — same whitespace-normalized statement text', result)
        self.assertNotIn(HEADER, result)
        # Even if seeded metadata points to the new blob, recheck its exact declaration and contract.
        blob = self.blob(pin, self.good.path)
        with mock.patch.object(table_orbit, '_DONORS', (replace(self.good, blob=blob),)):
            self.assertEqual(self.advice(pin, target), '')

    def test_ineligible_receipts_do_not_query_donors(self):
        target = statement(DONOR)
        with mock.patch.object(table_orbit, '_checked_sources') as checked_sources:
            self.assertNotIn(HEADER, self.render(self.accepted, '¬ (' + target + ')'))
            self.assertNotIn(HEADER, self.render(self.accepted, target, imports=['PEqualNP.Library.Other']))
            self.assertNotIn(HEADER, self.render(self.accepted, target, shard=True, shard_spec={'range': True}))
            with mock.patch.object(brief, '_as_written', side_effect=lambda _, gap: {**gap, 'kind': 'check'}):
                self.assertNotIn(HEADER, self.render(self.accepted, target, kind='refute'))
            checked_sources.assert_not_called()


if __name__ == '__main__':
    unittest.main()
