"""Exact fractions, positive support, and fractional raster CLI regressions."""
from fractions import Fraction
from itertools import pairwise
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio as rio
import shapely
from rasterio.transform import from_origin
from rasterio.windows import Window
from rasterio.windows import transform as window_transform
from shapely.affinity import affine_transform
from shapely.geometry import MultiPoint, MultiPolygon, Point, Polygon, box

from test_analysis_extensions import raster, rcli, tif
from test_daily import frame, write
from _grid import windows
from _raster_coverage import check_cell_areas
from _raster_numeric import coverage


def grid(transform, height, width):
    return SimpleNamespace(transform=transform, width=width, height=height,
                           crs=rio.crs.CRS.from_epsg(26918))


def geos_reference(geometry, ds, size=None):
    weights = np.zeros((ds.height, ds.width))
    for win in windows(ds.width, ds.height, size or max(ds.width, ds.height)):
        transform = window_transform(win, ds.transform) if size else ds.transform
        r, c = np.mgrid[:int(win.height), :int(win.width)]
        x, y = transform * (c, r)
        x1, y1 = transform * (c + 1, r + 1)
        polygons = shapely.box(x, y1, x1, y)
        denominator = shapely.area(polygons) if size else abs(transform.determinant)
        weights[win.toslices()] = np.minimum(1, shapely.area(shapely.intersection(geometry, polygons)) / denominator)
    return weights


@pytest.mark.parametrize('transform', [from_origin(0, 32, 1, 1),
                                        from_origin(500000, 2500000, 0.1, 0.07),
                                        from_origin(1e9, 1e9, 0.013, 0.021)])
def test_world_coordinates_agree_with_geos_for_each_area_denominator(transform):
    outer = [(1, 3), (23, 2), (30.9, 22.3), (12.25, 31), (4, 28), (7, 9)]
    hole = [(10.2, 8.8), (17, 10), (16, 14), (10.5, 13)]
    geometry = MultiPolygon([Polygon(outer, [hole]), box(1.25, 12, 2, 14),
                             Polygon([(2, 31), (3, 28), (3, 29), (2.05, 31)])])
    geometry = affine_transform(geometry, [transform.a, 0, 0, -transform.e,
                                           transform.c + 0.137 * transform.a,
                                           transform.f + 31.917 * transform.e])
    ds = grid(transform, 32, 32)
    actual = coverage(geometry, ds, 'fractional', [ds.height * ds.width])
    reference = geos_reference(geometry, ds)
    np.testing.assert_allclose(actual, reference, rtol=0, atol=1e-12)
    np.testing.assert_array_equal(actual > 0, reference > 0)
    for size in (3, 7, 16, 256):
        actual.fill(0)
        for window, weights in raster.zonal_weights(ds, geometry, 'fractional', size):
            actual[window.toslices()] = weights
        reference = geos_reference(geometry, ds, size)
        np.testing.assert_allclose(actual, reference, rtol=0, atol=1e-12)
        np.testing.assert_array_equal(actual > 0, reference > 0)


def rational_clip_area(vertices, left, bottom, right, top):
    """Clipped shoelace oracle for convex input with coordinates stored in binary64."""
    polygon = [tuple(map(Fraction, xy)) for xy in vertices]
    for axis, limit, sign in ((0, left, 1), (0, right, -1), (1, bottom, 1), (1, top, -1)):
        limit = Fraction(limit)
        if not polygon:
            return Fraction(0)
        clipped = []
        for a, b in pairwise([polygon[-1], *polygon]):
            a_in = (a[axis] - limit) * sign >= 0
            b_in = (b[axis] - limit) * sign >= 0
            if a_in != b_in:
                t = (limit - a[axis]) / (b[axis] - a[axis])
                clipped.append(tuple(start + t * (stop - start) for start, stop in zip(a, b)))
            if b_in:
                clipped.append(b)
        polygon = clipped
    return abs(sum(a[0] * b[1] - a[1] * b[0]
                   for a, b in pairwise([polygon[-1], *polygon]))) / 2 if polygon else Fraction(0)


@pytest.mark.parametrize('size, thickness', [(64, 1e-12), (1024, 1e-14)])
def test_extremely_thin_diagonal_support_matches_rational_oracle(size, thickness):
    vertices = [(0.1, 0.2), (size - 0.1, size - 0.2),
                (size - 0.1, size - 0.2 + thickness), (0.1, 0.2 + thickness)]
    polygon = Polygon(vertices)
    ds = grid(from_origin(0, size, 1, 1), size, size)
    actual = coverage(polygon, ds, 'fractional', [size**2])
    reference = np.zeros((size, size))
    # The polygon lies strictly inside |x-y| < 1. Only these columns can have positive area.
    for y in range(size):
        for x in range(max(0, y - 1), min(size, y + 2)):
            reference[size - y - 1, x] = rational_clip_area(vertices, x, y, x + 1, y + 1)
    np.testing.assert_array_equal(actual > 0, reference > 0)
    np.testing.assert_allclose(actual, reference, rtol=0, atol=1e-12)


def test_cell_corner_contact_and_original_intersection_guard():
    ds = grid(from_origin(0, 4, 1, 1), 4, 4)
    vertices = [(0, 0), (4, 4), (4, 3)]
    geometry = Polygon(vertices)
    budget = [16]
    fractions = coverage(geometry, ds, 'fractional', budget)
    assert budget == [0]
    expected = np.array([[rational_clip_area(vertices, c, r, c + 1, r + 1) for c in range(4)]
                         for r in reversed(range(4))], dtype=float)
    np.testing.assert_allclose(fractions, expected, rtol=0, atol=1e-12)
    np.testing.assert_array_equal(fractions > 0, expected > 0)
    with pytest.raises(ValueError, match='max_intersections'):
        coverage(geometry, ds, 'fractional', [15])


