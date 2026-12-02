"""Cross-ID correspondence first. No implicit geometry adoption or rubber sheeting."""
import hashlib
import json
import math
import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import Point,LineString
from shapely.ops import substring
from _daily import stable
from _metric import analysis_frames
from _cartography import positive,impacts
from _frechet import Budget, Curve, overlap
from _conflation_topology import topology


FRECHET_COLUMNS = [
    'hypothesis_id', 'orientation', 'frechet_distance_lower_m', 'frechet_distance_upper_m',
    'source_support_m', 'target_support_m', 'source_coverage', 'target_coverage',
    'endpoint_grid_h_m', 'threshold_status', 'search_incomplete',
]


def _chord_angle(part, target):
    a = np.subtract(part.coords[-1], part.coords[0])
    b = np.subtract(target.coords[-1], target.coords[0])
    denominator = np.linalg.norm(a) * np.linalg.norm(b)
    if not denominator:
        return None
    return math.degrees(math.acos(float(np.clip(abs(np.dot(a, b) / denominator), 0, 1))))


def _projected_overlap(g, h, radius, minimum, angle_limit):
    start, end = sorted(g.project(Point(h.coords[k])) for k in (0, -1))
    if end - start <= minimum:
        return
    part = substring(g, start, end)
    tstart, tend = sorted(h.project(Point(part.coords[k])) for k in (0, -1))
    if tend - tstart <= minimum:
        return
    target = substring(h, tstart, tend)
    angle = _chord_angle(part, target)
    shape = part.hausdorff_distance(target)
    if angle is not None and angle <= angle_limit and shape <= radius:
        yield (start, end, tstart, tend), angle, shape, {}


def _integer_option(p, name, default, minimum, maximum=None):
    value = p.get(name, default)
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f'Invalid {name}')
    return value


def _frechet_options(p, radius, factor):
    step = positive({'step': p.get('frechet_endpoint_step_m', radius * factor)}, 'step') / factor
    atol = positive({'atol': p.get('frechet_distance_atol_m', 1e-7)}, 'atol') / factor
    refinements = _integer_option(p, 'frechet_refinements', 1, 0, 12)
    vertices = _integer_option(p, 'frechet_max_grid_vertices', 2048, 2)
    budget = Budget(_integer_option(p, 'frechet_max_work', 2_000_000, 1))
    return step, refinements, atol, vertices, budget


def _frechet_overlaps(g, h, id_pair, radius, minimum, factor, options, pair_searches):
    origin = np.asarray(g.coords[0])
    source = Curve.from_xy(np.asarray(g.coords) - origin)
    options_atol = options[2]
    for orientation in ('forward', 'reverse'):
        coords = np.asarray(h.coords)
        target = Curve.from_xy((coords if orientation == 'forward' else coords[::-1]) - origin)
        windows, search = overlap(source, target, radius, minimum, *options)
        grid_h = search['grid_h']
        pair_searches.append({
            **id_pair, 'orientation': orientation, 'endpoint_search': search['endpoint_search'],
            'distance_evidence': search['distance_evidence'],
            'support_lower_m': search['support_lower'] * factor,
            'support_upper_m': search['support_upper'] * factor,
            'endpoint_grid_h_m': grid_h * factor if grid_h is not None else None,
        })
        for (start, end, tstart, tend), lower, upper in windows:
            if orientation == 'reverse':
                tstart, tend = target.length - tend, target.length - tstart
            end, tend = min(end, g.length), min(tend, h.length)
            part, target_part = substring(g, start, end), substring(h, tstart, tend)
            measures = (start, end, tstart, tend)
            token = [*id_pair.values(), orientation, *(x * factor for x in measures)]
            hypothesis_id = hashlib.sha256(json.dumps(token).encode('utf-8')).hexdigest()
            extra = {
                'hypothesis_id': hypothesis_id, 'orientation': orientation,
                'frechet_distance_lower_m': lower * factor,
                'frechet_distance_upper_m': upper * factor,
                'source_support_m': (end - start) * factor,
                'target_support_m': (tend - tstart) * factor,
                'source_coverage': (end - start) / g.length,
                'target_coverage': (tend - tstart) / h.length,
                'endpoint_grid_h_m': grid_h * factor if grid_h is not None else None,
                'threshold_status': 'boundary' if upper >= radius - options_atol else 'within',
            }
            yield measures, _chord_angle(part, target_part), part.hausdorff_distance(target_part), extra


