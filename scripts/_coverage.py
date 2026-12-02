"""Shared-edge graph for a valid, edge-matched polygon coverage."""
from collections import defaultdict
from dataclasses import dataclass
import math

import numpy as np
import shapely
from shapely.geometry import MultiPolygon, Polygon


def validate_coverage(geometries, gap_width=0.0):
    """Validate 2D polygonal coverage before and after changing the graph."""
    if (not all(callable(getattr(shapely, name, None)) for name in
                ('coverage_is_valid', 'coverage_invalid_edges'))
            or tuple(shapely.geos_version) < (3, 12, 0)):
        raise ValueError('Coverage simplification requires Shapely 2.1 / GEOS 3.12')
    if len(geometries) == 0 or any(g is None or g.is_empty or not g.is_valid
                                  or g.geom_type not in ('Polygon', 'MultiPolygon') for g in geometries):
        raise ValueError('Coverage requires nonempty valid Polygon/MultiPolygon inputs')
    if any(g.has_z for g in geometries) or (hasattr(shapely, 'has_m') and np.any(shapely.has_m(geometries))):
        raise ValueError('Coverage requires explicit 2D geometries; Z/M is not discarded')
    if not np.isfinite(gap_width) or gap_width < 0:
        raise ValueError('gap_width_m must be finite and nonnegative')
    if not bool(shapely.coverage_is_valid(geometries, gap_width=gap_width)):
        invalid = shapely.coverage_invalid_edges(geometries, gap_width=gap_width)
        positions = [i for i, edge in enumerate(invalid) if not edge.is_empty]
        raise ValueError(f'Invalid coverage: overlaps, unmatched edges or narrow gaps at rows {positions}')


def edge(a, b):
    return (a, b) if a < b else (b, a)


def ring_vertices(ring):
    vertices = list(ring.coords)[:-1]
    return [v for i, v in enumerate(vertices) if v != vertices[i - 1]]


@dataclass(frozen=True)
class Chain:
    points: tuple
    owners: tuple


class SharedEdges:
    def __init__(self, geometries, lock=None):
        self.geometries = geometries
        self.rings = [
            [[ring_vertices(ring) for ring in (part.exterior, *part.interiors)]
             for part in shapely.get_parts(geometry)] for geometry in geometries
        ]
        ownership = defaultdict(set)
        for owner, parts in enumerate(self.rings):
            for rings in parts:
                for ring in rings:
                    for i, point in enumerate(ring):
                        ownership[edge(ring[i - 1], point)].add(owner)
        self.ownership = {e: tuple(sorted(owners)) for e, owners in ownership.items()}
        adjacent = defaultdict(list)
        for a, b in ownership:
            adjacent[a].append(b)
            adjacent[b].append(a)
        junctions = {
            center for center, neighbors in adjacent.items()
            if (len(neighbors) != 2 or (lock is not None and lock(center))
                or self.ownership[edge(center, neighbors[0])] != self.ownership[edge(center, neighbors[1])])
        }
        visited = set()
        self.chains = []

        def walk(a, b):
            if edge(a, b) in visited:
                return
            owners = self.ownership[edge(a, b)]
            points = [a, b]
            visited.add(edge(a, b))
            while b not in junctions and b != points[0]:
                c = adjacent[b][0] if adjacent[b][0] != a else adjacent[b][1]
                visited.add(edge(b, c))
                points.append(c)
                a, b = b, c
            self.chains.append(Chain(tuple(points), owners))

        for a in sorted(junctions):
            for b in sorted(adjacent[a]):
                walk(a, b)
        for a, b in sorted(ownership):
            walk(a, b)

    def polygons(self, removed):
        return np.asarray([
            self.geometries[i] if not remove else self._polygon(i, remove)
            for i, remove in enumerate(removed)
        ], dtype=object)

    def _polygon(self, owner, removed):
        parts = []
        for rings in self.rings[owner]:
            kept = [[v for v in ring if v not in removed] for ring in rings]
            if any(len(ring) < 3 for ring in kept):
                return Polygon()
            parts.append(Polygon(kept[0], kept[1:]))
        return parts[0] if self.geometries[owner].geom_type == 'Polygon' else MultiPolygon(parts)

    def linework(self, frame_bounds):
        """Exact two-sided seams and one-sided outlines, excluding only frame edges."""
        groups = defaultdict(list)
        xmin, ymin, xmax, ymax = frame_bounds
        for (a, b), owners in self.ownership.items():
            on_frame = (a[0] == b[0] and a[0] in (xmin, xmax)) or (a[1] == b[1] and a[1] in (ymin, ymax))
            if len(owners) == 2 or not on_frame:
                groups[owners if len(owners) == 2 else ()].append((a, b))

        def merged(segments):
            return shapely.line_merge(shapely.MultiLineString(segments))

        coast = groups.pop((), [])
        return [(i, j, merged(segments)) for (i, j), segments in sorted(groups.items())], (
            shapely.get_parts(merged(coast)) if coast else [])


