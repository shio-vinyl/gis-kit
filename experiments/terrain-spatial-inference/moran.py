"""Sparse Monte Carlo and exact reference nulls for Moran's I and binary Gi*."""

from itertools import islice, permutations
from math import factorial
import warnings

import numpy as np
from scipy.integrate import IntegrationWarning, quad
from scipy.linalg import helmert
from scipy.sparse import csr_matrix
from scipy.special import betainc


class Statistics:
    """Binary neighbor graph and nonnegative, nonconstant observations."""

    def __init__(self, values, adjacency):
        y = np.asarray(values, dtype=float)
        if (y.ndim != 1 or len(y) < 4 or not np.isfinite(y).all()
                or np.any(y < 0) or np.min(y) == np.max(y)):
            raise ValueError("need at least four finite nonnegative nonconstant values")
        n = len(y)
        weights = csr_matrix(adjacency, dtype=float, copy=True)
        weights.sum_duplicates()
        weights.eliminate_zeros()
        weights.sort_indices()
        if (weights.shape != (n, n) or np.any(weights.diagonal() != 0)
                or np.any(weights.data != 1) or weights.nnz == 0):
            raise ValueError("need binary neighbors without self loops and with at least one edge")
        self.n = n
        self.y = y / y.max()
        self.total = self.y.sum()
        self.z = self.y - self.y.mean()
        self.z2 = self.z @ self.z
        self.degree = np.diff(weights.indptr)
        self.island = self.degree == 0
        self.neighbor_total = weights @ self.y
        self.weights = weights.multiply(
            np.divide(1, self.degree, out=np.zeros(n), where=~self.island)[:, None]
        ).tocsr()
        self.global_i = self._global(self.z)
        lag = self.weights @ self.z
        self.local_i = (n-1) * self.z * lag / self.z2
        self.local_quadrant = np.select(
            [(self.z > 0) & (lag > 0), lag > 0, self.z <= 0], [1, 2, 3], default=4
        )
        star_degree = self.degree + 1
        self.gi_star = (self.neighbor_total + self.y) / self.total
        variance = star_degree * (n-star_degree) * (self.z2/n) / ((n-1)*self.total**2)
        self.gi_z = np.divide(
            self.gi_star - star_degree/n, np.sqrt(variance),
            out=np.full(n, np.nan), where=variance > 0,
        )

    def _global(self, z):
        lag = (self.weights @ z.T).T
        factor = self.n / ((~self.island).sum() * self.z2)
        return factor * np.einsum("...i,...i->...", z, lag)

    def _local_counts(self, sampled_ranks):
        """Collect upper-tail counts without materializing n by permutations."""
        local_upper = np.zeros(self.n, dtype=np.int64)
        gi_upper = np.zeros(self.n, dtype=np.int64)
        for degree in np.unique(self.degree[~self.island]):
            focals = np.flatnonzero(self.degree == degree)
            ranks = np.sort(sampled_ranks[:, :degree], axis=1)
            # Bound each gather to roughly one million elements.
            tile_size = max(1, 1_000_000 // (len(ranks)*degree))
            for start in range(0, len(focals), tile_size):
                ids = focals[start:start+tile_size]
                mapped = ranks[:, None, :] + (ranks[:, None, :] >= ids[None, :, None])
                totals = self.y[mapped].sum(axis=2)
                expected = self.neighbor_total[ids]
                # Treat floating-point disagreement at the summation roundoff
                # scale as a tie. The upper tail includes ties in both tests.
                difference = totals - expected
                error = 4 * np.finfo(float).eps * degree
                signed = np.sign(self.z[ids]) * difference
                local_upper[ids] = np.count_nonzero(signed >= -error, axis=0)
                gi_upper[ids] = np.count_nonzero(difference >= -error, axis=0)
        return local_upper, gi_upper

    def permutation(self, count, seed, *, batch_size=64):
        """Global label permutations and focal-conditional subset permutations.

        One sample of ordered ranks is shared across rows in each repetition,
        matching the PySAL sampling design. The PRNG sequence can differ.
        """
        if (not isinstance(count, (int, np.integer)) or isinstance(count, (bool, np.bool_))
                or count < 1 or not isinstance(batch_size, (int, np.integer)) or batch_size < 1):
            raise ValueError("need positive integer count and batch size")
        global_seed, local_seed = np.random.SeedSequence(seed).spawn(2)
        global_rng = np.random.default_rng(global_seed)
        local_rng = np.random.default_rng(local_seed)
        degree = self.degree.max()
        batch_size = min(batch_size, max(1, 1_000_000 // self.n))
        global_upper = 0
        local_upper = np.zeros(self.n, dtype=np.int64)
        gi_upper = np.zeros(self.n, dtype=np.int64)
        for first in range(0, count, batch_size):
            size = min(batch_size, count-first)
            samples = np.array([global_rng.permutation(self.z) for _ in range(size)])
            global_upper += np.count_nonzero(self._global_upper(self._global(samples)))
            ranks = np.array([local_rng.choice(self.n-1, degree, replace=False) for _ in range(size)])
            local_counts, gi_counts = self._local_counts(ranks)
            local_upper += local_counts
            gi_upper += gi_counts
        local_p = _folded(local_upper, count, correction=1)
        gi_p = _folded(gi_upper, count, correction=1)
        local_p[self.island] = np.nan
        gi_p[self.island | ~np.isfinite(self.gi_z)] = np.nan
        return dict(global_p=float(_folded(global_upper, count, correction=1)),
                    local_p=local_p, gi_p=gi_p)

    def _global_upper(self, values):
        tolerance = 8 * np.finfo(float).eps * self.n
        return values >= self.global_i - tolerance

    def exact_permutation(self):
        """Exhaustive fixed-label reference, intentionally limited to n <= 9."""
        if self.n > 9:
            raise ValueError("exact permutation enumeration is limited to n <= 9")
        upper = 0
        assignments = permutations(self.z)
        while batch := tuple(islice(assignments, 1024)):
            upper += np.count_nonzero(self._global_upper(self._global(np.asarray(batch))))
        # Every degree-prefix subset occurs equally often in (n-1)! orderings.
        rank_orders = np.asarray(list(permutations(range(self.n-1))))
        local_upper, gi_upper = self._local_counts(rank_orders)
        local_p = _folded(local_upper, len(rank_orders), correction=0)
        gi_p = _folded(gi_upper, len(rank_orders), correction=0)
        local_p[self.island] = np.nan
        gi_p[self.island | ~np.isfinite(self.gi_z)] = np.nan
        return dict(global_p=float(_folded(upper, factorial(self.n), correction=0)),
                    local_p=local_p, gi_p=gi_p)

    def gaussian_moran(self):
        """Moran reference p-values under Gaussian exchangeability.

        This null treats the centered response direction as uniform on a
        sphere. For each local null, also condition on the observed centered
        focal value and total variation. The remaining direction is spherical.
        """
        if self.n > 512:
            raise ValueError("dense global eigenspectrum is limited to n <= 512")
        scale = self.n / (~self.island).sum()
        symmetric = scale * ((self.weights + self.weights.T) / 2)
        basis = helmert(self.n)
        eigenvalues = np.linalg.eigvalsh(basis @ (symmetric @ basis.T))
        global_cdf = imhof_cdf(eigenvalues, self.global_i)

        n = self.n
        residual_norm = np.sqrt(np.maximum(self.z2 - (n/(n-1))*self.z**2, 0))
        lag_norm = np.sqrt(np.maximum(self.degree * (1 - self.degree/(n-1)), 0))
        center = -self.degree * self.z / (n-1)
        spread = lag_norm * residual_norm
        difference = self.neighbor_total - self.degree*self.y.mean() - center
        valid = (spread > 0) & ~self.island & (self.z != 0)
        position = np.clip(np.divide(
            difference, spread, out=np.zeros(n), where=valid
        ), -1, 1)
        local_p = betainc((n-3)/2, .5, 1-position**2)
        local_p[~valid] = np.nan
        return dict(global_p=2*min(global_cdf, 1-global_cdf), local_p=local_p)


def _folded(upper, total, correction):
    return np.minimum(1, 2*(np.minimum(upper, total-upper)+correction)/(total+correction))


def imhof_cdf(eigenvalues, observed):
    """CDF of the Gaussian quotient using the sign of a quadratic form."""
    eigenvalues = np.asarray(eigenvalues, dtype=float)
    if eigenvalues.ndim != 1 or not len(eigenvalues) or not np.isfinite(eigenvalues).all():
        raise ValueError("need finite eigenvalues")
    if not np.isfinite(observed):
        raise ValueError("need finite observed statistic")
    offset = eigenvalues - observed
    bound = np.max(np.abs(offset))
    spectral_span = np.ptp(eigenvalues)
    if spectral_span <= 32*np.finfo(float).eps*max(1, np.max(np.abs(eigenvalues))):
        # Mid-CDF convention for a deterministic null at its point mass.
        if bound <= 32*np.finfo(float).eps*max(1, abs(observed)):
            return .5
        return float(observed > eigenvalues[-1])
    if np.all(offset >= 0):
        return 0.
    if np.all(offset <= 0):
        return 1.
    offset /= bound

    def integrand(u):
        if u == 0:
            return offset.sum()/2
        scaled = u*offset
        attenuation = np.exp(-.25*np.log1p(scaled*scaled).sum())
        return np.sin(.5*np.arctan(scaled).sum()) * attenuation/u

    with warnings.catch_warnings():
        warnings.simplefilter("error", IntegrationWarning)
        try:
            integral, error = quad(integrand, 0, np.inf, epsabs=1e-9, limit=400)
        except IntegrationWarning as exc:
            raise RuntimeError("Imhof quadrature did not converge") from exc
    cdf = .5 - integral/np.pi
    if not -error <= cdf <= 1+error or error > 1e-7:
        raise RuntimeError("Imhof quadrature exceeded its error tolerance")
    return float(np.clip(cdf, 0, 1))
