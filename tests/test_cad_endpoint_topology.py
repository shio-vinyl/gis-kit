"""Adversarial local CAD geometry with known displacement and matching optima."""
import itertools
import sys
from pathlib import Path

import numpy as np
import shapely

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import _cad_faces as faces


def test_chain_displacement_and_permutation_invariance():
    lines = [[(x, 0), (x, 20+3*x)] for x in range(5)]
    expected = None
    for order in (range(5), reversed(range(5)), (3, 1, 0, 4, 2)):
        source = [lines[i] for i in order]
        result, moves = faces.snap(source, 1.0)
        assert all(m[2] <= 1 for m in moves)
        centers = {tuple(c[0]) for c in result}
        assert len(centers) == 2
        for old, new in zip(source, result):
            assert np.hypot(*(new[0] - old[0])) <= 1
        normalized = sorted(tuple(map(tuple, c)) for c in result)
        if expected is not None:
            assert normalized == expected
        expected = normalized


def test_moving_end_cannot_pierce_neighbor():
    source = [np.array(c) for c in [[(0., 0.), (0., 5.)],
                                    [(.2, 1.), (.7, 1.)],
                                    [(1., -5.), (1., 5.)]]]
    assert not faces.safe_moves(source, {(0, 0): (1., 0.)}, target_line=2)


def test_gap_solution_has_maximum_cardinality_and_stable_geometry():
    # Middle pair is closest. Taking it prevents both exterior pairs.
    edges = [shapely.LineString([(x, 0), (x, 10+i*5)]) for i, x in enumerate([0, 2, 3, 5])]
    expected = [((0., 0.), (2., 0.)), ((3., 0.), (5., 0.))]
    for order in itertools.permutations(edges):
        result = faces.gaps(order, 2)
        low = [tuple(item[0].coords) for item in result if item[0].bounds[1] == 0]
        assert low == expected


def test_solid_obstacle_disqualifies_bridge():
    edges = [shapely.LineString(c) for c in [[(-1, 0), (-5, 0)],
                                             [(1, 0), (5, 0)], [(0, -5), (0, 5)]]]
    result = faces.gaps(edges, 2)
    assert all(not candidate[0].crosses(edges[2]) for candidate in result)
    assert all(candidate[0].length <= 1 for candidate in result)


def test_projection_refusal_is_reported_by_snap():
    obstacle = [(0.7, 1.), (.95, 1.), (.95, 1.1), (.7, 1.1), (.7, 1.)]
    target = [(1., -5.), (10., -5.), (10., 3.), (1., 3.), (1., -5.)]
    source = [[(0., 0.), (0., 5.)], obstacle, target]
    refused = []
    result, _ = faces.snap(source, 1., refused)
    assert tuple(result[0][0]) == (0., 0.)
    assert any(r['reason'] == 'projection_refused' for r in refused)
