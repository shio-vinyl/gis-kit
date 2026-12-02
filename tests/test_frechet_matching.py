"""Geometry, resource, approval and declared-network regressions for line matching."""
from itertools import product
import math

import numpy as np
import pytest
import shapely
from shapely.geometry import LineString

from test_daily import frame, run
import _conflation as matching
from _frechet import Budget, Curve, FreeSpace, _maximal_windows


def params(**overrides):
    return {
        'id': 'id', 'analysis_crs': 'EPSG:32645', 'radius_m': 0.3,
        'min_overlap_m': 1., 'line_method': 'frechet',
        'frechet_endpoint_step_m': 0.5, 'frechet_refinements': 0, **overrides,
    }


def curve(coordinates):
    return Curve.from_xy(coordinates)


def lines(coordinates, **columns):
    return frame([LineString(x) for x in coordinates], **columns).set_crs(32645, allow_override=True)


def test_continuous_partials_and_sample_invariance():
    target = curve([(0, 0), (2.3, 0), (2.3, 0), (7.7, 0), (10, 0)])
    source = curve([(2.3, 0), (7.7, 0)])
    assert FreeSpace(source, target, 0, Budget(100)).decide(partial=True) == pytest.approx((2.3, 7.7))
    assert FreeSpace(source, target, 0, Budget(100)).decide() is None
    source = curve([(8, 0), (2, 0)])
    assert FreeSpace(source, target, 3, Budget(100)).decide(partial=True) == pytest.approx((5, 5))
    assert FreeSpace(source, target, 2.99, Budget(100)).decide(partial=True) is None
    source = curve([(0, 0), (10, 0)])
    assert FreeSpace(source, target, 0, Budget(100)).decide() == (0, 10)
    assert shapely.frechet_distance(LineString(source.xy), LineString(target.xy)) > 0


@pytest.mark.parametrize('source,tail', [
    ([(0, 0), (0, 10), (10, 10), (10, 0)], [(10, -2), (0, -3)]),
    ([(0, 0), (0, 10), (10, 10), (10, 0), (20, 0), (20, 10)],
     [(22, 10), (22, -4), (0, -4)]),
    ([(0, 0), (4, 0), (4, 2), (1, 2), (1, 4), (5, 4)], [(7, 4), (7, -4), (0, -4)]),
])
@pytest.mark.parametrize('reverse', [False, True])
def test_embedded_curves_projected_endpoints_collapse(source, tail, reverse):
    target = [(-4, -2), *source, *tail]
    length = LineString(source).length
    if reverse:
        target.reverse()
    # Sub-meter residuals are evaluated in local coordinates, even at UTM scale.
    a, b = (lines([np.asarray(x) + (500_000, 9_000_000)]) for x in (source, target))
    legacy, _ = matching.match(a, b, params(line_method='projected', max_angle_deg=25))
    assert legacy.empty
    result, details = matching.match(a, b, params(radius_m=.15))
    assert len(result) == 1
    row = result.iloc[0]
    assert row.orientation == ('reverse' if reverse else 'forward')
    assert row.source_start_m == 0
    assert row.source_end_m == pytest.approx(length)
    assert row.target_start_m == pytest.approx(LineString(target).length - math.hypot(4, 2) - length
                                                if reverse else math.hypot(4, 2))
    assert row.target_support_m == pytest.approx(length)
    assert row.frechet_distance_upper_m < 1e-7
    assert details['frechet']['endpoint_search_complete']


def test_same_endpoint_hairpin_preserves_order_and_disjoint_hypotheses():
    p = [(0, 0), (20, 0), (20, 1), (0, 1), (0, 2), (20, 2)]
    q = [(0, 0), (0, 1), (20, 1), (20, 0), (21, 0), (21, 2), (20, 2)]
    a, b = lines([p]), lines([q])
    config = params(radius_m=1.1, min_overlap_m=5, frechet_endpoint_step_m=1)
    legacy, _ = matching.match(a, b, {**config, 'line_method': 'projected', 'max_angle_deg': 25})
    assert legacy.iloc[0].source_end_m == 62
    assert legacy.iloc[0].shape_distance_m == 1
    assert FreeSpace(curve(p), curve(q), 10.04, Budget(100)).decide() is None
    assert FreeSpace(curve(p), curve(q), 10.06, Budget(100)).decide() is not None
    result, details = matching.match(a, b, config)
    assert result.source_support_m.max() < 30
    assert {'forward', 'reverse'} == set(result.orientation)
    forward = result[result.orientation == 'forward']
    assert forward.source_start_m.min() == 0
    assert forward.source_start_m.max() >= 38
    assert result.hypothesis_id.is_unique
    assert details['frechet']['endpoint_search_complete']


