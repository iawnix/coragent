"""Bounded independent-point internal-coordinate scans with terminal-result continuation."""
import copy
import hashlib
import itertools
import math
from pathlib import Path
import subprocess

import numpy as np

from conformers import internal_value
from ensemble_material import canonical, checked, xyz_text
from material import object_fields
from path_contract import candidate_material, integer, material, positive, settings
from path_process import write_json


def axes_for(value, m):
    if not isinstance(value, list) or not 1 <= len(value) <= 2: raise ValueError('one or two scan axes required')
    axes = []; keys = set()
    for axis in value:
        object_fields(axis, ('kind', 'atoms', 'values', 'unit', 'tolerance'), 'scan axis')
        kind = axis.get('kind'); n = {'distance': 2, 'angle': 3, 'dihedral': 4}.get(kind)
        ids = axis.get('atoms')
        if not n or not isinstance(ids, list) or len(ids) != n or len(set(ids)) != n or any(i not in m['ids'] for i in ids): raise ValueError('axis needs distinct existing atom IDs')
        indexes = [m['ids'].index(i) for i in ids]; key = min(tuple(indexes), tuple(reversed(indexes)))
        if key in keys: raise ValueError('duplicate scan axis')
        keys.add(key)
        if axis.get('unit') != ('angstrom' if n == 2 else 'degree'): raise ValueError('axis unit must be angstrom or degree')
        positive(axis.get('tolerance'), 'axis tolerance')
        values = axis.get('values')
        if not isinstance(values, list) or not 1 <= len(values) <= 256 or any(type(v) not in (int,float) or not math.isfinite(v) for v in values): raise ValueError('finite bounded axis values required')
        if any((n == 2 and v <= .1) or (n == 3 and not 0 < v < 180) or (n == 4 and not -180 <= v <= 180) for v in values): raise ValueError('axis values outside supported ranges')
        if len(set(values)) != len(values): raise ValueError('duplicate scan values')
        if kind == 'dihedral' and len({v % 360.0 for v in values}) != len(values): raise ValueError('duplicate periodic dihedral values')
        if internal_value(m['coordinates'][indexes]) is None: raise ValueError('undefined initial internal coordinate')
        axes.append({**axis, 'indexes': indexes})
    if math.prod(len(a['values']) for a in axes) > 256: raise ValueError('scan grid exceeds 256 points')
    return axes


def measure(axes, xyz, targets):
    actual = [internal_value(np.asarray(xyz)[a['indexes']]) for a in axes]
    delta = [None if v is None else abs(v-t) for v,t in zip(actual, targets)]
    delta = [min(d, 360-d) if d is not None and a['kind'] == 'dihedral' else d for a,d in zip(axes, delta)]
    return actual, delta, all(d is not None and d <= a['tolerance'] for a,d in zip(axes, delta))


def seal(row):
    return canonical({k:v for k,v in row.items() if k != 'record_sha256'})


def _grid_shape(axes):
    return tuple(len(a['values']) for a in axes)


def _grid_coord(index, shape):
    if len(shape) == 1:
        return (index,)
    return divmod(index, shape[1])


def _grid_index(coord, shape):
    if len(shape) == 1:
        return coord[0]
    return coord[0] * shape[1] + coord[1]


def _axis_layout(axis):
    vals = axis['values']
    n = len(vals)
    if axis['kind'] != 'dihedral':
        order = sorted(range(n), key=lambda i: vals[i])
        span = (vals[order[-1]] - vals[order[0]]) if n > 1 else 1.0
        return {'order': order, 'rank': {pos: r for r, pos in enumerate(order)}, 'periodic': False, 'span': max(span, 1e-9)}
    angles = [v % 360.0 for v in vals]
    cyc = sorted(range(n), key=lambda i: angles[i])
    if n == 1:
        return {'order': cyc, 'rank': {cyc[0]: 0}, 'periodic': False, 'span': 360.0}
    gaps = [((angles[cyc[(j + 1) % n]] - angles[cyc[j]]) % 360.0) for j in range(n)]
    max_gap = max(gaps)
    max_gap_idx = gaps.index(max_gap)
    other_gaps = [g for j, g in enumerate(gaps) if j != max_gap_idx]
    periodic = n >= 3 and max_gap < 180.0 and max_gap < 1.5 * max(other_gaps)
    if periodic:
        order = cyc
        span = 360.0
    else:
        start = (max_gap_idx + 1) % n
        order = cyc[start:] + cyc[:start]
        span = max(360.0 - max_gap, 1e-9)
    return {'order': order, 'rank': {pos: r for r, pos in enumerate(order)}, 'periodic': periodic, 'span': span}


def _axis_neighbors(pos, layout):
    order = layout['order']
    n = len(order)
    r = layout['rank'][pos]
    if n == 1:
        return [], True
    if layout['periodic']:
        return [order[(r - 1) % n], order[(r + 1) % n]], False
    if r == 0:
        return [order[1]], True
    if r == n - 1:
        return [order[n - 2]], True
    return [order[r - 1], order[r + 1]], False


