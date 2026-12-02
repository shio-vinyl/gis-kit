"""Analytic interpolating TPS and outward-rounded continuous-domain bounds."""
from collections import deque
from decimal import Decimal, localcontext
from fractions import Fraction
from functools import lru_cache
from math import inf, nextafter, sqrt

import numpy as np
from shapely.geometry import Point, box


def down(x):
    return nextafter(x, -inf)


def up(x):
    return nextafter(x, inf)


@lru_cache(maxsize=8192)
def log_bounds(value):
    with localcontext() as ctx:
        ctx.prec = 40
        log = Decimal.from_float(value).ln(context=ctx)
        return down(float(log.next_minus(context=ctx))), up(float(log.next_plus(context=ctx)))


class Interval:
    """Closed binary64 interval. Each primitive rounds outwards."""

    def __init__(self, lo, hi=None):
        self.lo = float(lo)
        self.hi = self.lo if hi is None else float(hi)

    def __add__(self, other):
        return Interval(down(self.lo + other.lo), up(self.hi + other.hi))

    def __sub__(self, other):
        return Interval(down(self.lo - other.hi), up(self.hi - other.lo))

    def __mul__(self, other):
        terms = (self.lo * other.lo, self.lo * other.hi,
                 self.hi * other.lo, self.hi * other.hi)
        return Interval(down(min(terms)), up(max(terms)))

    def square(self):
        lo_squared, hi_squared = self.lo * self.lo, self.hi * self.hi
        lo = 0 if self.lo <= 0 <= self.hi else down(min(lo_squared, hi_squared))
        return Interval(lo, up(max(lo_squared, hi_squared)))

    def magnitude(self):
        return max(-self.lo, self.hi)

    def sqrt(self):
        return Interval(max(0, down(sqrt(max(0, self.lo)))), up(sqrt(self.hi)))

    def log(self):
        # Decimal.ln is correctly rounded. Widen at the Decimal precision
        # before conversion, then widen once more for the binary conversion.
        return Interval(log_bounds(self.lo)[0], log_bounds(self.hi)[1])

    def __repr__(self):
        return f'Interval({self.lo}, {self.hi})'


def radial(q):
    if q.lo > 0:
        return q.log() * q
    if q.hi == 0:
        return Interval(0)
    # U is continuous at zero. Its sole interior minimum is -1/e.
    edge = Interval(q.hi)
    edge = edge * edge.log()
    stationary = -0.368 if q.hi >= 0.367 else 0
    return Interval(min(0, edge.lo, stationary), max(0, edge.hi))


def radial_gradient(dx, dy, q):
    if q.lo > 0:
        slope = Interval(2) * (Interval(1) + q.log())
        return dx * slope, dy * slope
    if q.hi <= 0:
        return Interval(0), Interval(0)
    # r |1+ln(r²)| vanishes at r=0. Its only nonzero interior
    # extremum is 2 exp(-3/2) < 0.447, attained at q=exp(-3)>0.049.
    peak = 0.447 if q.hi >= 0.049 else 0
    edge = Interval(q.hi)
    bound = max(peak, ((Interval(1) + edge.log()) * edge.sqrt()).magnitude())
    bound = up(2 * bound)
    return Interval(-bound, bound), Interval(-bound, bound)


def squared_distance(dx, dy):
    q = dx.square() + dy.square()
    return Interval(max(0, q.lo), q.hi)


def interval_matmul(left, lo, hi):
    """Enclose products of a point matrix with an interval matrix."""
    lower = np.zeros((left.shape[0], lo.shape[1]))
    upper = np.zeros_like(lower)
    for k, column in enumerate(left.T):
        column = column[:, None]
        a, b = column * lo[k], column * hi[k]
        lower = np.nextafter(lower + np.nextafter(np.minimum(a, b), -np.inf), -np.inf)
        upper = np.nextafter(upper + np.nextafter(np.maximum(a, b), np.inf), np.inf)
    return lower, upper


def row_sum_upper(values):
    total = np.zeros(values.shape[0])
    for column in values.T:
        total = np.nextafter(total + column, np.inf)
    return total


