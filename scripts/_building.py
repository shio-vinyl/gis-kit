"""Orthogonal footprint fitting with bounded changes and local fallback."""
import math

import numpy as np
import shapely
from shapely.geometry import MultiPolygon, Polygon, box

from _coverage import ring_vertices, simplify_chain


def angular_distance(a, b, period):
    return abs((a - b + period / 2) % period - period / 2)


def dominant_frames(rings):
    """Identify one or more length-supported pairs of perpendicular axes."""
    edges = np.concatenate([np.diff(np.asarray(ring), axis=0) for ring in rings])
    weights = np.linalg.norm(edges, axis=1)
    period = math.pi / 2
    angles = np.arctan2(edges[:, 1], edges[:, 0]) % period
    total = float(weights.sum())
    remaining = weights.copy()
    frames = []
    # A 90-degree circular histogram finds modes without discontinuity near north/east.
    bins = np.arange(90) * period / 90
    distance = (angles[None, :] - bins[:, None] + period / 2) % period - period / 2
    membership = np.abs(distance) <= math.radians(12)
    while True:
        support = membership @ remaining
        index = int(support.argmax())
        if not support[index] or (frames and support[index] < total * .15):
            return frames
        cluster = membership[index] & (remaining > 0)
        phase = np.sum(remaining[cluster] * np.exp(4j * angles[cluster]))
        frames.append(float(np.angle(phase) / 4))
        remaining[cluster] = 0


def fit_ring(ring, axes):
    """Fit supporting lines in the permitted orientations, then intersect them."""
    coords = np.asarray(ring)
    origin = coords[0]
    shifted = coords - origin
    lines = []
    for a, b in zip(shifted, shifted[1:]):
        delta = b - a
        angle = math.atan2(delta[1], delta[0])
        direction = min(axes, key=lambda axis: angular_distance(angle, axis, math.pi))
        if angular_distance(angle, direction, math.pi) > math.radians(35):
            return None
        length = float(np.linalg.norm(delta))
        tangent = np.array([math.cos(direction), math.sin(direction)])
        normal = np.array([-tangent[1], tangent[0]])
        offset = float((a + b) @ normal / 2)
        sense = bool(delta @ tangent > 0)
        if lines and lines[-1][0:2] == (direction, sense):
            _, _, _, previous, weight = lines.pop()
            offset = (previous * weight + offset * length) / (weight + length)
            length += weight
        lines.append((direction, sense, normal, offset, length))
    if lines[0][0:2] == lines[-1][0:2] and len(lines) > 1:
        direction, sense, normal, first, first_weight = lines[0]
        _, _, _, last, last_weight = lines.pop()
        weight = first_weight + last_weight
        lines[0] = (direction, sense, normal, (first * first_weight + last * last_weight) / weight, weight)
    if len(lines) < 4:
        return None

    vertices = []
    for i, (_, _, normal, offset, _) in enumerate(lines):
        _, _, previous_normal, previous_offset, _ = lines[i - 1]
        matrix = np.array([previous_normal, normal])
        if abs(np.linalg.det(matrix)) < .1:
            return None
        vertices.append(np.linalg.solve(matrix, [previous_offset, offset]) + origin)
    return vertices


def fit_part(part, limit):
    rings = []
    for ring in (part.exterior, *part.interiors):
        coords = ring_vertices(ring)
        rings.append((*coords, coords[0]))
    frames = dominant_frames(rings)
    for directions in (frames, frames[:1]) if len(frames) > 1 else (frames,):
        axes = [axis + shift for axis in directions for shift in (0, math.pi / 2)]
        for proportion in (.15, .4, .75):
            reduced = [simplify_chain(ring, limit * proportion)[0] for ring in rings]
            fitted = [fit_ring(ring, axes) for ring in reduced]
            if all(ring is not None for ring in fitted):
                yield Polygon(fitted[0], fitted[1:])


def bounded_options(original, limit, area_limit, unit_factor):
    """Rank candidates by vertex count, then by symmetric-difference area."""
    options = []
    for part in shapely.get_parts(shapely.normalize(original)):
        choices = list(fit_part(part, limit))
        if not part.interiors and part.convex_hull.area - part.area <= part.area * .01:
            choices.append(part.minimum_rotated_rectangle)
        # A round buffer is an inner polygonal approximation of the Euclidean
        # neighborhood. Mutual containment certifies continuous Hausdorff.
        safe_limit = math.nextafter(limit, 0)
        if safe_limit == 0:
            return []
        source_buffer = part.buffer(safe_limit)
        valid = [
            g for g in choices if g.is_valid and not g.is_empty and not g.equals(part)
            and shapely.get_num_coordinates(g) <= shapely.get_num_coordinates(part)
            and source_buffer.covers(g) and g.buffer(safe_limit).covers(part)
        ]
        valid.sort(key=lambda g: (shapely.get_num_coordinates(g), g.symmetric_difference(part).area, g.wkb))
        options.append(valid + [part])

    # Fit all parts where possible, then use lower-ranked local fits and unchanged parts.
    trials = []
    for rank in range(max(map(len, options))):
        parts = [choices[min(rank, len(choices) - 1)] for choices in options]
        candidate = parts[0] if original.geom_type == 'Polygon' else MultiPolygon(parts)
        if (candidate.is_valid and not candidate.equals(original)
                and abs(candidate.area - original.area) * unit_factor**2 <= area_limit):
            trials.append(candidate)
    return trials


def regularize(geometries, ids, protected, displacement, area_limit, unit_factor):
    if any(g is None or g.is_empty or not g.is_valid or g.has_z for g in geometries):
        raise ValueError('Buildings require nonempty valid 2D polygons')
    tree = shapely.STRtree(geometries)
    limit = displacement / unit_factor
    result = geometries.copy()
    decisions = []
    for i, (ident, source) in enumerate(zip(ids, geometries)):
        if ident in protected:
            decisions.append({'id': ident, 'reason': 'protected'})
            continue
        xmin, ymin, xmax, ymax = source.bounds
        reach = 2 * limit
        nearby = sorted(int(j) for j in tree.query(box(xmin - reach, ymin - reach, xmax + reach, ymax + reach)) if j != i)
        if any(source.boundary.intersection(geometries[j].boundary).length > 0 for j in nearby):
            decisions.append({'id': ident, 'reason': 'shared_edge_protected'})
            continue
        options = bounded_options(source, limit, area_limit, unit_factor) if limit > 0 else []
        existing = {j: source.intersection(geometries[j]) for j in nearby}
        reason = 'neighbor_conflict' if options else 'no_bounded_fit'
        for candidate in options:
            # A future building is checked against this committed fit when its turn
            # comes. At every step the group has no increase in pairwise overlap.
            if any(candidate.intersection(result[j]).difference(existing[j]).area > 0 for j in nearby):
                continue
            result[i] = candidate
            reason = 'orthogonal_candidate'
            break
        decisions.append({'id': ident, 'reason': reason})
    return result, decisions