@pytest.mark.parametrize('size', [None, 3])
def test_high_origin_sliver_clips_binary64_coordinates_before_measuring_support(size):
    transform = from_origin(1e9, 1e9, 0.013, 0.021)
    geometry = affine_transform(Polygon([(1, 3), (7, 9), (10, 3)]),
                                [transform.a, 0, 0, -transform.e, transform.c, transform.f + 32*transform.e])
    ds = grid(transform, 32, 32)
    actual = np.zeros((32, 32))
    if size is None:
        actual = coverage(geometry, ds, 'fractional', [1024])
    else:
        for window, weights in raster.zonal_weights(ds, geometry, 'fractional', size):
            actual[window.toslices()] = weights
    reference = geos_reference(geometry, ds, size)
    areas = []
    for r, c in np.argwhere((actual > 0) & (reference == 0)):
        col, row = int(c), int(r)
        cell_transform = transform
        if size is not None:
            c0, r0 = col // size * size, row // size * size
            cell_transform = window_transform(Window(c0, r0, size, size), transform)
            col, row = col - c0, row - r0
        x, y = cell_transform * (col, row)
        x1, y1 = cell_transform * (col + 1, row + 1)
        area = rational_clip_area(list(geometry.exterior.coords), x, y1, x1, y)
        denominator = abs(transform.determinant) if size is None else (x1 - x) * (y - y1)
        assert area > 0
        assert actual[r, c] == float(area / Fraction(denominator))
        areas.append(area)
    assert areas


def test_seeded_coincident_edges_and_vertices():
    rng = np.random.default_rng(425861)
    ds = grid(from_origin(0, 16, 1, 1), 16, 16)
    for _ in range(40):
        geometry = MultiPoint(rng.integers(-4, 20, (10, 2))).convex_hull
        actual = coverage(geometry, ds, 'fractional', [256])
        reference = geos_reference(geometry, ds)
        np.testing.assert_allclose(actual, reference, rtol=0, atol=1e-12)
        np.testing.assert_array_equal(actual > 0, reference > 0)


def test_zonal_crops_to_candidate_blocks_and_limits_tiles():
    ds = grid(from_origin(0, 8192, 1, 1), 8192, 8192)
    geometry = box(1024.5, 7000.5, 1600.25, 7042.75)
    windows_and_weights = raster.zonal_weights(ds, geometry, 'fractional', 1024)
    total = 0
    for window, weights in windows_and_weights:
        assert 1024 <= window.col_off < 1792 and window.row_off == 1024
        assert window.width <= 256 and window.height <= 256
        total += weights.sum()
    assert total == geometry.area


def test_zonal_rejects_collapsed_cells_before_skipping_blocks():
    transform = from_origin(1e12, 1e12, 0.000001, 0.000001)
    with pytest.raises(ZeroDivisionError, match='zero geometric area'):
        check_cell_areas(transform, 8, 8, 4)


@pytest.mark.parametrize('operation', ['zonal', 'allocate', 'rasterize', 'class_area', 'zonal_fill'])
def test_fractional_cli_preserves_nodata_and_area_contract(tmp_path, operation):
    values = np.array([[0, 2, 3, 4], [2, -99, 8, 3], [4, 8, 1, 5], [0, 0, 2, -99]])
    transform = from_origin(0, 4, 1, 1)
    geometry = Point(2.1, 2).buffer(1.95).difference(Point(2.1, 2).buffer(0.6))
    source = tif(tmp_path/'source.tif', values, transform)
    vector = write(tmp_path, 'zones', frame([geometry], id=['z'], value=[100]))
    p = dict(vector=str(vector), id='id', method='fractional', block_size=2, histogram=True)
    if operation == 'allocate':
        p.update(method='area', total_field='value', quantity='total', assumption='redistribute_over_eligible_support')
    if operation == 'rasterize':
        p.update(field='value', coverage='fractional', overlap='first')
    record = rcli(tmp_path, operation, operation, [source], p)
    fractions = geos_reference(geometry, grid(transform, 4, 4))
    valid = (fractions > 0) & (values != -99)
    weight = fractions[valid].sum()
    total = np.sum(values[valid] * fractions[valid])
    assert '_raster_coverage.py' in record['implementation_sha256']
    if operation == 'zonal':
        row, = record['zones']
        assert row['valid_pixels'] == valid.sum()
        assert row['min'] == values[valid].min()
        assert row['max'] == values[valid].max()
        assert row['weight'] == pytest.approx(weight)
        assert row['sum'] == pytest.approx(total)
        assert row['mean'] == pytest.approx(total / weight)
        assert row['histogram'] == pytest.approx({str(float(v)): fractions[valid & (values == v)].sum()
                                                  for v in np.unique(values[valid])})
    elif operation == 'class_area':
        row, = record['zones']
        assert row['valid_area_m2'] == pytest.approx(weight)
        assert row['raster_support_area_m2'] == pytest.approx(fractions.sum())
        assert sum(c['area_m2'] for c in row['classes']) == pytest.approx(weight)
    else:
        if operation == 'allocate':
            row, = record['zones']
            assert row['readback_total'] == pytest.approx(100, abs=row['tolerance'])
            expected = np.where(valid, 100 * fractions / weight, np.nan)
        elif operation == 'rasterize':
            expected = np.where(fractions > 0, fractions * 100, np.nan)
        else:
            expected = np.where(valid, total / weight, np.nan)
        with rio.open(tmp_path/operation/'result.tif') as ds:
            np.testing.assert_allclose(ds.read(1), expected, rtol=0, atol=1e-12)
