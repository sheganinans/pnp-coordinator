#!/usr/bin/env python3
"""Generate an unchecked Lean witness for an exact positive side-six statement."""

import argparse
from collections import Counter
from itertools import combinations
from pathlib import Path
import re
import sys


SIDE = 6
INPUTS = 2 * SIDE
MAX_STATEMENT = 4096
MODULE = re.compile(r'PEqualNP\.Outside\.L_meta_[1-9][0-9]{0,12}')
STATEMENT = re.compile(
    r'∃ C : PEqualNP\.CircuitLowerBounds\.Circuit, '
    r'PEqualNP\.MetaComplexity\.Monotone2 C ∧ '
    r'PEqualNP\.MetaComplexity\.NestedCover\.ReadsBack 12 C ∧ '
    r'C\.size ≤ ([0-9]{1,10}) ∧ '
    r'PEqualNP\.Represents\.Represents \(fun \(i : Fin 6\) \(j : Fin 6\) '
    r'=> Nat\.testBit ([0-9]{1,11}) \(6 \* i\.val \+ j\.val\)\) C'
)


def signature(statement):
    text = ' '.join(statement.split())
    if text.startswith('(') and text.endswith(')'):
        text = text[1:-1].strip()
    match = STATEMENT.fullmatch(text)
    if not match:
        raise ValueError('unsupported proof statement')
    cap, mask = map(int, match.groups())
    if mask >= 1 << (SIDE * SIDE):
        raise ValueError('table mask outside 36 bits')
    return cap, mask


def synthesize(mask):
    gates = []

    def gate(op, *operands):
        wire = INPUTS + len(gates)
        gates.append((op, operands))
        return wire

    def fold_or(wires):
        first, *rest = sorted(wires)
        for operand in rest:
            first = gate('or', first, operand)
        return first

    rows = [{SIDE + j for j in range(SIDE) if mask >> (SIDE * i + j) & 1}
            for i in range(SIDE)]
    full = {i for i, row in enumerate(rows) if len(row) == SIDE}
    while True:
        frequency = Counter(pair for i, row in enumerate(rows) if i not in full
                            for pair in combinations(sorted(row), 2))
        if not frequency:
            break
        pair = min(frequency, key=lambda p: (-frequency[p], p))
        if frequency[pair] < 2:
            break
        wire = gate('or', *pair)
        for i, row in enumerate(rows):
            if i not in full and all(w in row for w in pair):
                row.difference_update(pair)
                row.add(wire)

    terms = [i if i in full else gate('and', i, fold_or(row))
             for i, row in enumerate(rows) if row]
    out = fold_or(terms) if terms else gate('or')
    return gates, out


def validate(gates, output, cap, mask):
    if len(gates) > cap:
        raise ValueError('construction exceeds posted cap; no lower bound established')
    if not (0 <= output < INPUTS + len(gates)):
        raise ValueError('output wire outside circuit')
    for wire, (op, operands) in enumerate(gates, INPUTS):
        if op not in ('and', 'or') or len(operands) > 2 or any(not 0 <= w < wire for w in operands):
            raise ValueError('invalid witness gate')
    for i in range(SIDE):
        for j in range(SIDE):
            values = [k in (i, SIDE + j) for k in range(INPUTS)]
            for op, operands in gates:
                combine = all if op == 'and' else any
                values.append(combine(values[w] for w in operands))
            if values[output] != bool(mask >> (SIDE * i + j) & 1):
                raise ValueError('witness replay differs from the exact table')


def render(module, statement):
    if not MODULE.fullmatch(module):
        raise ValueError('unsupported proof module')
    cap, mask = signature(statement)
    gates, output = synthesize(mask)
    validate(gates, output, cap, mask)
    # Do not echo unverified whitespace, comments, or tokens into proof source.
    term = ' '.join(statement.split())
    lines = ',\n    '.join(f'⟨.{op}, [{", ".join(map(str, args))}]⟩' for op, args in gates)
    return f'''import Mathlib
import PEqualNP.Defs

namespace {module}

def generated : PEqualNP.CircuitLowerBounds.Circuit :=
  ⟨[{lines}], {output}⟩

end {module}

theorem {module} : {term} := by
  refine ⟨{module}.generated, ?_, by decide, by decide, by decide⟩
  simp [PEqualNP.MetaComplexity.Monotone2, {module}.generated]
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('module')
    parser.add_argument('statement', type=Path, help='exact posted Lean term, with no declaration or proof')
    args = parser.parse_args()
    try:
        with args.statement.open('rb') as stream:
            data = stream.read(MAX_STATEMENT + 1)
        if len(data) > MAX_STATEMENT:
            raise ValueError('statement too large')
        output = render(args.module, data.decode('utf-8'))
    except (OSError, ValueError) as exc:
        parser.exit(1, f'side-six-witness: {exc}\n')
    sys.stdout.write(output)


if __name__ == '__main__':
    main()
