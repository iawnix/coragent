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
from path_contract import candidate_material, check_candidate_template, integer, material, positive, settings
from path_process import write_json


def _dihedral_arc_offset(value, start):
    offset = (value - start) % 360.0
    return 0.0 if abs(offset - 360.0) <= 1e-9 else offset


def axes_for(value, m):
    if not isinstance(value, list) or not 1 <= len(value) <= 2: raise ValueError('one or two scan axes required')
    axes = []; keys = set()
    for axis in value:
        kind = axis.get('kind') if isinstance(axis, dict) else None
        allowed_fields = ('kind', 'atoms', 'values', 'unit', 'tolerance', 'periodic', 'arc') if kind == 'dihedral' else ('kind', 'atoms', 'values', 'unit', 'tolerance')
        object_fields(axis, allowed_fields, 'scan axis')
        n = {'distance': 2, 'angle': 3, 'dihedral': 4}.get(kind)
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
        if kind == 'dihedral':
            if len({v % 360.0 for v in values}) != len(values): raise ValueError('duplicate periodic dihedral values')
            periodic = axis.get('periodic', False)
            if type(periodic) is not bool: raise ValueError('dihedral axis periodic must be boolean')
            arc = axis.get('arc')
            if arc is not None:
                if periodic:
                    raise ValueError('dihedral axis cannot set both periodic=true and arc')
                if (not isinstance(arc, list) or len(arc) != 2
                        or any(type(v) not in (int, float) or not math.isfinite(v) or not -180 <= v <= 180 for v in arc)):
                    raise ValueError('dihedral arc must be [start, end] angles in [-180, 180]')
                arc_span = (arc[1] - arc[0]) % 360.0
                if arc_span <= 1e-9:
                    raise ValueError('dihedral arc start and end must define a non-zero span')
                if any(_dihedral_arc_offset(v, arc[0]) > arc_span + 1e-9 for v in values):
                    raise ValueError('dihedral scan value lies outside declared arc')
            if periodic:
                if len(values) < 3:
                    raise ValueError('periodic dihedral scan requires at least 3 distinct values')
                angles = sorted(v % 360.0 for v in values)
                max_gap = max((angles[(j + 1) % len(angles)] - angles[j]) % 360.0 for j in range(len(angles)))
                if max_gap >= 180.0:
                    raise ValueError('periodic dihedral scan cannot bridge an unsampled gap of 180 degrees or more')
        if internal_value(m['coordinates'][indexes]) is None: raise ValueError('undefined initial internal coordinate')
        entry = {**axis, 'indexes': indexes}
        if kind == 'dihedral':
            entry['periodic'] = bool(axis.get('periodic', False))
        axes.append(entry)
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
        return {'order': order, 'rank': {pos: r for r, pos in enumerate(order)}, 'periodic': False,
                'span': max(span, 1e-9), 'arc_origin': None, 'arc_info': None}
    angles = [v % 360.0 for v in vals]
    cyc = sorted(range(n), key=lambda i: angles[i])
    arc = axis.get('arc')
    periodic = bool(axis.get('periodic', False))
    if n == 1:
        info = {'mode': 'explicit_arc', 'start': arc[0], 'end': arc[1], 'span_degrees': (arc[1] - arc[0]) % 360.0, 'ambiguous': False} if arc is not None else {'mode': 'inferred_arc', 'start': vals[0], 'end': vals[0], 'ambiguous': False}
        origin = arc[0] % 360.0 if arc is not None else angles[0]
        return {'order': cyc, 'rank': {cyc[0]: 0}, 'periodic': False, 'span': 360.0, 'arc_origin': origin, 'arc_info': info}
    if periodic:
        return {'order': cyc, 'rank': {pos: r for r, pos in enumerate(cyc)}, 'periodic': True,
                'span': 360.0, 'arc_origin': None, 'arc_info': {'mode': 'periodic'}}
    if arc is not None:
        start, end = arc
        arc_span = (end - start) % 360.0
        order = sorted(range(n), key=lambda i: _dihedral_arc_offset(vals[i], start))
        sampled_span = _dihedral_arc_offset(vals[order[-1]], start) - _dihedral_arc_offset(vals[order[0]], start)
        info = {
            'mode': 'explicit_arc',
            'start': start,
            'end': end,
            'span_degrees': arc_span,
            'cut_between': [vals[order[-1]], vals[order[0]]],
            'ambiguous': False,
        }
        return {'order': order, 'rank': {pos: r for r, pos in enumerate(order)}, 'periodic': False,
                'span': max(sampled_span, 1e-9), 'arc_origin': start % 360.0, 'arc_info': info}
    gaps = [((angles[cyc[(j + 1) % n]] - angles[cyc[j]]) % 360.0) for j in range(n)]
    max_gap = max(gaps)
    max_gap_indices = [j for j, g in enumerate(gaps) if abs(g - max_gap) <= 1e-9]
    if len(max_gap_indices) == 1:
        start_idx = (max_gap_indices[0] + 1) % n
        order = cyc[start_idx:] + cyc[:start_idx]
        cut_gap = max_gap
        interior_gaps = [g for j, g in enumerate(gaps) if j != max_gap_indices[0]]
        max_interior_gap = max(interior_gaps) if interior_gaps else 0.0
        ambiguous = n >= 3 and cut_gap < 180.0 and max_interior_gap > 0.5 * cut_gap
    else:
        # Tied maximum gaps (e.g. evenly spaced full-circle angles without periodic=True):
        # keep open boundaries in signed [-180, 180] coordinate order rather than closing the loop.
        order = sorted(range(n), key=lambda i: vals[i])
        cut_gap = (angles[order[0]] - angles[order[-1]]) % 360.0
        interior_gaps = [((angles[order[j + 1]] - angles[order[j]]) % 360.0) for j in range(n - 1)]
        max_interior_gap = max(interior_gaps) if interior_gaps else 0.0
        ambiguous = n >= 3
    info = {
        'mode': 'inferred_arc',
        'start': vals[order[0]],
        'end': vals[order[-1]],
        'cut_between': [vals[order[-1]], vals[order[0]]],
        'cut_gap_degrees': cut_gap,
        'max_interior_gap_degrees': max_interior_gap,
        'ambiguous': ambiguous,
    }
    return {'order': order, 'rank': {pos: r for r, pos in enumerate(order)}, 'periodic': False,
            'span': max(360.0 - cut_gap, 1e-9), 'arc_origin': angles[order[0]], 'arc_info': info}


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


