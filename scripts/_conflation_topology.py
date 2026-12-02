"""Optional path hypotheses on declared endpoint topology."""
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import math

import numpy as np
import pandas as pd
from shapely.geometry import Point
from shapely.ops import substring

from _frechet import Budget, Curve, FreeSpace, WorkLimit


@dataclass
class Edge:
    geometry: object
    nodes: tuple
    direction: str

    def node(self, direction, end):
        return self.nodes[int((direction == 1) == end)]

    def measure(self, direction, end):
        return self.geometry.length if (direction == 1) == end else 0.


class Network:
    def __init__(self, frame, key, spec, side):
        columns = spec.get(side + '_nodes')
        if (not isinstance(columns, list) or len(columns) != 2 or columns[0] == columns[1]
                or not all(isinstance(c, str) and c in frame for c in columns)):
            raise ValueError(f'topology.{side}_nodes requires two endpoint columns')
        direction_column = spec.get(side + '_direction')
        if direction_column is not None and direction_column not in frame:
            raise ValueError(f'Unknown topology.{side}_direction column')
        self.edges = {}
        self.coordinates = {}
        self.gaps = set()
        for _, row in frame.iterrows():
            if row.geometry.geom_type != 'LineString':
                continue
            nodes = tuple(None if pd.isna(row[c]) or str(row[c]) == '' else str(row[c])
                          for c in columns)
            direction = row[direction_column] if direction_column is not None else 'both'
            if not isinstance(direction, str) or direction not in ('both', 'forward', 'reverse'):
                raise ValueError('Network edge direction must be both, forward or reverse')
            self.edges[str(row[key])] = Edge(row.geometry, nodes, direction)
            for node, xy in zip(nodes, (row.geometry.coords[0], row.geometry.coords[-1])):
                if node is not None and self.coordinates.setdefault(node, xy) != xy:
                    self.gaps.add(node)
        turns = spec.get(side + '_forbidden_turns', [])
        if not isinstance(turns, list) or any(not isinstance(x, list) or len(x) != 2 for x in turns):
            raise ValueError(f'topology.{side}_forbidden_turns requires ordered edge ID pairs')
        self.forbidden = {tuple(map(str, pair)) for pair in turns}
        if any(u == v or u not in self.edges or v not in self.edges for u, v in self.forbidden):
            raise ValueError('Unknown or repeated edge in forbidden turn')

    def permits(self, part):
        edge = self.edges[part.feature]
        return edge.direction in ('both', 'forward' if part.direction == 1 else 'reverse')

    def key(self, part, end):
        edge = self.edges[part.feature]
        return (('edge', part.feature), ('node', edge.node(part.direction, end)))


@dataclass(frozen=True)
class Part:
    feature: str
    direction: int
    start: float
    end: float


@dataclass(frozen=True)
class Step:
    hypothesis: str
    reverse: bool
    parts: tuple

    @property
    def token(self):
        return self.hypothesis, self.reverse


def _steps(rows, factor):
    for row in rows:
        if row.get('hypothesis_id') is None:
            continue
        for reverse in (False, True):
            parts = []
            for side in ('source', 'target'):
                direction = -1 if reverse else 1
                if side == 'target' and row['orientation'] == 'reverse':
                    direction *= -1
                start = row[side + '_start_m'] / factor
                end = row[side + '_end_m'] / factor
                if direction == -1:
                    start, end = end, start
                parts.append(Part(row[side + '_id'], direction, start, end))
            yield Step(row['hypothesis_id'], reverse, tuple(parts))


def _interface(network, before, after, epsilon):
    """Retrieve a declared junction or the feasible range of a cut on one edge."""
    if before.feature == after.feature:
        if (before.direction != after.direction
                or before.direction * (after.end - before.start) <= 0
                or abs(before.end - after.start) > 2 * epsilon):
            return 'overlapping_or_discontinuous_intervals', None
        return 'cut', (before.end, after.start)

    edge, following = network.edges[before.feature], network.edges[after.feature]
    a, b = edge.node(before.direction, True), following.node(after.direction, False)
    if a is None or b is None:
        return 'unknown_node', None
    if a != b:
        return 'different_nodes', None
    if a in network.gaps:
        return 'discontinuous_node_coordinates', None
    if (before.feature, after.feature) in network.forbidden:
        return 'forbidden_turn', None
    u, v = edge.measure(before.direction, True), following.measure(after.direction, False)
    if abs(u - before.end) > epsilon or abs(v - after.start) > epsilon:
        return 'unreached_node', None
    return 'node', (u, v, a, network.coordinates[a])