def _axis_coord_delta(axis, v1, v2):
    if axis['kind'] == 'dihedral':
        d = abs((v1 - v2) % 360.0)
        return min(d, 360.0 - d)
    return abs(v1 - v2)


def _rank_distance(c1, c2, layout):
    d = abs(layout['rank'][c1] - layout['rank'][c2])
    return min(d, len(layout['order']) - d) if layout['periodic'] else d


def _is_physical_boundary(index, shape, layouts):
    coord = _grid_coord(index, shape)
    return any(_axis_neighbors(c, layout)[1] for c, layout in zip(coord, layouts))


def _seed_for_point(index, rows, axes, shape, layouts, original_xyz, policy):
    if policy == 'independent':
        return original_xyz.copy(), {'kind': 'original_material'}
    succeeded = [r for r in rows if r['index'] != index and r.get('status') == 'succeeded' and r.get('material')]
    if not succeeded:
        return original_xyz.copy(), {'kind': 'original_material'}
    coord = _grid_coord(index, shape)
    cur_targets = rows[index]['targets']
    best_prev = min(
        succeeded,
        key=lambda r: (
            sum(_rank_distance(a, b, layout) for a, b, layout in zip(coord, _grid_coord(r['index'], shape), layouts)),
            round(sum((_axis_coord_delta(ax, t1, t2) / layout['span']) ** 2
                      for ax, t1, t2, layout in zip(axes, cur_targets, r['targets'], layouts)), 12),
            0 if r['index'] < index else 1,
            abs(r['index'] - index),
            r['index'],
        ),
    )
    return checked(best_prev['material'])['coordinates'].copy(), {'kind': 'previous_point', 'point_index': best_prev['index']}


def _interior_peaks(rows, shape, layouts):
    peaks = []
    for row in rows:
        if row.get('status') != 'succeeded':
            continue
        coord = _grid_coord(row['index'], shape)
        axis_nbrs = [_axis_neighbors(c, layout) for c, layout in zip(coord, layouts)]
        if any(is_bnd for _, is_bnd in axis_nbrs):
            continue
        neighbors = []
        for axis_idx, (nbr_positions, _) in enumerate(axis_nbrs):
            for nbr_pos in nbr_positions:
                nc = list(coord)
                nc[axis_idx] = nbr_pos
                neighbors.append(rows[_grid_index(tuple(nc), shape)])
        if all(n.get('status') == 'succeeded' and row['energy_hartree'] > n['energy_hartree'] for n in neighbors):
            peaks.append(row)
    return peaks


def _normalize_previous_policy(value):
    if value in ('sequential', 'independent'):
        return value, False
    if value == 'each_point_uses_original_geometry':
        return 'independent', True
    raise ValueError('previous scan result has unsupported seed_policy')


