"""Design-of-experiments sampling.

Latin hypercube sampling with per-dimension stratification, deterministic
reproduction from (n, d, seed), and optional bounds.
"""

try:
    import numpy as np
except Exception:  # pragma: no cover - numpy is required at call time
    np = None

__all__ = ["latin_hypercube"]


def _as_bound(entry):
    if isinstance(entry, dict):
        lo = entry.get("min", entry.get("lo"))
        hi = entry.get("max", entry.get("hi"))
    else:
        lo, hi = entry
    return float(lo), float(hi)


def _validate(n, d, seed, bounds):
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise ValueError("n must be a positive integer")
    if not isinstance(d, int) or isinstance(d, bool) or d < 1:
        raise ValueError("d must be a positive integer")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    if bounds is not None:
        if len(bounds) != d:
            raise ValueError("bounds length must equal d")
        parsed = [_as_bound(item) for item in bounds]
        for lo, hi in parsed:
            if not lo < hi:
                raise ValueError("each bound must satisfy min < max")
        return parsed
    return [(0.0, 1.0)] * d


def latin_hypercube(n, d, seed, bounds=None):
    """Return an (n, d) Latin hypercube sample.

    Each dimension is split into n equal bins and sampled once per bin; the
    bin order is a seeded permutation and the within-bin offset is uniform.
    """
    if np is None:
        raise RuntimeError("numpy is required for latin_hypercube")
    parsed = _validate(n, d, seed, bounds)
    rng = np.random.default_rng(seed)
    unit = np.empty((n, d), dtype=float)
    for column in range(d):
        permutation = rng.permutation(n)
        unit[:, column] = (permutation + rng.random(n)) / float(n)
    lo = np.array([item[0] for item in parsed], dtype=float)
    hi = np.array([item[1] for item in parsed], dtype=float)
    return lo + unit * (hi - lo)