def _axis_coord_delta(axis, v1, v2, layout=None):
    if axis['kind'] == 'dihedral':
        if layout is not None and not layout['periodic'] and layout.get('arc_origin') is not None:
            origin = layout['arc_origin']
            return abs(_dihedral_arc_offset(v1, origin) - _dihedral_arc_offset(v2, origin))
        d = abs((v1 - v2) % 360.0)
        return min(d, 360.0 - d)
    return abs(v1 - v2)


def _rank_distance(c1, c2, layout):
    d = abs(layout['rank'][c1] - layout['rank'][c2])
    return min(d, len(layout['order']) - d) if layout['periodic'] else d


def _is_physical_boundary(index, shape, layouts, varying_axes):
    if not varying_axes:
        return True
    coord = _grid_coord(index, shape)
    return any(_axis_neighbors(coord[i], layouts[i])[1] for i in varying_axes)


def _actual_bracketed_on_axis(axis, left_row, row, right_row, axis_idx):
    a_left = (left_row.get('actual') or [None] * (axis_idx + 1))[axis_idx]
    a_mid = (row.get('actual') or [None] * (axis_idx + 1))[axis_idx]
    a_right = (right_row.get('actual') or [None] * (axis_idx + 1))[axis_idx]
    if a_left is None or a_mid is None or a_right is None:
        return False
    if axis['kind'] != 'dihedral':
        return a_left < a_mid < a_right
    t_left = left_row['targets'][axis_idx]
    t_mid = row['targets'][axis_idx]
    t_right = right_row['targets'][axis_idx]
    t_lm = (t_mid - t_left) % 360.0
    t_mr = (t_right - t_mid) % 360.0
    d_left = ((a_left - t_left + 180.0) % 360.0) - 180.0
    d_mid = ((a_mid - t_mid + 180.0) % 360.0) - 180.0
    d_right = ((a_right - t_right + 180.0) % 360.0) - 180.0
    return d_left < (t_lm + d_mid) < (t_lm + t_mr + d_right)


def _unwrapped_actual(row, axis, layout, axis_idx):
    val = (row.get('actual') or [None] * (axis_idx + 1))[axis_idx]
    if val is None:
        return None
    if axis['kind'] != 'dihedral':
        return val
    origin = layout['arc_origin']
    target = row['targets'][axis_idx]
    t_u = _dihedral_arc_offset(target, origin)
    d = ((val - target + 180.0) % 360.0) - 180.0
    return t_u + d


