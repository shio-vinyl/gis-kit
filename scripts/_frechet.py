"""Directed continuous free-space decisions and bounded overlap searches."""
from dataclasses import dataclass
from functools import cached_property, lru_cache
from math import ceil, hypot, sqrt, ulp

import numpy as np
import shapely
from shapely.geometry import LineString, Point
from shapely.ops import substring


class WorkLimit(Exception):
    """A search ran out of work or endpoint-grid vertices."""


@dataclass
class Budget:
    limit: int
    used: int = 0

    def spend(self, count=1):
        if self.used + count > self.limit:
            raise WorkLimit('frechet_max_work')
        self.used += count


@dataclass
class Curve:
    xy: np.ndarray
    measures: np.ndarray

    @classmethod
    def from_xy(cls, xy):
        xy = np.asarray(xy, dtype=float)
        changes = np.any(xy[1:] != xy[:-1], axis=1)
        xy = xy[np.r_[True, changes]]
        delta = np.diff(xy, axis=0)
        measures = np.r_[0., np.cumsum(np.hypot(delta[:, 0], delta[:, 1]))]
        if len(xy) < 2 or not np.isfinite(measures).all():
            raise ValueError('Fréchet matching requires finite nonconstant lines')
        return cls(xy, measures)

    @cached_property
    def points(self):
        return self.xy.tolist()

    @property
    def length(self):
        return float(self.measures[-1])

    def measure(self, parameter):
        i = min(int(parameter), len(self.measures) - 2)
        return float(self.measures[i] + (parameter - i) * (self.measures[i + 1] - self.measures[i]))

    def grid(self, step, anchors, max_vertices):
        """Split segments at their original vertices, sample points, and projected anchors."""
        measures = []
        for start, end in zip(self.measures, self.measures[1:]):
            ratio = (end - start) / step
            if ratio > max_vertices - len(measures):
                raise WorkLimit('frechet_max_grid_vertices')
            pieces = ceil(ratio)
            if len(measures) + pieces >= max_vertices:
                raise WorkLimit('frechet_max_grid_vertices')
            measures.extend(np.linspace(start, end, pieces, endpoint=False))
        measures.append(self.length)
        distances = np.unique(np.r_[measures, np.clip(anchors, 0., self.length)])
        if len(distances) > max_vertices:
            raise WorkLimit('frechet_max_grid_vertices')
        xy = np.column_stack([np.interp(distances, self.measures, coord) for coord in self.xy.T])
        return Curve(xy, distances)

    def subcurve(self, start, end):
        return Curve.from_xy(substring(LineString(self.xy), start, end).coords)


def _interval(start, end, point, epsilon):
    """Free parameters on one segment boundary, using signed perpendicular distance."""
    x, y = start
    u, v = end
    px, py = point
    dx, dy = u - x, v - y
    ax, ay = px - x, py - y
    length = hypot(dx, dy)
    if not length:
        return (0., 1.) if hypot(ax, ay) <= epsilon else None
    ux, uy = dx / length, dy / length
    perpendicular = abs(ax * uy - ay * ux)
    at_start = hypot(ax, ay) <= epsilon
    at_end = hypot(px - u, py - v) <= epsilon
    if perpendicular > epsilon and not (at_start or at_end):
        return None
    center = ax * ux + ay * uy
    spread = sqrt(max(0., (epsilon - perpendicular) * (epsilon + perpendicular)))
    lo = 0. if at_start else max(0., (center - spread) / length)
    hi = 1. if at_end else min(1., (center + spread) / length)
    return (lo, hi) if lo <= hi else None