def candidates(left, right, p, *, details=None):
    key = p['id']
    rkey = p.get('right_id', key)
    stable(left, key)
    stable(right, rkey)
    (a, b), factor = analysis_frames([left, right], p.get('analysis_crs'))
    a = a.sort_values(key, key=lambda x: x.astype(str)).reset_index(drop=True)
    b = b.sort_values(rkey, key=lambda x: x.astype(str)).reset_index(drop=True)
    if not a.geom_type.isin(['Point', 'LineString']).all() or not b.geom_type.isin(['Point', 'LineString']).all():
        raise ValueError('Matching requires Point or simple LineString; explode multipart explicitly')
    if any(not g.is_simple or (g.geom_type == 'LineString' and g.is_ring) for g in [*a.geometry, *b.geometry]):
        raise ValueError('Simple open lines required')
    radius = positive(p, 'radius_m') / factor
    minimum = positive(p, 'min_overlap_m', True) / factor
    method = p.get('line_method', 'projected')
    if method not in ('projected', 'frechet'):
        raise ValueError('Unknown line_method')
    if 'topology' in p and method != 'frechet':
        raise ValueError('Topology candidates require line_method=frechet')
    if method == 'projected':
        angle_limit = positive(p, 'max_angle_deg', True)
        if angle_limit > 90:
            raise ValueError('max_angle_deg must be at most 90')
    else:
        options = _frechet_options(p, radius, factor)

    limit = int(p.get('max_pairs', 100000))
    pair_searches = []
    rows = []
    by_source = {str(x): [] for x in a[key]}
    for _, row in a.iterrows():
        g = row.geometry
        for j in sorted(b.sindex.query(g.buffer(radius))):
            ref = b.iloc[j]
            h = ref.geometry
            if h.geom_type != g.geom_type:
                continue
            distance = g.distance(h)
            if distance > radius:
                continue
            attr = {f: bool(pd.notna(row[f]) and pd.notna(ref[t]) and row[f] == ref[t])
                    for f, t in p.get('attributes', {}).items()}
            if p.get('require_attributes', False) and not all(attr.values()):
                continue
            id_pair = {'source_id': str(row[key]), 'target_id': str(ref[rkey])}
            if g.geom_type == 'Point':
                evidence = [((None,) * 4, None, distance, {})]
            elif method == 'frechet':
                if len(pair_searches) >= 2 * limit:
                    raise ValueError('Fréchet search exceeds max_pairs before candidate enumeration completes')
                evidence = _frechet_overlaps(g, h, id_pair, radius, minimum, factor, options, pair_searches)
            else:
                evidence = _projected_overlap(g, h, radius, minimum, angle_limit)
            for measures, angle, shape, extra in evidence:
                start, end, tstart, tend = (x * factor if x is not None else None for x in measures)
                record = {
                    **id_pair, 'distance_m': distance * factor, 'shape_distance_m': shape * factor,
                    'angle_deg': angle, 'source_start_m': start, 'source_end_m': end,
                    'target_start_m': tstart, 'target_end_m': tend, 'attributes': attr,
                    'status': 'candidate', **extra,
                }
                rows.append(record)
                by_source[id_pair['source_id']].append(record)
                if len(rows) > limit:
                    raise ValueError('Matching exceeds max_pairs')
    if details is not None and method == 'frechet':
        unresolved = [x for x in pair_searches if _frechet_unresolved(x, minimum * factor)]
        details['frechet'] = {
            'kind': 'continuous_free_space', 'epsilon_m': radius * factor,
            'distance_atol_m': options[2] * factor, 'work_used': options[-1].used,
            'endpoint_search_complete': all(x['endpoint_search'] == 'complete' for x in pair_searches),
            'unresolved_source': sorted({x['source_id'] for x in unresolved}),
            'unresolved_target': sorted({x['target_id'] for x in unresolved}),
            'pairs': pair_searches,
        }
    return a, b, factor, rows, by_source


