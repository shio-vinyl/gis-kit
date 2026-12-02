"""Exact polygon coverage on north-up grids, with bounded tile workspaces."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from fractions import Fraction
from functools import cached_property
from itertools import pairwise
import math

import numpy as np
import shapely
from rasterio.windows import Window
from shapely.errors import GEOSException

TILE_SIZE = 256
_INTERSECTION_BATCH = 2048
_EPS = np.finfo(np.longdouble).eps
_MIN_STEP = np.finfo(np.longdouble).smallest_subnormal


def _polygon_rings(geometry):
    if geometry.geom_type == 'Polygon':
        if not geometry.is_empty:
            yield geometry.exterior, 1
            yield from ((ring, -1) for ring in geometry.interiors)
    elif hasattr(geometry, 'geoms'):
        for part in geometry.geoms:
            yield from _polygon_rings(part)


def _fraction(x):
    return Fraction(*x.as_integer_ratio())


def _edge_columns(edges, y, levels, side, *, centers=None, exact_y=None):
    """Find grid lines or centers left of each crossing, resolving ties exactly."""
    bottom, top, x_bottom, x_top = edges.T.astype(np.longdouble)
    endpoint = (y == bottom) | (y == top) | (x_bottom == x_top)
    with np.errstate(over='ignore', invalid='ignore', divide='ignore', under='ignore'):
        x = x_bottom + (x_top - x_bottom) * ((y - bottom) / (top - bottom))
        x = np.where(endpoint, np.where(y == top, x_top, x_bottom), x)
        # Enclose rounding in subtraction, interpolation and the two search limits.
        error = np.where(endpoint, 0, 16 * _EPS * (abs(x_bottom) + abs(x_top)) + _MIN_STEP)
        if centers is not None:
            error = error + 4 * _EPS * np.max(abs(levels)) + _MIN_STEP
        lower, upper = x - error, x + error
    uncertain = ~np.isfinite(lower) | ~np.isfinite(upper)
    if exact_y is not None:
        uncertain[:] = True
    start = np.searchsorted(levels, np.where(uncertain, -np.inf, lower), side=side)
    stop = np.searchsorted(levels, np.where(uncertain, np.inf, upper), side=side)
    for i in np.flatnonzero(start != stop):
        y0, y1, x0, x1 = map(_fraction, edges[i])
        if y0 == y1 or x0 == x1:
            crossing = x0
        else:
            ordinate = exact_y if exact_y is not None else _fraction(y[i])
            crossing = x0 + (x1 - x0) * (ordinate - y0) / (y1 - y0)
        lo, hi = start[i], stop[i]
        while lo < hi:
            middle = (lo + hi) // 2
            if centers is None:
                level = _fraction(levels[middle])
            else:
                level = (_fraction(centers[middle]) + _fraction(centers[middle + 1])) / 2
            if level < crossing or (side == 'right' and level == crossing):
                lo = middle + 1
            else:
                hi = middle
        start[i] = lo
    return start


def _ring_area(ring, left, bottom, right, top):
    """Integrate clamp(x - left, 0, width) dy within the row, exactly."""
    total = Fraction(0)
    width = right - left
    for (x0, y0), (x1, y1) in pairwise(ring):
        start, end = max(bottom, min(y0, y1)), min(top, max(y0, y1))
        if start >= end:
            continue
        dx, dy = x1 - x0, y1 - y0
        cuts = [start, end]
        if dx:
            for limit in (left, right):
                crossing = y0 + (limit - x0) * dy / dx
                if start < crossing < end:
                    cuts.append(crossing)
        heights = sorted(cuts)
        values = [min(width, max(0, x0 + dx * (y - y0) / dy - left)) for y in heights]
        integral = sum((end - start) * (a + b) for (start, end), (a, b)
                       in zip(pairwise(heights), pairwise(values))) / 2
        total += integral if dy > 0 else -integral
    return abs(total)


def _scanline(edges, x, x_centers, top, bottom):
    """Return interior column spans using a half-open rule at shared vertices."""
    top, bottom = np.longdouble(top), np.longdouble(bottom)
    a, b = top / 2, bottom / 2
    mid = a + b
    # TwoSum recovers rounding loss in the midpoint addition.
    shift = mid - a
    midpoint_rounded = (a - (mid - shift)) + (b - shift) != 0 or a * 2 != top or b * 2 != bottom
    exact_y = None
    if midpoint_rounded:
        exact_y = (_fraction(top) + _fraction(bottom)) / 2
        crosses = np.array([_fraction(lo) <= exact_y < _fraction(hi) for lo, hi in edges[:, :2]], dtype=bool)
    else:
        crosses = (edges[:, 0].astype(np.longdouble) <= mid) & (mid < edges[:, 1].astype(np.longdouble))
    columns = _edge_columns(edges[crosses], np.full(np.count_nonzero(crosses), mid),
                            x_centers, 'left', centers=x, exact_y=exact_y)
    return np.sort(columns).reshape(-1, 2)


def _block_origin(step, origin, offset):
    # Match rasterio.windows.transform's translation composition.
    return (step * offset + origin - origin) + origin


def _block_range(length, size, step, origin, low, high, *, local):
    """Find blocks whose cell edges can have positive-area overlap with bounds."""
    blocks = range((length + size - 1) // size)

    def start(i):
        return _block_origin(step, origin, i * size) if local else step * (i * size) + origin

    def end(i):
        if local:
            return step * min(size, length - i * size) + start(i)
        return step * min(length, (i + 1) * size) + origin

    first = bisect_right(blocks, low, key=end)
    stop = bisect_left(blocks, high, key=start)
    return range(first, stop)


def check_cell_areas(transform, width, height, size):
    """Detect collapsed zonal cells even when their blocks will be skipped."""
    axes = ((transform.a, transform.c, width), (transform.e, transform.f, height))
    margins = [max(0, abs(step) - 16 * math.ulp(abs(origin) + abs(step * length)))
               for step, origin, length in axes]
    if margins[0] * margins[1] > 0:
        return
    minima = []
    for step, origin, length in axes:
        extent = math.inf
        for offset in range(0, length, size):
            local = _block_origin(step, origin, offset)
            count = min(size, length - offset)
            for start in range(0, count, TILE_SIZE):
                coords = step * np.arange(start, min(start + TILE_SIZE, count) + 1) + local
                extent = min(extent, np.min(abs(np.diff(coords))))
        minima.append(extent)
    if minima[0] * minima[1] == 0:
        raise ZeroDivisionError('Pixel has zero geometric area')


class FractionalCoverage:
    """Scan spans and clip the cells whose open interiors an edge crosses."""

    def __init__(self, geometry):
        self.geometry = geometry
        self.rings = [(shapely.get_coordinates(ring), sign) for ring, sign in _polygon_rings(geometry)]
        edges = np.empty((sum(len(ring) - 1 for ring, _ in self.rings), 4))
        offset = 0
        for ring, _ in self.rings:
            end = offset + len(ring) - 1
            edges[offset:end, :2] = np.column_stack((ring[:-1, 1], ring[1:, 1]))
            edges[offset:end, 2:] = np.column_stack((ring[:-1, 0], ring[1:, 0]))
            offset = end
        descending = edges[:, 0] > edges[:, 1]
        edges[descending] = edges[descending][:, [1, 0, 3, 2]]
        self.edges = edges[np.argsort(edges[:, 0])]
        self.bounds = geometry.bounds

    @cached_property
    def exact_rings(self):
        return [(tuple(tuple(map(_fraction, point)) for point in ring), sign) for ring, sign in self.rings]

    def _block_indices(self, transform, width, height, size, *, local):
        west, south, east, north = self.bounds
        rows = _block_range(height, size, -transform.e, -transform.f, -north, -south, local=local)
        cols = _block_range(width, size, transform.a, transform.c, west, east, local=local)
        return rows, cols

    def grid_tiles(self, transform, width, height, nominal_area):
        if self.rings:
            rows, cols = self._block_indices(transform, width, height, 1, local=False)
            yield from self.tiles(transform, rows.start, rows.stop, cols.start, cols.stop,
                                  nominal_area=nominal_area)

    def blocks(self, transform, width, height, size):
        """Preserve each covering zonal block's original local affine origin."""
        if not self.rings:
            return
        rows, cols = self._block_indices(transform, width, height, size, local=True)
        for row in rows:
            for col in cols:
                r, c = row * size, col * size
                yield Window(c, r, min(size, width - c), min(size, height - r))

    def tiles(self, transform, row0, row1, col0, col1, *, nominal_area=None):
        """Yield offsets and fractions, with at most one bounded result tile live."""
        if not self.rings:
            return
        west, south, east, north = self.bounds
        for r in range(row0, row1, TILE_SIZE):
            y = transform.e * np.arange(r, min(r + TILE_SIZE, row1) + 1) + transform.f
            if y[0] <= south or y[-1] >= north:
                continue
            for c in range(col0, col1, TILE_SIZE):
                x = transform.a * np.arange(c, min(c + TILE_SIZE, col1) + 1) + transform.c
                if x[-1] > west and x[0] < east:
                    yield r, c, self._tile(x, y, nominal_area)

    def _tile(self, x, y, nominal_area):
        heights = y[:-1] - y[1:]
        widths = np.diff(x)
        if nominal_area is None and heights.min() * widths.min() == 0:
            raise ZeroDivisionError('Pixel has zero geometric area')
        x_centers = x[:-1].astype(np.longdouble) / 2 + x[1:].astype(np.longdouble) / 2
        out = np.zeros((len(heights), len(widths)))
        edges = self.edges[:np.searchsorted(self.edges[:, 0], y[0], side='left')]
        edges = edges[edges[:, 1] > y[-1]]
        if not len(edges):
            return out
        # A tile with no boundary in its open interior has uniform membership.
        crosses_tile = ((np.maximum(edges[:, 2], edges[:, 3]) > x[0]) &
                        (np.minimum(edges[:, 2], edges[:, 3]) < x[-1]))
        if not crosses_tile.any():
            nonempty_rows = np.flatnonzero(heights > 0)
            if len(nonempty_rows):
                r = nonempty_rows[0]
                spans = _scanline(edges, x, x_centers, y[r], y[r + 1])
                if np.any(spans[:, 0] < spans[:, 1]):
                    if nominal_area is None:
                        out.fill(1)
                    else:
                        np.multiply(heights[:, None], widths, out=out)
                        out /= nominal_area
            return np.minimum(1, out, out=out)

        boundary = np.zeros(out.shape, dtype=bool)
        # A row event covers just the rows whose open interiors overlap the edge's y range.
        first = np.searchsorted(-y[1:], -edges[:, 1], side='right')
        stop = np.searchsorted(-y[:-1], -edges[:, 0], side='left')
        starts, stops = defaultdict(list), defaultdict(list)
        for edge in np.flatnonzero(first < stop):
            starts[first[edge]].append(edge)
            stops[stop[edge]].append(edge)
        active = set()
        for row, (top, bottom) in enumerate(pairwise(y)):
            active.difference_update(stops.get(row, ()))
            active.update(starts.get(row, ()))
            if not active or top == bottom:
                continue
            current = edges[list(active)]
            low, high = np.maximum(bottom, current[:, 0]), np.minimum(top, current[:, 1])
            horizontal = current[:, 0] == current[:, 1]
            for x0, x1 in current[horizontal, 2:]:
                start = np.searchsorted(x[1:], min(x0, x1), side='right')
                end = np.searchsorted(x[:-1], max(x0, x1), side='left')
                boundary[row, start:end] = True
            sloped = ~horizontal
            rising = current[sloped, 2] <= current[sloped, 3]
            low, high = low[sloped], high[sloped]
            left = _edge_columns(current[sloped], np.where(rising, low, high), x[1:], 'right')
            right = _edge_columns(current[sloped], np.where(rising, high, low), x[:-1], 'left')
            for start, end in zip(left, right):
                boundary[row, start:end] = True

            for start, end in _scanline(current, x, x_centers, top, bottom):
                out[row, start:end] = 1 if nominal_area is None else heights[row] * widths[start:end] / nominal_area

        valid = boundary & (widths > 0) & (heights[:, None] > 0)
        rows, cols = np.nonzero(valid)
        for offset in range(0, len(rows), _INTERSECTION_BATCH):
            r = rows[offset:offset + _INTERSECTION_BATCH]
            c = cols[offset:offset + _INTERSECTION_BATCH]
            xl, yb, xr, yt = x[c], y[r + 1], x[c + 1], y[r]
            pixels = shapely.box(xl, yb, xr, yt)
            denominator = widths[c] * heights[r] if nominal_area is None else nominal_area
            if np.any(denominator == 0):
                raise ZeroDivisionError('Pixel has zero geometric area')
            try:
                area = shapely.area(shapely.intersection(self.geometry, pixels))
            except GEOSException:
                area = np.full(len(r), np.nan)
            fractions = area / denominator
            for i in np.flatnonzero(~np.isfinite(fractions) | (fractions <= 0)):
                cell = tuple(map(_fraction, (xl[i], yb[i], xr[i], yt[i])))
                exact = sum(sign * _ring_area(ring, *cell) for ring, sign in self.exact_rings)
                scale = _fraction(denominator[i] if nominal_area is None else nominal_area)
                if exact > 0:
                    fractions[i] = max(float(min(1, exact / scale)), math.ulp(0.0))
                else:
                    fractions[i] = 0.0
            out[r, c] = fractions
        return np.clip(out, 0, 1, out=out)