def _link(networks, left, right, epsilon):
    if left.hypothesis == right.hypothesis:
        return 'repeated_hypothesis', None
    if not all(net.permits(part) for step in (left, right) for net, part in zip(networks, step.parts)):
        return 'edge_direction', None
    states = [_interface(net, a, b, epsilon)
              for net, a, b in zip(networks, left.parts, right.parts)]
    for kind, _ in states:
        if kind not in ('node', 'cut'):
            return kind, None
    if all(kind == 'cut' for kind, _ in states):
        return 'same_edge_pair', None
    node_xy = next(value[3] for kind, value in states if kind == 'node')
    if all(kind == 'node' for kind, _ in states) and Point(node_xy).distance(Point(states[1][1][3])) > epsilon:
        return 'junction_distance', None

    seams = []
    for net, before, (kind, values) in zip(networks, left.parts, states):
        if kind == 'node':
            a, b, identifier, _ = values
            seams.append((a, b, {'kind': 'node', 'node_id': identifier}))
        else:
            lo, hi = sorted(values)
            edge = net.edges[before.feature].geometry
            section = substring(edge, lo, hi)
            cut = lo + section.project(Point(node_xy)) if section.geom_type == 'LineString' else lo
            seams.append((cut, cut, {'kind': 'virtual_cut', 'feature_id': before.feature,
                                      'measure': cut}))
    return 'supported', tuple(seams)


def _canonical(path):
    forward = tuple(x.token for x in path)
    reverse = tuple((x.hypothesis, not x.reverse) for x in reversed(path))
    return min(forward, reverse)


def _path_evidence(path, seams, networks, factor, epsilon, budget):
    sides = [[], []]
    node_map = ({}, {})
    for source, target in seams:
        a, b = source[2].get('node_id'), target[2].get('node_id')
        if a is not None and b is not None:
            if node_map[0].setdefault(a, b) != b or node_map[1].setdefault(b, a) != a:
                return None
    for i, step in enumerate(path):
        lines = []
        for j, (net, part) in enumerate(zip(networks, step.parts)):
            edge = net.edges[part.feature]
            start = seams[i - 1][j][1] if i else part.start
            end = seams[i][j][0] if i < len(seams) else part.end
            if part.direction * (end - start) <= 1e-9 / factor:
                return None
            geom = substring(edge.geometry, start, end)
            if geom.geom_type != 'LineString':
                return None
            lines.append(np.asarray(geom.coords))
            sides[j].append({
                'feature_id': part.feature, 'direction': 'forward' if part.direction == 1 else 'reverse',
                'start_m': min(start, end) * factor, 'end_m': max(start, end) * factor,
            })

        # Verified component witnesses concatenate at the declared nodes or identical cuts.
        origin = lines[0][0]
        src, tgt = (Curve.from_xy(line - origin) for line in lines)
        if FreeSpace(src, tgt, epsilon, budget).decide() is None:
            return None
    return sides


def _simple_extension(path, step):
    if any(x.hypothesis == step.hypothesis for x in path):
        return False
    for side, part in enumerate(step.parts):
        earlier = path[-1].parts[side]
        if earlier.feature == part.feature:
            if part.direction * (part.end - earlier.end) <= 0:
                return False
        elif any(x.parts[side].feature == part.feature for x in path):
            return False
    return True


