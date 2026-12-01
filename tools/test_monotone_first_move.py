import itertools
from pathlib import Path
import runpy
import unittest

move = runpy.run_path(str(Path(__file__).with_name("monotone-first-move.py")))
PIN = "9bda5101a33b2efa1584a2f68053db2fb840c993"
REP = "PEqualNP.Represents.RepSizeAtMost"
# Proposition text from landed L_meta_100226, L_meta_100285 and L_meta_10085 at PIN.
CLOSED = (
    (f"(¬ ({REP} (fun (u : Fin 4) (v : Fin 5) => (39160 : ℕ).testBit (5 * u.val + v.val)) 8))", (4, 5, 8, 39160)),
    (f"(¬ ({REP} (fun (u : Fin 4) (v : Fin 6) => (817007 : ℕ).testBit (6 * u.val + v.val)) 12))", (4, 6, 12, 817007)),
    (f"¬ ({REP} (fun u v : Fin 5 => (7586086 : ℕ).testBit (5 * u.val + v.val)) 10)", (5, 5, 10, 7586086)),
)


def analyze(statement, pin=PIN):
    return move["advisory"](pin, statement.encode())


class MonotoneFirstMoveTest(unittest.TestCase):
    def test_closed_statements_and_exact_evidence(self):
        for statement, (n, m, cap, mask) in CLOSED:
            for pin in sorted(move["PINS"]):
                with self.subTest(statement=statement, pin=pin):
                    result = analyze(statement, pin)
                    self.assertEqual(result["status"], "analyzed")
                    self.assertTrue(result["advisory_only"])
                    self.assertIn("per-gap import permit", result["direct_import_route"])
                    self.assertEqual(result, analyze(statement, pin))
                    self.assertEqual((result["dimensions"], result["gate_cap"], result["row_major_mask"]), ([n, m], cap, mask))
                    grid = result["table"]
                    self.assertEqual(sum(grid[r][c] << (r * m + c) for r, c in itertools.product(range(n), range(m))), mask)
                    structure = result["structure"]
                    total = structure["forced_row_count"] + structure["forced_column_count"]
                    for axis, field, count_key in ((0, "forced_rows", "forced_row_count"),
                                                   (1, "forced_columns", "forced_column_count")):
                        support = {point[axis] for point in itertools.product(range(n), range(m)) if grid[point[0]][point[1]] and any(
                            not grid[other[0]][other[1]] and point[1 - axis] == other[1 - axis]
                            for other in itertools.product(range(n), range(m)))}
                        self.assertEqual(support, set(structure[field]))
                        self.assertEqual(len(support), structure[count_key])
                        for index, ((r1, c1), (r0, c0)) in structure[field].items():
                            self.assertEqual((r1, c1)[axis], index)
                            self.assertEqual((r1, c1)[1 - axis], (r0, c0)[1 - axis])
                            self.assertEqual((grid[r1][c1], grid[r0][c0]), (1, 0))
                    cores = result["induced"]["cores"]
                    self.assertTrue(cores)
                    self.assertEqual(len(cores), len({core["masked_table"] for core in cores}))
                    for core in cores:
                        for r, c in core["row_zero_witnesses"] + core["column_zero_witnesses"]:
                            self.assertIn(r, core["rows"])
                            self.assertIn(c, core["columns"])
                            self.assertEqual(grid[r][c], 0)
                        r, c = core["one_witness"]
                        self.assertEqual(grid[r][c], 1)
                        ones = {(r, c) for r, c in itertools.product(core["rows"], core["columns"]) if grid[r][c]}
                        self.assertEqual(core["masked_table"], sum(1 << (r * m + c) for r, c in ones))
                        retained = len({r for r, _ in ones}) + len({c for _, c in ones})
                        self.assertEqual(core["gate_saving"], total - retained)
                        self.assertEqual(core["inequality_right_side"], cap + retained)
                        self.assertEqual(core["signed_cap_difference"], cap + retained - total)

    def test_declines_altered_goals_and_pin(self):
        s, _ = CLOSED[0]
        controls = [s.replace("¬", ""), s.replace("¬", "¬ ¬"), s + " ∧ True",
                    s + " := by sorry", s.replace(REP, "PEqualNP.Represents.RepSize2AtMost"),
                    s.replace("5 * u.val", "4 * u.val"), s.replace("5 * u.val + v.val", "5 * v.val + u.val"),
                    s.replace("Fin 4", "Fin 0"), s.replace("Fin 4", "Fin 7"),
                    s.replace("39160", "1048576"), s.replace(" 8))", " 65))"),
                    s.replace(".testBit", ". testBit"), s.replace("39160", "39 160"),
                    s.replace("(u : Fin 4)", "(v : Fin 4)"), s + " " * 4096]
        # Exact outer statement of the accepted L_meta_64165 precedent is not our promised shape.
        controls.append("""(¬ (∃ C : PEqualNP.CircuitLowerBounds.Circuit,
  PEqualNP.MetaComplexity.Monotone2 C ∧
  PEqualNP.MetaComplexity.NestedCover.ReadsBack 10 C ∧
  C.size ≤ 11 ∧
  PEqualNP.Represents.Represents (fun (i : Fin 5) (j : Fin 5) => Nat.testBit 18127043 (5 * i.val + j.val)) C))""")
        for bad in controls:
            with self.subTest(statement=bad[:180]):
                self.assertEqual(analyze(bad)["status"], "declined")
        self.assertEqual(analyze(s, PIN[:8])["status"], "declined")
        self.assertEqual(move["advisory"](PIN, b"\xff")["status"], "declined")

    def test_pattern_requires_singleton_zeros(self):
        def scan(n, mask):
            return analyze(f"¬ ({REP} (fun i j : Fin {n} => Nat.testBit {mask} ({n} * i.val + j.val)) 1)")

        # r0 OR c0 satisfies the raw three-one pattern; it is not a lower bound of two.
        weak = scan(2, 7)
        self.assertEqual(weak["structure"]["forced_input_gate_floor"], 1)
        self.assertIsNone(weak["structure"]["pattern_11_10"])
        self.assertFalse(weak["induced"]["cores"])
        strong = scan(3, 267)
        structure = strong["structure"]
        self.assertEqual(structure["forced_input_gate_floor"], 5)
        self.assertEqual(structure["suggested_gate_floor"], 6)
        self.assertEqual(structure["pattern_11_10"]["zeros"], [[1, 1], [0, 2], [2, 0]])
        core = strong["induced"]["cores"][0]
        self.assertGreater(len(core["rows"]) + len(core["columns"]), core["retained_nonempty_total"])
        self.assertEqual(core["gate_saving"], 4)
        self.assertIsNone(core["reduced_gate_cap"])


if __name__ == "__main__":
    unittest.main()
