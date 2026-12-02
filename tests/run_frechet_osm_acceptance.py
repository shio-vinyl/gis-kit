#!/usr/bin/env python3
"""Check controlled conflation cases on the pinned GraphHopper Berlin OSM fixture."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import sys
from xml.etree import ElementTree

import geopandas as gpd
from pyproj import Transformer
from shapely.geometry import LineString

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from _conflation import match, match_split


SHA256 = '3c169ff803060d5ed8634563e055e9dcb28c3d58aa234bcdb5b3ce78af9a2b5e'


def check(path):
    content = path.read_bytes()
    if content.startswith(b'\x1f\x8b'):
        content = gzip.decompress(content)
    assert hashlib.sha256(content).hexdigest() == SHA256, 'Unexpected Berlin OSM fixture'
    root = ElementTree.fromstring(content)
    project = Transformer.from_crs(4326, 32633, always_xy=True)
    nodes = {n.get('id'): project.transform(float(n.get('lon')), float(n.get('lat')))
             for n in root.findall('node')}
    ways = {w.get('id'): ([n.get('ref') for n in w.findall('nd')],
                         {t.get('k'): t.get('v') for t in w.findall('tag')})
            for w in root.findall('way')}

    def road(identifier, refs, reverse=False):
        if reverse:
            refs = refs[::-1]
        return {'id': identifier, 'u': refs[0], 'v': refs[-1],
                'direction': 'reverse' if reverse else 'forward',
                'geometry': LineString([nodes[ref] for ref in refs])}

    options = {
        'id': 'id', 'analysis_crs': 'EPSG:32633', 'line_method': 'frechet',
        'frechet_refinements': 0,
        'topology': {'source_nodes': ['u', 'v'], 'target_nodes': ['u', 'v'],
                     'source_direction': 'direction', 'target_direction': 'direction'},
    }

    # Three actual Großer Stern ring ways, audited against the declared OSM nodes.
    ring = ('30806884', '30806885', '30194724')
    distractors = ('4400154', '206170872', '4413638', '154879575', '206170867')
    first, middle, last = (ways[identifier][0] for identifier in ring)
    assert first[-1] == middle[0] == '3366747771'
    assert middle[-1] == last[0] == '3087286154'
    assert all(ways[identifier][1]['oneway'] == 'yes' for identifier in (*ring, *distractors))
    source = gpd.GeoDataFrame([road('ring', first + middle[1:] + last[1:])], crs=32633)
    target = gpd.GeoDataFrame(
        [road(identifier, ways[identifier][0], reverse=identifier == ring[1])
         for identifier in (*ring, *distractors)], crs=32633)
    ring_params = {**options, 'radius_m': .2, 'min_overlap_m': 8, 'frechet_endpoint_step_m': 1}
    table, details = match(source, target, ring_params)
    assert dict(zip(table.target_id, table.orientation)) == dict(zip(ring, ('forward', 'reverse', 'forward')))
    assert len(table) == 3 and not table.search_incomplete.any()
    assert details['topology']['status'] == 'complete'
    best = details['topology']['groups'][0]
    assert (best['source_feature_count'], best['target_feature_count']) == (1, 3)
    assert [part['feature_id'] for part in best['target_path']] == list(ring)
    assert [join['target']['node_id'] for join in best['junctions']] == ['3366747771', '3087286154']
    segments, _ = match_split(source, target, ring_params)
    original = source.geometry.iloc[0]
    length_error = abs(segments.length.sum() - original.length)
    shape_error = original.hausdorff_distance(segments.geometry.union_all())
    assert len(segments) == 3 and length_error < 1e-9 and shape_error < 1e-9

    # Opposite one-way carriageways parallel to one another east of the same ring.
    main = ways['206170874'][0][2:8]
    opposite = ways['340498991'][0][1:10]
    for identifier in ('206170874', '340498991'):
        assert ways[identifier][1]['oneway'] == 'yes'
        assert ways[identifier][1]['name'] == 'Straße des 17. Juni'
    assert main[3] == '414959615' and main[0] == '1437263608' and main[-1] == '1343913793'
    assert opposite[0] == '1343913755' and opposite[-1] == '1437263610'
    source = gpd.GeoDataFrame([road('eastbound', main)], crs=32633)
    target = gpd.GeoDataFrame([road('206170874-a', main[:4]), road('206170874-b', main[3:]),
                               road('340498991', opposite)], crs=32633)
    table, details = match(source, target, {**options, 'radius_m': 17, 'min_overlap_m': 45,
                                            'frechet_endpoint_step_m': 10})
    assert len(table) == 3 and table.ambiguous.all() and not table.search_incomplete.any()
    alternative, = table[table.target_id == '340498991'].itertuples(index=False)
    assert alternative.orientation == 'reverse'
    chain, = details['topology']['groups']
    assert (chain['source_feature_count'], chain['target_feature_count']) == (1, 2)
    assert [part['feature_id'] for part in chain['target_path']] == ['206170874-a', '206170874-b']
    assert any(x['reason'] == 'edge_direction' for x in details['topology']['relations'])
    return {
        'osm_sha256': SHA256,
        'ring': {'audited_way_ids': ring, 'unmatched_adjacent_way_ids': distractors,
                 'group_support_m': best['support_m'], 'split_length_error_m': length_error,
                 'split_hausdorff_error_m': shape_error},
        'parallel': {'group_support_m': chain['support_m'], 'pair_candidates': len(table),
                     'opposite_way_frechet_upper_m': alternative.frechet_distance_upper_m},
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('osm_file', type=Path, help='GraphHopper berlin-siegessaeule.osm.gz or its XML')
    print(json.dumps(check(parser.parse_args().osm_file), indent=2))
