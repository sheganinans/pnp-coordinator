import argparse
import json
import os
from pathlib import Path
import shlex
import sys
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

            entrypoint = root / "approved env" / "bin" / "python"
            entrypoint.parent.mkdir(parents=True)
            entrypoint.symlink_to(sys.executable)
            blocked = root / "nonexecutable"
            blocked.touch(mode=0o600)
            without_opt_in = os.environ.copy()
            without_opt_in.pop("PNP_PYSAT_PYTHON", None)
            for selection in (None, root / "missing", "relative/python", entrypoint.parent, blocked, entrypoint):
                with self.subTest(pysat=selection):
                    env = (without_opt_in if selection is None else
                           {**without_opt_in, "PNP_PYSAT_PYTHON": str(selection)})
                    with patch.dict(os.environ, env, clear=True):
                        rendered, _ = render(PAIR)
                    self.assertNotIn("SAT_BIN=", rendered)
                    self.assertIn("## Optional pair-promise witness replay", rendered)
                    if selection == entrypoint:
                        self.assertIn(f"PYSAT_PYTHON={shlex.quote(str(entrypoint))}", rendered)
                        self.assertIn(f"env -u LD_LIBRARY_PATH {shlex.quote(str(entrypoint))} ", rendered)
                        self.assertIn("--shared-dag", rendered)
                        self.assertIn("`cadical195` or `glucose4`", rendered)
                    else:
                        self.assertNotIn("PYSAT_PYTHON=", rendered)
                        self.assertNotIn("--shared-dag", rendered)

            bin_dir = root / ".workdir/search-tools/nix-21a67dc47014/bin"
            bin_dir.mkdir(parents=True)
            launcher = bin_dir / "solver-python"
            with patch.object(brief, "__file__", str(root / "brief.py")):
                for target in (None, blocked, entrypoint):
                    with self.subTest(solver_launcher=target):
                        if target is not None:
                            launcher.symlink_to(target)
                        rendered, _ = render(PAIR)
                        self.assertIn(f"PROOF_TOOLS_BIN={shlex.quote(str(bin_dir))}", rendered)
                        invocation = '"$PROOF_TOOLS_BIN/solver-python" search.py'
                        if target == entrypoint:
                            self.assertIn(invocation, rendered)
                        else:
                            self.assertNotIn(invocation, rendered)
                        launcher.unlink(missing_ok=True)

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

            closed_table = ("let ways := fun a b : Fin 3 => a.val + b.val; "
                            "∀ a b : Fin 3, ways a b = ([0, 1, 2, 1, 2, 3, 2, 3, 4] : List Nat).getD "
                            "(3 * a.val + b.val) 0")
            finite, anchors = render(closed_table, imports=["Mathlib"])
            self.assertIn("**Finite table lead:**", finite)
            self.assertIn("use `decide` on the closed equalities", finite)
            self.assertNotIn("## Optional pair-promise witness replay", finite)
            self.assertEqual(anchors, set())

            for statement, fields in (
                ("True", {}),
                (f"({PAIR}) ∨ True", {}),
                (TABLE.replace("tableFun 1", "tableFun 2"), {}),
                (PAIR, {"kind": "refute"}),
                (PAIR, {"sharded": True, "shard_spec": "fixture range"}),
                (PAIR, {"imports": ["Mathlib"]}),
                (closed_table, {"kind": "refute"}),
                (closed_table, {"sharded": True, "shard_spec": "fixture range"}),
                ("let x := 1; x = 1", {}),
            ):
                with self.subTest(statement=statement, fields=fields):
                    other, anchors = render(statement, **fields)
                    self.assertNotIn("**Alternate-witness lead:**", other)
                    self.assertNotIn("**Reduction-first lead:**", other)
                    self.assertNotIn("**Finite table lead:**", other)
                    self.assertEqual(anchors, set())