def test_internal_endpoints_and_strict_minimum():
    a = lines([[(0, 0), (10, 0)]])
    b = lines([[(2.3, .4), (7.7, .4)]])
    result, _ = matching.match(a, b, params(radius_m=.5))
    assert list(result.source_start_m) == pytest.approx([2.3])
    assert list(result.source_end_m) == pytest.approx([7.7])
    assert list(result.frechet_distance_upper_m) == pytest.approx([.4], abs=1e-7)
    rejected, _ = matching.match(a, b, params(radius_m=.5, min_overlap_m=5.4))
    assert rejected.empty


def test_crossing_support_bound_and_adaptive_grid():
    a = lines([[(-5, 0), (5, 0)]])
    b = lines([[(0, -5), (0, 5)]])
    config = params(radius_m=1, min_overlap_m=.1, frechet_endpoint_step_m=1)
    coarse, d0 = matching.match(a, b, config)
    fine, d1 = matching.match(a, b, {**config, 'frechet_refinements': 2})
    assert set(coarse.orientation) == set(fine.orientation) == {'forward', 'reverse'}
    for first, last in zip(d0['frechet']['pairs'], d1['frechet']['pairs']):
        assert first['support_lower_m'] <= last['support_lower_m'] <= math.sqrt(2) <= last['support_upper_m']
        assert last['endpoint_grid_h_m'] == .25
    rejected, _ = matching.match(a, b, {**config, 'min_overlap_m': 5})
    assert rejected.empty


def test_grid_search_matches_small_exhaustive_continuous_oracle():
    rng = np.random.default_rng(295)
    for _ in range(20):
        p, q = (curve(np.cumsum(rng.normal(size=(5, 2)), axis=0)) for _ in range(2))
        eps, budget = 2.0, Budget(100_000)
        actual = []
        _maximal_windows(p, q, eps, 0, budget, actual)
        feasible = []
        for a, b, c, d in product(range(5), repeat=4):
            if a < b and c < d:
                x, y = (curve(g.xy[start:end + 1]) for g, start, end in ((p, a, b), (q, c, d)))
                if FreeSpace(x, y, eps, budget).decide() is not None:
                    feasible.append((a, b, c, d))
        expected = {w for w in feasible if not any(
            v != w and v[0] <= w[0] and v[1] >= w[1] and v[2] <= w[2] and v[3] >= w[3]
            for v in feasible
        )}
        assert set(actual) == expected


def params_topology(**options):
    return {'source_nodes': ['u', 'v'], 'target_nodes': ['u', 'v'], **options}


def test_topology_1n_and_cut_reconstruction_with_reversed_storage():
    a = lines([[(0, 0), (4, 0), (4, 6)]], id=['a'], u=['s0'], v=['s1'])
    b = lines([[(0, 0), (4, 0)], [(4, 6), (4, 0)]],
              id=['first', 'last'], u=['t0', 't2'], v=['t1', 't1'])
    config = params(radius_m=.2, topology=params_topology())
    table, details = matching.match(a, b, config)
    assert set(table.orientation) == {'forward', 'reverse'}
    group, = details['topology']['groups']
    assert (group['source_feature_count'], group['target_feature_count']) == (1, 2)
    assert group['support_m'] == 10
    assert group['junctions'] == [{
        'source': {'kind': 'virtual_cut', 'feature_id': 'a', 'measure_m': 4.},
        'target': {'kind': 'node', 'node_id': 't1'},
    }]
    output, _ = matching.match_split(a, b, config)
    assert list(output.start_m) == [0, 4]
    assert list(output.end_m) == [4, 10]
    assert abs(output.length.sum() - a.length.iloc[0]) < 1e-9
    assert output.geometry.union_all().hausdorff_distance(a.geometry.iloc[0]) < 1e-9


def test_topology_mn_with_nonaligned_boundaries():
    a = lines([[(0, 0), (4, 0)], [(4, 0), (10, 0)]],
              id=['a', 'b'], u=['s0', 's1'], v=['s1', 's2'])
    b = lines([[(0, 0), (6, 0)], [(6, 0), (10, 0)]],
              id=['x', 'y'], u=['t0', 't1'], v=['t1', 't2'])
    table, details = matching.match(a, b, params(
        radius_m=.2, frechet_endpoint_step_m=.2, topology=params_topology()))
    assert set(zip(table.source_id, table.target_id)) == {('a', 'x'), ('b', 'x'), ('b', 'y')}
    top = details['topology']['groups'][0]
    assert (top['source_feature_count'], top['target_feature_count']) == (2, 2)
    assert top['source_support_m'] == pytest.approx(10)
    assert top['target_support_m'] == pytest.approx(10)