def _frechet_unresolved(pair, minimum):
    lower, upper = pair['support_lower_m'], pair['support_upper_m']
    # Subtraction of recovered arc lengths can differ from the length ceiling by a few ulps.
    equal_support = lower > minimum and upper - lower <= 8 * math.ulp(upper)
    return (pair['endpoint_search'] != 'complete' or pair['distance_evidence'] != 'complete'
            or (upper > minimum and not equal_support))


def match(left, right, p):
    details = {}
    a, b, factor, rows, groups = candidates(left, right, p, details=details)
    for group in groups.values():
        # Disjoint sections of the same line can have separate correspondences.
        for r in group:
            r['ambiguous'] = any(s is not r and (r['source_start_m'] is None or
                min(r['source_end_m'], s['source_end_m']) >
                max(r['source_start_m'], s['source_start_m']) + 1e-9) for s in group)
    columns = ['source_id', 'target_id', 'distance_m', 'shape_distance_m', 'angle_deg', 'source_start_m',
               'source_end_m', 'target_start_m', 'target_end_m', 'attributes', 'status', 'ambiguous']
    unresolved_source = set(details.get('frechet', {}).get('unresolved_source', ()))
    unresolved_target = set(details.get('frechet', {}).get('unresolved_target', ()))
    if 'frechet' in details:
        columns += FRECHET_COLUMNS
        for row in rows:
            row['search_incomplete'] = row['source_id'] in unresolved_source
    table = pd.DataFrame([{**r, 'attributes': json.dumps(r['attributes'], sort_keys=True)}
                          for r in rows], columns=columns)
    if 'topology' in p:
        details['topology'] = topology(a, b, p, rows, factor,
                                       geometry_complete=details['frechet']['endpoint_search_complete'])
    target_ids = {r['target_id'] for r in rows}
    semantics = ('continuous directed Fréchet threshold; finite endpoint-grid hypotheses; '
                 'distance, undirected chord angle, Hausdorff and attributes are separate evidence'
                 if 'frechet' in details else
                 'distance/undirected chord angle/overlap Hausdorff/attribute evidence; no probability or '
                 'automatic adoption; projected endpoint correspondence may reject strongly curved alternatives')
    return table, {
        **details, 'status': 'candidate', 'adopted': False,
        'unmatched': [k for k, v in groups.items() if not v and k not in unresolved_source],
        'unmatched_target': [str(x) for x in b[p.get('right_id', p['id'])]
                             if str(x) not in target_ids and str(x) not in unresolved_target],
        'analysis_crs': str(a.crs), 'semantics': semantics,
    }