def _is_actual_slice_boundary(row, passed, axes, shape, layouts, varying_axes):
    coord = _grid_coord(row['index'], shape)
    for axis_idx in varying_axes:
        if layouts[axis_idx]['periodic']:
            continue
        val = _unwrapped_actual(row, axes[axis_idx], layouts[axis_idx], axis_idx)
        if val is None:
            continue
        slice_vals = []
        for r in passed:
            if not all(_grid_coord(r['index'], shape)[k] == coord[k] for k in range(len(shape)) if k != axis_idx):
                continue
            u = _unwrapped_actual(r, axes[axis_idx], layouts[axis_idx], axis_idx)
            if u is not None:
                slice_vals.append(u)
        if len(slice_vals) > 1 and (val <= min(slice_vals) or val >= max(slice_vals)):
            return True
    return False


def _has_actual_bracketing_issue(row, rows, axes, shape, layouts, varying_axes):
    coord = _grid_coord(row['index'], shape)
    for axis_idx in varying_axes:
        nbr_positions, is_bnd = _axis_neighbors(coord[axis_idx], layouts[axis_idx])
        if is_bnd or len(nbr_positions) != 2:
            continue
        left_nc = list(coord); left_nc[axis_idx] = nbr_positions[0]
        right_nc = list(coord); right_nc[axis_idx] = nbr_positions[1]
        left_row = rows[_grid_index(tuple(left_nc), shape)]
        right_row = rows[_grid_index(tuple(right_nc), shape)]
        if left_row.get('status') == 'succeeded' and right_row.get('status') == 'succeeded':
            if not _actual_bracketed_on_axis(axes[axis_idx], left_row, row, right_row, axis_idx):
                return True
    return False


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
            round(sum((_axis_coord_delta(ax, t1, t2, layout) / layout['span']) ** 2
                      for ax, t1, t2, layout in zip(axes, cur_targets, r['targets'], layouts)), 12),
            0 if r['index'] < index else 1,
            abs(r['index'] - index),
            r['index'],
        ),
    )
    return checked(best_prev['material'])['coordinates'].copy(), {'kind': 'previous_point', 'point_index': best_prev['index']}


def _interior_peaks(rows, axes, shape, layouts, varying_axes):
    if not varying_axes:
        return []
    peaks = []
    for row in rows:
        if row.get('status') != 'succeeded':
            continue
        coord = _grid_coord(row['index'], shape)
        axis_nbrs = [(axis_idx, *_axis_neighbors(coord[axis_idx], layouts[axis_idx])) for axis_idx in varying_axes]
        if any(is_bnd for _, _, is_bnd in axis_nbrs):
            continue
        valid = True
        for axis_idx, nbr_positions, _ in axis_nbrs:
            left_nc = list(coord); left_nc[axis_idx] = nbr_positions[0]
            right_nc = list(coord); right_nc[axis_idx] = nbr_positions[1]
            left_row = rows[_grid_index(tuple(left_nc), shape)]
            right_row = rows[_grid_index(tuple(right_nc), shape)]
            if (left_row.get('status') != 'succeeded' or right_row.get('status') != 'succeeded'
                    or not (row['energy_hartree'] > left_row['energy_hartree'] and row['energy_hartree'] > right_row['energy_hartree'])
                    or not _actual_bracketed_on_axis(axes[axis_idx], left_row, row, right_row, axis_idx)):
                valid = False
                break
        if valid:
            peaks.append(row)
    return peaks


def _normalize_previous_policy(value):
    if value in ('sequential', 'independent'):
        return value, False
    if value == 'each_point_uses_original_geometry':
        return 'independent', True
    raise ValueError('previous scan result has unsupported seed_policy')


