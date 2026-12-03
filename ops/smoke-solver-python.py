"""Operator qualification: exercise search-library entrypoints, never the live checker."""
import os
from importlib.metadata import version
import subprocess
import sys

# Test HiGHS in a clean process before another extension can preload libz.
subprocess.run([sys.executable, '-I', '-B', '-c',
                "import highspy; h=highspy.Highs(); h.setOptionValue('output_flag',False); "
                "h.setOptionValue('threads',1); v=h.addVariable(lb=2,ub=5,obj=1); "
                "assert h.run()==highspy.HighsStatus.kOk and h.val(v)==2"],
               check=True, timeout=20)

import cvc5
import flint
import highspy
import mpmath
import networkx as nx
import numpy as np
import pycosat
import six
import sympy as sp
import z3
from ortools.sat.python import cp_model
from pysat.card import CardEnc
from pysat.solvers import Solver
from scipy.optimize import linprog

assert all(os.environ.get(key) == '1' for key in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'))
clauses = CardEnc.atmost(lits=[1, 2], bound=1).clauses
for name in ('cadical195', 'glucose4'):
    with Solver(name=name, bootstrap_with=clauses) as sat:
        assert sat.solve(assumptions=[1, -2]) and not sat.solve(assumptions=[1, 2])
assert pycosat.solve([[1], [-1]]) == 'UNSAT'

x, y = sp.symbols('x y')
assert list(sp.groebner([x-y, y-2], x, y)) == [x-2, y-2]
assert flint.fmpz_poly([-1, 0, 1]).gcd(flint.fmpz_poly([-1, 1])) == flint.fmpz_poly([-1, 1])
assert mpmath.mp.sqrt(4) == 2 and six.text_type(7) == '7'
assert nx.is_isomorphic(nx.path_graph(4), nx.relabel_nodes(nx.path_graph(4), lambda n: str(n)))
assert np.allclose(np.linalg.solve([[2.0, 1.0], [1.0, 2.0]], [3.0, 3.0]), [1.0, 1.0])
linear = linprog([1], bounds=[(3, 5)], method='highs')
assert linear.success and linear.fun == 3.0
mip = highspy.Highs()
mip.setOptionValue('output_flag', False)
mip.setOptionValue('threads', 1)
var = mip.addVariable(lb=2, ub=5, obj=1, type=highspy.HighsVarType.kInteger)
assert mip.run() == highspy.HighsStatus.kOk and mip.val(var) == 2

zs = z3.Solver()
z = z3.Int('z')
zs.add(2*z == 3)
assert zs.check() == z3.unsat
cs = cvc5.Solver()
cs.setLogic('QF_LIA')
z = cs.mkConst(cs.getIntegerSort(), 'z')
cs.assertFormula(cs.mkTerm(cvc5.Kind.EQUAL, cs.mkTerm(cvc5.Kind.MULT, cs.mkInteger(2), z), cs.mkInteger(3)))
assert cs.checkSat().isUnsat()
model = cp_model.CpModel()
x = model.new_int_var(0, 4, 'x')
model.add(x + 1 == 3)
cp = cp_model.CpSolver()
cp.parameters.num_workers = 1
assert cp.solve(model) == cp_model.OPTIMAL and cp.value(x) == 2

for package in ('python-sat', 'six', 'sympy', 'mpmath', 'python-flint', 'networkx', 'numpy', 'scipy',
                'highspy', 'pycosat', 'z3-solver', 'cvc5', 'ortools'):
    print(f'{package}=={version(package)}')