def squared_departures(coords, a, b):
    start = coords[a]
    chord = coords[b] - start
    interior = coords[a + 1:b] - start
    length2 = chord @ chord
    if length2:
        fraction = np.clip(interior @ chord / length2, 0, 1)
        interior = interior - fraction[:, None] * chord
    return np.einsum('ij,ij->i', interior, interior)


def simplify_chain(points, limit):
    """Keep original vertices. Each chord and its source subpath have Hausdorff <= limit.

    Distance to a chord is convex on every original segment. In the reverse
    direction, the continuous projection of the subpath onto the chord visits
    every chord point because the two endpoints are fixed.
    """
    coords = np.asarray(points)
    anchors = [0, len(points) - 1]
    if points[0] == points[-1]:
        far = int(np.argmax(squared_departures(coords, *anchors))) + 1
        anchors.insert(1, far)
        # Give a closed chain a third anchor so it cannot contract to a doubled segment.
        a, b, offset = max(
            ((a, b, squared_departures(coords, a, b)) for a, b in zip(anchors, anchors[1:]) if b > a + 1),
            key=lambda interval: float(max(interval[2])),
        )
        anchors.append(a + 1 + int(np.argmax(offset)))
        anchors.sort()
    kept = set(anchors)
    pending = list(zip(anchors, anchors[1:]))
    departure2 = 0.0
    while pending:
        a, b = pending.pop()
        if b == a + 1:
            continue
        distances = squared_departures(coords, a, b)
        i = int(np.argmax(distances))
        worst = float(distances[i])
        if worst > limit**2:
            index = a + 1 + i
            kept.add(index)
            pending.extend(((a, index), (index, b)))
        else:
            departure2 = max(worst, departure2)
    return tuple(points[i] for i in sorted(kept)), math.sqrt(departure2)


def simplify_coverage(geometries, limit, *, area_limit=None, simplify_boundary=False,
                      gap_width=0, lock=None, unit_factor=1):
    """Apply shared chords once, rolling back changes at faces beyond a hard limit."""
    validate_coverage(geometries, gap_width)
    graph = SharedEdges(geometries, lock)
    source_area = shapely.area(geometries)
    limits = {}
    changed = {}
    for i, chain in enumerate(graph.chains):
        if len(chain.points) <= 2 or (len(chain.owners) == 1 and not simplify_boundary):
            continue
        coords, bound = simplify_chain(chain.points, limit)
        if coords != chain.points:
            changed[i] = (coords, bound)
            limits[i] = limit

    while changed:
        removed = [set() for _ in geometries]
        for i, (coords, _) in changed.items():
            chain = graph.chains[i]
            omitted = set(chain.points).difference(coords)
            for owner in chain.owners:
                removed[owner].update(omitted)
        result = graph.polygons(removed)
        bad = shapely.is_empty(result) | ~shapely.is_valid(result)
        if area_limit is not None:
            bad |= np.abs(shapely.area(result) - source_area) * unit_factor**2 > area_limit
        if not bad.any():
            invalid_edges = shapely.coverage_invalid_edges(result, gap_width=gap_width)
            bad |= ~shapely.is_empty(invalid_edges)
        if not bad.any():
            # Two originally distinct chains must never adopt the same chord.
            # This would introduce a new seam even if the faces form a valid coverage.
            chords = {}
            for i, chain in enumerate(graph.chains):
                coords = changed[i][0] if i in changed else chain.points
                for a, b in zip(coords, coords[1:]):
                    e = edge(a, b)
                    if e in chords:
                        for owner in (*chain.owners, *chords[e]):
                            bad[owner] = True
                    chords[e] = chain.owners
        if not bad.any():
            bounds = [0.0] * len(geometries)
            for i, (_, bound) in changed.items():
                for owner in graph.chains[i].owners:
                    bounds[owner] = max(bounds[owner], bound)
            validate_coverage(result, gap_width)
            return result, bounds

        retry = [i for i in changed if any(bad[owner] for owner in graph.chains[i].owners)]
        if not retry:
            # An unchanged face may be the first one flagged as a topology conflict.
            retry = list(changed)
        for i in retry:
            limits[i] /= 2
            chain = graph.chains[i]
            if limits[i] > limit / 64:
                coords, bound = simplify_chain(chain.points, limits[i])
                if coords != chain.points:
                    changed[i] = (coords, bound)
                    continue
            del changed[i]
    return geometries, [0.0] * len(geometries)
