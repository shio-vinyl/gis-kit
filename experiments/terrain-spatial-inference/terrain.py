"""Monotone semi-Lagrangian fast sweeps for a sampled convex Finsler metric."""

from dataclasses import dataclass
from itertools import combinations, product

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra


OFFSETS = np.array([(0, 1), (1, 1), (1, 0), (1, -1),
                    (0, -1), (-1, -1), (-1, 0), (-1, 1)])


@dataclass(frozen=True)
class Metric:
    """F(v) = max_j (scale_j * sqrt(v' tensor v) + drift_j' v).

    Axes follow array row and column order, increasing with each index.
    Each branch is convex. A branch or a convex combination of two branches
    must provide a strictly positive lower bound in every direction.
    """

    tensor: np.ndarray
    scale: np.ndarray
    drift: np.ndarray

    def __post_init__(self):
        if (self.tensor.shape != (2, 2) or not np.all(np.isfinite(self.tensor))
                or not np.allclose(self.tensor, self.tensor.T)
                or np.linalg.eigvalsh(self.tensor)[0] <= 0):
            raise ValueError("tensor must be symmetric positive definite")
        if (self.scale.ndim != 3 or min(self.scale.shape) < 1
                or self.drift.shape != (*self.scale.shape, 2)
                or not np.all(np.isfinite(self.scale)) or np.any(self.scale <= 0)
                or not np.all(np.isfinite(self.drift))):
            raise ValueError("expected positive scales and finite row/column drift")
        inverse = np.linalg.inv(self.tensor)

        def dual_squared(vector):
            return np.einsum("...i,ij,...j->...", vector, inverse, vector)

        positive = np.any(self.scale**2 > dual_squared(self.drift), axis=-1)
        for i, j in combinations(range(self.scale.shape[-1]), 2):
            if positive.all():
                break
            first = self.drift[..., i, :]
            difference = self.drift[..., j, :] - first
            denominator = dual_squared(difference)
            alpha = -np.einsum("...i,ij,...j->...", first, inverse, difference)
            t = np.clip(np.divide(
                alpha, denominator, out=np.zeros_like(alpha), where=denominator > 0
            ), 0, 1)
            blended_drift = first + t[..., None]*difference
            blended_scale = self.scale[..., i] + t*(self.scale[..., j] - self.scale[..., i])
            positive |= blended_scale**2 > dual_squared(blended_drift)
        if not positive.all():
            raise ValueError("metric branches need a strictly positive lower bound")

    def reversed(self):
        return Metric(self.tensor, self.scale, -self.drift)


def randers(shape, tensor, drift=(0.0, 0.0)):
    """Spatially constant Randers benchmark, in seconds per horizontal metre."""
    return Metric(
        np.asarray(tensor, dtype=float),
        np.ones((*shape, 1)),
        np.broadcast_to(np.asarray(drift, dtype=float), (*shape, 1, 2)),
    )


def walking_metric(elevation, friction, spacing, coefficients=(.72, 6, 1.9998, -1.9998),
                   slope_factor=-.2125, friction_lambda=1):
    """Continuous walk-coefficient envelope with a slope-break offset.

    The uphill and mild downhill formulas follow r.walk. The steep formula
    adds (c-d)*break_grade to make the cost continuous. If the declared
    slope break would make the steep branch concave, move it toward zero
    to retain at least 5% of the base walking cost as its norm coefficient.
    Friction is in seconds/metre. NaN friction marks blocked cells.
    """
    elevation, friction = np.asarray(elevation, float), np.asarray(friction, float)
    if (elevation.ndim != 2 or min(elevation.shape) < 2
            or elevation.shape != friction.shape or not np.all(np.isfinite(elevation))
            or np.any(np.isinf(friction)) or np.any(friction < 0)):
        raise ValueError("expected matching finite DEM and nonnegative friction or NaN")
    a, b, c, d = coefficients
    if (not np.isfinite([a, b, c, d, slope_factor, friction_lambda]).all()
            or not b >= c > d or not d <= 0 <= c or not slope_factor < 0
            or not a + c*slope_factor > 0 or not friction_lambda >= 0):
        raise ValueError("walking coefficients need a positive convex continuous envelope")
    break_grade = max(slope_factor, -.95*a / (c-d))
    spacing = _spacing(spacing)
    gradient = np.stack(np.gradient(elevation, *spacing), axis=-1)
    drift = gradient[..., None, :] * np.array([b, c, d])[:, None]
    base = a + friction_lambda * np.nan_to_num(friction, nan=0.0)
    scale = base[..., None] + np.array([0, 0, (c-d)*break_grade])
    # The mild and steep drifts have opposite signs. Their convex
    # combination at zero drift provides a positive isotropic lower bound.
    return Metric(np.eye(2), scale, drift)


