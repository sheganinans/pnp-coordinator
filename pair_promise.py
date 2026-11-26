"""Find a circuit witness for a small symmetric singleton/pair promise."""

import argparse
from itertools import combinations_with_replacement
import json
import re

EXAMPLE = 'lean/PEqualNP/Outside/L_meta_24157.lean'
ANCHORS = {
    'lean/PEqualNP/Defs/CircuitLowerBounds.lean': '28def87577cee2426f3336fbb578d87ab386ad61',
    'lean/PEqualNP/Defs/MetaComplexity.lean': 'ba015c00b8696d21db411449e61f21f083b84789',
    EXAMPLE: '76a8ccce8877e09df860036ecece0088fcdacd41',
}
_STATEMENT = re.compile(
    r'∃ C : PEqualNP\.CircuitLowerBounds\.Circuit, PEqualNP\.MetaComplexity\.FanInTwo C'
    r' ∧ C\.size ≤ (?P<limit>[0-9]{1,2}) ∧ ∀ i j : Fin (?P<n>[1-6]),'
    r' C\.eval \(List\.ofFn fun k : Fin (?P=n) => decide \(k = i ∨ k = j\)\)'
    r' = \((?P<mask>[0-9]{1,11}) : ℕ\)\.testBit \((?P=n) \* min i\.val j\.val \+ max i\.val j\.val\)'
)
# A fixed iteration cap is reproducible and bounds unsuccessful six-input runs.
_PAIR_LIMIT = 8_000_000
_SIGNATURE_LIMIT = 120_000
_SHARED_CONFLICT_LIMIT = 30_000


def _supported(n, mask, limit):
    return 1 <= n <= 6 and 0 <= mask < (1 << (n * n)) and 0 <= limit <= 16


def match_statement(statement):
    match = _STATEMENT.fullmatch(' '.join(statement.split()))
    if match:
        values = tuple(int(match[k]) for k in ('n', 'mask', 'limit'))
        if _supported(*values):
            return values
    return None


def _replay(n, mask, limit, gates, output):
    if len(gates) > limit or not 0 <= output < n + len(gates):
        return False
    for wire, (op, args) in enumerate(gates, n):
        if op not in ('and', 'or', 'not') or len(args) not in ((1,) if op == 'not' else (0, 2)):
            return False
        if any(not 0 <= wire_in < wire for wire_in in args):
            return False
    for i in range(n):
        for j in range(n):
            wires = [k == i or k == j for k in range(n)]
            for op, args in gates:
                if op == 'not':
                    value = not wires[args[0]]
                elif op == 'and':
                    value = all(wires[k] for k in args)
                else:
                    value = any(wires[k] for k in args)
                wires.append(value)
            bit = n * min(i, j) + max(i, j)
            if wires[output] != bool((mask >> bit) & 1):
                return False
    return True


def _witness(n, mask, limit, inputs, recipes, target, formula_cost):
    gates = []
    wires = {signature: k for k, signature in enumerate(inputs)}

    def emit(signature):
        if signature not in wires:
            op, args = recipes[signature]
            gate = op, tuple(emit(child) for child in args)
            wires[signature] = n + len(gates)
            gates.append(gate)
        return wires[signature]

    output = emit(target)
    return _checked_witness(n, mask, limit, gates, output, formula_cost=formula_cost)


def _checked_witness(n, mask, limit, gates, output, **search):
    if not _replay(n, mask, limit, gates, output):
        raise RuntimeError('generated circuit failed independent replay')
    lean_gates = ', '.join(f'⟨.{op}, [{", ".join(map(str, args))}]⟩' for op, args in gates)
    return {'status': 'witness', 'gates': gates, 'output': output, 'size': len(gates),
            'ordered_rows_checked': n * n, 'lean_circuit': f'⟨[{lean_gates}], {output}⟩', **search}


