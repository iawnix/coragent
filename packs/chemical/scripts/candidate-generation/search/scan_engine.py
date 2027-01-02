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
        kind = axis.get('kind') if isinstance(axis, dict) else None
        allowed_fields = ('kind', 'atoms', 'values', 'unit', 'tolerance', 'periodic') if kind == 'dihedral' else ('kind', 'atoms', 'values', 'unit', 'tolerance')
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
        return {'order': order, 'rank': {pos: r for r, pos in enumerate(order)}, 'periodic': False, 'span': max(span, 1e-9)}
    angles = [v % 360.0 for v in vals]
    cyc = sorted(range(n), key=lambda i: angles[i])
    if n == 1:
        return {'order': cyc, 'rank': {cyc[0]: 0}, 'periodic': False, 'span': 360.0}
    gaps = [((angles[cyc[(j + 1) % n]] - angles[cyc[j]]) % 360.0) for j in range(n)]
    max_gap = max(gaps)
    periodic = bool(axis.get('periodic', False))
    if periodic:
        order = cyc
        span = 360.0
    else:
        max_gap_indices = [j for j, g in enumerate(gaps) if abs(g - max_gap) <= 1e-9]
        if len(max_gap_indices) == 1:
            start = (max_gap_indices[0] + 1) % n
            order = cyc[start:] + cyc[:start]
        else:
            # Tied maximum gaps (e.g. evenly spaced full-circle angles without periodic=True):
            # keep open boundaries in signed [-180, 180] coordinate order rather than closing the loop.
            order = sorted(range(n), key=lambda i: vals[i])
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


def _is_actual_slice_boundary(row, passed, axes, shape, varying_axes):
    coord = _grid_coord(row['index'], shape)
    for axis_idx in varying_axes:
        if axes[axis_idx]['kind'] == 'dihedral':
            continue
        val = (row.get('actual') or [None] * (axis_idx + 1))[axis_idx]
        if val is None:
            continue
        slice_vals = [
            r['actual'][axis_idx]
            for r in passed
            if all(_grid_coord(r['index'], shape)[k] == coord[k] for k in range(len(shape)) if k != axis_idx)
            and r.get('actual') is not None
            and r['actual'][axis_idx] is not None
        ]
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
            round(sum((_axis_coord_delta(ax, t1, t2) / layout['span']) ** 2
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
    varying_axes = [i for i, a in enumerate(axes) if len(a['values']) > 1]
    plan = {k:v for k,v in spec.items() if k not in ('previous','retry_failed')}
    plan['axes'] = _canonical_plan_axes(spec['axes'])
    plan['seed_policy'] = seed_policy
    plan_sha = canonical({'backend': backend, 'plan': plan})
    if any(a.get('periodic') for a in axes):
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
                actual_boundary = _is_actual_slice_boundary(best, passed, axes, shape, varying_axes)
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
    result['executed_points'] = executed; save()
    return result