class TPS:
    def __init__(self, pixels, world, evidence=None):
        pixels, world = np.asarray(pixels, dtype=float), np.asarray(world, dtype=float)
        self.scale = float(2 ** int(np.ceil(np.log2(max(1., np.max(np.abs(pixels)))))))
        self.xy = pixels / self.scale
        if not np.array_equal(self.xy * self.scale, pixels):
            raise ValueError('TPS pixel normalization is not exactly representable')
        self.origin = world[0]
        n = len(pixels)
        affine = np.column_stack((np.ones(n), self.xy))
        lo = np.block([[np.zeros((n, n)), affine], [affine.T, np.zeros((3, 3))]])
        hi = lo.copy()
        for i in range(n):
            for j in range(i):
                dx = Interval(self.xy[i, 0]) - Interval(self.xy[j, 0])
                dy = Interval(self.xy[i, 1]) - Interval(self.xy[j, 1])
                kernel = radial(squared_distance(dx, dy))
                lo[i, j] = lo[j, i] = kernel.lo
                hi[i, j] = hi[j, i] = kernel.hi
        matrix = (lo + hi) / 2
        rhs = np.vstack((world - self.origin, np.zeros((3, 2))))
        if evidence is None:
            try:
                self.coeff = np.linalg.solve(matrix, rhs)
                preconditioner = np.linalg.inv(matrix)
            except np.linalg.LinAlgError as exc:
                raise ValueError('Degenerate TPS fit controls') from exc
        else:
            self.coeff = np.asarray(evidence['coefficients'], dtype=float)
            preconditioner = np.asarray(evidence['preconditioner'], dtype=float)
        if (self.coeff.shape != rhs.shape or preconditioner.shape != matrix.shape or
                not np.isfinite(self.coeff).all() or not np.isfinite(preconditioner).all()):
            raise ValueError('Invalid TPS coefficient enclosure inputs')

        # If ||I-RM||∞ < 1, M is invertible. Bound the error of the
        # numeric coefficients by ||R(b-Mc)||∞ / (1-||I-RM||∞).
        rm_lo, rm_hi = interval_matmul(preconditioner, lo, hi)
        identity = np.eye(len(matrix))
        e = np.maximum(np.nextafter(identity - rm_lo, np.inf),
                       np.nextafter(rm_hi - identity, np.inf))
        contraction = float(max(row_sum_upper(e)))
        self.solve_evidence = dict(
            coefficient_preconditioner_defect_upper=contraction if np.isfinite(contraction) else None,
            normalized_pixel_scale=self.scale, coefficients=self.coeff.tolist(),
            preconditioner=preconditioner.tolist(), world_origin=self.origin.tolist())
        self.bounds = None
        if not contraction < 1:
            return
        mc_lo, mc_hi = interval_matmul(self.coeff.T, lo.T, hi.T)
        rhs_lo = np.nextafter(rhs, -np.inf)
        rhs_hi = np.nextafter(rhs, np.inf)
        residual_lo = np.nextafter(rhs_lo - mc_hi.T, -np.inf)
        residual_hi = np.nextafter(rhs_hi - mc_lo.T, np.inf)
        zlo, zhi = interval_matmul(preconditioner, residual_lo, residual_hi)
        error = np.nextafter(np.max(np.maximum(-zlo, zhi), axis=0) /
                             down(1 - contraction), np.inf)
        if np.isfinite(error).all():
            self.bounds = [[Interval(down(c - w), up(c + w)) for c, w in zip(row, error)]
                           for row in self.coeff]
            self.solve_evidence['coefficient_error_upper'] = error.tolist()

    def relative(self, points, jacobian=False):
        points = np.asarray(points, dtype=float)
        if len(points) > 4096:
            return np.concatenate([self.relative(points[i:i + 4096], jacobian)
                                   for i in range(0, len(points), 4096)])
        p = points / self.scale
        d = p[:, None, :] - self.xy
        q = np.sum(d * d, axis=2)
        log_q = np.zeros_like(q)
        np.log(q, where=q > 0, out=log_q)
        if jacobian:
            gradient = d * (2 * (1 + log_q))[:, :, None]
            return (np.einsum('nka,ko->noa', gradient, self.coeff[:-3])
                    + self.coeff[-2:].T) / self.scale
        return (q * log_q) @ self.coeff[:-3] + p @ self.coeff[-2:] + self.coeff[-3]

    def forward(self, points):
        points = np.asarray(points, dtype=float).reshape(-1, 2)
        result = np.empty_like(points)
        for start in range(0, len(points), 4096):
            part = slice(start, start + 4096)
            result[part] = self.relative(points[part]) + self.origin
        return result

    def inverse(self, targets, initial, *, relative=False):
        """Batched damped Newton. Return estimates, convergence and residuals."""
        targets = np.asarray(targets, dtype=float)
        targets = targets if relative else targets - self.origin
        estimates = np.array(initial, dtype=float, copy=True)
        converged = np.zeros(len(estimates), dtype=bool)
        residuals = np.full(len(estimates), np.inf)
        eps = np.finfo(float).eps
        for start in range(0, len(estimates), 4096):
            part = slice(start, start + 4096)
            x, target = estimates[part], targets[part]
            finite = np.isfinite(x).all(axis=1) & np.isfinite(target).all(axis=1)
            active = np.flatnonzero(finite)
            for _ in range(30):
                if not len(active):
                    break
                value = self.relative(x[active])
                error = value - target[active]
                residual = np.max(np.abs(error), axis=1)
                residuals[start + active] = residual
                j = self.relative(x[active], jacobian=True)
                a, b, c, d = j.reshape(-1, 4).T
                det = a * d - b * c
                regular = np.isfinite(det) & (det != 0)
                with np.errstate(divide='ignore', invalid='ignore', over='ignore'):
                    update = np.column_stack((d * error[:, 0] - b * error[:, 1],
                                              a * error[:, 1] - c * error[:, 0])) / det[:, None]
                # Zero residual or a machine-scale pixel step with a machine-scale world residual.
                done = (residual == 0) | (regular &
                    (np.max(np.abs(update), axis=1) <= 8 * eps * np.maximum(1, np.max(np.abs(x[active]), axis=1))) &
                    (residual <= 8 * eps * np.maximum(1, np.max(np.abs(target[active]), axis=1))))
                converged[start + active[done]] = True
                keep = ~done & regular & np.isfinite(update).all(axis=1)
                active, update, residual = active[keep], update[keep], residual[keep]
                accepted = []
                for power in range(16):
                    if not len(active):
                        break
                    candidates = x[active] - (2. ** -power) * update
                    trial = np.max(np.abs(self.relative(candidates) - target[active]), axis=1)
                    improved = trial < residual
                    x[active[improved]] = candidates[improved]
                    accepted.extend(active[improved])
                    residuals[start + active[improved]] = trial[improved]
                    active, update, residual = active[~improved], update[~improved], residual[~improved]
                active = np.asarray(accepted, dtype=int)
        return estimates, converged, residuals

    def offsets(self, bounds):
        xmin, ymin, xmax, ymax = bounds
        scale = Interval(1 / self.scale)
        x, y = Interval(xmin, xmax) * scale, Interval(ymin, ymax) * scale
        for cx, cy in self.xy:
            dx, dy = x - Interval(cx), y - Interval(cy)
            yield dx, dy, squared_distance(dx, dy)

    def jacobian_bounds(self, bounds):
        rows = [list(row) for row in zip(*self.bounds[-2:])]
        for (dx, dy, q), c in zip(self.offsets(bounds), self.bounds):
            gradient = radial_gradient(dx, dy, q)
            for i in range(2):
                for j in range(2):
                    rows[i][j] = rows[i][j] + c[i] * gradient[j]
        return rows

    def value_bounds(self, p):
        x, y = (value * Interval(1 / self.scale) for value in p)
        value = [Interval(o) + c + a * x + b * y
                 for o, c, a, b in zip(self.origin, *self.bounds[-3:])]
        for (_, _, q), c in zip(self.offsets((p[0].lo, p[1].lo, p[0].hi, p[1].hi)), self.bounds):
            term = radial(q)
            value = [v + weight * term for v, weight in zip(value, c)]
        return value

    def chord_bound(self, a, b, pa, pb):
        """Upper bound on the world-space deviation from linear interpolation."""
        bounds = (min(a[0].lo, b[0].lo), min(a[1].lo, b[1].lo),
                  max(a[0].hi, b[0].hi), max(a[1].hi, b[1].hi))
        delta = [(y - x) * Interval(1 / self.scale) for x, y in zip(a, b)]
        length_squared = delta[0].square() + delta[1].square()
        # For C¹ curves, derivative oscillation / 4 bounds the error. This
        # remains finite at the GCPs where the TPS Hessian is logarithmically singular.
        span = 0.
        for row in self.jacobian_bounds(bounds):
            speed = row[0] * delta[0] + row[1] * delta[1]
            span = up(span + up(speed.hi - speed.lo))
        first = up(span / 4)
        # On regular boxes, ||D²(q ln q)|| ≤ 2 (|1+ln q|+2).
        # The chord remainder for t in [0,1] is bounded by ||f''||/8.
        second = 0.
        for (_, _, q), c in zip(self.offsets(bounds), self.bounds):
            if q.lo <= 0:
                second = inf
                break
            slope = (Interval(1) + q.log()).magnitude()
            term = Interval(2) * (Interval(slope) + Interval(2)) * length_squared
            second = up(second + up(term.hi * up(c[0].magnitude() + c[1].magnitude())))
        endpoint_error = max(up(sum((v - Interval(p)).magnitude() for v, p in zip(self.value_bounds(x), y)))
                             for x, y in ((a, pa), (b, pb)))
        return up(min(first, up(second / 8)) + endpoint_error)