class FreeSpace:
    def __init__(self, p, q, epsilon, budget, *, cache=0):
        self.p = p
        self.q = q
        # Resolve boundary cancellation at the local curve scale. This is a
        # roundoff guard for decisions, separate from the reported bisection width.
        self.epsilon = epsilon + 4 * ulp(max(p.length, q.length, epsilon)) if epsilon else 0.
        self.budget = budget
        p_points, q_points, eps = p.points, q.points, self.epsilon

        def cell(i, j):
            a, b = p_points[i], p_points[i + 1]
            c, d = q_points[j], q_points[j + 1]
            return _interval(c, d, a, eps), _interval(c, d, b, eps), _interval(a, b, d, eps)

        self.cell = lru_cache(maxsize=cache)(cell) if cache else cell

    def scan(self, i_start=0, j_start=0, *, partial=False):
        """Yield reachable right boundaries, with the start witness for each suffix."""
        incoming = {j_start: (0., float(j_start))}
        for i in range(i_start, len(self.p.xy) - 1):
            free_start = partial and i == i_start
            if not incoming and not free_start:
                return
            j = 0 if free_start else min(incoming)
            last = len(self.q.xy) - 2 if free_start else max(incoming)
            from_bottom = None
            outgoing = {}
            while j < len(self.q.xy) - 1 and (j <= last or from_bottom is not None):
                self.budget.spend()
                from_left = incoming.get(j)
                if from_left is not None or from_bottom is not None or free_start:
                    left, right, top = self.cell(i, j)
                    if not left:
                        from_left = None
                    elif free_start:
                        from_left = (left[0], j + left[0])
                    elif from_left is not None:
                        lo = max(left[0], from_left[0])
                        from_left = (lo, from_left[1]) if lo <= left[1] else None

                    # Within a cell any monotone line between free points stays free.
                    if right:
                        if from_bottom is not None:
                            outgoing[j] = (right[0], right[1], from_bottom[1])
                        elif from_left is not None:
                            lo = max(right[0], from_left[0])
                            if lo <= right[1]:
                                outgoing[j] = (lo, right[1], from_left[1])
                    if top and from_left is not None:
                        from_bottom = (top[0], from_left[1])
                    elif top and from_bottom is not None and max(top[0], from_bottom[0]) <= top[1]:
                        from_bottom = (max(top[0], from_bottom[0]), from_bottom[1])
                    else:
                        from_bottom = None
                j += 1
            yield i + 1, outgoing
            incoming = {j: (lo, start) for j, (lo, _, start) in outgoing.items()}

    def decide(self, *, partial=False):
        """Match all of P to all of Q, or return one continuous subcurve of Q."""
        if not partial:
            self.budget.spend()
            for i in (0, -1):
                px, py = self.p.points[i]
                qx, qy = self.q.points[i]
                if hypot(px - qx, py - qy) > self.epsilon:
                    return None
        for i, outgoing in self.scan(partial=partial):
            if i != len(self.p.xy) - 1:
                continue
            if partial and outgoing:
                j = next(iter(outgoing))
                lo, _, start = outgoing[j]
                return self.q.measure(start), self.q.measure(j + lo)
            end = outgoing.get(len(self.q.xy) - 2)
            if not partial and end is not None and end[1] == 1.:
                return 0., self.q.length
        return None

    def maximal_ends(self, i_start, j_start, min_overlap):
        """For this start, find reachable grid ends undominated in both measures."""
        ends = []
        for i, outgoing in self.scan(i_start, j_start):
            if self.p.measures[i] - self.p.measures[i_start] <= min_overlap:
                continue
            j = max((j + 1 if hi == 1. else j for j, (lo, hi, _) in outgoing.items()
                     if lo == 0. or hi == 1.), default=j_start)
            if self.q.measures[j] - self.q.measures[j_start] > min_overlap:
                ends.append((i, j))
        farthest_j = j_start
        for i, j in reversed(ends):
            if j > farthest_j:
                yield i, j
                farthest_j = j


def _distance(p, q, epsilon, atol, budget, *, partial=False, witness=None):
    """Bisect with a known feasible epsilon. Bounds are floating-point estimates."""
    lower, upper = 0., epsilon
    exact = FreeSpace(p, q, 0., budget).decide(partial=partial)
    if exact is not None:
        return 0., 0., exact
    best = witness
    while upper - lower > atol:
        middle = (lower + upper) / 2
        if middle in (lower, upper):
            break
        result = FreeSpace(p, q, middle, budget).decide(partial=partial)
        if result is None:
            lower = middle
        else:
            best, upper = result, middle
    return lower, upper, best


def _maximal_windows(p, q, epsilon, min_overlap, budget, windows):
    free_space = FreeSpace(p, q, epsilon, budget, cache=4096)
    # Lexicographically ordered starts mean a later start cannot contain an earlier one.
    for i, coord in enumerate(p.xy[:-1]):
        if p.length - p.measures[i] <= min_overlap:
            break
        budget.spend(len(q.xy))
        offsets = q.xy - coord
        indices = np.flatnonzero(np.hypot(offsets[:, 0], offsets[:, 1]) <= free_space.epsilon)
        for j in indices:
            if q.length - q.measures[j] <= min_overlap:
                break
            for end_i, end_j in free_space.maximal_ends(i, j, min_overlap):
                budget.spend(len(windows) + 1)
                if not any(a <= i and c <= j and b >= end_i and d >= end_j
                           for a, b, c, d in windows):
                    windows.append((i, end_i, j, end_j))