def match_split(left, right, p):
    details = {}
    a, b, factor, rows, groups = candidates(left, right, p, details=details)
    key = p['id']
    if not a.geom_type.eq('LineString').all():
        raise ValueError('Split requires lines')
    columns = ['segment_id', 'source_id', 'start_m', 'end_m', 'target_ids', 'match_status', 'geometry']
    unresolved_source = set(details.get('frechet', {}).get('unresolved_source', ()))
    if 'frechet' in details:
        columns.extend(('hypothesis_ids', 'search_incomplete'))
    out = []
    for _, row in a.iterrows():
        g = row.geometry
        group = groups[str(row[key])]
        breaks = sorted({0., g.length, *(min(g.length, r[k] / factor)
                                        for r in group for k in ('source_start_m', 'source_end_m'))})
        for n, (start, end) in enumerate(zip(breaks, breaks[1:])):
            if end - start <= 1e-12:
                continue
            middle = (start + end) * factor / 2
            hits = [r for r in group if r['source_start_m'] <= middle <= r['source_end_m']]
            record = {
                'segment_id': json.dumps([str(row[key]), n]), 'source_id': str(row[key]),
                'start_m': start * factor, 'end_m': end * factor,
                'target_ids': json.dumps(sorted({r['target_id'] for r in hits})),
                'match_status': 'unmatched' if not hits else ('ambiguous' if len(hits) > 1 else 'candidate'),
                'geometry': substring(g, start, end),
            }
            if 'frechet' in details:
                record['hypothesis_ids'] = json.dumps(sorted(r['hypothesis_id'] for r in hits))
                record['search_incomplete'] = str(row[key]) in unresolved_source
            out.append(record)
    result = gpd.GeoDataFrame(out, columns=columns, geometry='geometry', crs=a.crs)
    for _, row in a.iterrows():
        parts = result[result.source_id == str(row[key])].geometry
        if (not math.isclose(parts.length.sum(), row.geometry.length, rel_tol=1e-12, abs_tol=1e-9)
                or row.geometry.hausdorff_distance(parts.union_all()) > 1e-9):
            raise ValueError('Segment reconstruction failed')
    if 'topology' in p:
        details['topology'] = topology(a, b, p, rows, factor,
                                       geometry_complete=details['frechet']['endpoint_search_complete'])
    return result, {
        **details, 'status': 'candidate', 'adopted': False, 'correspondences': rows,
        'source_length_m': float(a.length.sum() * factor),
        'output_length_m': float(result.length.sum() * factor),
        'semantics': 'cuts only source; all alternatives and unmatched intervals retained',
    }


def match_transfer(left, right, p, hashes):
    if not p.get('approved_by') or p.get('source_sha256') != hashes[0] or p.get('reference_sha256') != hashes[1]:
        raise ValueError('Missing or stale fingerprint-bound approval')
    details = {}
    a, b, factor, rows, groups = candidates(left, right, p, details=details)
    key = p['id']
    rkey = p.get('right_id', key)
    selections = p['selections']
    source_ids = set(a[key].astype(str))
    if not set(selections) <= source_ids:
        raise ValueError('Unknown selected source')
    if set(details.get('frechet', {}).get('unresolved_source', ())) & set(selections):
        raise ValueError('Incomplete Fréchet evidence for selected source')
    fields = p['transfer_fields']
    if set(fields) & set(a):
        raise ValueError('Transfer field collision')
    out = left.sort_values(key, key=lambda x: x.astype(str)).reset_index(drop=True).copy()
    for target, source in fields.items():
        if source not in b or source == b.geometry.name:
            raise ValueError('Unknown or geometry transfer field')
        out[target] = pd.Series([None] * len(out), dtype=object)
    adopted = []
    for i, row in a.iterrows():
        oid = str(row[key])
        if oid not in selections:
            continue
        tid = str(selections[oid])
        current = [r for r in groups[oid] if r['target_id'] == tid]
        if len(current) != 1:
            raise ValueError('Approved target is not a unique current candidate')
        candidate = current[0]
        if candidate.get('threshold_status') == 'boundary':
            raise ValueError('Unresolved Fréchet threshold for selected candidate')
        if row.geometry.geom_type == 'LineString' and (
                candidate['source_start_m'] > 1e-9
                or abs(candidate['source_end_m'] - row.geometry.length * factor) > 1e-9):
            raise ValueError('Partial match must be split and reviewed before attribute transfer')
        ref = b.loc[b[rkey].astype(str) == tid].iloc[0]
        for target, source in fields.items():
            out.at[i, target] = ref[source]
        adopted.append({'source_id': oid, 'target_id': tid, 'evidence': candidate})
    for target in fields:
        out[target] = out[target].convert_dtypes()
        if (pd.api.types.is_integer_dtype(out[target].dtype) and out[target].isna().any()
                and any(abs(int(v)) > 2**53 for v in out[target].dropna())):
            raise ValueError('Nullable large integers cannot be safely read back; prepare explicit string field')
    return out, {
        'adopted': True, 'approved_by': p['approved_by'],
        'adoption_scope': 'explicit attribute fields only; geometry unchanged', 'selections': adopted,
        'unmatched_or_unselected': sorted(source_ids - set(selections)),
    }


