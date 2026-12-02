"""Snap, node and polygonize CAD linework into candidate faces; gaps and dangles are reported, never closed silently."""
from __future__ import annotations

import numpy as np
import shapely
from shapely import STRtree

ON_EDGE = 1e-6  # metres: an edge midpoint this close to a source line came from it
SAME_EDGE_RATIO = 3
MAX_CLUSTER_LOCATIONS = 12


class Joins:
    """Union-find over endpoint indices."""

    def __init__(self, n):
        self.parent = list(range(n))

    def find(self, i):
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, a, b):
        a, b = self.find(a), self.find(b)
        if a != b:
            self.parent[max(a, b)] = min(a, b)


def as_lines(coordinate_arrays):
    """An object array of LineStrings; the arrays may have different lengths."""
    return np.array([shapely.linestrings(c) for c in coordinate_arrays], dtype=object)


def insert_vertex(coords, point, *, projected=None):
    """coords with the point on the line nearest to `point` inserted as a vertex; returns (coords, inserted point)."""
    line = shapely.linestrings(coords)
    distance = shapely.line_locate_point(line, shapely.points(point))
    lengths = np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(coords, axis=0).T))])
    k = int(min(max(np.searchsorted(lengths, distance, side='right'), 1), len(coords)-1))
    p = projected if projected is not None else shapely.get_coordinates(
        shapely.line_interpolate_point(line, distance)
    )[0]
    for existing in (coords[k-1], coords[k]):
        if (np.array_equal(existing, p) if projected is not None else
                np.allclose(existing, p, rtol=0, atol=1e-12)):
            return coords, existing.copy()
    return np.insert(coords, k, p, axis=0), p


def cluster_center(points, weights, radius):
    """Least-square center in the intersection of the displacement disks."""
    center = np.average(points, axis=0, weights=weights)

    def feasible(q):
        return np.all(np.hypot(*(points - q).T) <= radius)

    if feasible(center):
        return center
    choices = []
    for i, a in enumerate(points):
        offset = center - a
        length = np.hypot(*offset)
        if length:
            choices.append(a + offset * (radius / length))
        for b in points[:i]:
            delta = b - a
            half = np.hypot(*delta) / 2
            if 0 < half <= radius:
                midpoint = a + delta / 2
                normal = np.array([-delta[1], delta[0]]) / (2 * half)
                height = np.sqrt((radius - half) * (radius + half))
                choices.extend((midpoint + height * normal, midpoint - height * normal))
    candidates = [q for q in choices if feasible(q)]
    if candidates:
        return min(candidates, key=lambda q: (np.sum((q - center)**2), tuple(q)))


def partition(points, weights, radius):
    """Exact set partition at the representable candidate centers; deterministic ties."""
    from functools import lru_cache
    from itertools import combinations
    from math import fsum

    @lru_cache(None)
    def solve(ids):
        if not ids:
            return 0, 0., ()
        best = None
        for n in range(len(ids), 0, -1):
            for others in combinations(ids[1:], n - 1):
                group = (ids[0], *others)
                idx = list(group)
                center = cluster_center(points[idx], weights[idx], radius)
                if center is None:
                    continue
                cost = fsum(float(w * np.sum((q-center)**2)) for w, q in zip(weights[idx], points[idx]))
                count, tail_cost, tail = solve(tuple(i for i in ids if i not in group))
                proposal = (1 + count, cost + tail_cost, ((group, tuple(center)),) + tail)
                if best is None or proposal < best:
                    best = proposal
                if best[0] == 1:
                    return best
        return best

    return solve(tuple(range(len(points))))[2]


def orientation(a, b):
    return np.sign(a[0]*b[1] - a[1]*b[0])


