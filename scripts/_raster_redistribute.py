"""Windowed conservative remapping between north-up rasters in one projection."""
from contextlib import ExitStack
import hashlib
import math

import numpy as np
import rasterio as rio
from rasterio.windows import Window

import _raster_numeric as n
from _budget import budget as memory_budget, require
from _grid import positive_integer, windows


def _workspace(source, target, size):
    limit = memory_budget()
    axis_bytes = 192*(source.width+source.height+target.width+target.height)
    while True:
        source_cells = min(source.width, size)*min(source.height, size)
        target_cells = min(target.width, size)*min(target.height, size)
        estimate = axis_bytes+192*(source_cells+target_cells)
        if size == 1 or limit is None or estimate <= limit:
            break
        size //= 2
    require(estimate, basis='decoded_pixels', input=source.name)
    return size, target_cells


def _compensated_add(total, correction, value):
    # Small contributions must survive when many source tiles feed one cell.
    increment = value-correction
    updated = total+increment
    return updated, (updated-total)-increment


def _preflight(source, read, size, scale, xc, yc, x_coverage, y_coverage, budget):
    """Validate the entire source and account for unallocated mass independently."""
    total = np.zeros(2)
    correction = np.zeros_like(total)
    has_data = False
    for win in windows(source.width, source.height, size):
        rows, cols = win.toslices()
        data = read(win)
        valid = np.isfinite(data)
        if not valid.any():
            continue
        has_data = True
        mass = n._conserved_mass(data, valid, scale)
        budget[0] -= int(yc[rows] @ (valid @ xc[cols]))
        if budget[0] < 0:
            raise ValueError('Exceeded max_intersections guard')
        outside = np.maximum(0., 1.-y_coverage[rows, None]*x_coverage[None, cols])
        sums = np.array([math.fsum(mass.ravel()), math.fsum((mass*outside).ravel())])
        total, correction = _compensated_add(total, correction, sums)
    return float(total[0]), float(total[1]), has_data


def _source_interval(axis, slc):
    # Target cells and CSR source indices are sorted in raster order.
    lo, hi = axis.indptr[slc.start], axis.indptr[slc.stop]
    if lo == hi:
        return 0, 0
    return int(axis.indices[lo]), int(axis.indices[hi-1])+1


def _target_tile(win, x, y, size, scale, read, has_data):
    rows, cols = win.toslices()
    mass = np.zeros((int(win.height), int(win.width)))
    support = np.zeros_like(mass)
    if not has_data:
        return mass, support
    r0, r1 = _source_interval(y, rows)
    c0, c1 = _source_interval(x, cols)
    mass_correction = np.zeros_like(mass)
    support_correction = np.zeros_like(mass)
    for row in range(r0, r1, size):
        for col in range(c0, c1, size):
            height, width = min(size, r1-row), min(size, c1-col)
            yw = y[rows, row:row+height]
            xw = x[cols, col:col+width]
            if not yw.nnz or not xw.nnz:
                continue
            data = read(Window(col, row, width, height))
            valid = np.isfinite(data)
            if not valid.any():
                continue
            values = np.where(valid, data, 0.)*scale  # Validated during source preflight.
            mass, mass_correction = _compensated_add(mass, mass_correction, n._remap_axes(xw, yw, values))
            support, support_correction = _compensated_add(
                support, support_correction, n._remap_axes(xw, yw, valid.astype(float)))
    return mass, support


def redistribute_windows(datasets, selector, target, p, stage, budget):
    source = datasets[0]
    kind, src_area, dst_area = n._redistribution_units(source, target, p)
    scale = src_area if kind == 'density' else 1.
    size, capacity = _workspace(source, target, positive_integer(p.get('block_size', 256)))
    cache = positive_integer(p.get('gdal_cache_mb', 64))
    fmt = n.choice(p.get('format', 'GTiff'), ('GTiff', 'COG'))
    paths = [stage/'result.tif', stage/'coverage.tif']
    descriptions = [None, ['known_source_area_fraction']]
    dtype = np.dtype('float64')
    profile = dict(driver='GTiff', width=target.width, height=target.height, count=1, crs=target.crs,
                   transform=target.transform, dtype=dtype.name, nodata=np.nan, compress='deflate',
                   tiled=True, blockxsize=256, blockysize=256, BIGTIFF='IF_SAFER')
    expected = [hashlib.sha256(), hashlib.sha256()]
    known_pixels = 0
    assigned = correction = 0.

    def read(win):
        return n.read_operand(datasets, selector, p, 'redistribute', win)

    with rio.Env(GDAL_CACHEMAX=cache*1024**2, GDAL_NUM_THREADS='1'), ExitStack() as stack:
        x, xc, x_coverage = n._overlap_axis(source, target, 1)
        y, yc, y_coverage = n._overlap_axis(source, target, 0)
        original, unallocated, has_data = _preflight(source, read, size, scale, xc, yc, x_coverage, y_coverage, budget)
        writers = [stack.enter_context(rio.open(path, 'w', **profile)) for path in paths]
        writers[1].descriptions = tuple(descriptions[1])
        for win in windows(target.width, target.height, size):
            mass, support = _target_tile(win, x, y, size, scale, read, has_data)
            assigned, correction = _compensated_add(assigned, correction, math.fsum(mass.ravel()))
            touched = support > 0
            known_pixels += int(touched.sum())
            values = np.where(touched, mass/dst_area if kind == 'density' else mass, np.nan)
            coverage = np.where(touched, np.clip((support*src_area)/dst_area, 0., 1.), np.nan)
            for writer, digest, data in zip(writers, expected, (values, coverage)):
                encoded, valid, _, _ = n.encode(data, p)
                writer.write(encoded, window=win)
                digest.update(encoded.astype('<f8', copy=False).tobytes())
                digest.update(valid.tobytes())
        tolerance = n._conservation_tolerance(original, assigned, unallocated)
        stack.close()
        result, support = [
            n._readback_windows(path, target, fmt, size, capacity, expected[i],
                                1, dtype, description, known_pixels, 0.)
            for i, (path, description) in enumerate(zip(paths, descriptions))]
        with rio.open(paths[0]) as check:
            back = n.band_fsum(check, 1, capacity)*(dst_area if kind == 'density' else 1)
    summary = n._redistribution_summary(result, support, kind, original, assigned, unallocated, back, tolerance)
    summary['execution'] = dict(mode='windowed', block_size=size, max_window_pixels=capacity, gdal_cache_mb=cache,
                                memory_boundary='Bounded source and destination tiles; axis weights resident; codec blocks additional')
    return summary