def synthesize(n, mask, limit):
    if not _supported(n, mask, limit):
        raise ValueError('expected 1–6 inputs, a square-mask numeral, and a gate bound of 0–16')
    rows = list(combinations_with_replacement(range(n), 2))
    full = (1 << len(rows)) - 1
    inputs = [sum((k == i or k == j) << r for r, (i, j) in enumerate(rows)) for k in range(n)]
    target = sum(((mask >> (n * i + j)) & 1) << r for r, (i, j) in enumerate(rows))
    buckets = [inputs]
    recipes = dict.fromkeys(inputs)
    pairs = 0
    completed = 0

    def stop(reason):
        return {'status': 'no_witness', 'reason': reason, 'formula_cost_completed': completed,
                'signature_count': len(recipes), 'operand_pairs': pairs}

    if target in recipes:
        return _witness(n, mask, limit, inputs, recipes, target, 0)
    for cost in range(1, limit + 1):
        new = []

        def add(sig, op, *args):
            if sig not in recipes:
                recipes[sig] = op, args
                new.append(sig)
            return sig == target

        # Nullary AND and OR are true and false under the pinned evaluator.
        found = cost == 1 and (add(full, 'and') or add(0, 'or'))
        if not found:
            for a in buckets[-1]:
                if add(full ^ a, 'not', a):
                    found = True
                    break
                if len(recipes) >= _SIGNATURE_LIMIT:
                    return stop('signature_limit')
        if not found:
            for lo in range((cost - 1) // 2 + 1):
                hi = cost - 1 - lo
                right = buckets[hi]
                for ai, a in enumerate(buckets[lo]):
                    for bi in range(ai if lo == hi else 0, len(right)):
                        if pairs == _PAIR_LIMIT:
                            return stop('pair_limit')
                        pairs += 1
                        b = right[bi]
                        if add(a & b, 'and', a, b) or add(a | b, 'or', a, b):
                            found = True
                            break
                        if len(recipes) >= _SIGNATURE_LIMIT:
                            return stop('signature_limit')
                    if found:
                        break
                if found:
                    break
        if found:
            return _witness(n, mask, limit, inputs, recipes, target, cost)
        completed = cost
        buckets.append(new)
    return stop('formula_bound')


def _shared_dag(n, mask, limit):
    """Bounded witness search only; search failure is not a proof of exclusion."""
    if not limit or not _supported(n, mask, limit):
        return synthesize(n, mask, limit)

    from pysat.card import CardEnc
    from pysat.formula import IDPool
    from pysat.solvers import Cadical195

    rows = tuple(combinations_with_replacement(range(n), 2))
    pool = IDPool()
    clauses = []
    output = n + limit - 1

    def v(*key):
        return pool.id(key)

    def one(ids):
        clauses.extend(CardEnc.equals(ids, bound=1, vpool=pool).clauses)

    for r, pair in enumerate(rows):
        for k in range(n):
            clauses.append((v('w', k, r) * (1 if k in pair else -1),))
    for k in range(n, output + 1):
        ops = [v('op', k, o) for o in range(3)]
        one(ops)
        for arm in range(2):
            one([v('s', k, arm, j) for j in range(k)])
            for j in range(k):
                sel = v('s', k, arm, j)
                for r in range(len(rows)):
                    a, b = v('a', k, arm, r), v('w', j, r)
                    clauses.extend(((-sel, -a, b), (-sel, a, -b)))
        for j in range(k):
            # NOT ties both selectors together; binary operands are unordered.
            clauses.append((-ops[2], -v('s', k, 0, j), v('s', k, 1, j)))
            clauses.extend((-v('s', k, 0, j), -v('s', k, 1, i)) for i in range(j))
        for r in range(len(rows)):
            a, b, z = v('a', k, 0, r), v('a', k, 1, r), v('w', k, r)
            for op, rules in zip(ops, (((-z, a), (-z, b), (z, -a, -b)),
                                       ((z, -a), (z, -b), (-z, a, b)),
                                       ((z, a), (-z, -a)))):
                clauses.extend((-op, *rule) for rule in rules)
    # Require each gate to feed the output cone. Equal operands permit padding.
    for k in range(n, output):
        clauses.append(tuple(v('s', j, a, k) for j in range(k + 1, output + 1) for a in range(2)))
    for r, (i, j) in enumerate(rows):
        clauses.append((v('w', output, r) * (1 if mask >> (n * i + j) & 1 else -1),))

    with Cadical195(bootstrap_with=clauses) as solver:
        solver.conf_budget(_SHARED_CONFLICT_LIMIT)
        found = solver.solve_limited()
        conflicts = solver.accum_stats()['conflicts']
        if not found:
            return {'status': 'no_witness', 'reason': 'conflict_limit' if found is None else 'encoding_unsat',
                    'conflicts': conflicts}
        model = set(solver.get_model())

    gates = []
    for k in range(n, output + 1):
        op = next(o for o in range(3) if v('op', k, o) in model)
        args = tuple(next(j for j in range(k) if v('s', k, a, j) in model) for a in range(1 if op == 2 else 2))
        gates.append((('and', 'or', 'not')[op], args))
    return _checked_witness(n, mask, limit, gates, output, conflicts=conflicts)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog='A miss does not exclude shared circuits.')
    parser.add_argument('inputs', type=int)
    parser.add_argument('mask', type=int, help='decimal numeral from the posted statement')
    parser.add_argument('gate_bound', type=int)
    parser.add_argument('--shared-dag', action='store_true', help='try bounded shared-DAG synthesis with PySAT')
    args = parser.parse_args()
    try:
        search = _shared_dag if args.shared_dag else synthesize
        result = search(args.inputs, args.mask, args.gate_bound)
    except ValueError as exc:
        parser.error(str(exc))
    except ImportError:
        parser.error('--shared-dag requires PySAT; use the shared SAT Python from the brief')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