def edge_match(left,right,p):
    key=p['id'];rkey=p.get('right_id',key);stable(left,key);stable(right,rkey)
    (a,b),factor=analysis_frames([left,right],p.get('analysis_crs'));a=a.reset_index(drop=True);b=b.reset_index(drop=True)
    if not a.geom_type.eq('LineString').all() or not b.geom_type.eq('LineString').all():raise ValueError('Endpoint seam candidates require LineString')
    maximum=positive(p,'max_displacement_m',True)/factor;out=a.copy();changes=[];seen=set()
    for selection in p['endpoint_pairs']:
        oid,tid=str(selection['source_id']),str(selection['target_id']);end,tend=selection['source_end'],selection['target_end']
        if end not in (0,-1) or tend not in (0,-1) or (oid,end) in seen:raise ValueError('Unique endpoint selections required')
        seen.add((oid,end));indices=a.index[a[key].astype(str)==oid];refs=b[b[rkey].astype(str)==tid]
        if len(indices)!=1 or len(refs)!=1:raise ValueError('Unknown seam ID')
        i=indices[0];coords=list(out.geometry.iloc[i].coords);target=tuple(refs.iloc[0].geometry.coords[tend]);origin=tuple(a.geometry.iloc[i].coords[end])
        if Point(origin).distance(Point(target))>maximum:raise ValueError('Seam displacement exceeds limit')
        # Junction identity is geometric here: move all coincident source endpoints together.
        for j,g in enumerate(out.geometry):
            xy=list(g.coords)
            for k in (0,-1):
                if tuple(a.geometry.iloc[j].coords[k])==origin:xy[k]=target
            candidate=LineString(xy)
            if candidate.length==0 or not candidate.is_simple:raise ValueError('Seam creates collapsed or non-simple line')
            out.at[j,out.geometry.name]=candidate
        changes.append({'source_id':oid,'target_id':tid,'source_end':end,'target_end':tend})
    # Reject inconsistent approvals and new geometric intersections, including unsplit crossings.
    for selection in p['endpoint_pairs']:
        g=out[out[key].astype(str)==str(selection['source_id'])].iloc[0].geometry
        h=b[b[rkey].astype(str)==str(selection['target_id'])].iloc[0].geometry
        if tuple(g.coords[selection['source_end']])!=tuple(h.coords[selection['target_end']]):raise ValueError('Conflicting shared endpoint targets')
    for i,g in enumerate(out.geometry):
        for j in out.sindex.query(g):
            if j>i and not g.intersection(out.geometry.iloc[j]).equals(a.geometry.iloc[i].intersection(a.geometry.iloc[j])):
                old=a.geometry.iloc[i].intersection(a.geometry.iloc[j]);new=g.intersection(out.geometry.iloc[j])
                # A pre-existing shared endpoint may move; other changes require separate topology review.
                if old.geom_type!='Point' or new.geom_type!='Point' or not all(any(new.equals(Point(h.coords[k])) for k in (0,-1)) for h in (g,out.geometry.iloc[j])):raise ValueError('Seam changes crossing topology')
    return out,{'status':'candidate','adopted':False,'endpoint_pairs':changes,'impacts':impacts(a,out,factor,key),'semantics':'explicit endpoint pairs; coincident source junction endpoints move together; use cleanup_adopt for reviewed geometry'}
