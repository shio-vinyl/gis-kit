"""Continuous TPS regression fixtures independent of native raster resampling."""
import numpy as np
import pytest
from rasterio.control import GroundControlPoint
from rasterio.transform import GCPTransformer
from shapely.geometry import LineString, Polygon, box

from test_professional import G
from _tps import Interval, PolygonDomain, TPS, VectorSampler, certify, radial, verify_certificate


BOUNDARY = np.array([(0, 0), (5, 0), (10, 0), (10, 5),
                     (10, 10), (5, 10), (0, 10), (0, 5)], dtype=float)


def grid(x, y):
    xx, yy = np.meshgrid(x, y)
    return np.column_stack((xx.ravel(), yy.ravel()))


def native(pixels, world):
    return GCPTransformer([GroundControlPoint(row=y + .5, col=x + .5, x=u, y=v)
                           for (x, y), (u, v) in zip(pixels, world)], tps=True)


def test_subgrid_fold_missed_by_previous_centered_difference_diagnostic():
    pixels = np.vstack((BOUNDARY, [(4.98, 5.01), (5.02, 5.01)]))
    world = pixels.copy()
    world[-2:, 0] += (.021, -.021)
    model = TPS(pixels, world)
    area = box(0, 0, 10, 10)
    sample = np.vstack((grid(np.arange(0, 10, 3), np.arange(0, 10, 3)), pixels))
    dx = model.forward(sample + [.5, 0]) - model.forward(sample - [.5, 0])
    dy = model.forward(sample + [0, .5]) - model.forward(sample - [0, .5])
    assert np.linalg.det(np.stack((dx, dy), axis=2)).min() > .56

    certificate = certify(model, area, 1, 200)
    assert certificate['status'] == 'fold'
    x, y = certificate['witness']['pixel']
    assert np.hypot(x - 5, y - 5.01) < .02
    assert certificate['witness']['signed_determinant_upper'] < 0
    assert np.linalg.det(model.relative([[x, y]], jacobian=True)[0]) < -.06
    assert verify_certificate(certificate, pixels, world, area)


def test_certificate_subdivision_dense_reference_and_replay():
    pixels = BOUNDARY
    x, y = pixels.T
    world = np.column_stack((x + .03*y*y, y))
    area = Polygon(box(0, 0, 10, 10).exterior.coords, [box(6, 6, 7, 7).exterior.coords])
    model = TPS(pixels, world)
    certificate = certify(model, area, 1, 3)
    assert certificate['status'] == 'certified'
    assert certificate['visited_cells'] > 1
    assert verify_certificate(certificate, pixels, world, area)

    points = grid(np.linspace(0, 10, 501), np.linspace(0, 10, 501))
    jac = np.concatenate([model.relative(chunk, jacobian=True) for chunk in np.array_split(points, 32)])
    assert np.linalg.det(jac).min() > .95
    assert np.linalg.cond(jac).max() < 3
    certificate['leaves'].pop()
    assert not verify_certificate(certificate, pixels, world, area)


def test_polygon_boundary_and_hole_exclusions():
    polygon = Polygon([(0, 0), (10, 0), (0, 10)], [box(1, 1, 2, 2).exterior.coords])
    domain = PolygonDomain(polygon)
    assert domain.covers(1, 1) and domain.covers(5, 5)
    assert not domain.covers(1.5, 1.5)
    assert domain.intersects_box((.5, .5, 2.5, 2.5))
    assert domain.intersects_box((1.5, 1.5, 2, 2))
    assert not domain.intersects_box((1.25, 1.25, 1.75, 1.75))
    assert not domain.intersects_box((6, 6, 9, 9))


def stable_model():
    x, y = BOUNDARY.T
    world = np.column_stack((400000 + 2*x + .022*y*y, 3000000 - 2*y))
    return world, TPS(BOUNDARY, world)


def test_newton_improves_roundtrip_and_exposes_unconverged_points():
    world, model = stable_model()
    points = grid(np.linspace(1, 9, 59), np.linspace(1, 9, 43))
    targets = model.relative(points)
    with native(BOUNDARY, world) as tr:
        initial = G.approximate_inverse(tr, targets + model.origin)
        restored, converged, residual = G.inverse(tr, targets, model, relative=True)
    assert np.max(np.linalg.norm(initial - points, axis=1)) > .005
    assert converged.all()
    assert np.max(np.linalg.norm(restored - points, axis=1)) < 5e-14
    assert np.max(residual) < 5e-14
    _, converged, residual = model.inverse(targets[:1], [[np.nan, 2]], relative=True)
    assert not converged[0] and np.isinf(residual[0])


@pytest.mark.parametrize('tolerance', [.01, .001])
def test_adaptive_target_chord_error_including_a_control(tolerance):
    _, model = stable_model()
    # The diagonal hits the bottom-middle control. Its TPS Hessian is
    # unbounded there, but the corresponding derivative is continuous.
    coords = [(0, 5), (5, 0), (10, 5)]
    sampler = VectorSampler(model, tolerance)
    transformed = sampler.geometry(LineString(coords))
    assert len(transformed.coords) > len(coords)
    assert 0 < sampler.max_bound <= tolerance
    t = np.linspace(0, 1, 10001)[:, None]
    samples = np.concatenate([(1 - t) * a + t * b for a, b in zip(coords, coords[1:])])
    dense = LineString(model.forward(samples))
    error = dense.hausdorff_distance(transformed)
    assert 0 < error <= sampler.max_bound < tolerance


def test_budget_exhaustion_holds_without_counterexample():
    x, y = BOUNDARY.T
    model = TPS(BOUNDARY, np.column_stack((x + .03*y*y, y)))
    certificate = certify(model, box(0, 0, 10, 10), 1, 3, max_cells=1)
    assert certificate['status'] == 'inconclusive'
    assert certificate['unresolved_cells'] == 4


def test_radial_interval_approaching_zero_encloses_negative_values():
    smallest = np.nextafter(0., 1.)
    bound = radial(Interval(0., 4 * smallest))
    interior = 2 * smallest * np.log(2 * smallest)
    assert bound.lo <= interior < 0 <= bound.hi