def determinant_and_frobenius(j, orientation):
    (a, b), (c, d) = j
    determinant = (a * d - b * c) * Interval(orientation)
    squared_norm = a.square() + b.square() + c.square() + d.square()
    return determinant, squared_norm


def monotone(j, preconditioner):
    """A positive symmetric part gives strong monotonicity after a fixed preconditioner."""
    m = [[sum_intervals(Interval(preconditioner[i, k]) * j[k][l] for k in range(2))
          for l in range(2)] for i in range(2)]
    a, d = m[0][0], m[1][1]
    b = Interval(.5) * (m[0][1] + m[1][0])
    return a.lo > 0 and (a * d - b.square()).lo > 0


def sum_intervals(values):
    result = Interval(0)
    for value in values:
        result = result + value
    return result


class PolygonDomain:
    """Exact binary-coordinate tests for quadtree exclusions and witnesses."""

    def __init__(self, area):
        self.rings = [list((Fraction(x), Fraction(y)) for x, y in ring.coords)
                      for ring in (area.exterior, *area.interiors)]

    def covers(self, x, y):
        x, y = Fraction(x), Fraction(y)
        inside = False
        for ring in self.rings:
            for (ax, ay), (bx, by) in zip(ring, ring[1:]):
                cross = (bx - ax) * (y - ay) - (by - ay) * (x - ax)
                if cross == 0 and min(ax, bx) <= x <= max(ax, bx) and min(ay, by) <= y <= max(ay, by):
                    return True
                if (ay > y) != (by > y) and (cross > 0) == (by > ay):
                    inside = not inside
        return inside

    def intersects_box(self, bounds):
        xmin, ymin, xmax, ymax = map(Fraction, bounds)
        if self.covers(xmin, ymin):
            return True
        for ring in self.rings:
            for (ax, ay), (bx, by) in zip(ring, ring[1:]):
                lo, hi = Fraction(0), Fraction(1)
                for start, end, lower, upper in ((ax, bx, xmin, xmax), (ay, by, ymin, ymax)):
                    if start == end:
                        if not lower <= start <= upper:
                            break
                    else:
                        t, u = (lower - start) / (end - start), (upper - start) / (end - start)
                        lo, hi = max(lo, min(t, u)), min(hi, max(t, u))
                        if lo > hi:
                            break
                else:
                    return True
        return False


