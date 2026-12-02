#!/usr/bin/env python3
"""Reproduce the #81 numerical, scale, and optional backend comparisons."""

import argparse
from itertools import combinations, permutations
import json
from math import factorial, lcm
import os
from pathlib import Path
import platform
import resource
import subprocess
import sys
import tempfile
from time import perf_counter

import numpy as np
from scipy import __version__ as scipy_version
from scipy.sparse import csr_matrix

from moran import Statistics, imhof_cdf
from terrain import corridor, graph_costs, randers, solve, walking_metric


ROOT = Path(__file__).resolve().parents[2]
TENSOR = np.array([[1.15, .52], [.52, 2.5]])
DRIFT = np.array([.4, .2])
VALUES = np.array([2, 8, 3, 7, 2, 1, 4, 9])
POINTS = np.array([[0, 0], [1, 0], [2, 0], [0, 1], [1, 1], [3, 1], [2, 2], [8, 8]])


def grid(n):
    spacing = 2 / (n-1)
    coords = (np.moveaxis(np.indices((n, n)), 0, -1) - n//2) * spacing
    return coords, (spacing, spacing)


def terrain_checks():
    circles = []
    ellipses = []
    for n in (41, 81, 161):
        coords, spacing = grid(n)
        mask = np.ones((n, n), bool)
        center = (n//2, n//2)
        radius = np.linalg.norm(coords, axis=-1)
        annulus = np.abs(radius - .75) <= spacing[0]
        flat, _ = solve(randers(mask.shape, .72**2 * np.eye(2)), mask, spacing, center)
        graph = graph_costs(np.zeros(mask.shape), np.zeros(mask.shape), spacing, center)
        circles.append({
            "grid": n,
            "fast_sweeping_max_relative_error": float(np.max(np.abs(flat[annulus]/(.72*radius[annulus])-1))),
            "eight_neighbor_max_relative_error": float(np.max(np.abs(graph[annulus]/(.72*radius[annulus])-1))),
        })

        metric = randers(mask.shape, TENSOR, DRIFT)
        result, _ = solve(metric, mask, spacing, center)
        centered = result - coords @ DRIFT
        ellipse_exact = np.sqrt(np.einsum("...i,ij,...j->...", coords, TENSOR, coords))
        time_contour = np.abs(ellipse_exact - .75) <= spacing[0]
        ellipses.append({
            "grid": n,
            "ellipse_max_relative_error": float(np.max(np.abs(centered[time_contour]/ellipse_exact[time_contour]-1))),
            "directed_max_relative_error": float(np.max(np.abs(
                result[annulus] / (ellipse_exact + coords @ DRIFT)[annulus] - 1
            ))),
        })

    assert circles[-1]["fast_sweeping_max_relative_error"] < .01
    assert circles[-1]["eight_neighbor_max_relative_error"] > .08
    for name, results in (("fast_sweeping_max_relative_error", circles),
                          ("ellipse_max_relative_error", ellipses),
                          ("directed_max_relative_error", ellipses)):
        assert np.all(np.diff([r[name] for r in results]) < 0), results
    assert ellipses[-1]["ellipse_max_relative_error"] < .035
    assert ellipses[-1]["directed_max_relative_error"] < .03

    planar = []
    for n in (41, 81, 161):
        coords, spacing = grid(n)
        mask = np.ones((n, n), bool)
        elevation = coords @ [.19, .24]
        friction = np.full(mask.shape, .18)
        metric = walking_metric(elevation, friction, spacing)
        start = (n//4, 3*n//8)
        end = (3*n//4, 5*n//8)
        forward, _, excess, discrepancy, cycles = corridor(metric, mask, spacing, start, end)
        delta = coords - coords[start]
        grade_distance = delta @ [.19, .24]
        distance = np.linalg.norm(delta, axis=-1)
        d = -1.9998
        break_grade = max(-.2125, -.95*.72/(1.9998-d))
        exact = .90*distance + np.maximum.reduce([
            6*grade_distance, 1.9998*grade_distance,
            d*grade_distance + (1.9998-d)*break_grade*distance,
        ])
        annulus = np.abs(distance - .35) <= spacing[0]
        planar.append({
            "grid": n, "forward_seconds": float(forward[end]), "exact_seconds": float(exact[end]),
            "ring_max_relative_error": float(np.max(np.abs(forward[annulus]/exact[annulus]-1))),
            "reverse_minus_forward_seconds": discrepancy, "minimum_excess_seconds": float(excess.min()),
            "sweep_cycles": cycles,
        })
    assert np.all(np.diff([r["ring_max_relative_error"] for r in planar]) < 0)
    assert planar[-1]["ring_max_relative_error"] < .07
    assert abs(planar[-1]["reverse_minus_forward_seconds"]) < .03

    heterogeneous = []
    previous = None
    for n in (31, 61, 121):
        coords, spacing = grid(n)
        row, col = np.moveaxis(coords, -1, 0)
        elevation = .16*row + .20*col + .07*np.sin(np.pi*row)*np.cos(np.pi*col) + .03*row**2
        friction = .04 + .30*np.exp(-12*((row+.2)**2 + (col-.05)**2))
        mask = np.ones((n, n), bool)
        start, end = (0, (n-1)//6), (n-1, 2*(n-1)//3)
        metric = walking_metric(elevation, friction, spacing)
        forward, _, excess, discrepancy, cycles = corridor(metric, mask, spacing, start, end)
        heterogeneous.append({
            "grid": n, "forward_seconds": float(forward[end]),
            "reverse_minus_forward_seconds": discrepancy, "minimum_excess_seconds": float(excess.min()),
            "sweep_cycles": cycles,
            "previous_grid_excess_max_abs_seconds": None if previous is None else
            float(np.max(np.abs(excess[::2, ::2] - previous))),
        })
        previous = excess
    assert np.all(np.diff([abs(r["reverse_minus_forward_seconds"]) for r in heterogeneous]) < 0)
    assert abs(heterogeneous[-1]["reverse_minus_forward_seconds"]) < .02
    assert (heterogeneous[-1]["previous_grid_excess_max_abs_seconds"]
            < heterogeneous[-2]["previous_grid_excess_max_abs_seconds"])
    assert abs(heterogeneous[-1]["minimum_excess_seconds"]) < .012
    mask = np.eye(3, dtype=bool)
    f, r, e, error, _ = corridor(randers(mask.shape, np.eye(2)), mask, (1, 1), (0, 0), (2, 2))
    assert np.isinf(f[-1, -1]) and np.isinf(r[0, 0]) and np.isnan(e).all() and error is None
    return dict(circle=circles, ellipses=ellipses, planar_walk=planar,
                heterogeneous_corridor=heterogeneous, corner_only_connection_blocked=True)


def fixture_graph():
    offset = POINTS[:, None, :] - POINTS[None, :, :]
    distance = np.square(offset).sum(axis=-1)
    return csr_matrix((distance > 0) & (distance <= 2))


def integer_reference(values, adjacency):
    """Slow exact integer oracle independent of floating-point implementation."""
    graph = adjacency.toarray()
    n = len(values)
    degree = graph.sum(axis=1)
    multiplier = lcm(*degree[degree > 0])
    edge = [(int(i), int(j), int(multiplier//degree[i])) for i, j in zip(*graph.nonzero())]
    centered = (n*values - values.sum()).tolist()

    def numerator(permuted):
        return sum(weight*permuted[i]*permuted[j] for i, j, weight in edge)

    obs = numerator(centered)
    above = sum(numerator(permuted) >= obs for permuted in permutations(centered))
    total = factorial(n)
    global_p = 2*min(above, total-above)/total
    exact = dict(global_p=global_p, local_p=np.full(n, np.nan), gi_p=np.full(n, np.nan))
    ranges = {key: np.full((n, 2), np.nan) for key in ("local_p", "gi_p")}
    for i, size in enumerate(degree):
        if size == 0:
            continue
        actual = values[graph[i]].sum()
        candidates = np.array([
            sum(subset) for subset in combinations(np.delete(values, i).tolist(), size)
        ])
        difference = candidates - actual
        signed = centered[i] * difference
        for key, sample in (("local_p", signed), ("gi_p", difference)):
            if key == "gi_p" and size == n-1:
                continue
            upper = np.mean(sample >= 0)
            exact[key][i] = 2*min(upper, 1-upper)
            strictly_above = np.mean(sample > 0)
            # Range if a backend rounds some exact ties below the observation.
            ends = [exact[key][i], 2*min(strictly_above, 1-strictly_above)]
            if strictly_above <= .5 <= upper:
                ends.append(1)
            ranges[key][i] = min(ends), max(ends)
    return exact, ranges


def p_errors(first, second):
    return {key: float(np.nanmax(np.abs(first[key] - second[key]))) for key in first}


def gaussian_reference(stats):
    rng = np.random.default_rng(71)
    repetitions = 200_000
    sample = rng.normal(size=(repetitions, stats.n))
    sample -= sample.mean(axis=1, keepdims=True)
    scale = stats.n / (~stats.island).sum()
    ratios = scale*np.sum(sample * (stats.weights@sample.T).T, axis=1) / np.square(sample).sum(axis=1)
    cdf = np.mean(ratios < stats.global_i)
    local = np.full(stats.n, np.nan)
    for i in np.flatnonzero(~stats.island):
        ids = np.arange(stats.n) != i
        sample = rng.normal(size=(repetitions, stats.n-1))
        sample -= sample.mean(axis=1, keepdims=True)
        observed = stats.z[ids]
        centered = observed - observed.mean()
        sample *= np.sqrt(np.square(centered).sum()/np.square(sample).sum(axis=1))[:, None]
        sample += observed.mean()
        neighbors = stats.weights[i, ids].toarray().ravel() > 0
        cdf_local = np.mean(sample[:, neighbors].sum(axis=1) < observed[neighbors].sum())
        local[i] = 2*min(cdf_local, 1-cdf_local)
    return dict(global_p=2*min(cdf, 1-cdf), local_p=local)


def lattice(size):
    n = size**2
    grid = np.arange(n).reshape(size, size)
    first = np.r_[grid[:-1].ravel(), grid[:, :-1].ravel()]
    second = np.r_[grid[1:].ravel(), grid[:, 1:].ravel()]
    rows, cols = np.r_[first, second], np.r_[second, first]
    adjacency = csr_matrix((np.ones(len(rows)), (rows, cols)), shape=(n, n))
    values = np.random.default_rng(5).lognormal(size=n)
    return values, adjacency


def spatial_checks():
    adjacency = fixture_graph()
    stats = Statistics(VALUES, adjacency)
    exact = stats.exact_permutation()
    oracle, _ = integer_reference(VALUES, adjacency)
    for key in exact:
        np.testing.assert_allclose(exact[key], oracle[key], atol=1e-14, rtol=0)
    small_mc = stats.permutation(999, 1298)
    large_mc = stats.permutation(99_999, 1298)
    errors = p_errors(exact, large_mc)
    assert max(errors.values()) < .012, errors
    assert max(errors.values()) < max(p_errors(exact, small_mc).values())
    for key, value in stats.permutation(241, 10, batch_size=7).items():
        np.testing.assert_array_equal(value, stats.permutation(241, 10, batch_size=64)[key])

    np.testing.assert_allclose(imhof_cdf([0, 1], .25), 1/3, atol=1e-8)
    gaussian = stats.gaussian_moran()
    gaussian_errors = p_errors(gaussian, gaussian_reference(stats))
    assert max(gaussian_errors.values()) < .01, gaussian_errors
    assert stats.island[-1] and np.isnan(large_mc["local_p"][-1]) and np.isnan(large_mc["gi_p"][-1])
    complete = np.ones((len(VALUES), len(VALUES))) - np.eye(len(VALUES))
    degenerate = Statistics(VALUES, complete)
    assert np.isnan(degenerate.permutation(99, 4)["gi_p"]).all()

    values, adjacency = lattice(150)
    started = perf_counter()
    result = Statistics(values, adjacency).permutation(999, 413)
    wall = perf_counter()-started
    assert np.isfinite(result["local_p"]).all() and np.isfinite(result["gi_p"]).all()
    return dict(
        exact_global_p=exact["global_p"], monte_carlo_999_global_p=small_mc["global_p"],
        monte_carlo_99999_global_p=large_mc["global_p"], monte_carlo_99999_max_abs_error=errors,
        gaussian_global_p=gaussian["global_p"], gaussian_200000_max_abs_error=gaussian_errors,
        sparse_scale=dict(n=len(values), edges=adjacency.nnz, permutations=999, wall_seconds=wall),
    )


def compare_grass(grass):
    import rasterio
    from rasterio.transform import from_origin, xy

    n = 41
    shape = (n, n)
    start, end = (20, 20), (28, 33)
    transform = from_origin(400_000, 3_000_000, 1, 1)
    flat = np.zeros(shape)
    mask = np.ones(shape, bool)
    model, _ = solve(randers(shape, .72**2 * np.eye(2)), mask, (1, 1), start)
    with tempfile.TemporaryDirectory(prefix="verify-finsler-grass-") as temp:
        work = Path(temp)
        for name in ("dem", "friction"):
            with rasterio.open(work/f"{name}.tif", "w", driver="GTiff", height=n, width=n,
                               count=1, crs="EPSG:32645", transform=transform,
                               dtype="float64", nodata=np.nan) as raster:
                raster.write(flat, 1)
                raster.set_band_unit(1, "m" if name == "dem" else "s/m")
        params = dict(
            start=list(xy(transform, *start)), end=list(xy(transform, *end)),
            walk_coeff=[.72, 6, 1.9998, -1.9998], slope_factor=-.2125, friction_lambda=1,
            corridor_extra_seconds=2, cost_assumptions="Synthetic comparison; friction is zero",
            vertical_unit="metre", vertical_datum="Synthetic", source_description="Synthetic",
        )
        parameter_file = work/"params.json"
        parameter_file.write_text(json.dumps(params), encoding="utf-8")
        subprocess.run([
            sys.executable, str(ROOT/"scripts/terrain-cost.py"), str(work/"dem.tif"),
            "--friction", str(work/"friction.tif"), "--params", str(parameter_file),
            "--grass", grass, "--output", str(work/"result"),
        ], check=True)
        record = json.loads((work/"result/record.json").read_text(encoding="utf-8"))
        with rasterio.open(work/"result/from_start.tif") as src:
            backend = src.read(1)
    control = graph_costs(flat, flat, (1, 1), start)
    np.testing.assert_allclose(backend, control, atol=1e-8, rtol=0)
    exact = .72*np.linalg.norm(np.asarray(end)-start)
    assert abs(model[end]-exact) < abs(backend[end]-exact)
    return dict(version=record["backend_version"].splitlines()[0], exact_seconds=exact,
                grass_seconds=float(backend[end]), continuous_seconds=float(model[end]),
                grass_vs_graph_max_abs_seconds=float(np.max(np.abs(backend-control))))


def run_pysal(python, values, adjacency, count):
    with tempfile.TemporaryDirectory(prefix="verify-finsler-pysal-") as temp:
        work = Path(temp)
        source = work/"input.json"
        output = work/"output.json"
        graph = {i: adjacency.indices[adjacency.indptr[i]:adjacency.indptr[i+1]].tolist()
                 for i in range(adjacency.shape[0])}
        source.write_text(json.dumps(dict(values=values.tolist(), neighbors=graph, permutations=count,
                                         seed=1298)), encoding="utf-8")
        env = dict(os.environ, NUMBA_DISABLE_JIT="1", HOME=str(work), PYSALDATA=str(work/"data"),
                   NUMBA_CACHE_DIR=str(work/"numba"), MPLCONFIGDIR=str(work/"mpl"))
        started = perf_counter()
        subprocess.run([python, str(ROOT/"scripts/_pysal_worker.py"), str(source), str(output)],
                       check=True, env=env)
        elapsed = perf_counter()-started
        return json.loads(output.read_text(encoding="utf-8")), elapsed


def compare_pysal(python):
    fixture = fixture_graph()
    small = Statistics(VALUES, fixture)
    esda_small, _ = run_pysal(python, VALUES, fixture, 9999)
    for ours, theirs in ((small.global_i, esda_small["global_I"]), (small.local_i, esda_small["local_I"]),
                         (small.local_quadrant, esda_small["local_quadrant"]),
                         (small.gi_star, esda_small["gi_star"]), (small.gi_z, esda_small["gi_z"])):
        np.testing.assert_allclose(ours, theirs, atol=1e-12)
    exact = small.exact_permutation()
    esda_p = {key: np.asarray(esda_small[key], float) for key in exact}
    esda_p["local_p"][small.island] = np.nan
    esda_p["gi_p"][small.island] = np.nan
    small_errors = p_errors(exact, esda_p)
    tolerance = .035  # Conservative Monte Carlo band at 9,999 repetitions.
    assert small_errors["global_p"] < tolerance
    _, tie_ranges = integer_reference(VALUES, fixture)
    for key, (lower, upper) in ((key, bounds.T) for key, bounds in tie_ranges.items()):
        valid = ~small.island
        assert np.all(esda_p[key][valid] >= lower[valid] - tolerance)
        assert np.all(esda_p[key][valid] <= upper[valid] + tolerance)
    max_delta_row = int(np.nanargmax(np.abs(exact["local_p"] - esda_p["local_p"])))

    values, adjacency = lattice(44)
    _, backend_elapsed = run_pysal(python, values, adjacency, 999)
    started = perf_counter()
    Statistics(values, adjacency).permutation(999, 1298)
    now_elapsed = perf_counter()-started
    return dict(versions={key: esda_small[key] for key in ("esda", "libpysal", "numpy")},
                fixed_label_p_max_abs_difference=small_errors,
                largest_local_moran_delta=dict(
                    row=max_delta_row, enumerated_p=float(exact["local_p"][max_delta_row]),
                    pysal_p=float(esda_p["local_p"][max_delta_row]),
                    exact_tie_range=tie_ranges["local_p"][max_delta_row].tolist(),
                ),
                speed_case=dict(n=len(values), edges=adjacency.nnz, permutations=999,
                                pysal_worker_seconds=backend_elapsed, sparse_in_process_seconds=now_elapsed,
                                worker_to_in_process_wall_ratio=backend_elapsed/now_elapsed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--grass", help="optional existing GRASS launcher")
    parser.add_argument("--pysal-python", help="optional existing PySAL Python interpreter")
    args = parser.parse_args()
    report = dict(versions=dict(python=platform.python_version(), numpy=np.__version__,
                                scipy=scipy_version, platform=platform.system()),
                  terrain=terrain_checks(), spatial=spatial_checks())
    if args.grass:
        report["grass_cross_check"] = compare_grass(args.grass)
    if args.pysal_python:
        report["pysal_cross_check"] = compare_pysal(args.pysal_python)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report["verifier_self_peak_rss_bytes"] = peak if sys.platform == "darwin" else 1024*peak
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
