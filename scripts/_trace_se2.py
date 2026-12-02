"""Deterministic minimum path on a discrete position/heading lattice."""
import heapq
import math

import cv2
import numpy as np
from scipy.ndimage import gaussian_filter
from skimage.graph import MCP_Geometric

# Ordered by angle in image coordinates. The eight intermediate headings
# reduce directional quantization while bounding each move to sqrt(5) pixels.
STEPS = (
    (0, 1), (1, 2), (1, 1), (2, 1), (1, 0), (2, -1), (1, -1), (1, -2),
    (0, -1), (-1, -2), (-1, -1), (-2, -1), (-1, 0), (-2, 1), (-1, 1), (-1, 2),
)
SCALES = (0.8, 1.5, 2.5)
CURVATURE_WEIGHT = 48.0
SQRT2 = math.sqrt(2)
SQRT5 = math.sqrt(5)
RELAXATION = SQRT5 / (1 + SQRT2)


def ridge_costs(gray):
    """Measure signed dark-ridge contrast from directional Gaussian Hessians."""
    gray = np.asarray(gray, dtype=np.float32) / 255
    background = gaussian_filter(gray, 6.0)
    dark = np.clip((background - gray) / .35, 0, 1)
    response = np.zeros((len(STEPS) // 2, *gray.shape), dtype=np.float32)
    for sigma in SCALES:
        xx = gaussian_filter(gray, sigma, order=(0, 2)) * sigma**2
        yy = gaussian_filter(gray, sigma, order=(2, 0)) * sigma**2
        xy = gaussian_filter(gray, sigma, order=(1, 1)) * sigma**2
        for heading, (dy, dx) in enumerate(STEPS[:len(response)]):
            length2 = dx**2 + dy**2
            normal = (xx * dy**2 - 2 * xy * dx * dy + yy * dx**2) / length2
            tangent = xx + yy - normal
            ridge = np.minimum(normal, normal - np.abs(tangent) * .65)
            np.maximum(response[heading], ridge, out=response[heading])
    np.clip(response / .18, 0, 1, out=response)
    response *= .25 + .75 * cv2.GaussianBlur(dark, (0, 0), .8)
    # Saturating image evidence limits the advantage of taking a much longer
    # detour through heavy ink. The positive floor still prices every step.
    response[:] = np.sqrt(response)
    strength = response.max(axis=0)
    costs = 1.0 + 12.0 * (1 - response)**2
    return costs, strength


def snap_seed(strength, seed, snap):
    x, y = seed
    height, width = strength.shape
    if not (0 <= x <= width - 1 and 0 <= y <= height - 1):
        raise ValueError('Both SE(2) seeds must be inside the crop')
    # Include fractional seeds by using their nearest pixel as the minimum.
    center_x, center_y = math.floor(x + .5), math.floor(y + .5)
    radius = min(math.ceil(snap), max(height, width))
    top, left = max(0, center_y - radius), max(0, center_x - radius)
    region = strength[top:center_y + radius + 1, left:center_x + radius + 1]
    peak = float(region.max())
    if peak < .055:
        raise ValueError('Seed has insufficient dark-ridge evidence')
    center_distance = math.hypot(center_y - y, center_x - x)
    if center_distance <= snap and strength[center_y, center_x] >= max(.055, peak * .55):
        return (center_y, center_x), center_distance
    candidates = []
    for row, col in np.argwhere(region >= max(.055, peak * .55)):
        py, px = int(row + top), int(col + left)
        distance = math.hypot(py - y, px - x)
        if distance <= snap:
            candidates.append((distance, -float(strength[py, px]), py, px))
    if not candidates:
        raise ValueError('Seed too far from dark-ridge evidence')
    distance, _, py, px = min(candidates)
    return (py, px), distance


def axis_lower_bound(costs, end):
    # Every movement crossing an interval samples only its adjacent positions
    # and, for a two-pixel move, at most one more on either side. Charge the
    # minimum over that span for each crossed interval, ignoring the other axis.
    count = len(costs) - 1
    padded = np.pad(costs, (1, 1), mode='edge')
    intervals = np.minimum.reduce([padded[i:i + count] for i in range(4)])
    cumulative = np.r_[0.0, np.cumsum(intervals, dtype=float)]
    return np.abs(cumulative - cumulative[end])


def minimum_path(costs, start, end):
    """A* with an admissible heading-relaxed planar geodesic heuristic."""
    height, width = costs.shape[1:]
    count = len(STEPS)
    # Any knight-length step is integrated along the cheaper of its two
    # cardinal/diagonal decompositions, scaled to the straight-step length.
    # The planar metric relaxes each of those substeps and every short step.
    relaxed = costs.min(axis=0).astype(float)
    planar = MCP_Geometric(relaxed * RELAXATION)
    remaining = planar.find_costs([end])[0]
    np.maximum(remaining, axis_lower_bound(relaxed.min(axis=0), end[1])[None, :], out=remaining)
    np.maximum(remaining, axis_lower_bound(relaxed.min(axis=1), end[0])[:, None], out=remaining)
    del planar, relaxed

    angles = [math.atan2(dy, dx) for dy, dx in STEPS]
    transitions = []
    for h in range(count):
        choices = []
        for heading in (h, (h - 1) % count, (h + 1) % count):
            delta = (angles[heading] - angles[h] + math.pi) % (2 * math.pi) - math.pi
            length = math.hypot(*STEPS[heading])
            choices.append((heading, length, CURVATURE_WEIGHT * delta**2 / length))
        transitions.append(choices)

    dist = np.full((count, height, width), np.inf)
    parent = np.full((count, height, width), -1, dtype=np.int8)
    y, x = start
    dist[:, y, x] = 0
    queue = [(float(remaining[y, x]), 0.0, h, y, x) for h in range(count)]
    heapq.heapify(queue)
    while queue:
        _, cost, h, y, x = heapq.heappop(queue)
        if cost != dist[h, y, x]:
            continue
        if (y, x) == end:
            break
        for heading, length, turn in transitions[h]:
            dy, dx = STEPS[heading]
            ny, nx = y + dy, x + dx
            if not (0 <= ny < height and 0 <= nx < width):
                continue
            field = costs[heading % len(costs)]
            a, b = float(field[y, x]), float(field[ny, nx])
            if length == SQRT5:
                sy = 0 if abs(dx) == 2 else dy // 2
                sx = 0 if abs(dy) == 2 else dx // 2
                middle = float(field[y + sy, x + sx])
                other = float(field[ny - sy, nx - sx])
                movement = RELAXATION * min(a + middle + SQRT2 * (middle + b),
                                             SQRT2 * (a + other) + other + b) / 2
            else:
                movement = length * (a + b) / 2
            total = cost + movement + turn
            if total < dist[heading, ny, nx]:
                dist[heading, ny, nx] = total
                parent[heading, ny, nx] = h
                heapq.heappush(queue, (total + float(remaining[ny, nx]), total, heading, ny, nx))
    else:
        raise ValueError('No orientation-lifted path connects the supplied seeds')

    path = [(y, x)]
    while parent[h, y, x] != -1:
        previous = int(parent[h, y, x])
        dy, dx = STEPS[h]
        y, x = y - dy, x - dx
        path.append((y, x))
        h = previous
    return path[::-1], cost


def trace(gray, start, end, snap):
    costs, strength = ridge_costs(gray)
    first, start_distance = snap_seed(strength, start, snap)
    last, end_distance = snap_seed(strength, end, snap)
    if first == last:
        raise ValueError('Both seeds snap to the same pixel')
    points, cost = minimum_path(costs, first, last)
    return points, strength, {
        'method': 'se2', 'heading_bins': len(STEPS), 'ridge_sigmas_pixels': SCALES,
        'curvature_weight': CURVATURE_WEIGHT, 'path_cost': cost,
        'start_distance': start_distance, 'end_distance': end_distance,
        'warning': 'Low-evidence spans are interpolated by the path cost and require visual review',
    }
