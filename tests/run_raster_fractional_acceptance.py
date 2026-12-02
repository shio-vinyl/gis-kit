#!/usr/bin/env python3
"""Compare publication, numerical outputs, wall time and peak RSS against the scalar CLI (Linux)."""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

import geopandas as gpd
import numpy as np
import rasterio as rio
import shapely
from rasterio.windows import Window
from shapely.geometry import Point


OPERATIONS = ('zonal', 'allocate', 'rasterize', 'class_area', 'zonal_fill')


def fixture(root, size):
    source = root / 'grid.tif'
    transform = rio.transform.from_origin(0, size, 1, 1)
    with rio.open(source, 'w', driver='GTiff', width=size, height=size, count=1, tiled=True,
                  blockxsize=256, blockysize=256, dtype='int16', nodata=-99, crs='EPSG:26918',
                  transform=transform, compress='deflate') as ds:
        for _, window in ds.block_windows(1):
            rows = np.arange(window.row_off, window.row_off + window.height)
            cols = np.arange(window.col_off, window.col_off + window.width)
            values = rows[:, None] * 5 + cols * 3
            ds.write(np.where(values % 101 == 0, -99, values % 11).astype('int16'), 1, window=window)
    center = Point(0.5 * size + 0.17, 0.5 * size - 0.09)
    geometry = center.buffer(0.46 * size, quad_segs=48).difference(center.buffer(0.19 * size, quad_segs=32))
    vector = root / 'zones.gpkg'
    gpd.GeoDataFrame(dict(id=['z'], total=[1234567.89]), geometry=[geometry], crs='EPSG:26918').to_file(vector)
    return source, vector


def params(operation, vector, size):
    p = dict(vector=str(vector), id='id', method='fractional', block_size=256, max_intersections=size**2)
    if operation == 'zonal':
        p['histogram'] = True
    elif operation == 'allocate':
        p.update(method='area', total_field='total', quantity='total', assumption='redistribute_over_eligible_support')
    elif operation == 'rasterize':
        p.update(field='total', coverage='fractional', overlap='first')
    return p


def run(script, operation, source, spec, output):
    started = time.perf_counter()
    env = {**os.environ, 'OPENBLAS_NUM_THREADS': '1', 'GDAL_CACHEMAX': '32',
           'GIS_KIT_MEMORY_BUDGET': '512MiB', 'PYTHONDONTWRITEBYTECODE': '1'}
    with output.with_suffix('.log').open('wb') as log:
        process = subprocess.Popen([sys.executable, str(script), operation, str(source), '--params',
                                    str(spec), '--output', str(output)], env=env, stdout=log, stderr=log)
        _, status, usage = os.wait4(process.pid, 0)
        process.returncode = os.waitstatus_to_exitcode(status)
        if process.returncode != 0:
            raise RuntimeError(output.with_suffix('.log').read_text(encoding='utf-8'))
    return dict(seconds=time.perf_counter() - started, peak_rss_mib=usage.ru_maxrss / 1024)


def outputs_equal(old, new):
    old_record = json.loads((old / 'record.json').read_text(encoding='utf-8'))
    new_record = json.loads((new / 'record.json').read_text(encoding='utf-8'))
    if 'zones' in old_record and old_record['zones'] != new_record['zones']:
        raise AssertionError('Zone statistics differ')
    for artifact in old.glob('*.tif'):
        with rio.open(artifact) as a, rio.open(new / artifact.name) as b:
            assert (a.shape, a.count, a.transform, a.crs) == (b.shape, b.count, b.transform, b.crs)
            for row in range(0, a.height, 256):
                window = Window(0, row, a.width, min(256, a.height - row))
                np.testing.assert_array_equal(a.read(window=window), b.read(window=window))
                np.testing.assert_array_equal(a.read_masks(window=window), b.read_masks(window=window))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline', type=Path, help='Baseline checkout with the scalar scripts/raster.py')
    parser.add_argument('output', type=Path, help='New directory for inputs, bundles and results')
    parser.add_argument('--size', type=int, default=768)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--operations', nargs='+', choices=OPERATIONS, default=OPERATIONS)
    parser.add_argument('--candidate-only', action='store_true', help='Run large streaming cases without the scalar baseline')
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    source, vector = fixture(args.output, args.size)
    scripts = dict(baseline=args.baseline / 'scripts/raster.py',
                   candidate=Path(__file__).resolve().parents[1] / 'scripts/raster.py')
    results = {}
    for operation in args.operations:
        spec = args.output / f'{operation}.json'
        spec.write_text(json.dumps(params(operation, vector, args.size)), encoding='utf-8')
        records = {'baseline': [], 'candidate': []}
        for i in range(args.repeats):
            outputs = {mode: args.output / f'{operation}-{mode}-{i}' for mode in scripts}
            modes = ('candidate',) if args.candidate_only else tuple(scripts)[::(-1 if i % 2 else 1)]
            for mode in modes:
                records[mode].append(run(scripts[mode], operation, source, spec, outputs[mode]))
            if not args.candidate_only:
                outputs_equal(outputs['baseline'], outputs['candidate'])
        results[operation] = {mode: {key: statistics.median(row[key] for row in rows)
                                      for key in ('seconds', 'peak_rss_mib')}
                              for mode, rows in records.items() if rows}
        results[operation]['runs'] = records
        print(operation, results[operation], flush=True)
    report = dict(grid_size=args.size, python=sys.version, shapely=shapely.__version__,
                  numpy=np.__version__, rasterio=rio.__version__, results=results)
    (args.output / 'benchmark.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