def scan(spec, output, backend, optimizer_factory, *, max_points=256):
    object_fields(spec, ('schema_version', 'material', 'settings', 'axes', 'seed_policy', 'previous', 'retry_failed'), 'scan input')
    if spec.get('schema_version') != 'chemical-scan-input/1': raise ValueError('chemical-scan-input/1 required')
    integer(max_points, 1, 256, 'max_points')
    if type(spec.get('retry_failed', False)) is not bool: raise ValueError('retry_failed must be boolean')
    seed_policy = spec.get('seed_policy', 'sequential')
    if seed_policy not in ('sequential', 'independent'):
        raise ValueError('seed_policy must be sequential or independent')
    m = material(spec['material']); s = settings(spec['settings'], backend); axes = axes_for(spec['axes'], m)
    shape = _grid_shape(axes)
    layouts = [_axis_layout(a) for a in axes]
    plan = {k:v for k,v in spec.items() if k not in ('previous','retry_failed')}
    plan['seed_policy'] = seed_policy
    plan_sha = canonical({'backend': backend, 'plan': plan})
    legacy_plan_sha = canonical({'backend': backend, 'plan': {k:v for k,v in plan.items() if k != 'seed_policy'}})
    targets = list(itertools.product(*(a['values'] for a in axes)))
    rows = [{'index': i, 'targets': list(t), 'status': 'pending'} for i,t in enumerate(targets)]
    previous = spec.get('previous')
    if previous is not None:
        if (not isinstance(previous, dict) or previous.get('schema_version') != 'chemical-scan-result/1'
                or previous.get('status') not in ('completed', 'partial', 'failed') or len(previous.get('points', [])) != len(rows)):
            raise ValueError('continuation requires a matching terminal collected scan result; running/unknown dispatch is not retryable')
        prev_policy, is_legacy_policy = _normalize_previous_policy(previous.get('seed_policy'))
        if prev_policy != seed_policy:
            raise ValueError(f'previous scan seed_policy ({previous.get("seed_policy")}) differs from requested seed_policy ({seed_policy})')
        expected_prev_sha = legacy_plan_sha if is_legacy_policy else plan_sha
        if previous.get('plan_sha256') != expected_prev_sha:
            raise ValueError('continuation requires a matching terminal collected scan result; running/unknown dispatch is not retryable')
        for i, old in enumerate(previous['points']):
            if old.get('index') != i or old.get('targets') != list(targets[i]) or old.get('record_sha256') != seal(old): raise ValueError('previous point binding differs')
            if old.get('status') not in ('succeeded','failed','pending'): raise ValueError('unknown point dispatch state cannot be replayed')
            if old['status'] == 'succeeded':
                reused = checked(old['material'])
                if reused['ids'] != m['ids'] or not measure(axes, reused['coordinates'], targets[i])[2]: raise ValueError('previous successful point geometry/constraints differ')
                if type(old.get('energy_hartree')) not in (int,float) or not math.isfinite(old['energy_hartree']) or not old.get('evidence') or not old.get('primary_sha256'): raise ValueError('previous successful point evidence missing')
                rows[i] = copy.deepcopy(old); rows[i]['reused_from_sha256'] = canonical(previous)
            elif old['status'] == 'failed' and not spec.get('retry_failed', False): rows[i] = copy.deepcopy(old)
    out = Path(output)
    if out.exists(): raise ValueError('new output directory required')
    optimizer = optimizer_factory(m, s)
    out.mkdir(parents=True)
    result = {'schema_version':'chemical-scan-result/1', 'plan_sha256':plan_sha, 'backend':backend, 'settings':s,
              'axes':axes, 'points':rows, 'status':'running', 'seed_policy':seed_policy,
              'source_material_sha256':m['sha256'], 'previous_sha256':canonical(previous) if previous else None,
              'scope':'Constrained candidate geometries and physical electronic energies; not saddle evidence or a free-energy surface'}
    def save():
        for r in rows: r['record_sha256'] = seal(r)
        write_json(out/'result.json', result)
    save(); executed = 0
    for row in rows:
        if row['status'] != 'pending' or executed >= max_points: continue
        seed_xyz, seed_source = _seed_for_point(row['index'], rows, axes, shape, layouts, m['coordinates'], seed_policy)
        row['status'] = 'running'; row['seed_source'] = seed_source; save(); executed += 1
        directory = out / f'points/{row["index"]:04d}'
        try:
            coords, energy, evidence = optimizer.optimize(seed_xyz, axes, row['targets'], directory)
            actual, deviation, satisfied = measure(axes, coords, row['targets'])
            derived = candidate_material(m, coords, {'operation':'relaxed_scan', 'plan_sha256':plan_sha, 'point_index':row['index'], 'targets':row['targets'], 'seed_source':seed_source})
            row.update(actual=actual, deviations=deviation, material=derived, energy_hartree=energy, evidence=evidence)
            if type(energy) not in (int,float) or not math.isfinite(energy): raise ValueError('physical electronic energy missing')
            if not satisfied: raise ValueError('optimized coordinates outside declared target tolerances')
            row['status'] = 'succeeded'
        except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            row.update(status='failed', error={'type':type(exc).__name__, 'reason':str(exc)})
            if isinstance(exc, InterruptedError): break
        finally:
            row['primary_sha256'] = {str(p.relative_to(out)):'sha256:'+hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(directory.rglob('*')) if p.is_file()}
            save()
    result['status'] = 'completed' if all(r['status']=='succeeded' for r in rows) else 'partial' if any(r['status']=='pending' for r in rows) else 'failed'
    passed = [r for r in rows if r['status']=='succeeded']
    if passed:
        peaks = _interior_peaks(rows, shape, layouts)
        if peaks:
            best = max(peaks, key=lambda r: r['energy_hartree'])
            kind = 'highest_interior_peak'
            is_peak = True
            is_boundary = False
            warning = None
        else:
            best = max(passed, key=lambda r: r['energy_hartree'])
            is_boundary = _is_physical_boundary(best['index'], shape, layouts)
            kind = 'highest_successful_sampled_point'
            is_peak = False
            warning = 'highest_point_is_on_scan_boundary_not_interior_peak' if is_boundary else 'no_strict_interior_peak_detected'
        candidate = checked(best['material'])
        (out/'candidate.xyz').write_text(xyz_text(candidate['atoms'],candidate['coordinates']))
        write_json(out/'candidate.material.json', candidate['value'])
        result['candidate'] = {
            'point_index': best['index'],
            'kind': kind,
            'is_interior_peak': is_peak,
            'is_boundary': is_boundary,
            'interior_peak_indices': [r['index'] for r in peaks],
            'validated_ts': False,
        }
        if warning is not None:
            result['candidate']['warning'] = warning
    result['executed_points'] = executed; save()
    return result
