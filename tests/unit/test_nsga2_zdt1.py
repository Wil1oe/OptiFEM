"""NSGA-II on ZDT1 (SPECIFICATION 11.1) and the T-253 sort fix.

SPECIFICATION 11.1 asks for "NSGA-II on ZDT1 -> known Pareto front". The
analytic test that pinned it was removed with the retired phase files (T-206),
so nothing checked it any more. This module restores the original criterion
unchanged: 30 variables, pop 96, gens 150, seeds 1/2/3, IGD <= 0.01 against
the analytic front and hypervolume error <= 1 % (T-078 tolerances).

The ZDT1 stall (T-084/T-107/T-108) was the pairwise constrained-domination
loop in core.optimize._fast_sort: one Python call with two numpy reductions per
pair, 13.7 M calls and 98 % of a 28 s seed. T-253 builds the domination matrix
with whole-array numpy instead; the reference implementation below is the old
loop, kept here to prove the fronts (and so every seeded result) are
identical, and each seed must now finish well inside the old 150 s guard.
"""

import sys
import time
import unittest
from pathlib import Path

try:
    import numpy as np
except ImportError as exc:  # environment dependent
    raise unittest.SkipTest("NSGA-II tests need numpy: %s" % exc)

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "Mod") not in sys.path:
    sys.path.insert(0, str(ROOT / "Mod"))

from OptiFEM.core import optimize  # noqa: E402

IGD_TOL = 0.01          # SPECIFICATION 11 / T-078, unchanged
HV_TOL = 0.01           # relative hypervolume error, unchanged
PER_SEED_BUDGET_S = 150  # the T-107 guard; a seed now takes ~1 s


def zdt1(X):
    f1 = X[:, 0]
    g = 1.0 + 9.0 * np.mean(X[:, 1:], axis=1)
    return np.column_stack([f1, g * (1.0 - np.sqrt(f1 / g))])


def reference_front(n=500):
    f1 = np.linspace(0.0, 1.0, n)
    return np.column_stack([f1, 1.0 - np.sqrt(f1)])


def igd(front, reference):
    distances = np.sqrt(((reference[:, None, :] - front[None, :, :]) ** 2).sum(axis=2))
    return float(distances.min(axis=1).mean())


def hv2d(front, ref=(1.1, 1.1)):
    points = sorted((float(a), float(b)) for a, b in front if a < ref[0] and b < ref[1])
    area = 0.0
    for index, (a, b) in enumerate(points):
        nxt = points[index + 1][0] if index + 1 < len(points) else ref[0]
        area += (nxt - a) * (ref[1] - b)
    return area


def non_dominated(front):
    for i in range(len(front)):
        for j in range(len(front)):
            if i != j and np.all(front[j] <= front[i]) and np.any(front[j] < front[i]):
                return False
    return True


def pairwise_fast_sort(F, G, feasible):
    """The pre-T-253 _fast_sort, verbatim in behaviour (reference only)."""
    n = len(F)
    viol = optimize._violation(G) if G is not None and len(G) else np.zeros(n)

    def dominates(i, j):
        if feasible[i] and not feasible[j]:
            return True
        if feasible[j] and not feasible[i]:
            return False
        if not feasible[i] and not feasible[j]:
            return viol[i] < viol[j]
        return bool(np.all(F[i] <= F[j]) and np.any(F[i] < F[j]))

    dominated_by = [set() for _ in range(n)]
    count = [0] * n
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            if dominates(i, j):
                dominated_by[i].add(j)
            elif dominates(j, i):
                count[i] += 1
    fronts = []
    current = [i for i in range(n) if count[i] == 0]
    while current:
        fronts.append(current)
        nxt = []
        for i in current:
            for j in dominated_by[i]:
                count[j] -= 1
                if count[j] == 0:
                    nxt.append(j)
        current = nxt
    return fronts