def _spacing(spacing):
    spacing = np.asarray(spacing, float)
    if spacing.shape != (2,) or np.any(~np.isfinite(spacing)) or np.any(spacing <= 0):
        raise ValueError("spacing must contain two positive axis lengths")
    return spacing


def _neighbor_grid(mask, spacing, *, corner_contact=False):
    height, width = mask.shape
    rows, columns = np.indices(mask.shape)
    rr = rows[..., None] + OFFSETS[:, 0]
    cc = columns[..., None] + OFFSETS[:, 1]
    in_grid = (rr >= 0) & (rr < height) & (cc >= 0) & (cc < width)
    rr, cc = rr.clip(0, height - 1), cc.clip(0, width - 1)
    allowed = mask[..., None] & in_grid & mask[rr, cc]
    # A diagonal step requires both adjacent orthogonal cells to be open.
    if not corner_contact:
        allowed &= mask[rr, columns[..., None]] & mask[rows[..., None], cc]
    return rr, cc, allowed, -OFFSETS * spacing


def graph_costs(elevation, friction, spacing, source, coefficients=(.72, 6, 1.9998, -1.9998),
                slope_factor=-.2125, friction_lambda=1):
    """Independent fixed 8-neighbor r.walk edge formula for benchmark controls."""
    mask = np.isfinite(friction)
    spacing = _spacing(spacing)
    rr, cc, allowed, velocity = _neighbor_grid(mask, spacing, corner_contact=True)
    length = np.linalg.norm(velocity, axis=1)
    difference = elevation[rr, cc] - elevation[..., None]
    a, b, c, d = coefficients
    factor = np.where(difference >= 0, b, np.where(difference / length >= slope_factor, c, d))
    weight = length * (a + friction_lambda * (friction[..., None] + friction[rr, cc])/2)
    weight += factor * difference
    size = mask.size
    start = np.broadcast_to(np.arange(size).reshape((*mask.shape, 1)), allowed.shape)
    end = np.ravel_multi_index((rr, cc), mask.shape)
    graph = csr_matrix((weight[allowed], (start[allowed], end[allowed])), shape=(size, size))
    return dijkstra(graph, indices=np.ravel_multi_index(source, mask.shape)).reshape(mask.shape)


def _switches(q0, q1, scale, aa, bb, cc):
    """Find candidate intersections between branch costs on a stencil edge."""
    intersections = []
    for left, right in combinations(range(scale.shape[-1]), 2):
        first = q0[..., left] - q0[..., right]
        change = q1[..., left] - q1[..., right]
        norm_scale = (scale[..., left] - scale[..., right]) ** 2
        a = change**2 - norm_scale*aa
        b = first*change - norm_scale*bb
        c = first**2 - norm_scale*cc
        # Include either sign of the squared equation: extra candidates
        # are evaluated against the original convex objective.
        with np.errstate(divide="ignore", invalid="ignore"):
            discriminant = np.sqrt(np.maximum(b*b - a*c, 0))
            numer = -b - np.copysign(discriminant, b)
            first_root = numer / a
            second_root = c / numer
            linear_root = -.5 * c / b
        intersections.extend([
            np.where(a != 0, first_root, linear_root),
            np.where((a != 0) & (second_root != first_root), second_root, np.nan),
        ])
    return intersections