def condition_threshold(max_condition):
    return Interval(2) if max_condition < 1 else (
        Interval(max_condition) + Interval(down(1 / max_condition), up(1 / max_condition)))


def split_cell(bounds):
    xmin, ymin, xmax, ymax = bounds
    x, y = (xmin + xmax) / 2, (ymin + ymax) / 2
    children = ((xmin, ymin, x, y), (x, ymin, xmax, y),
                (xmin, y, x, ymax), (x, y, xmax, ymax))
    return x, y, children


def certify(model, area, orientation, max_condition, *, max_cells=16384, max_depth=24):
    """Certify orientation and conditioning on a polygon, or isolate a witness."""
    root = tuple(area.bounds)
    domain = PolygonDomain(area)
    center = [(root[0] + root[2]) / 2, (root[1] + root[3]) / 2]
    try:
        preconditioner = np.linalg.inv(model.relative([center], jacobian=True)[0])
    except np.linalg.LinAlgError:
        preconditioner = None
    threshold = condition_threshold(max_condition)
    condition_witness = None
    queue = deque([(root, '')])
    visited, leaves, unresolved = 0, [], []
    excluded = []
    injective = preconditioner is not None and np.isfinite(preconditioner).all()
    result = dict(schema_version=1, status='inconclusive', method='outward-rounded analytic TPS quadtree',
                  jacobian_coordinate_space='isotropically normalized source pixels to target CRS',
                  root=root, orientation=int(orientation), max_condition=max_condition,
                  max_cells=max_cells, max_depth=max_depth, fit=model.solve_evidence, leaves=leaves,
                  excluded=excluded)
    if model.bounds is None:
        result.update(reason='Fit coefficient enclosure failed', visited_cells=0,
                      unresolved_cells=1, first_unresolved='')
        return result
    while queue and visited < max_cells:
        bounds, path = queue.popleft()
        visited += 1
        if not area.intersects(box(*bounds)) and not domain.intersects_box(bounds):
            excluded.append(path)
            injective = injective and monotone(model.jacobian_bounds(bounds), preconditioner)
            continue
        xmin, ymin, xmax, ymax = bounds
        x, y, children = split_cell(bounds)
        jac = model.jacobian_bounds(bounds)
        det, f2 = determinant_and_frobenius(jac, orientation)
        # For singular values s1 ≥ s2 > 0, ||J||²_F / |det J| = k + 1/k.
        if det.lo > 0 and (condition_witness is not None or
                          (max_condition >= 1 and f2.hi <= (Interval(det.lo) * threshold).lo)):
            leaves.append([path, det.lo, f2.hi])
            injective = injective and monotone(jac, preconditioner)
            continue
        if area.covers(Point(x, y)) and domain.covers(x, y):
            probe, squared_norm = determinant_and_frobenius(model.jacobian_bounds((x, y, x, y)), orientation)
            if probe.hi < 0:
                result.update(status='fold', witness=dict(pixel=[x, y], signed_determinant_upper=probe.hi))
                break
            if condition_witness is None and (max_condition < 1 or
                    (probe.lo > 0 and squared_norm.lo > (probe * threshold).hi)):
                condition_witness = dict(pixel=[x, y], signed_determinant_upper=probe.hi,
                                         squared_frobenius_lower=squared_norm.lo)
                if det.lo > 0:
                    continue
        if len(path) >= max_depth or not (xmin < x < xmax and ymin < y < ymax):
            unresolved.append([path, det.lo, det.hi, f2.hi])
            continue
        queue.extend((child, path + str(i)) for i, child in enumerate(children))
    if condition_witness is not None and 'witness' not in result:
        result.update(status='condition', witness=condition_witness)
    if not queue and not unresolved and 'witness' not in result:
        result.update(status='certified', injective_on_bounding_rectangle=bool(injective),
                      injectivity_preconditioner=preconditioner.tolist() if injective else None)
    result.update(visited_cells=visited, unresolved_cells=len(queue) + len(unresolved),
                  first_unresolved=unresolved[0] if unresolved else (queue[0][1] if queue else None))
    return result