def safe_moves(lines, updates, target_line=None, target_coords=None):
    """Check changed segments against old intersections and intended junctions."""
    changed = {i: lines[i].copy() for i, _ in updates}
    for (i, end), point in updates.items():
        changed[i][end] = point
    junctions = {}
    for (i, end), point in updates.items():
        previous = lines[i][end]
        adjacent = 1 if end == 0 else -2
        branches = junctions.setdefault((tuple(previous), tuple(point)), [])
        old_branch, new_branch = lines[i][adjacent]-previous, changed[i][adjacent]-point
        for old_peer, new_peer in branches:
            before = orientation(old_peer, old_branch)
            if before and orientation(new_peer, new_branch) != before:
                return False
        branches.append((old_branch, new_branch))
    for i, new in changed.items():
        old = lines[i]
        if np.any(np.all(new[1:] == new[:-1], axis=1) & np.any(old[1:] != old[:-1], axis=1)):
            return False
        # Preserve every previously noncollinear local turn.
        for k in {1, len(new)-2}:
            if not 0 < k < len(new)-1:
                continue
            def turn(x):
                a, b = x[k]-x[k-1], x[k+1]-x[k]
                return orientation(a, b)
            if turn(old) and turn(old) != turn(new):
                return False
        if not shapely.linestrings(new).is_simple:
            return False

    old_geoms = as_lines(lines)
    tree = STRtree(old_geoms)
    target_geom = shapely.linestrings(target_coords) if target_coords is not None else None
    if target_geom is not None and not target_geom.equals(old_geoms[target_line]):
        if old_geoms[target_line].is_simple and not target_geom.is_simple:
            return False
        neighbors = set(tree.query(target_geom)) | set(tree.query(old_geoms[target_line]))
        for j in neighbors - set(changed) - {target_line}:
            before = old_geoms[target_line].intersection(old_geoms[j])
            after = target_geom.intersection(old_geoms[j])
            if not before.equals(after):
                return False
    # A segment can jump completely across an isolated obstacle, leaving
    # both its old and final positions disjoint. Check the swept area too.
    for (i, at), pos in updates.items():
        adjacent = 1 if at == 0 else -2
        swept = shapely.MultiPoint([lines[i][at], pos, lines[i][adjacent],
                                    changed[i][adjacent]]).convex_hull
        neighbors = set(tree.query(swept, predicate='intersects'))
        if target_line is not None:
            neighbors.add(target_line)
        for j in neighbors - set(changed):
            if j != i:
                obstacle = target_geom if j == target_line and target_geom is not None else old_geoms[j]
                contact = swept.intersection(obstacle)
                if not contact.difference(old_geoms[i]).difference(shapely.Point(pos)).is_empty:
                    return False
    tested = set()
    for i, new in changed.items():
        shape = shapely.linestrings(new)
        neighbors = set(tree.query(shape)) | set(tree.query(old_geoms[i])) | set(changed)
        if target_line is not None:
            neighbors.add(target_line)
        for j in neighbors:
            pair = tuple(sorted((i, j)))
            if i == j or pair in tested:
                continue
            tested.add(pair)
            other = shapely.linestrings(changed[j]) if j in changed else old_geoms[j]
            if j == target_line and target_geom is not None:
                other = target_geom
            before = old_geoms[i].intersection(old_geoms[j])
            after = shape.intersection(other)
            added = after.difference(before)
            allowed = []
            for (line, _), pos in updates.items():
                if line not in pair:
                    continue
                peer = j if line == i else i
                pts = changed.get(peer, lines[peer])
                if peer == target_line or any(np.array_equal(pos, p) for p in (pts[0], pts[-1])):
                    allowed.append(shapely.Point(pos))
            if allowed:
                added = added.difference(shapely.union_all(allowed))
            if not added.is_empty:
                return False
            # Existing interior intersections may not disappear. Coincident
            # endpoints may move together to their explicitly shared new point.
            removed = before.difference(after)
            for (line, at), pos in updates.items():
                peer = j if line == i else i
                if line in pair and any(
                    np.array_equal(pos, q) and np.array_equal(lines[line][at], lines[k][end])
                    for (k, end), q in updates.items() if k == peer
                ):
                    removed = removed.difference(shapely.Point(lines[line][at]))
            if not removed.is_empty:
                return False
    return True