def _canonical_plan_axes(raw_axes):
    normalized = []
    for axis in raw_axes:
        item = dict(axis)
        if item.get('kind') == 'dihedral':
            item['periodic'] = bool(item.get('periodic', False))
        normalized.append(item)
    return normalized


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
    for axis, layout in zip(axes, layouts):
        if layout['arc_info'] is not None:
            axis['dihedral_arc'] = layout['arc_info']
    varying_axes = [i for i, a in enumerate(axes) if len(a['values']) > 1]
    plan = {k:v for k,v in spec.items() if k not in ('previous','retry_failed')}
    plan['axes'] = _canonical_plan_axes(spec['axes'])
    plan['seed_policy'] = seed_policy
    plan_sha = canonical({'backend': backend, 'plan': plan})
    if any(a.get('periodic') or a.get('arc') is not None for a in axes):
        legacy_plan_sha = None
    else:
        legacy_axes = [{k: v for k, v in a.items() if k != 'periodic'} for a in spec['axes']]
        legacy_plan = {k: v for k, v in plan.items() if k != 'seed_policy'}
        legacy_plan['axes'] = legacy_axes
        legacy_plan_sha = canonical({'backend': backend, 'plan': legacy_plan})
    targets = list(itertools.product(*(a['values'] for a in axes)))
    rows = [{'index': i, 'targets': list(t), 'status': 'pending'} for i,t in enumerate(targets)]
    previous = spec.get('previous')
    inherited_legacy_sha = None
    if previous is not None:
        if (not isinstance(previous, dict) or previous.get('schema_version') != 'chemical-scan-result/1'
                or previous.get('status') not in ('completed', 'partial', 'failed') or len(previous.get('points', [])) != len(rows)):
            raise ValueError('continuation requires a matching terminal collected scan result; running/unknown dispatch is not retryable')
        if previous.get('source_material_sha256') != m['sha256']:
            raise ValueError('previous scan source_material_sha256 differs from current material')
        prev_policy, is_legacy_policy = _normalize_previous_policy(previous.get('seed_policy'))
        if prev_policy != seed_policy:
            raise ValueError(f'previous scan seed_policy ({previous.get("seed_policy")}) differs from requested seed_policy ({seed_policy})')
        if is_legacy_policy:
            if legacy_plan_sha is None or previous.get('plan_sha256') != legacy_plan_sha:
                raise ValueError('continuation requires a matching terminal collected scan result; running/unknown dispatch is not retryable')
            inherited_legacy_sha = legacy_plan_sha
            allowed_point_plan_shas = {legacy_plan_sha}
        else:
            if previous.get('plan_sha256') != plan_sha:
                raise ValueError('continuation requires a matching terminal collected scan result; running/unknown dispatch is not retryable')
            prev_legacy = previous.get('legacy_plan_sha256')
            if prev_legacy is not None:
                if seed_policy != 'independent' or legacy_plan_sha is None or prev_legacy != legacy_plan_sha:
                    raise ValueError('previous scan legacy_plan_sha256 is incompatible with current plan')
                inherited_legacy_sha = legacy_plan_sha
                allowed_point_plan_shas = {plan_sha, legacy_plan_sha}
            else:
                allowed_point_plan_shas = {plan_sha}
        for i, old in enumerate(previous['points']):
            if old.get('index') != i or old.get('targets') != list(targets[i]) or old.get('record_sha256') != seal(old): raise ValueError('previous point binding differs')
            if old.get('status') not in ('succeeded','failed','pending'): raise ValueError('unknown point dispatch state cannot be replayed')
            if old['status'] == 'succeeded':
                reused = checked(old['material'])
                derivation = old['material'].get('derivation') if isinstance(old.get('material'), dict) else None
                if (not isinstance(derivation, dict)
                        or derivation.get('operation') != 'relaxed_scan'
                        or derivation.get('template_sha256') != m['sha256']
                        or derivation.get('plan_sha256') not in allowed_point_plan_shas
                        or derivation.get('point_index') != i
                        or derivation.get('targets') != list(targets[i])):
                    raise ValueError('previous successful point provenance does not match current scan plan')
                if (not is_legacy_policy and inherited_legacy_sha is not None
                        and derivation.get('plan_sha256') == inherited_legacy_sha
                        and not (isinstance(old.get('reused_from_sha256'), str) and old['reused_from_sha256'].startswith('sha256:'))):
                    raise ValueError('legacy scan point requires prior reuse lineage')
                measured_actual, _, satisfied = measure(axes, reused['coordinates'], targets[i])
                if reused['ids'] != m['ids'] or not satisfied: raise ValueError('previous successful point geometry/constraints differ')
                if type(old.get('energy_hartree')) not in (int,float) or not math.isfinite(old['energy_hartree']) or not old.get('evidence') or not old.get('primary_sha256'): raise ValueError('previous successful point evidence missing')
                if (not isinstance(old.get('actual'), list) or len(old['actual']) != len(axes)
                        or any(a is None or b is None or _axis_coord_delta(ax, a, b) > 1e-6 for ax, a, b in zip(axes, old['actual'], measured_actual))):
                    raise ValueError('previous successful point actual coordinates differ from material geometry')
                rows[i] = copy.deepcopy(old); rows[i]['reused_from_sha256'] = canonical(previous)
            elif old['status'] == 'failed' and not spec.get('retry_failed', False): rows[i] = copy.deepcopy(old)
    out = Path(output)
    if out.exists(): raise ValueError('new output directory required')
    check_candidate_template(m)
    optimizer = optimizer_factory(m, s)
    out.mkdir(parents=True)
    result = {'schema_version':'chemical-scan-result/1', 'plan_sha256':plan_sha, 'backend':backend, 'settings':s,
              'axes':axes, 'points':rows, 'status':'running', 'seed_policy':seed_policy,
              'source_material_sha256':m['sha256'], 'previous_sha256':canonical(previous) if previous else None,
              'scope':'Constrained candidate geometries and physical electronic energies; not saddle evidence or a free-energy surface'}
    if inherited_legacy_sha is not None:
        result['legacy_plan_sha256'] = inherited_legacy_sha
    def save():
        for r in rows: r['record_sha256'] = seal(r)
        write_json(out/'result.json', result)
    save(); executed = 0
    try:
        for row in rows:
            if row['status'] != 'pending' or executed >= max_points: continue
            seed_xyz, seed_source = _seed_for_point(row['index'], rows, axes, shape, layouts, m['coordinates'], seed_policy)
            row['status'] = 'running'; row['seed_source'] = seed_source; save(); executed += 1
            directory = out / f'points/{row["index"]:04d}'
            try:
                coords, energy, evidence = optimizer.optimize(seed_xyz, axes, row['targets'], directory)
                actual, deviation, satisfied = measure(axes, coords, row['targets'])
                if type(energy) not in (int,float) or not math.isfinite(energy): raise ValueError('physical electronic energy missing')
                row.update(actual=actual, deviations=deviation, energy_hartree=energy, evidence=evidence)
                derived = candidate_material(m, coords, {'operation':'relaxed_scan', 'plan_sha256':plan_sha, 'point_index':row['index'], 'targets':row['targets'], 'seed_source':seed_source})
                row['material'] = derived
                if not satisfied: raise ValueError('optimized coordinates outside declared target tolerances')
                row['status'] = 'succeeded'
            except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                row.update(status='failed', error={'type':type(exc).__name__, 'reason':str(exc)})
                if isinstance(exc, InterruptedError):
                    result['stop_reason'] = 'interrupted'
                    break
            finally:
                row['primary_sha256'] = {str(p.relative_to(out)):'sha256:'+hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(directory.rglob('*')) if p.is_file()}
                save()
        _finish_scan(result, out, rows, axes, shape, layouts, varying_axes)
        if result['status'] == 'partial':
            result.setdefault('stop_reason', 'max_points')
    except Exception as exc:
        error = {'type': type(exc).__name__, 'reason': str(exc)}
        for row in rows:
            if row['status'] == 'running':
                row.update(status='failed', error=error)
        result.update(status='failed', error=error, stop_reason='unexpected_error')
        raise
    finally:
        result['executed_points'] = executed
        save()
    return result