class TestZDT1Convergence(unittest.TestCase):
    def test_zdt1_convergence_three_seeds(self):
        reference = reference_front()
        reference_hv = hv2d(reference)
        for seed in (1, 2, 3):
            start = time.perf_counter()
            pareto = optimize.nsga2(zdt1, None, [(0.0, 1.0)] * 30, pop=96, gens=150,
                                    seed=seed)
            wall = time.perf_counter() - start
            X, F = np.asarray(pareto.X), np.asarray(pareto.F)
            self.assertTrue(np.all(X >= 0.0) and np.all(X <= 1.0))
            self.assertTrue(np.all(pareto.feasible))
            self.assertTrue(non_dominated(F))
            value = igd(F, reference)
            hv_error = abs(hv2d(F) - reference_hv) / reference_hv
            self.assertLessEqual(value, IGD_TOL, (seed, value))
            self.assertLessEqual(hv_error, HV_TOL, (seed, hv_error))
            self.assertLess(wall, PER_SEED_BUDGET_S,
                            "zdt1 seed %d took %.1f s (stall)" % (seed, wall))

    def test_seed_one_front_is_pinned(self):
        # T-078/T-253 measured value for seed 1; the sort rewrite must not move it.
        pareto = optimize.nsga2(zdt1, None, [(0.0, 1.0)] * 30, pop=96, gens=150, seed=1)
        self.assertAlmostEqual(igd(np.asarray(pareto.F), reference_front()),
                               0.004820261642752279, places=12)


class TestSortMatchesPairwiseReference(unittest.TestCase):
    def _check(self, F, G, feasible):
        self.assertEqual(optimize._fast_sort(F, G, feasible),
                         pairwise_fast_sort(F, G, feasible))

    def test_random_constrained_populations(self):
        rng = np.random.default_rng(253)
        for trial in range(60):
            n = int(rng.integers(1, 80))
            m = int(rng.integers(1, 4))
            F = rng.random((n, m))
            if trial % 3 == 0:
                F = np.round(F * 4) / 4          # ties and duplicates
            G = rng.normal(size=(n, 2)) if trial % 2 else np.zeros((n, 0))
            feasible = np.all(G <= 0.0, axis=1) if G.size else np.ones(n, dtype=bool)
            self._check(F, G, feasible)

    def test_all_infeasible_ranked_by_violation(self):
        F = np.array([[0.0], [1.0], [2.0], [3.0]])
        G = np.array([[3.0], [1.0], [1.0], [2.0]])
        feasible = np.zeros(4, dtype=bool)
        self._check(F, G, feasible)
        self.assertEqual(optimize._fast_sort(F, G, feasible), [[1, 2], [3], [0]])

    def test_empty_population(self):
        self.assertEqual(optimize._fast_sort(np.zeros((0, 2)), None, np.zeros(0, bool)), [])


class TestConstraintsAndVariableTypes(unittest.TestCase):
    def test_feasible_points_are_preferred(self):
        def objective(X):
            return (X ** 2).sum(axis=1, keepdims=True)

        def constraint(X):
            return (X[:, 0] + X[:, 1] - 1.0).reshape(-1, 1)

        pareto = optimize.nsga2(objective, constraint, [(-2.0, 2.0), (-2.0, 2.0)],
                                pop=40, gens=60, seed=1)
        self.assertTrue(np.all(pareto.feasible))
        self.assertGreaterEqual(float(pareto.F.min()), 0.0)

    def test_infeasible_front_ranked_by_violation(self):
        def objective(X):
            return (X ** 2).sum(axis=1, keepdims=True)

        def constraint(X):
            return (X ** 2).sum(axis=1, keepdims=True) + 1.0

        pareto = optimize.nsga2(objective, constraint, [(-2.0, 2.0), (-2.0, 2.0)],
                                pop=40, gens=60, seed=1)
        self.assertFalse(np.any(pareto.feasible))
        self.assertGreater(float(pareto.violation.min()), 0.0)

    def test_integer_and_categorical_bounds(self):
        def objective(X):
            return np.column_stack([X[:, 0], X[:, 1]])

        bounds = [{"type": "integer", "min": 0, "max": 5},
                  {"type": "categorical", "values": ["a", "b", "c"]}]
        pareto = optimize.nsga2(objective, None, bounds, pop=20, gens=10, seed=0)
        integers = np.unique(pareto.X[:, 0])
        categories = np.unique(pareto.X[:, 1])
        self.assertTrue(np.all(integers == np.rint(integers)))
        self.assertTrue(np.all((integers >= 0) & (integers <= 5)))
        self.assertTrue(np.all((categories >= 0) & (categories <= 2)))


if __name__ == "__main__":
    unittest.main()