def verify_certificate(certificate, pixels, world, area):
    """Replay the proof from the frozen fit points and declared frame."""
    if certificate.get('schema_version') != 1 or tuple(certificate['root']) != tuple(area.bounds):
        return False
    status = certificate['status']
    max_condition = certificate['max_condition']
    orientation = certificate['orientation']
    if orientation not in (-1, 1) or not np.isfinite(max_condition) or max_condition <= 0:
        return False
    try:
        model = TPS(pixels, world, evidence=certificate['fit'])
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    if model.bounds is None:
        return False
    domain = PolygonDomain(area)
    threshold = condition_threshold(max_condition)
    if status in ('fold', 'condition'):
        witness = certificate['witness']
        x, y = witness['pixel']
        if not domain.covers(x, y):
            return False
        det, f2 = determinant_and_frobenius(model.jacobian_bounds((x, y, x, y)), orientation)
        if status == 'fold':
            return det.hi <= witness['signed_determinant_upper'] < 0
        if max_condition < 1:
            return True
        return (det.lo > 0 and f2.lo >= witness['squared_frobenius_lower'] >
                (det * threshold).hi)
    if status != 'certified' or max_condition < 1 or certificate['unresolved_cells']:
        return False

    leaves = {path: (det, f2) for path, det, f2 in certificate['leaves']}
    excluded = set(certificate['excluded'])
    if leaves.keys() & excluded or len(leaves) != len(certificate['leaves']) or len(excluded) != len(certificate['excluded']):
        return False
    parent_paths = {path[:i] for path in leaves.keys() | excluded for i in range(len(path))}
    preconditioner = certificate.get('injectivity_preconditioner')
    if certificate['injective_on_bounding_rectangle']:
        preconditioner = np.asarray(preconditioner, dtype=float)
        if preconditioner.shape != (2, 2) or not np.isfinite(preconditioner).all():
            return False
    else:
        preconditioner = None
    pending = [(tuple(area.bounds), '')]
    while pending:
        bounds, path = pending.pop()
        if path in parent_paths:
            if path in leaves or path in excluded:
                return False
            pending.extend((child, path + str(i)) for i, child in enumerate(split_cell(bounds)[2]))
            continue
        if path in excluded:
            if domain.intersects_box(bounds):
                return False
            excluded.remove(path)
        elif path in leaves:
            jac = model.jacobian_bounds(bounds)
            det, f2 = determinant_and_frobenius(jac, orientation)
            lower, upper = leaves.pop(path)
            if not (0 < lower <= det.lo and f2.hi <= upper <= (Interval(lower) * threshold).lo):
                return False
        else:
            return False
        if preconditioner is not None and not monotone(model.jacobian_bounds(bounds), preconditioner):
            return False
    return not leaves and not excluded


