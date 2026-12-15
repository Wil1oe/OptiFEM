"""NSGA-II multi-objective optimization.

Canonical Deb-style implementation: bounded SBX (eta 15, probability 0.9),
polynomial mutation (eta 20), binary tournament, fast non-dominated sorting
with crowding distance, feasibility-first constrained domination, integer and
categorical variables, and a seeded RNG.
"""

from dataclasses import dataclass

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None

__all__ = ["Pareto", "nsga2"]


@dataclass
class Pareto:
    X: "np.ndarray"
    F: "np.ndarray"
    G: "np.ndarray"
    feasible: "np.ndarray"

    @property
    def violation(self):
        if self.G is None or len(self.G) == 0:
            return np.zeros(len(self.F))
        return np.sum(np.maximum(self.G, 0.0), axis=1)

    @property
    def objectives(self):
        return self.F


def _require():
    if np is None:
        raise RuntimeError("numpy is required for nsga2")


def _parse_bounds(bounds):
    specs = []
    for entry in bounds:
        if isinstance(entry, dict):
            kind = str(entry.get("type", "continuous")).lower()
            if kind == "categorical":
                values = list(entry.get("values") or [])
                if not values:
                    raise ValueError("categorical bounds need values")
                specs.append({"kind": "categorical", "lo": 0.0,
                              "hi": float(len(values) - 1), "values": values})
            else:
                lo = float(entry.get("min", entry.get("lo")))
                hi = float(entry.get("max", entry.get("hi")))
                specs.append({"kind": kind, "lo": lo, "hi": hi, "values": None})
        else:
            lo, hi = entry
            specs.append({"kind": "continuous", "lo": float(lo), "hi": float(hi),
                          "values": None})
        if not specs[-1]["lo"] < specs[-1]["hi"]:
            raise ValueError("each bound must satisfy min < max")
    if not specs:
        raise ValueError("bounds must not be empty")
    return specs


def _decode(genes, specs):
    out = np.empty_like(genes, dtype=float)
    for j, spec in enumerate(specs):
        column = genes[:, j]
        if spec["kind"] in ("integer", "categorical"):
            column = np.rint(column)
        out[:, j] = np.clip(column, spec["lo"], spec["hi"])
    return out


def _violation(G):
    if G is None or len(G) == 0:
        return np.zeros(len(G) if G is not None else 0)
    return np.sum(np.maximum(G, 0.0), axis=1)


def _domination_matrix(F, viol, feasible):
    """D[i, j] is True when row i constrained-dominates row j.

    Same rule as Deb's constrained domination: a feasible row dominates an
    infeasible one, two infeasible rows compare by total violation, and two
    feasible rows by Pareto dominance. Built with whole-array numpy operations
    (T-253): the former per-pair Python call with two numpy reductions per pair
    was 98 % of an NSGA-II run (13.7 M calls for one ZDT1 seed) and was the
    root cause of the ZDT1 test stall.
    """
    n = len(F)
    F = np.asarray(F, dtype=float).reshape(n, -1)
    feas = np.asarray(feasible, dtype=bool).reshape(-1)
    viol = np.asarray(viol, dtype=float).reshape(-1)
    le = np.all(F[:, None, :] <= F[None, :, :], axis=2)
    lt = np.any(F[:, None, :] < F[None, :, :], axis=2)
    both_feasible = feas[:, None] & feas[None, :]
    both_infeasible = ~feas[:, None] & ~feas[None, :]
    D = (feas[:, None] & ~feas[None, :]) \
        | (both_infeasible & (viol[:, None] < viol[None, :])) \
        | (both_feasible & le & lt)
    np.fill_diagonal(D, False)
    return D


def _fast_sort(F, G, feasible):
    n = len(F)
    if n == 0:
        return []
    viol = _violation(G) if G is not None and len(G) else np.zeros(n)
    D = _domination_matrix(F, viol, feasible)
    # Domination is asymmetric under every branch of the rule, so the former
    # "if i dominates j ... elif j dominates i" split is D[i, j] and D[j, i].
    # Sets are filled in ascending j exactly as before, so front order (and so
    # every seeded result) is unchanged.
    dominated_by = [set(np.flatnonzero(D[i]).tolist()) for i in range(n)]
    count = (D.T & ~D).sum(axis=1).astype(int).tolist()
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


def _crowding(F, front):
    distance = {i: 0.0 for i in front}
    if len(front) <= 2:
        return {i: float("inf") for i in front}
    for m in range(F.shape[1]):
        order = sorted(front, key=lambda i: F[i, m])
        distance[order[0]] = distance[order[-1]] = float("inf")
        span = F[order[-1], m] - F[order[0], m]
        if span <= 0:
            continue
        for k in range(1, len(order) - 1):
            distance[order[k]] += (F[order[k + 1], m] - F[order[k - 1], m]) / span
    return distance