def _finish_scan(result, out, rows, axes, shape, layouts, varying_axes):
    result['status'] = 'completed' if all(r['status']=='succeeded' for r in rows) else 'partial' if any(r['status']=='pending' for r in rows) else 'failed'
    passed = [r for r in rows if r['status']=='succeeded']
    if passed:
        peaks = _interior_peaks(rows, axes, shape, layouts, varying_axes)
        if peaks:
            best = max(peaks, key=lambda r: r['energy_hartree'])
            kind = 'highest_interior_peak'
            is_peak = True
            is_boundary = False
            warning = None
        else:
            best = max(passed, key=lambda r: r['energy_hartree'])
            is_peak = False
            kind = 'highest_successful_sampled_point'
            if not varying_axes:
                is_boundary = True
                warning = 'single_point_scan_has_no_interior_peak'
            else:
                target_boundary = _is_physical_boundary(best['index'], shape, layouts, varying_axes)
                actual_boundary = _is_actual_slice_boundary(best, passed, axes, shape, layouts, varying_axes)
                is_boundary = target_boundary or actual_boundary
                if is_boundary:
                    warning = 'highest_point_is_on_scan_boundary_not_interior_peak'
                elif _has_actual_bracketing_issue(best, rows, axes, shape, layouts, varying_axes):
                    warning = 'actual_coordinate_order_not_bracketed'
                else:
                    warning = 'no_strict_interior_peak_detected'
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
        if any((layouts[i]['arc_info'] or {}).get('ambiguous') for i in varying_axes):
            result['candidate']['review_warnings'] = ['inferred_dihedral_arc_cut_ambiguous_declare_arc_explicitly']