def topology(left, right, p, rows, factor, *, geometry_complete):
    spec = p['topology']
    if not isinstance(spec, dict):
        raise ValueError('topology must be an object')
    max_states = spec.get('max_states', 10_000)
    if type(max_states) is not int or max_states < 1:
        raise ValueError('Invalid topology.max_states')
    networks = (Network(left, p['id'], spec, 'source'),
                Network(right, p.get('right_id', p['id']), spec, 'target'))
    epsilon = float(p['radius_m']) / factor
    steps = list(_steps(rows, factor))
    entry = [defaultdict(list), defaultdict(list)]
    for i, step in enumerate(steps):
        for index, net, part in zip(entry, networks, step.parts):
            for key in net.key(part, False):
                if key[1] is not None:
                    index[key].append(i)

    groups = []
    relations = []
    seen_paths = set()
    count = 0
    budget = Budget(max_states * 100)
    reason = 'complete' if geometry_complete else 'geometry_search_incomplete'

    def neighbours(step):
        for side, (net, part) in enumerate(zip(networks, step.parts)):
            for key in net.key(part, True):
                if key[1] is not None:
                    yield from entry[side][key]

    def spend():
        nonlocal count
        if count == max_states:
            raise WorkLimit('topology.max_states')
        count += 1

    links = {}
    try:
        for i, left_step in enumerate(steps):
            following = []
            links[i] = following
            for j in sorted(set(neighbours(left_step))):
                right_step = steps[j]
                if (left_step.hypothesis == right_step.hypothesis
                        or all(a.feature == b.feature for a, b in zip(left_step.parts, right_step.parts))):
                    continue
                spend()
                state, seams = _link(networks, left_step, right_step, epsilon)
                if seams is not None:
                    following.append((j, seams))
                elif any(net.edges[a.feature].node(a.direction, True) is not None
                         and net.edges[a.feature].node(a.direction, True) ==
                         net.edges[b.feature].node(b.direction, False)
                         for net, a, b in zip(networks, left_step.parts, right_step.parts)
                         if a.feature != b.feature):
                    relations.append({
                        'from_hypothesis_id': left_step.hypothesis,
                        'to_hypothesis_id': right_step.hypothesis,
                        'from_reversed': left_step.reverse, 'to_reversed': right_step.reverse,
                        'status': 'unknown' if state == 'unknown_node' else 'conflict',
                        'reason': state,
                    })

        for start in range(len(steps)):
            stack = [(start, (steps[start],), ())]
            while stack:
                last, path, seams = stack.pop()
                if seams:
                    spend()
                    token = _canonical(path)
                    if token not in seen_paths:
                        evidence = _path_evidence(path, seams, networks, factor, epsilon, budget)
                        if evidence is not None:
                            seen_paths.add(token)
                            counts = [len({p['feature_id'] for p in seq}) for seq in evidence]
                            lengths = [math.fsum(p['end_m'] - p['start_m'] for p in seq) for seq in evidence]
                            junctions = []
                            for connection in seams:
                                anchors = []
                                for _, _, anchor in connection:
                                    item = dict(anchor)
                                    if 'measure' in item:
                                        item['measure_m'] = item.pop('measure') * factor
                                    anchors.append(item)
                                junctions.append(dict(zip(('source', 'target'), anchors)))
                            groups.append({
                                'status': 'candidate', 'topology': 'supported',
                                'group_id': hashlib.sha256(json.dumps(token).encode('utf-8')).hexdigest(),
                                'source_feature_count': counts[0], 'target_feature_count': counts[1],
                                'source_support_m': lengths[0], 'target_support_m': lengths[1],
                                'support_m': min(lengths), 'source_path': evidence[0],
                                'target_path': evidence[1], 'junctions': junctions,
                                'hypotheses': [{'id': x.hypothesis, 'reversed': x.reverse} for x in path],
                            })
                for j, join in reversed(links[last]):
                    if _simple_extension(path, steps[j]):
                        stack.append((j, (*path, steps[j]), (*seams, join)))
    except WorkLimit as exc:
        reason = 'topology.frechet_work' if str(exc) == 'frechet_max_work' else str(exc)
    groups.sort(key=lambda g: (-g['support_m'], -len(g['junctions']),
                               tuple(x['id'] for x in g['hypotheses'])))
    return {'status': reason, 'states_examined': count, 'groups': groups, 'relations': relations}
