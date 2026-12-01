#!/usr/bin/env python3
"""Offline first-move evidence for a strictly pinned monotone promise syntax."""

import argparse
import itertools
import json
import re
import sys

PINS = frozenset({
    "65b1aac6a268dd4260edc296818906e5a7374ded",
    "9bda5101a33b2efa1584a2f68053db2fb840c993",
})
MAX_BYTES = 4096
MAX_SIDE = 6
MAX_CAP = 64
TOP = 3
REP = "PEqualNP.Represents.RepSizeAtMost"
INDUCED = [f"PEqualNP.Outside.L_meta_{n}.RepInduced.induced" for n in (64165, 68541)]
ORDINARY = ("Advisory finite-table evidence only. A Lean candidate, including any "
            "restriction or lower-bound argument, still needs the ordinary trusted checker.")
IMPORT_ROUTE = ("No direct-import route established: the pinned guard requires an explicit "
                "per-gap import permit. Landed modules below are precedents, not permissions.")

# Whole proposition only. Tokenize punctuation separately, keeping identifiers/field
# notation intact. Do not erase whitespace wholesale (that would join split tokens).
TOKEN = re.compile(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*|\.testBit\b|[0-9]+|=>|[ \t\r\n]+|.", re.DOTALL)
NAT = r"(0|[1-9][0-9]{0,19})"
NAME = r"([a-z][a-z0-9_]*)"
BODY = rf"{re.escape(REP)} \( fun (.*?) => (.*?) \( {NAT} \* {NAME}\.val \+ {NAME}\.val \) \) {NAT}"
SEPARATE = re.compile(rf"\( {NAME} : Fin {NAT} \) \( {NAME} : Fin {NAT} \)")
SHARED = re.compile(rf"{NAME} {NAME} : Fin {NAT}")
LITERAL = re.compile(rf"\( {NAT} : (?:ℕ|Nat) \) \.testBit")
PREFIX = re.compile(rf"Nat\.testBit {NAT}")


def unwrap(tokens):
    # Strip only parentheses enclosing the whole term, not a prefix.
    while len(tokens) >= 2 and tokens[0] == "(" and tokens[-1] == ")":
        depth, i = 0, 0
        for i, token in enumerate(tokens):
            depth += (token == "(") - (token == ")")
            if depth == 0:
                break
        if i != len(tokens) - 1:
            break
        tokens = tokens[1:-1]
    return tokens


def recover(statement):
    tokens = [m.group() for m in TOKEN.finditer(statement) if m.group()[0] not in " \t\r\n"]
    tokens = unwrap(tokens)
    if not tokens or tokens[0] != "¬":
        raise ValueError("expected a whole negative RepSizeAtMost proposition")
    match = re.fullmatch(BODY, " ".join(unwrap(tokens[1:])))
    if not match:
        raise ValueError("unsupported RepSizeAtMost or table syntax")
    binders, expr, stride, row_name, col_name, cap = match.groups()
    if (separate := SEPARATE.fullmatch(binders)) is not None:
        i, n, j, m = separate.groups()
    elif (shared := SHARED.fullmatch(binders)) is not None:
        i, j, n = shared.groups()
        m = n
    else:
        raise ValueError("expected explicit Fin binders")
    # This small language deliberately excludes keywords and arbitrary Lean names.
    if i not in ("i", "u", "a") or j not in ("j", "v", "b") or (i, j) != (row_name, col_name):
        raise ValueError("expected the row and column binders in row-major order")
    bit = LITERAL.fullmatch(expr) or PREFIX.fullmatch(expr)
    if bit is None:
        raise ValueError("expected a literal Nat.testBit table")
    n, m, cap, mask = int(n), int(m), int(cap), int(bit[1])
    if not (1 <= n <= MAX_SIDE and 1 <= m <= MAX_SIDE and cap <= MAX_CAP):
        raise ValueError("dimensions or gate cap outside scan envelope")
    if int(stride) != m or mask.bit_length() > n * m:
        raise ValueError("wrong row stride or out-of-table mask bits")
    return n, m, cap, mask


def witnesses(grid):
    n, m = len(grid), len(grid[0])
    rows, cols = {}, {}
    for r, c in itertools.product(range(n), range(m)):
        if not grid[r][c]:
            continue
        if r not in rows:
            zero_r = next((i for i in range(n) if not grid[i][c]), None)
            if zero_r is not None:
                rows[r] = [[r, c], [zero_r, c]]
        if c not in cols:
            zero_c = next((j for j in range(m) if not grid[r][j]), None)
            if zero_c is not None:
                cols[c] = [[r, c], [r, zero_c]]
    # 11/10 alone is not enough (e.g. r0 OR c0). The 0 at (s,d) rules
    # out singletons s,d; explicitly rule out singletons r,c as well.
    pattern = None
    for r, s, c, d in itertools.product(range(n), range(n), range(m), range(m)):
        if not (grid[r][c] and grid[r][d] and grid[s][c] and not grid[s][d]):
            continue
        zero_c = next((j for j in range(m) if not grid[r][j]), None)
        zero_r = next((i for i in range(n) if not grid[i][c]), None)
        if zero_c is not None and zero_r is not None:
            pattern = {"rows": [r, s], "columns": [c, d], "ones": [[r, c], [r, d], [s, c]],
                       "zeros": [[s, d], [r, zero_c], [zero_r, c]]}
            break
    total = len(rows) + len(cols)
    return {"forced_rows": dict(sorted(rows.items())), "forced_columns": dict(sorted(cols.items())),
            "forced_row_count": len(rows), "forced_column_count": len(cols),
            "pattern_11_10": pattern, "forced_input_gate_floor": max(0, total - 1),
            "suggested_gate_floor": total if pattern else max(0, total - 1)}


def subsets(n):
    return [s for k in range(1, n + 1) for s in itertools.combinations(range(n), k)]


def induced(grid, cap, forced_total):
    n, m = len(grid), len(grid[0])
    ranked = {}
    eligible = positive = 0
    for rows, cols in itertools.product(subsets(n), subsets(m)):
        row_zero = [next((c for c in cols if not grid[r][c]), None) for r in rows]
        col_zero = [next((r for r in rows if not grid[r][c]), None) for c in cols]
        if None in row_zero or None in col_zero:
            continue
        ones = [(r, c) for r, c in itertools.product(rows, cols) if grid[r][c]]
        if not ones:
            continue
        eligible += 1
        nonempty_rows = sorted({r for r, _ in ones})
        nonempty_cols = sorted({c for _, c in ones})
        retained = len(nonempty_rows) + len(nonempty_cols)
        saving = forced_total - retained
        if saving <= 0:
            continue
        positive += 1
        # Keep the original dimensions and index order in the induced conclusion.
        table_mask = sum(1 << (m * r + c) for r, c in ones)
        reduced_cap = cap - saving
        record = {"rows": rows, "columns": cols,
                  "row_zero_witnesses": list(zip(rows, row_zero)),
                  "column_zero_witnesses": list(zip(col_zero, cols)),
                  "one_witness": ones[0], "masked_table": table_mask,
                  "retained_nonempty_rows": nonempty_rows, "retained_nonempty_columns": nonempty_cols,
                  "original_forced_total": forced_total, "retained_nonempty_total": retained,
                  "inequality_right_side": cap + retained, "gate_saving": saving,
                  # Negative difference is an arithmetic obligation, not a Nat gate cap.
                  "reduced_gate_cap": reduced_cap if reduced_cap >= 0 else None,
                  "signed_cap_difference": reduced_cap}
        rank = (reduced_cap, retained, len(ones), len(rows) + len(cols), rows, cols)
        previous = ranked.get(table_mask)
        if previous is None or rank < previous[0]:
            ranked[table_mask] = (rank, record)
    best = sorted(ranked.values(), key=lambda item: item[0])[:TOP]
    return {"eligible_count": eligible, "positive_saving_count": positive,
            "ranking": "distinct masked tables; ascending signed cap difference, retained lines, one count, selected lines, indices",
            "inequality": "s' + original_forced_total <= original_cap + retained_nonempty_total",
            "lean_lemmas": INDUCED, "cores": [record for _, record in best]}


def advisory(pin, raw):
    result = {"pin": pin, "ordinary_route": ORDINARY, "advisory_only": True}
    result["direct_import_route"] = IMPORT_ROUTE
    if pin not in PINS:
        return {**result, "status": "declined", "reason": "unknown upstream pin"}
    if len(raw) > MAX_BYTES:
        return {**result, "status": "declined", "reason": "statement exceeds byte limit"}
    try:
        n, m, cap, mask = recover(raw.decode("utf-8"))
    except ValueError as exc:
        return {**result, "status": "declined", "reason": str(exc)}
    grid = [[(mask >> (r * m + c)) & 1 for c in range(m)] for r in range(n)]
    evidence = witnesses(grid)
    total = evidence["forced_row_count"] + evidence["forced_column_count"]
    return {**result, "status": "analyzed", "dimensions": [n, m], "gate_cap": cap,
            "row_major_mask": mask, "table": grid, "structure": evidence,
            "forced_count_lemma": "PEqualNP.Outside.L_meta_20626.reads_le",
            "pattern_argument": ("All four singleton inputs are false by monotonicity. At the "
                                 "forced-input gate floor, connectivity would require a read-once tree; "
                                 "its true pairs with false singletons form disjoint bicliques, excluding 11/10. "
                                 "This argument is a proof suggestion, not a checked certificate."),
            "induced": induced(grid, cap, total)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pin", required=True, help="full upstream source revision")
    parser.add_argument("statement", nargs="?", help="proposition file (default: stdin)")
    args = parser.parse_args()
    if args.statement is None:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
    else:
        with open(args.statement, "rb") as source:
            raw = source.read(MAX_BYTES + 1)
    print(json.dumps(advisory(args.pin, raw), sort_keys=True))


if __name__ == "__main__":
    main()