def _can_span(p, q, epsilon, minimum, budget):
    """Necessary endpoint span test on a widened vertex grid, ignoring coupling."""
    first = np.full(len(p.xy), -1, dtype=int)
    last = first.copy()
    budget.spend(len(p.xy) * len(q.xy))
    for i, coord in enumerate(p.xy):
        offsets = q.xy - coord
        free = np.flatnonzero(np.hypot(offsets[:, 0], offsets[:, 1]) <= epsilon)
        if free.size:
            first[i], last[i] = free[0], free[-1]
    suffix = np.maximum.accumulate(last[::-1])[::-1]
    for i, j in enumerate(first):
        if j < 0:
            continue
        end = np.searchsorted(p.measures, p.measures[i] + minimum)
        if end < len(suffix) and suffix[end] >= j and q.measures[suffix[end]] - q.measures[j] >= minimum:
            return True
    return False



def _discrete_support(p, q, epsilon, budget):
    """Maximum min-span with discrete coupling, used at the expanded threshold."""
    best = 0.
    for start in range(len(p.xy) - 1):
        if p.length - p.measures[start] <= best:
            break
        incoming = {}
        for i in range(start, len(p.xy)):
            budget.spend(len(q.xy))
            offsets = q.xy - p.xy[i]
            free = np.flatnonzero(np.hypot(offsets[:, 0], offsets[:, 1]) <= epsilon)
            outgoing = {}
            for j in free:
                # Earliest reachable target start dominates all later starts in this cell.
                first = min(incoming.get(j, j + 1), incoming.get(j - 1, j + 1),
                            outgoing.get(j - 1, j + 1), j if i == start else j + 1)
                if first <= j:
                    outgoing[j] = first
                    best = max(best, min(p.measures[i] - p.measures[start],
                                         q.measures[j] - q.measures[first]))
            if not outgoing:
                break
            incoming = outgoing
    return float(best)


def _support(window):
    a, b, c, d = window
    return min(b - a, d - c)


def _tighten(p, q, window, epsilon, atol, budget):
    """If one side has spare length, prefer a verified tighter witness at equal support."""
    a, b, c, d = window
    part, target = p.subcurve(a, b), q.subcurve(c, d)
    # A free grid corner can move a few ulps when mapped back to the original line.
    feasible = FreeSpace(part, target, epsilon, budget).decide() is not None
    lower, upper, _ = _distance(part, target, epsilon, atol, budget) if feasible else (0., epsilon, None)
    support = _support(window)
    measure_slack = 8 * ulp(max(p.length, q.length))
    swap = b - a < d - c
    shorter, longer = (part, target) if swap else (target, part)
    if longer.length <= shorter.length + measure_slack:
        return (window, lower, upper) if feasible else None
    line = LineString(longer.xy)
    projected = tuple(line.project(Point(x)) for x in (shorter.xy[0], shorter.xy[-1]))
    initial = FreeSpace(shorter, longer, upper, budget).decide(partial=True)
    options = [projected]
    if initial is not None:
        _, _, witness = _distance(shorter, longer, upper, atol, budget, partial=True, witness=initial)
        options.append(witness)
    for start, end in options:
        if end <= start or end - start + measure_slack < support:
            continue
        candidate = (a, b, c + start, min(d, c + end)) if swap else (a + start, min(b, a + end), c, d)
        if candidate == window or _support(candidate) + measure_slack < support:
            continue
        segment = longer.subcurve(start, end)
        if FreeSpace(shorter, segment, upper, budget).decide() is not None:
            candidate_lower, candidate_upper, _ = _distance(shorter, segment, upper, atol, budget)
            # The projected witness is stable when both choices tie within distance_atol.
            if window == (a, b, c, d) or candidate_upper + atol < upper:
                window, lower, upper = candidate, candidate_lower, candidate_upper
                feasible = True

    return (window, lower, upper) if feasible else None