def snap(lines, tolerance, rejected=None):
    """Bound every endpoint's displacement and record topology refusals."""
    lines = [np.array(c, dtype=float) for c in lines]
    rejected = [] if rejected is None else rejected
    owners = {}
    for i, coords in enumerate(lines):
        if len(coords) >= 2 and not np.array_equal(coords[0], coords[-1]):
            for at in (0, -1):
                owners.setdefault(tuple(coords[at]), []).append((i, at))
    keys = sorted(owners)
    if not keys:
        return lines, []
    points = shapely.points(keys)
    joins = Joins(len(keys))
    for a, b in STRtree(points).query(points, predicate='dwithin', distance=2*tolerance).T:
        joins.union(a, b)
    components = {}
    for i, key in enumerate(keys):
        components.setdefault(joins.find(i), []).append(key)
    singles, moves = [], []
    for component in components.values():
        points = np.array(component)
        weights = np.array([len(owners[key]) for key in component])
        if len(component) > MAX_CLUSTER_LOCATIONS and cluster_center(points, weights, tolerance) is None:
            rejected.append(dict(reason='cluster_search_limit', locations=len(component)))
            continue
        for group, center in partition(points, weights, tolerance):
            ends = [end for i in group for end in owners[component[i]]]
            if len(ends) == 1:
                singles.append(ends[0])
                continue
            updates = {end: center for end in ends}
            if all(np.array_equal(lines[i][at], center) for i, at in ends):
                continue
            if not safe_moves(lines, updates):
                members = points[list(group)]
                counts = weights[list(group)]
                original_centers = members if len(members) <= MAX_CLUSTER_LOCATIONS else ()
                alternatives = [
                    (float(np.sum(counts*np.sum((members-point)**2, axis=1))), tuple(point))
                    for point in original_centers
                    if tuple(point) != center and np.all(np.hypot(*(members-point).T) <= tolerance)
                ]
                for _, alternative in sorted(alternatives):
                    if safe_moves(lines, {end: alternative for end in ends}):
                        center = alternative
                        break
                else:
                    rejected.append(dict(reason='cluster_topology', target=center))
                    continue
            for i, at in ends:
                distance = float(np.hypot(*(lines[i][at] - center)))
                lines[i][at] = center
                if distance:
                    moves.append(('endpoint', i, distance))
    # Refresh after each accepted projection. Inserting a vertex changes
    # indexing, but endpoints are addressed by 0 and -1 throughout.
    geometries = as_lines(lines)
    tree = STRtree(geometries)
    for i, at in singles:
        point = shapely.Point(lines[i][at])
        hits = tree.query(point, predicate='dwithin', distance=tolerance)
        targets = sorted((point.distance(geometries[j]), geometries[j].wkb, j) for j in hits if i != j)
        for _, _, j in targets:
            augmented, pos = insert_vertex(lines[j], lines[i][at])
            distance = float(np.hypot(*(lines[i][at] - pos)))
            if not distance and np.array_equal(augmented, lines[j]):
                break
            if distance > tolerance or not safe_moves(lines, {(i, at): pos}, j, augmented):
                rejected.append(dict(reason='projection_refused', point=list(point.coords[0]), target=list(pos)))
                continue
            lines[j] = augmented
            lines[i][at] = pos
            if distance:
                moves.append(('to-line', i, distance))
            geometries = as_lines(lines)
            tree = STRtree(geometries)
            break
    return lines, moves


def faces(linework):
    """Node the linework, then polygonize: (edges, faces, dangles, cut edges, invalid rings)."""
    noded = shapely.union_all(linework)
    edges = shapely.get_parts(noded)
    edges = edges[shapely.length(edges) > 0]
    polygons, cuts, dangles, invalid = shapely.polygonize_full(edges)
    return edges, *(shapely.get_parts(g) for g in (polygons, cuts, dangles, invalid))


def free_ends(edges):
    """Edge end coordinates used by exactly one edge, with the index of that edge."""
    counts, first = {}, {}
    for i, edge in enumerate(edges):
        coords = shapely.get_coordinates(edge)
        for point in (tuple(coords[0]), tuple(coords[-1])):
            counts[point] = counts.get(point, 0) + 1
            first.setdefault(point, i)
    return [(np.array(p), first[p]) for p, n in counts.items() if n == 1]


