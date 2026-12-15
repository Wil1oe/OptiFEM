#!/usr/bin/env python3
"""Standalone canonical NSGA-II reference for ZDT1 (Deb 2002 pseudocode).

Independent of OptiFEM.core.optimize; used only to separate an implementation
defect from a budget limit at pop=96, gens=150, SBX eta=15 pc=0.9,
polynomial mutation eta=20 pm=1/n, binary tournament, elitist survival.
"""

import sys
import numpy as np


def zdt1(X):
    f1 = X[:, 0]
    g = 1.0 + 9.0 * np.mean(X[:, 1:], axis=1)
    return np.column_stack([f1, g * (1.0 - np.sqrt(f1 / g))])


def reference_front(n=500):
    f1 = np.linspace(0.0, 1.0, n)
    return np.column_stack([f1, 1.0 - np.sqrt(f1)])


def igd(front, reference):
    d = np.sqrt(((reference[:, None, :] - front[None, :, :]) ** 2).sum(axis=2))
    return float(d.min(axis=1).mean())


def hv2d(front, ref=(1.1, 1.1)):
    points = sorted((float(a), float(b)) for a, b in front if a < ref[0] and b < ref[1])
    area = 0.0
    for i, (a, b) in enumerate(points):
        nxt = points[i + 1][0] if i + 1 < len(points) else ref[0]
        area += (nxt - a) * (ref[1] - b)
    return area


def non_dominated_sort(F):
    n = len(F)
    dominated_by = [set() for _ in range(n)]
    count = [0] * n
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            if np.all(F[i] <= F[j]) and np.any(F[i] < F[j]):
                dominated_by[i].add(j)
            elif np.all(F[j] <= F[i]) and np.any(F[j] < F[i]):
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


def crowding(F, front):
    distance = {i: 0.0 for i in front}
    if len(front) <= 2:
        return {i: float("inf") for i in front}
    for m in range(F.shape[1]):
        order = sorted(front, key=lambda i: F[i, m])
        distance[order[0]] = distance[order[-1]] = float("inf")
        span = F[order[-1], m] - F[order[0], m]
        if span > 0:
            for k in range(1, len(order) - 1):
                distance[order[k]] += (F[order[k + 1], m] - F[order[k - 1], m]) / span
    return distance


def sbx(p1, p2, rng, eta=15.0, pc=0.9):
    c1, c2 = p1.copy(), p2.copy()
    if rng.random() > pc:
        return c1, c2
    for j in range(len(p1)):
        if rng.random() > 0.5 or abs(p1[j] - p2[j]) < 1e-14:
            continue
        y1, y2 = min(p1[j], p2[j]), max(p1[j], p2[j])
        u = rng.random()
        beta = (2.0 * u) ** (1.0 / (eta + 1.0)) if u <= 0.5 else \
            (1.0 / (2.0 * (1.0 - u))) ** (1.0 / (eta + 1.0))
        c1[j] = np.clip(0.5 * ((1 + beta) * y1 + (1 - beta) * y2), 0.0, 1.0)
        c2[j] = np.clip(0.5 * ((1 - beta) * y1 + (1 + beta) * y2), 0.0, 1.0)
    return c1, c2


def mutate(x, rng, eta=20.0):
    pm = 1.0 / len(x)
    for j in range(len(x)):
        if rng.random() >= pm:
            continue
        u = rng.random()
        delta = (2.0 * u) ** (1.0 / (eta + 1.0)) - 1.0 if u < 0.5 else \
            1.0 - (2.0 * (1.0 - u)) ** (1.0 / (eta + 1.0))
        x[j] = np.clip(x[j] + delta, 0.0, 1.0)
    return x


def run(seed=1, pop=96, gens=150, d=30):
    rng = np.random.default_rng(seed)
    P = rng.random((pop, d))
    F = zdt1(P)
    for _ in range(gens):
        fronts = non_dominated_sort(F)
        crowd = {}
        for front in fronts:
            crowd.update(crowding(F, front))
        rank = {}
        for r, front in enumerate(fronts):
            for i in front:
                rank[i] = r

        def pick():
            a, b = rng.integers(0, pop, size=2)
            if rank[a] != rank[b]:
                return a if rank[a] < rank[b] else b
            return a if crowd[a] >= crowd[b] else b

        Q = np.empty((pop, d))
        for k in range(0, pop, 2):
            p1 = P[pick()]
            p2 = P[pick()]
            c1, c2 = sbx(p1, p2, rng)
            Q[k] = mutate(c1, rng)
            if k + 1 < pop:
                Q[k + 1] = mutate(c2, rng)
        QF = zdt1(Q)
        RF = np.vstack([F, QF])
        RP = np.vstack([P, Q])
        fronts = non_dominated_sort(RF)
        selected = []
        for front in fronts:
            if len(selected) + len(front) <= pop:
                selected.extend(front)
            else:
                dist = crowding(RF, front)
                selected.extend(sorted(front, key=lambda i: dist[i], reverse=True)[: pop - len(selected)])
                break
        P = RP[selected]
        F = RF[selected]
    fronts = non_dominated_sort(F)
    return P[fronts[0]], F[fronts[0]]


if __name__ == "__main__":
    ref = reference_front()
    hvref = hv2d(ref)
    print("hv_ref", round(hvref, 5))
    for seed in (1, 2, 3):
        X, F = run(seed=seed)
        print("seed", seed, "IGD", round(igd(F, ref), 5),
              "HV", round(hv2d(F), 5),
              "HVrel", round(abs(hv2d(F) - hvref) / hvref, 5),
              "f2min", round(float(F[:, 1].min()), 5))