def overlap(p, q, epsilon, min_overlap, step, refinements, atol, max_vertices, budget):
    """Return verified witnesses plus bounds for the fully continuous support problem."""
    maximum = min(p.length, q.length)
    summary = dict(support_lower=0., support_upper=0., grid_h=None,
                   endpoint_search='complete', distance_evidence='complete')
    summary['support_upper'] = maximum
    if maximum <= min_overlap:
        return [], summary
    candidates = []
    try:
        if FreeSpace(p, q, epsilon, budget).decide() is not None:
            summary['support_lower'] = maximum
            try:
                lower, upper, _ = _distance(p, q, epsilon, atol, budget)
            except WorkLimit as exc:
                summary['distance_evidence'] = str(exc)
                lower, upper = 0., epsilon
            return [((0., p.length, 0., q.length), lower, upper)], summary

        if min_overlap:
            widths = float(max(np.diff(p.measures))) + float(max(np.diff(q.measures)))
            slack = 8 * ulp(max(p.length, q.length, epsilon))
            if not _can_span(p, q, epsilon + widths + slack, min_overlap - slack, budget):
                summary['support_upper'] = min_overlap
                return [], summary

        # A continuous, single-sided witness is useful even when the two-sided grid
        # runs out of resources. Add its endpoints to the grid for the full search.
        for query, target, swap in ((p, q, False), (q, p, True)):
            seed = FreeSpace(query, target, epsilon, budget).decide(partial=True)
            if seed is not None and seed[1] - seed[0] > min_overlap:
                candidates.append((*seed, 0., q.length) if swap else (0., p.length, *seed))
        budget.spend(2 * len(p.xy) * len(q.xy))
        p_anchors = shapely.line_locate_point(LineString(p.xy), shapely.points(q.xy))
        q_anchors = shapely.line_locate_point(LineString(q.xy), shapely.points(p.xy))
        for a, b, c, d in candidates:
            p_anchors = np.r_[p_anchors, a, b]
            q_anchors = np.r_[q_anchors, c, d]
        for level in range(refinements + 1):
            p_grid = p.grid(step / 2**level, np.r_[p_anchors, p.measures], max_vertices)
            q_grid = q.grid(step / 2**level, np.r_[q_anchors, q.measures], max_vertices)
            hp, hq = float(max(np.diff(p_grid.measures))), float(max(np.diff(q_grid.measures)))
            summary['grid_h'] = max(hp, hq)
            windows = []
            try:
                _maximal_windows(p_grid, q_grid, epsilon, min_overlap, budget, windows)
            finally:
                # Keep proven witnesses even if the scan is interrupted. The refined grid
                # includes the previous grid; keep prior alternatives until it completes.
                current = [
                    tuple(float(grid.measures[k]) for grid, k in zip((p_grid, p_grid, q_grid, q_grid), w))
                    for w in windows
                ]
                candidates = list(dict.fromkeys(candidates + current))
                summary['support_lower'] = max(map(_support, candidates), default=0.)
            candidates = current
            # Keep the grid nested, even if segment division at the next level rounds differently.
            p_anchors, q_anchors = p_grid.measures, q_grid.measures
        if summary['support_lower'] < maximum:
            expanded = epsilon + hp + hq + max(hp, hq) + 8 * ulp(max(p.length, q.length, epsilon))
            upper = _discrete_support(p_grid, q_grid, expanded, budget)
            summary['support_upper'] = min(maximum, max(upper, summary['support_lower']))
    except WorkLimit as exc:
        summary['endpoint_search'] = str(exc)

    verified = {}
    for window in candidates:
        try:
            if summary['distance_evidence'] != 'complete':
                raise WorkLimit(summary['distance_evidence'])
            result = _tighten(p, q, window, epsilon, atol, budget)
        except WorkLimit as exc:
            summary['distance_evidence'] = str(exc)
            result = window, 0., epsilon
        if result is None:
            if summary['endpoint_search'] == 'complete':
                summary['endpoint_search'] = 'numerical_boundary'
            continue
        witness, lower, upper = result
        if _support(witness) <= min_overlap:
            witness, lower, upper = window, 0., epsilon
            summary['distance_evidence'] = 'numerical_boundary'
        if witness not in verified or upper < verified[witness][1]:
            verified[witness] = (lower, upper)
    summary['support_lower'] = max(map(_support, verified), default=0.)
    summary['support_upper'] = max(summary['support_upper'], summary['support_lower'])
    return [(w, *verified[w]) for w in sorted(verified)], summary
