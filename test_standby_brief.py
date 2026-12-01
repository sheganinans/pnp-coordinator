import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import brief
import pair_promise


PAIR = (
    "∃ C : PEqualNP.CircuitLowerBounds.Circuit, PEqualNP.MetaComplexity.FanInTwo C "
    "∧ C.size ≤ 1 ∧ ∀ i j : Fin 2, "
    "C.eval (List.ofFn fun k : Fin 2 => decide (k = i ∨ k = j)) "
    "= (8 : ℕ).testBit (2 * min i.val j.val + max i.val j.val)"
)
TABLE = "PEqualNP.MetaComplexity.HasCircuitSize 1 (PEqualNP.MetaComplexity.tableFun 1 [false, true]) 0"


class StandbyBriefTests(unittest.TestCase):
    def test_rendered_routes_require_exact_statement_and_keep_replay_separate(self):
        gap = {
            "id": "L-circuit-lower-bound",
            "module": "PEqualNP.Outside.L_circuit_lower_bound",
            "file": "lean/PEqualNP/Outside/L_circuit_lower_bound.lean",
            "imports": ["PEqualNP.Defs"],
        }
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(brief, "_reviewed_notes", return_value=({}, (), None)),
              patch.object(brief, "snapshot", return_value=("0" * 40, False, [], pair_promise.ANCHORS)) as snapshot):
            root = Path(tmp)
            args = argparse.Namespace(receipt=root / "receipt.json", checkout=root,
                                      ref="fixture", evidence=None, frontier_note=())

            def render(statement, *, sharded=False, **fields):
                posted = dict(gap, statement=statement, **fields)
                receipt = {"gap": posted, "lease": {"id": "fixture-secret"}}
                if sharded:
                    receipt.update(shard=0, shards=2)
                args.receipt.write_text(json.dumps(receipt), encoding="utf-8")
                snapshot.reset_mock()
                result = brief.brief(args)
                self.assertEqual(snapshot.call_count, 1)
                self.assertNotIn("fixture-secret", result)
                return result, snapshot.call_args.args[3]

            witness, anchors = render(PAIR)
            self.assertIn("**Alternate-witness lead:**", witness)
            self.assertIn("replay every row required by the exact statement", witness)
            self.assertIn("## Optional pair-promise witness replay", witness)
            self.assertNotIn("**Reduction-first lead:**", witness)
            self.assertEqual(anchors, set(pair_promise.ANCHORS))

            lower, anchors = render(f"¬ ({PAIR})")
            self.assertIn("**Reduction-first lead:**", lower)
            self.assertIn("cheapest premise that could rule out the transfer", lower)
            self.assertIn("statement SHA-256, mode, imports, and any assigned scope", lower)
            self.assertIn("first failed premise and its exact replay or check citation and bounds", lower)
            self.assertIn("UNKNOWN is not a refutation", lower)
            self.assertNotIn("**Alternate-witness lead:**", lower)
            self.assertNotIn("## Optional pair-promise witness replay", lower)
            self.assertEqual(anchors, set())

            table, anchors = render(TABLE)
            self.assertIn("**Alternate-witness lead:**", table)
            self.assertEqual(anchors, set())

            for statement, fields in (
                ("True", {}),
                (f"({PAIR}) ∨ True", {}),
                (TABLE.replace("tableFun 1", "tableFun 2"), {}),
                (PAIR, {"kind": "refute"}),
                (PAIR, {"sharded": True, "shard_spec": "fixture range"}),
                (PAIR, {"imports": ["Mathlib"]}),
            ):
                with self.subTest(statement=statement, fields=fields):
                    other, anchors = render(statement, **fields)
                    self.assertNotIn("**Alternate-witness lead:**", other)
                    self.assertNotIn("**Reduction-first lead:**", other)
                    self.assertEqual(anchors, set())