def solve(metric, mask, spacing, source, *, tolerance=1e-11, max_cycles=32):
    """Solve by four alternating directional sweeps with 8 triangular updates.

    Every local update minimizes over a continuous point on a neighbor edge.
    The two neighbor arrivals are linearly interpolated. Spatially varying
    metric coefficients are sampled at the destination of the local step.
    """
    spacing = _spacing(spacing)
    mask = np.asarray(mask, dtype=bool)
    if not np.isfinite(tolerance) or tolerance <= 0 or max_cycles < 1:
        raise ValueError("need positive tolerance and at least one sweep cycle")
    if (mask.shape != metric.scale.shape[:2] or len(source) != 2
            or not all(0 <= index < size for index, size in zip(source, mask.shape))
            or not mask[source]):
        raise ValueError("source must be a traversable cell on the metric grid")

    rr, cc, allowed, velocity = _neighbor_grid(mask, spacing)
    v_change = np.roll(velocity, -1, axis=0) - velocity
    aa = np.einsum("ni,ij,nj->n", v_change, metric.tensor, v_change)
    bb = np.einsum("ni,ij,nj->n", v_change, metric.tensor, velocity)
    cc_sq = np.einsum("ni,ij,nj->n", velocity, metric.tensor, velocity)
    determinant = aa * cc_sq - bb**2
    scale = metric.scale[..., None, :]
    q0 = np.einsum("...ki,ni->...nk", metric.drift, velocity)
    change = np.einsum("...ki,ni->...nk", metric.drift, v_change)
    single_step = np.max(scale * np.sqrt(cc_sq[:, None]) + q0, axis=-1)
    switches = _switches(q0, change, scale, aa, bb, cc_sq)
    result = np.full(mask.shape, np.inf)
    result[source] = 0
    height, width = mask.shape
    wavefronts = []
    for reverse_rows, reverse_columns in product((False, True), repeat=2):
        for diagonal in range(height + width - 1):
            row = np.arange(max(0, diagonal-width+1), min(height, diagonal+1))
            col = diagonal - row
            row = height - 1 - row if reverse_rows else row
            col = width - 1 - col if reverse_columns else col
            active = mask[row, col] & ((row != source[0]) | (col != source[1]))
            if active.any():
                wavefronts.append((row[active], col[active]))

    for cycle in range(1, max_cycles + 1):
        previous = result.copy()
        for row, col in wavefronts:
            neighbors = result[rr[row, col], cc[row, col]]
            neighbors[~allowed[row, col]] = np.inf
            best = np.min(neighbors + single_step[row, col], axis=-1)
            other = np.roll(neighbors, -1, axis=1)
            pair = np.isfinite(neighbors) & np.isfinite(other)
            if pair.any():
                arrival = np.where(pair, neighbors, 0)
                arrival_change = np.where(pair, other, 0) - arrival
                branch_scale = scale[row, col]
                branch_drift = q0[row, col]
                drift_change = change[row, col]
                slope = arrival_change[..., None] + drift_change
                with np.errstate(invalid="ignore", divide="ignore"):
                    offset = -slope * np.sqrt(
                        determinant[:, None] / (branch_scale**2 * aa[:, None] - slope**2)
                    )
                    stationary = (offset - bb[:, None]) / aa[:, None]

                edge_best = np.full(arrival.shape, np.inf)
                candidates = [stationary[..., k] for k in range(stationary.shape[-1])]
                candidates.extend(switch[row, col] for switch in switches)
                for t in candidates:
                    valid = pair & (t > 0) & (t < 1)
                    if valid.any():
                        cells, edges = np.nonzero(valid)
                        t = t[cells, edges]
                        norm = np.sqrt((aa[edges]*t + 2*bb[edges])*t + cc_sq[edges])
                        walk = np.max(branch_scale[cells, 0]*norm[:, None]
                                      + branch_drift[cells, edges]
                                      + drift_change[cells, edges]*t[:, None], axis=-1)
                        value = arrival[cells, edges] + t*arrival_change[cells, edges] + walk
                        edge_best[cells, edges] = np.minimum(edge_best[cells, edges], value)
                best = np.minimum(best, np.min(edge_best, axis=-1))
            result[row, col] = np.minimum(result[row, col], best)
        reached = np.isfinite(result)
        if (np.array_equal(reached, np.isfinite(previous))
                and np.max(previous[reached] - result[reached]) <= tolerance):
            return result, cycle
    raise RuntimeError("fast sweeps did not converge within max_cycles")


def corridor(metric, mask, spacing, start, end):
    """Return raw excess and endpoint discrepancy for refinement checks."""
    forward, forward_cycles = solve(metric, mask, spacing, start)
    reverse, reverse_cycles = solve(metric.reversed(), mask, spacing, end)
    if not np.isfinite(forward[end]):
        if np.isfinite(reverse[start]):
            raise RuntimeError("forward and reverse reachability disagree")
        return forward, reverse, np.full(mask.shape, np.nan), None, (forward_cycles, reverse_cycles)
    if not np.isfinite(reverse[start]):
        raise RuntimeError("forward and reverse reachability disagree")
    through = np.isfinite(forward) & np.isfinite(reverse)
    excess = np.full(mask.shape, np.nan)
    excess[through] = forward[through] + reverse[through] - forward[end]
    return forward, reverse, excess, float(reverse[start] - forward[end]), (forward_cycles, reverse_cycles)