class VectorSampler:
    """Linearize the TPS image of straight segments in a sampled pixel export."""

    def __init__(self, model, tolerance, max_source_step=None, max_vertices=1000000):
        self.model = model
        self.tolerance = tolerance
        self.max_source_step = max_source_step
        self.max_vertices = max_vertices
        self.count = 0
        self.max_bound = 0.

    def add(self, vertex, result):
        self.count += 1
        if self.count > self.max_vertices:
            raise ValueError('Vector segmentization exceeds vertex guard')
        result.append(vertex)

    def coordinates(self, coords):
        coords = np.asarray(coords, dtype=float)
        transformed = self.model.forward(coords)
        result = []
        self.add(transformed[0], result)
        for index, (a, b) in enumerate(zip(coords, coords[1:])):
            ai, bi = tuple(map(Interval, a)), tuple(map(Interval, b))
            delta = tuple(y - x for x, y in zip(ai, bi))
            start = (0., ai, transformed[index])
            end = (1., bi, transformed[index + 1])
            stack = [(start, end, 0)]
            while stack:
                (t0, ax, pa), (t1, bx, pb), depth = stack.pop()
                distance = sum_intervals((y - x).square() for x, y in zip(ax, bx)).sqrt().hi
                if self.max_source_step is None or distance <= self.max_source_step:
                    error = self.model.chord_bound(ax, bx, pa, pb)
                    if error < self.tolerance:
                        self.max_bound = max(self.max_bound, error)
                        self.add(pb, result)
                        continue
                t = (t0 + t1) / 2
                if depth >= 24 or not t0 < t < t1:
                    raise ValueError('Cannot certify the requested world tolerance within vector subdivision guard')
                mid = tuple(x + Interval(t) * v for x, v in zip(ai, delta))
                # The interval represents the exact parameter value on the original chord.
                # Its centre supplies a nearby float; endpoint_error accounts for rounding.
                mapped = self.model.forward([[(v.lo + v.hi) / 2 for v in mid]])[0]
                center = (t, mid, mapped)
                stack.extend(((center, (t1, bx, pb), depth + 1), ((t0, ax, pa), center, depth + 1)))
        return result

    def geometry(self, geometry):
        name = geometry.geom_type
        factory = type(geometry)
        if name in ('LineString', 'LinearRing', 'Point'):
            return factory(self.coordinates(geometry.coords))
        if name == 'Polygon':
            return factory(self.coordinates(geometry.exterior.coords),
                           [self.coordinates(ring.coords) for ring in geometry.interiors])
        return factory([self.geometry(part) for part in geometry.geoms])