def gaps(edges, max_gap):
    """Maximum number of compatible bridges, then minimum total length."""
    from functools import lru_cache
    from math import fsum

    ends = sorted(free_ends(edges), key=lambda item: tuple(item[0]))
    if not ends:
        return []
    points = shapely.points(np.array([p for p, _ in ends]))
    point_tree, edge_tree = STRtree(points), STRtree(edges)
    candidates = []

    def offer(i, other, kind, target, target_shape=None):
        bridge = shapely.LineString([points[i], other])
        if not 0 < bridge.length <= max_gap:
            return
        # The bridge interior must be disjoint from all existing linework.
        # At the ends, contact is precisely what the bridge is intended for.
        obstacles = [edges[j] for j in edge_tree.query(bridge) if j != target or target_shape is None]
        if target_shape is not None:
            obstacles.append(target_shape)
        if any(not bridge.relate_pattern(obstacle, 'FF*******') for obstacle in obstacles):
            return
        candidates.append((bridge, kind, ends[i][1], target))

    for i, (_, edge) in enumerate(ends):
        for j in point_tree.query(points[i], predicate='dwithin', distance=max_gap):
            if j <= i:
                continue
            if ends[j][1] != edge or edges[edge].length > SAME_EDGE_RATIO * points[i].distance(points[j]):
                offer(i, points[j], 'endpoint', ends[j][1])
        for j in edge_tree.query(points[i], predicate='dwithin', distance=max_gap):
            if j == edge:
                continue
            offset = shapely.line_locate_point(edges[j], points[i])
            if 0 < offset < edges[j].length:
                augmented, projected = insert_vertex(shapely.get_coordinates(edges[j]), ends[i][0])
                if not any(np.array_equal(projected, end) for end in (augmented[0], augmented[-1])):
                    offer(i, shapely.Point(projected), 'to-line', j, shapely.linestrings(augmented))

    if not candidates:
        return []
    candidates.sort(key=lambda c: (tuple(c[0].coords), c[1], edges[c[2]].wkb, edges[c[3]].wkb))
    shapes = [c[0] for c in candidates]
    conflicts = [set() for c in candidates]
    components = Joins(len(candidates))
    for i, j in STRtree(shapes).query(shapes, predicate='intersects').T:
        if i != j:
            conflicts[i].add(int(j))
            components.union(i, j)
    groups = {}
    for i in range(len(candidates)):
        groups.setdefault(components.find(i), []).append(i)

    def rank(selected):
        return -len(selected), fsum(shapes[i].length for i in selected), selected

    @lru_cache(None)
    def choose(available):
        if not available:
            return ()
        i = max(available, key=lambda j: len(conflicts[j].intersection(available)))
        tail = tuple(j for j in available if j != i)
        without = choose(tail)
        with_i = tuple(sorted((i,) + choose(tuple(j for j in tail if j not in conflicts[i]))))
        return min(without, with_i, key=rank)

    result = []
    for group in groups.values():
        if len(group) > 48:
            raise ValueError('CAD gap conflict component exceeds exact search limit (48 candidates)')
        result.extend(choose(tuple(group)))
        choose.cache_clear()
    return [candidates[i] for i in sorted(result)]


def close_gaps(edges, candidates):
    """Insert selected projection coordinates at their exact junctions before noding."""
    targets = {}
    bridges = []
    for bridge, kind, _, target in candidates:
        bridges.append(bridge)
        if kind == 'to-line':
            destination = np.asarray(bridge.coords[-1])
            targets.setdefault(target, []).append(destination)
    updated = np.array(edges, dtype=object)
    for target, destinations in targets.items():
        coords = shapely.get_coordinates(edges[target])
        for point in destinations:
            coords, _ = insert_vertex(coords, point, projected=point)
        updated[target] = shapely.linestrings(coords)
    if targets:
        tree = STRtree(updated)
        before_tree = STRtree(edges)
        for target in targets:
            original, revised = edges[target], updated[target]
            if original.is_simple and not revised.is_simple:
                raise ValueError('CAD gap projection creates a self-intersection in its target')
            neighbors = set(tree.query(revised)) | set(before_tree.query(original))
            for peer in neighbors - {target}:
                if not original.intersection(edges[peer]).equals(revised.intersection(updated[peer])):
                    raise ValueError('CAD gap projection changes an existing linework intersection')
        for bridge in bridges:
            if any(not bridge.relate_pattern(updated[j], 'FF*******') for j in tree.query(bridge)):
                raise ValueError('CAD gap projection vertices conflict after insertion')
    return np.concatenate([updated, bridges])


def sources(geometries, lines, labels):
    """For each geometry, the sorted labels of source lines its midpoint lies on (within ON_EDGE)."""
    tree = STRtree(lines)
    result = []
    for geometry in geometries:
        mid = shapely.line_interpolate_point(geometry, 0.5, normalized=True)
        hits = tree.query(mid, predicate='dwithin', distance=ON_EDGE)
        result.append(sorted({labels[j] for j in hits if labels[j]}))
    return result


def boundary_labels(face, edges, edge_labels, edge_tree):
    """Labels (handles or layers) of the edges that make up a face's boundary."""
    ring = shapely.boundary(face)
    labels = set()
    for k in edge_tree.query(ring, predicate='intersects'):
        mid = shapely.line_interpolate_point(edges[k], 0.5, normalized=True)
        if shapely.distance(ring, mid) <= ON_EDGE:
            labels.update(edge_labels[k])
    return sorted(labels)