@pytest.mark.parametrize('case,reason', [
    ('gap', 'discontinuous_node_coordinates'),
    ('grade_separated', 'different_nodes'),
    ('unknown', 'unknown_node'),
    ('forbidden', 'forbidden_turn'),
    ('one_way', 'edge_direction'),
])
def test_topology_declared_restrictions_keep_pair_candidates(case, reason):
    a = lines([[(0, 0), (4, 0)], [(4, 0), (10, 0)]],
              id=['a', 'b'], u=['s0', 's1'], v=['s1', 's2'])
    join = 4.2 if case == 'gap' else 4.
    target_node = 'different' if case == 'grade_separated' else None if case == 'unknown' else 't1'
    b = lines([[(0, 0), (4, 0)], [(join, 0), (10, 0)]], id=['x', 'y'],
              u=['t0', target_node], v=['t1', 't2'],
              direction=['forward', 'reverse' if case == 'one_way' else 'forward'])
    options = {'target_direction': 'direction'}
    if case == 'forbidden':
        options['target_forbidden_turns'] = [['x', 'y']]
    table, details = matching.match(a, b, params(topology=params_topology(**options)))
    assert set(zip(table.source_id, table.target_id)) == {('a', 'x'), ('b', 'y')}
    assert not details['topology']['groups']
    assert reason in {item['reason'] for item in details['topology']['relations']}


def test_parallel_ambiguity_is_not_removed_by_topology():
    a = lines([[(0, 0), (10, 0)], [(10, 0), (10, 10)]],
              id=['main', 'branch'], u=['s0', 's1'], v=['s1', 's2'])
    b = lines([[(0, -.5), (10, -.5)], [(0, .5), (10, .5)], [(10, .5), (10, 10.5)]],
              id=['lower', 'upper', 'branch'], u=['t0', 't2', 't3'], v=['t1', 't3', 't4'])
    config = params(radius_m=.7, min_overlap_m=3, topology=params_topology())
    table, details = matching.match(a, b, config)
    assert set(table[table.source_id == 'main'].target_id) == {'lower', 'upper'}
    assert table[table.source_id == 'main'].ambiguous.all()
    group, = details['topology']['groups']
    assert {part['feature_id'] for part in group['target_path']} == {'upper', 'branch'}
    assert 'different_nodes' in {x['reason'] for x in details['topology']['relations']}
    again, repeated = matching.match(a.iloc[::-1], b.iloc[::-1], config)
    assert list(again.hypothesis_id) == list(table.hypothesis_id)
    assert repeated == details


def test_budget_and_same_pair_ambiguity_block_approved_transfer():
    a = lines([[(0, 0), (10, 0)]], id=['a'])
    b = lines([[(0, .25), (10, .25), (10, -.25), (0, -.25)]], id=['b'], name=['name'])
    config = params(radius_m=.35, min_overlap_m=4, approved_by='reviewer', source_sha256='s',
                    reference_sha256='r', selections={'a': 'b'}, transfer_fields={'new': 'name'})
    table, detail = matching.match(a, b, config)
    assert set(table.orientation) == {'forward', 'reverse'}
    assert table.ambiguous.all()
    assert detail['frechet']['endpoint_search_complete']
    with pytest.raises(ValueError, match='unique'):
        matching.match_transfer(a, b, config, ['s', 'r'])
    split, _ = matching.match_split(a, b, config)
    assert list(split.match_status) == ['ambiguous']
    assert list(split.target_ids) == ['["b"]']
    with pytest.raises(ValueError, match='stale'):
        matching.match_transfer(a, b, config, ['old', 'r'])

    short_budget = {**config, 'frechet_max_work': 3}
    _, detail = matching.match(a, b, short_budget)
    assert not detail['frechet']['endpoint_search_complete']
    with pytest.raises(ValueError, match='Incomplete'):
        matching.match_transfer(a, b, short_budget, ['s', 'r'])


def test_transfer_uses_original_geometry_and_cli_hashes_modules(tmp_path):
    import json

    a = lines([[(500000, 500000), (500010, 500000)]], id=['a'])
    b = lines([[(500000, 500000), (500010, 500000)]], id=['b'], name=['road'])
    config = params(min_overlap_m=4, analysis_crs=3857, approved_by='reviewer',
                    source_sha256='s', reference_sha256='r', selections={'a': 'b'},
                    transfer_fields={'new': 'name'})
    result, details = matching.match_transfer(a, b, config, ['s', 'r'])
    assert details['adopted']
    assert result.crs == a.crs
    assert result.geometry.equals(a.geometry)
    assert list(result.new) == ['road']

    src, dst = tmp_path / 'source.gpkg', tmp_path / 'target.gpkg'
    a.to_file(src)
    b.to_file(dst)
    run(tmp_path, 'frechet', 'match', src, params(), dst)
    record = json.loads((tmp_path / 'frechet' / 'record.json').read_text(encoding='utf-8'))
    assert record['status'] == 'hold'
    assert {'_frechet.py', '_conflation_topology.py'} <= set(record['implementation_sha256'])
