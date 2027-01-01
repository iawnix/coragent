"""Pure-NumPy geometry primitives for LLM-authored transition-state construction scripts.

These building blocks keep chemically informed Code-as-Geometry scripts short,
exact, and fragment-preserving: internal-coordinate (Z-matrix/NeRF) placement,
proper rigid fragment mounting, multi-anchor Kabsch docking, controlled
reaction-center pyramidalization/planarization, and graph-based mobile-group
selection.  All operations return new coordinate arrays without mutating inputs.
"""

from __future__ import annotations

from collections import deque
import math
from typing import Iterable, Sequence

import numpy as np


def _coords_array(coords: Sequence[Sequence[float]], name: str = "coords") -> np.ndarray:
    arr = np.asarray(coords, dtype=float)
    if arr.ndim != 2 or arr.shape[1] != 3 or arr.shape[0] < 1 or not np.isfinite(arr).all():
        raise ValueError(f"{name} must be a finite (N, 3) coordinate array")
    return arr.copy()


def _point(value: Sequence[float], name: str = "point") -> np.ndarray:
    arr = np.asarray(value, dtype=float)
    if arr.shape != (3,) or not np.isfinite(arr).all():
        raise ValueError(f"{name} must be a finite 3-vector")
    return arr


def _finite_number(value: float, name: str, *, low: float | None = None, high: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    out = float(value)
    if low is not None and out < low:
        raise ValueError(f"{name} must be >= {low}")
    if high is not None and out > high:
        raise ValueError(f"{name} must be <= {high}")
    return out


def unit(vector: Sequence[float], name: str = "vector") -> np.ndarray:
    """Return a unit 3-vector, rejecting zero or non-finite inputs."""
    arr = _point(vector, name)
    norm = float(np.linalg.norm(arr))
    if norm < 1e-10:
        raise ValueError(f"{name} is degenerate (near-zero norm)")
    return arr / norm


def rotation_matrix(axis: Sequence[float], degrees: float) -> np.ndarray:
    """Return the 3x3 right-handed Rodrigues rotation matrix about ``axis``."""
    x, y, z = unit(axis, "rotation axis")
    angle = math.radians(_finite_number(degrees, "degrees"))
    skew = np.array([[0.0, -z, y], [z, 0.0, -x], [-y, x, 0.0]], dtype=float)
    return np.eye(3) + math.sin(angle) * skew + (1.0 - math.cos(angle)) * (skew @ skew)


def align_rotation(source_vec: Sequence[float], target_vec: Sequence[float]) -> np.ndarray:
    """Return a proper rotation matrix (det=+1) rotating ``source_vec`` onto ``target_vec``."""
    src = unit(source_vec, "source_vec")
    dst = unit(target_vec, "target_vec")
    cross = np.cross(src, dst)
    cosine = float(np.clip(np.dot(src, dst), -1.0, 1.0))
    if float(np.linalg.norm(cross)) < 1e-10:
        if cosine > 0.0:
            return np.eye(3)
        basis = np.eye(3)[int(np.argmin(np.abs(src)))]
        return rotation_matrix(np.cross(src, basis), 180.0)
    return rotation_matrix(cross, math.degrees(math.acos(cosine)))


def internal_distance(a: Sequence[float], b: Sequence[float]) -> float:
    """Euclidean distance in angstrom between two 3D points."""
    return float(np.linalg.norm(_point(b, "b") - _point(a, "a")))


def internal_angle(a: Sequence[float], b: Sequence[float], c: Sequence[float]) -> float:
    """Bond angle A-B-C in degrees in [0, 180]."""
    v1 = unit(_point(a, "a") - _point(b, "b"), "a - b")
    v2 = unit(_point(c, "c") - _point(b, "b"), "c - b")
    return float(math.degrees(math.acos(float(np.clip(np.dot(v1, v2), -1.0, 1.0)))))


def internal_dihedral(a: Sequence[float], b: Sequence[float], c: Sequence[float], d: Sequence[float]) -> float:
    """Dihedral angle A-B-C-D in degrees in (-180, 180], matching CoRAgent's conformers.internal_value."""
    pa, pb, pc, pd = _point(a, "a"), _point(b, "b"), _point(c, "c"), _point(d, "d")
    axis = unit(pc - pb, "c - b")
    v = (pa - pb) - float(np.dot(pa - pb, axis)) * axis
    w = (pd - pc) - float(np.dot(pd - pc, axis)) * axis
    if float(np.linalg.norm(v)) < 1e-10 or float(np.linalg.norm(w)) < 1e-10:
        raise ValueError("collinear atoms define no dihedral angle")
    return float(math.degrees(math.atan2(float(np.dot(np.cross(axis, v), w)), float(np.dot(v, w)))))


def place_internal(
    a: Sequence[float],
    b: Sequence[float],
    c: Sequence[float],
    distance: float,
    angle_deg: float,
    dihedral_deg: float,
) -> np.ndarray:
    """Place atom D in 3D from A-B-C via exact Z-matrix / NeRF internal coordinates.

    Guarantees:
      - ``internal_distance(c, d) == distance``
      - ``internal_angle(b, c, d) == angle_deg``
      - ``internal_dihedral(a, b, c, d) == dihedral_deg`` (modulo 360)
    """
    pa, pb, pc = _point(a, "a"), _point(b, "b"), _point(c, "c")
    r = _finite_number(distance, "distance", low=1e-6)
    theta = _finite_number(angle_deg, "angle_deg", low=1e-4, high=180.0 - 1e-4)
    phi = _finite_number(dihedral_deg, "dihedral_deg")
    axis = unit(pc - pb, "c - b")
    v = (pa - pb) - float(np.dot(pa - pb, axis)) * axis
    e1 = unit(v, "A-B-C plane normal (A, B, C are collinear)")
    e2 = np.cross(axis, e1)
    theta_rad = math.radians(theta)
    phi_rad = math.radians(phi)
    direction = (
        -math.cos(theta_rad) * axis
        + math.sin(theta_rad) * (math.cos(phi_rad) * e1 + math.sin(phi_rad) * e2)
    )
    return pc + r * direction


def connected_mobile_group(
    num_atoms: int,
    edges: Iterable[tuple[int, int]],
    fixed_idx: int,
    mobile_seed_idx: int,
    *,
    allow_ring: bool = False,
) -> list[int]:
    """Return sorted atom indices reachable from ``mobile_seed_idx`` after cutting ``(fixed_idx, mobile_seed_idx)``.

    Raises ``ValueError`` if ``fixed_idx`` remains reachable (i.e. the cut bond is inside a ring)
    unless ``allow_ring=True`` is requested explicitly.
    """
    if num_atoms < 2:
        raise ValueError("num_atoms must be >= 2")
    if not (0 <= fixed_idx < num_atoms and 0 <= mobile_seed_idx < num_atoms) or fixed_idx == mobile_seed_idx:
        raise ValueError("fixed_idx and mobile_seed_idx must be distinct valid atom indices")
    adjacency: list[set[int]] = [set() for _ in range(num_atoms)]
    for u, v in edges:
        if not (0 <= u < num_atoms and 0 <= v < num_atoms) or u == v:
            raise ValueError(f"invalid edge ({u}, {v})")
        if {u, v} == {fixed_idx, mobile_seed_idx}:
            continue
        adjacency[u].add(v)
        adjacency[v].add(u)
    visited = {mobile_seed_idx}
    queue: deque[int] = deque([mobile_seed_idx])
    while queue:
        node = queue.popleft()
        for nbr in adjacency[node]:
            if nbr == fixed_idx:
                if not allow_ring:
                    raise ValueError(
                        f"bond ({fixed_idx}, {mobile_seed_idx}) belongs to a ring; "
                        "select explicit mobile_indices or break a second ring coordinate"
                    )
                continue
            if nbr not in visited:
                visited.add(nbr)
                queue.append(nbr)
    return sorted(visited)


def mount_fragment(
    fragment_coords: Sequence[Sequence[float]],
    anchor_idx: int,
    axis_vector_local: Sequence[float],
    target_anchor: Sequence[float],
    target_axis: Sequence[float],
    *,
    twist_deg: float = 0.0,
    ref_vector_local: Sequence[float] | None = None,
    target_ref: Sequence[float] | None = None,
) -> np.ndarray:
    """Rigidly mount an optimized fragment onto a reaction-center frame without distorting internal geometry.

    Applies a proper rotation (det=+1) and translation so that:
      1. ``fragment_coords[anchor_idx]`` lands at ``target_anchor``;
      2. ``axis_vector_local`` aligns with ``target_axis``;
      3. If both ``ref_vector_local`` and ``target_ref`` are given, aligns their projections
         perpendicular to ``target_axis`` before applying ``twist_deg`` about ``target_axis``.
    """
    coords = _coords_array(fragment_coords, "fragment_coords")
    if not 0 <= anchor_idx < len(coords):
        raise ValueError("anchor_idx out of range")
    dst_anchor = _point(target_anchor, "target_anchor")
    dst_axis = unit(target_axis, "target_axis")
    rot = align_rotation(axis_vector_local, dst_axis)
    if (ref_vector_local is None) != (target_ref is None):
        raise ValueError("ref_vector_local and target_ref must be supplied together")
    if ref_vector_local is not None and target_ref is not None:
        rotated_ref = rot @ unit(ref_vector_local, "ref_vector_local")
        proj_src = rotated_ref - float(np.dot(rotated_ref, dst_axis)) * dst_axis
        dst_r = unit(target_ref, "target_ref")
        proj_dst = dst_r - float(np.dot(dst_r, dst_axis)) * dst_axis
        norm_src = float(np.linalg.norm(proj_src))
        norm_dst = float(np.linalg.norm(proj_dst))
        if norm_src <= 1e-8 or norm_dst <= 1e-8:
            raise ValueError("ref_vector_local and target_ref must not be collinear with the alignment axis")
        ps = proj_src / norm_src
        pd = proj_dst / norm_dst
        signed = math.degrees(math.atan2(float(np.dot(np.cross(ps, pd), dst_axis)), float(np.dot(ps, pd))))
        rot = rotation_matrix(dst_axis, signed) @ rot
    twist = _finite_number(twist_deg, "twist_deg")
    if abs(twist) > 0.0:
        rot = rotation_matrix(dst_axis, twist) @ rot
    pivot = coords[anchor_idx].copy()
    return (coords - pivot) @ rot.T + dst_anchor


def kabsch_align(
    mobile_coords: Sequence[Sequence[float]],
    anchor_indices: Sequence[int],
    target_points: Sequence[Sequence[float]],
) -> tuple[np.ndarray, float]:
    """Fit ``mobile_coords`` rigidly (det(R)=+1) so ``anchor_indices`` match ``target_points``.

    Supports 2+ anchor points (ideal for cycloadditions, bidentate coordination, and
    multi-point hydrogen-bonded transition states). Returns ``(aligned_coords, anchor_rmsd)``.
    """
    coords = _coords_array(mobile_coords, "mobile_coords")
    targets = _coords_array(target_points, "target_points")
    anchors = list(anchor_indices)
    if len(anchors) < 2 or len(anchors) != len(targets):
        raise ValueError("kabsch_align requires at least 2 anchor_indices matching target_points length")
    if len(set(anchors)) != len(anchors) or any(not 0 <= idx < len(coords) for idx in anchors):
        raise ValueError("anchor_indices must be distinct valid atom indices")
    src = coords[anchors]
    src_center = src.mean(axis=0)
    dst_center = targets.mean(axis=0)
    p = src - src_center
    q = targets - dst_center
    if len(anchors) == 2:
        rot = align_rotation(p[1] - p[0], q[1] - q[0])
    else:
        cov = p.T @ q
        u, _, vt = np.linalg.svd(cov)
        sign = 1.0 if np.linalg.det(vt.T @ u.T) >= 0.0 else -1.0
        rot = vt.T @ np.diag([1.0, 1.0, sign]) @ u.T
    aligned = (coords - src_center) @ rot.T + dst_center
    rmsd = float(np.sqrt(np.mean(np.sum((aligned[anchors] - targets) ** 2, axis=1))))
    return aligned, rmsd


def pyramidalize_center(
    coords: Sequence[Sequence[float]],
    center_idx: int,
    neighbor_indices: Sequence[int],
    apex_direction: Sequence[float],
    out_of_plane_deg: float,
    *,
    neighbor_groups: Sequence[Sequence[int]] | None = None,
) -> np.ndarray:
    """Tilt substituents around ``center_idx`` to a target out-of-plane angle relative to ``apex_direction``.

    ``out_of_plane_deg == 0`` places all listed center-neighbor bonds perpendicular to
    ``apex_direction`` (planarized trigonal center, e.g. SN2 carbon); positive values tilt
    substituents *away* from ``apex_direction`` (umbrella / Burgi-Dunitz pyramidalization
    opposite an incoming nucleophile); negative values tilt toward ``apex_direction``.
    Center-neighbor bond lengths and rigid substituent internals are preserved.
    """
    xyz = _coords_array(coords, "coords")
    neighbors = list(neighbor_indices)
    if not 0 <= center_idx < len(xyz):
        raise ValueError("center_idx out of range")
    if len(neighbors) < 2 or len(set(neighbors)) != len(neighbors) or center_idx in neighbors:
        raise ValueError("neighbor_indices must contain at least 2 distinct indices excluding center_idx")
    if any(not 0 <= idx < len(xyz) for idx in neighbors):
        raise ValueError("neighbor_indices out of range")
    if neighbor_groups is not None and len(neighbor_groups) != len(neighbors):
        raise ValueError("neighbor_groups must match neighbor_indices length")
    apex = unit(apex_direction, "apex_direction")
    target_deg = _finite_number(out_of_plane_deg, "out_of_plane_deg", low=-60.0, high=60.0)
    center = xyz[center_idx].copy()
    for pos, nbr in enumerate(neighbors):
        group = list(neighbor_groups[pos]) if neighbor_groups is not None else [nbr]
        if nbr not in group or center_idx in group or any(not 0 <= idx < len(xyz) for idx in group):
            raise ValueError(f"invalid neighbor group for neighbor {nbr}")
        bond = xyz[nbr] - center
        bond_u = unit(bond, f"bond ({center_idx}, {nbr})")
        # Current angle away from the perpendicular plane toward -apex.
        current_deg = math.degrees(math.asin(float(np.clip(-np.dot(bond_u, apex), -1.0, 1.0))))
        delta = target_deg - current_deg
        if abs(delta) < 1e-8:
            continue
        rot_axis = np.cross(bond_u, -apex)
        if float(np.linalg.norm(rot_axis)) < 1e-8:
            raise ValueError(f"bond ({center_idx}, {nbr}) is collinear with apex_direction")
        rot = rotation_matrix(rot_axis, delta)
        xyz[group] = (xyz[group] - center) @ rot.T + center
    return xyz


def _validate_atom_index(n_atoms: int, idx: int, name: str) -> int:
    if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < n_atoms:
        raise ValueError(f"{name} out of range (expected 0..{n_atoms - 1})")
    return idx


def _validate_mobile_indices(n_atoms: int, mobile_indices: Sequence[int]) -> list[int]:
    mobile = [_validate_atom_index(n_atoms, idx, "mobile_indices") for idx in mobile_indices]
    if len(set(mobile)) != len(mobile):
        raise ValueError("mobile_indices must not contain duplicates")
    return mobile


def set_distance(
    coords: Sequence[Sequence[float]],
    fixed_idx: int,
    mobile_idx: int,
    target_distance: float,
    mobile_indices: Sequence[int],
) -> np.ndarray:
    """Translate ``mobile_indices`` along ``fixed_idx -> mobile_idx`` to achieve ``target_distance``."""
    xyz = _coords_array(coords, "coords")
    n_atoms = len(xyz)
    fixed_idx = _validate_atom_index(n_atoms, fixed_idx, "fixed_idx")
    mobile_idx = _validate_atom_index(n_atoms, mobile_idx, "mobile_idx")
    r = _finite_number(target_distance, "target_distance", low=1e-4)
    mobile = _validate_mobile_indices(n_atoms, mobile_indices)
    if fixed_idx == mobile_idx or fixed_idx in mobile or mobile_idx not in mobile:
        raise ValueError("mobile_indices must include mobile_idx and exclude fixed_idx")
    current = internal_distance(xyz[fixed_idx], xyz[mobile_idx])
    shift = unit(xyz[mobile_idx] - xyz[fixed_idx], "distance axis") * (r - current)
    xyz[mobile] += shift
    return xyz


def set_angle(
    coords: Sequence[Sequence[float]],
    a_idx: int,
    pivot_idx: int,
    c_idx: int,
    target_angle_deg: float,
    mobile_indices: Sequence[int],
) -> np.ndarray:
    """Rotate ``mobile_indices`` about ``pivot_idx`` to set angle ``A-pivot-C``."""
    xyz = _coords_array(coords, "coords")
    n_atoms = len(xyz)
    a_idx = _validate_atom_index(n_atoms, a_idx, "a_idx")
    pivot_idx = _validate_atom_index(n_atoms, pivot_idx, "pivot_idx")
    c_idx = _validate_atom_index(n_atoms, c_idx, "c_idx")
    if len({a_idx, pivot_idx, c_idx}) != 3:
        raise ValueError("a_idx, pivot_idx, and c_idx must be distinct")
    target = _finite_number(target_angle_deg, "target_angle_deg", low=1e-4, high=180.0 - 1e-4)
    mobile = _validate_mobile_indices(n_atoms, mobile_indices)
    if a_idx in mobile or pivot_idx in mobile or c_idx not in mobile:
        raise ValueError("mobile_indices must include c_idx and exclude a_idx/pivot_idx")
    current = internal_angle(xyz[a_idx], xyz[pivot_idx], xyz[c_idx])
    axis = np.cross(xyz[a_idx] - xyz[pivot_idx], xyz[c_idx] - xyz[pivot_idx])
    rot = rotation_matrix(axis, target - current)
    pivot = xyz[pivot_idx].copy()
    xyz[mobile] = (xyz[mobile] - pivot) @ rot.T + pivot
    return xyz


def set_dihedral(
    coords: Sequence[Sequence[float]],
    a_idx: int,
    b_idx: int,
    c_idx: int,
    d_idx: int,
    target_dihedral_deg: float,
    mobile_indices: Sequence[int],
) -> np.ndarray:
    """Rotate ``mobile_indices`` about axis ``B -> C`` to set dihedral ``A-B-C-D``."""
    xyz = _coords_array(coords, "coords")
    n_atoms = len(xyz)
    a_idx = _validate_atom_index(n_atoms, a_idx, "a_idx")
    b_idx = _validate_atom_index(n_atoms, b_idx, "b_idx")
    c_idx = _validate_atom_index(n_atoms, c_idx, "c_idx")
    d_idx = _validate_atom_index(n_atoms, d_idx, "d_idx")
    if len({a_idx, b_idx, c_idx, d_idx}) != 4:
        raise ValueError("a_idx, b_idx, c_idx, and d_idx must be distinct")
    target = _finite_number(target_dihedral_deg, "target_dihedral_deg")
    mobile = _validate_mobile_indices(n_atoms, mobile_indices)
    if any(idx in mobile for idx in (a_idx, b_idx, c_idx)) or d_idx not in mobile:
        raise ValueError("mobile_indices must include d_idx and exclude a_idx/b_idx/c_idx")
    current = internal_dihedral(xyz[a_idx], xyz[b_idx], xyz[c_idx], xyz[d_idx])
    delta = (target - current + 180.0) % 360.0 - 180.0
    rot = rotation_matrix(xyz[c_idx] - xyz[b_idx], delta)
    pivot = xyz[c_idx].copy()
    xyz[mobile] = (xyz[mobile] - pivot) @ rot.T + pivot
    return xyz


def audit_ts_seed(
    reference: Sequence[Sequence[float]],
    seed: Sequence[Sequence[float]],
    *,
    forming: Iterable[tuple[int, int]] = (),
    breaking: Iterable[tuple[int, int]] = (),
    spectators: Iterable[tuple[int, int]] = (),
    direction_tol: float = 0.01,
    spectator_tol: float = 0.15,
) -> list[dict]:
    """Compare a final seed to its mapped reactant, in Å with zero-based atom pairs.

    Tolerances are review heuristics for a declared hypothesis. They do not
    establish connectivity, detect all clashes or validate a saddle point.
    """
    start = _coords_array(reference, "reference")
    end = _coords_array(seed, "seed")
    if start.shape != end.shape:
        raise ValueError("reference and seed must share atom count and order")
    eps = _finite_number(direction_tol, "direction_tol", low=0)
    drift = _finite_number(spectator_tol, "spectator_tol", low=0)
    rows = []
    seen = set()
    for role, pairs in (("forming", forming), ("breaking", breaking), ("spectator", spectators)):
        for i, j in pairs:
            _validate_atom_index(len(start), i, "pair index")
            _validate_atom_index(len(start), j, "pair index")
            pair = tuple(sorted((i, j)))
            if i == j or pair in seen:
                raise ValueError("expected distinct atoms and unique undirected pairs")
            seen.add(pair)
            before = internal_distance(start[i], start[j])
            after = internal_distance(end[i], end[j])
            delta = after - before
            if role == "spectator":
                status = "distorted" if abs(delta) > drift else "consistent"
            else:
                progress = -delta if role == "forming" else delta
                status = "unchanged" if abs(progress) <= eps else "reversed" if progress < 0 else "consistent"
            rows.append({"atoms": [i, j], "role": role, "before": before, "after": after,
                         "delta": delta, "status": status})
    if not rows:
        raise ValueError("declare at least one pair to audit")
    return rows