def _sbx(p1, p2, specs, rng, pc=0.9, eta=15.0):
    c1, c2 = p1.copy(), p2.copy()
    if rng.random() > pc:
        return c1, c2
    for j, spec in enumerate(specs):
        if spec["kind"] == "categorical":
            if rng.random() <= 0.5:
                c1[j], c2[j] = p2[j], p1[j]
            continue
        if rng.random() > 0.5 or abs(p1[j] - p2[j]) < 1e-14:
            continue
        y1, y2 = min(p1[j], p2[j]), max(p1[j], p2[j])
        u = rng.random()
        beta = (2.0 * u) ** (1.0 / (eta + 1.0)) if u <= 0.5 else \
            (1.0 / (2.0 * (1.0 - u))) ** (1.0 / (eta + 1.0))
        c1[j] = np.clip(0.5 * ((1 + beta) * y1 + (1 - beta) * y2),
                        spec["lo"], spec["hi"])
        c2[j] = np.clip(0.5 * ((1 - beta) * y1 + (1 + beta) * y2),
                        spec["lo"], spec["hi"])
        if spec["kind"] == "integer":
            c1[j] = np.rint(c1[j])
            c2[j] = np.rint(c2[j])
    return c1, c2


def _mutate(genes, specs, rng, eta=20.0, pm=None):
    pm = (1.0 / len(specs)) if pm is None else float(pm)
    for j, spec in enumerate(specs):
        if rng.random() >= pm:
            continue
        if spec["kind"] == "categorical":
            genes[j] = float(rng.integers(0, len(spec["values"])))
            continue
        u = rng.random()
        delta = (2.0 * u) ** (1.0 / (eta + 1.0)) - 1.0 if u < 0.5 else \
            1.0 - (2.0 * (1.0 - u)) ** (1.0 / (eta + 1.0))
        genes[j] = np.clip(genes[j] + delta * (spec["hi"] - spec["lo"]),
                           spec["lo"], spec["hi"])
        if spec["kind"] == "integer":
            genes[j] = np.rint(genes[j])
    return genes


def nsga2(f, g, bounds, pop=96, gens=150, seed=0, pc=0.9, eta_c=15.0,
          eta_m=20.0, tournament=2, pm=None):
    """Run NSGA-II and return the final non-dominated front as a Pareto."""
    _require()
    if not callable(f):
        raise ValueError("f must be callable")
    if g is not None and not callable(g):
        raise ValueError("g must be callable or None")
    if not isinstance(pop, int) or pop < 2:
        raise ValueError("pop must be an integer >= 2")
    if not isinstance(gens, int) or gens < 1:
        raise ValueError("gens must be a positive integer")
    if not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    specs = _parse_bounds(bounds)
    d = len(specs)
    rng = np.random.default_rng(seed)
    genes = np.empty((pop, d), dtype=float)
    for j, spec in enumerate(specs):
        genes[:, j] = spec["lo"] + rng.random(pop) * (spec["hi"] - spec["lo"])

    def evaluate(rows):
        X = _decode(rows, specs)
        F = np.asarray(f(X), dtype=float)
        if F.ndim == 1:
            F = F.reshape(-1, 1)
        if len(F) != len(X):
            raise ValueError("f must return one objective row per point")
        if g is None:
            G = np.zeros((len(X), 0), dtype=float)
            feasible = np.ones(len(X), dtype=bool)
        else:
            G = np.asarray(g(X), dtype=float)
            if G.ndim == 1:
                G = G.reshape(-1, 1)
            if len(G) != len(X):
                raise ValueError("g must return one constraint row per point")
            feasible = np.all(G <= 0.0, axis=1)
        return X, F, G, feasible

    X, F, G, feasible = evaluate(genes)
    for _ in range(gens):
        fronts = _fast_sort(F, G, feasible)
        crowd = {}
        for front in fronts:
            crowd.update(_crowding(F, front))
        rank = [0] * pop
        for r, front in enumerate(fronts):
            for idx in front:
                rank[idx] = r
        crowd_values = [crowd.get(i, 0.0) for i in range(pop)]

        def pick():
            best = int(rng.integers(0, pop))
            for _ in range(max(1, int(tournament)) - 1):
                candidate = int(rng.integers(0, pop))
                if rank[candidate] < rank[best] or (
                        rank[candidate] == rank[best]
                        and crowd_values[candidate] > crowd_values[best]):
                    best = candidate
            return best

        offspring = np.empty((pop, d), dtype=float)
        for k in range(0, pop, 2):
            c1, c2 = _sbx(genes[pick()], genes[pick()], specs, rng, pc, eta_c)
            offspring[k] = _mutate(c1, specs, rng, eta_m, pm)
            if k + 1 < pop:
                offspring[k + 1] = _mutate(c2, specs, rng, eta_m, pm)
        OffX, OffF, OffG, OffFeas = evaluate(offspring)
        combined_genes = np.vstack([genes, offspring])
        combined_F = np.vstack([F, OffF])
        if G.size or OffG.size:
            combined_G = np.vstack([G.reshape(len(G), -1), OffG.reshape(len(OffG), -1)])
        else:
            combined_G = np.zeros((len(combined_genes), 0))
        combined_feas = np.concatenate([feasible, OffFeas])
        fronts = _fast_sort(combined_F, combined_G, combined_feas)
        selected = []
        for front in fronts:
            if len(selected) + len(front) <= pop:
                selected.extend(front)
            else:
                distance = _crowding(combined_F, front)
                selected.extend(sorted(front, key=lambda i: distance[i],
                                       reverse=True)[: pop - len(selected)])
                break
        genes = combined_genes[selected]
        F = combined_F[selected]
        G = combined_G[selected]
        feasible = combined_feas[selected]
    fronts = _fast_sort(F, G, feasible)
    first = fronts[0] if fronts else list(range(len(F)))
    X = _decode(genes, specs)[first]
    return Pareto(X=X, F=F[first], G=G[first] if G.size else np.zeros((len(first), 0)),
                  feasible=feasible[first])
