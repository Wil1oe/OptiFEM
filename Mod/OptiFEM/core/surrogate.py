"""Gaussian-process surrogate fitting.

Matern 5/2 ARD kernel, inputs normalized to [0, 1], outputs standardized,
noise 1e-6, marginal likelihood by L-BFGS with multiple restarts (a random
search fallback is used when scipy is unavailable), and seeded k-fold CV.
"""

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None
try:
    from scipy.linalg import cho_factor, cho_solve, solve_triangular
    from scipy.optimize import minimize
    from scipy.spatial.distance import cdist
except Exception:  # pragma: no cover
    cho_factor = cho_solve = solve_triangular = minimize = cdist = None

SQRT5 = 5.0 ** 0.5
__all__ = ["GP", "fit_gp", "cross_validate"]


def _require_numpy():
    if np is None:
        raise RuntimeError("numpy is required for the surrogate")


def _sqdist(a, b):
    if cdist is not None:
        return cdist(a, b, "sqeuclidean")
    diff = a[:, None, :] - b[None, :, :]
    return np.sum(diff * diff, axis=2)


def _matern52(r):
    return (1.0 + SQRT5 * r + (5.0 / 3.0) * r * r) * np.exp(-SQRT5 * r)


class GP:
    """Matern 5/2 ARD Gaussian process regressor."""

    def __init__(self, noise=1e-6, restarts=10, seed=0, jitter=1e-8):
        self.noise = float(noise)
        self.restarts = int(restarts)
        self.seed = int(seed)
        self.jitter = float(jitter)
        self.theta = None
        self.X_train = None
        self.alpha = None
        self.L = None
        self.xmin = None
        self.xspan = None
        self.ymean = 0.0
        self.ystd = 1.0

    def _kernel(self, a, b):
        length = np.exp(self.theta[: self.dim])
        sf2 = np.exp(2.0 * self.theta[self.dim])
        scaled_a = a / length
        scaled_b = b / length
        r = np.sqrt(np.maximum(_sqdist(scaled_a, scaled_b), 0.0))
        return sf2 * _matern52(r)

    def _nll(self, theta, xn, yn):
        self.theta = theta
        kernel = self._kernel(xn, xn)
        kernel = kernel + (self.noise + self.jitter) * np.eye(len(xn))
        try:
            if cho_factor is not None:
                factor = cho_factor(kernel, lower=True, check_finite=False)
                alpha = cho_solve(factor, yn, check_finite=False)
                logdet = 2.0 * np.sum(np.log(np.diag(factor[0])))
            else:
                chol = np.linalg.cholesky(kernel)
                alpha = np.linalg.solve(chol.T, np.linalg.solve(chol, yn))
                logdet = 2.0 * np.sum(np.log(np.diag(chol)))
        except Exception:
            return 1e12
        value = 0.5 * float(yn @ alpha) + 0.5 * logdet + 0.5 * len(xn) * np.log(2.0 * np.pi)
        return value if np.isfinite(value) else 1e12

    def fit(self, X, y):
        _require_numpy()
        X = np.asarray(X, dtype=float)
        y = np.asarray(y, dtype=float).reshape(-1)
        if X.ndim == 1:
            X = X[:, None]
        if X.ndim != 2 or len(X) != len(y) or len(y) < 2:
            raise ValueError("X must be (n, d) and y length n >= 2")
        if not np.all(np.isfinite(X)) or not np.all(np.isfinite(y)):
            raise ValueError("X and y must be finite")
        self.dim = X.shape[1]
        self.xmin = X.min(axis=0)
        span = X.max(axis=0) - self.xmin
        self.xspan = np.where(span > 0.0, span, 1.0)
        xn = (X - self.xmin) / self.xspan
        self.ymean = float(y.mean())
        self.ystd = float(y.std()) or 1.0
        yn = (y - self.ymean) / self.ystd
        lower = np.array([-5.0] * self.dim + [-3.0])
        upper = np.array([3.0] * self.dim + [3.0])
        rng = np.random.default_rng(self.seed)
        initial = np.log(np.full(self.dim, 0.3)).tolist() + [0.0]
        starts = [np.array(initial)]
        for _ in range(max(0, self.restarts - 1)):
            starts.append(rng.uniform(lower, upper))
        best_theta, best_value = None, np.inf
        for start in starts:
            if minimize is not None:
                result = minimize(self._nll, start, args=(xn, yn), method="L-BFGS-B",
                                  bounds=list(zip(lower, upper)),
                                  options={"maxiter": 300, "ftol": 1e-9})
                theta, value = result.x, result.fun
            else:  # coarse deterministic fallback
                theta = np.array(start)
                value = self._nll(theta, xn, yn)
                step = (upper - lower) / 8.0
                for _ in range(60):
                    improved = False
                    for k in range(len(theta)):
                        for sign in (-1.0, 1.0):
                            trial = theta.copy()
                            trial[k] = np.clip(trial[k] + sign * step[k], lower[k], upper[k])
                            candidate = self._nll(trial, xn, yn)
                            if candidate < value:
                                theta, value, improved = trial, candidate, True
                    if not improved:
                        step *= 0.5
            if value < best_value:
                best_theta, best_value = theta.copy(), value
        self.theta = best_theta
        self.X_train = xn
        kernel = self._kernel(xn, xn) + (self.noise + self.jitter) * np.eye(len(xn))
        chol = np.linalg.cholesky(kernel)
        self.L = chol
        self.alpha = np.linalg.solve(chol.T, np.linalg.solve(chol, yn))
        return self

    def predict(self, X, return_std=False):
        _require_numpy()
        if self.theta is None:
            raise RuntimeError("GP is not fitted")
        X = np.asarray(X, dtype=float)
        if X.ndim == 1:
            X = X[:, None]
        xn = (X - self.xmin) / self.xspan
        kernel = self._kernel(xn, self.X_train)
        mean = self.ymean + self.ystd * (kernel @ self.alpha)
        if not return_std:
            return mean
        solved = solve_triangular(self.L, kernel.T, lower=True, check_finite=False) \
            if solve_triangular is not None else np.linalg.solve(self.L, kernel.T)
        variance = np.maximum(1.0 - np.sum(solved * solved, axis=0), 0.0)
        return mean, self.ystd * np.sqrt(variance)


def fit_gp(X, y, noise=1e-6, restarts=10, seed=0):
    return GP(noise=noise, restarts=restarts, seed=seed).fit(X, y)


def cross_validate(gp, X, y, k=5, seed=0, restarts=3):
    """Return (r2, rmse) from deterministic seeded k-fold CV."""
    _require_numpy()
    X = np.asarray(X, dtype=float)
    y = np.asarray(y, dtype=float).reshape(-1)
    n = len(y)
    if k < 2 or k > n:
        raise ValueError("k must satisfy 2 <= k <= n")
    rng = np.random.default_rng(seed)
    indices = rng.permutation(n)
    folds = np.array_split(indices, k)
    predictions = np.empty(n, dtype=float)
    for fold_index, test_index in enumerate(folds):
        train_index = np.setdiff1d(indices, test_index, assume_unique=True)
        model = GP(noise=gp.noise, restarts=restarts, seed=seed + fold_index)
        model.fit(X[train_index], y[train_index])
        predictions[test_index] = model.predict(X[test_index])
    residual = y - predictions
    total = np.sum((y - y.mean()) ** 2)
    r2 = 1.0 - float(np.sum(residual ** 2) / total) if total > 0 else 1.0
    rmse = float(np.sqrt(np.mean(residual ** 2)))
    return r2, rmse
