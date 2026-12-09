"""Engine-agnostic closed-loop scientific workflow primitives for chemical executors.

Covers geometry displacement, Kabsch/raw RMSD, multi-frame XYZ ensemble I/O,
conformer deduplication, Boltzmann ensemble thermochemistry, unified TS
diagnostic reporting, and P-RFO/Bofill saddle-point steps (NumPy-only).
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

HARTREE_TO_KCAL = 627.5094740631
KB_HARTREE_PER_K = 3.1668115634556e-6
BOHR_TO_ANGSTROM = 0.529177210903


def write_xyz(path: Path, atoms: list[tuple[str, float, float, float]], comment: str) -> None:
    lines = [str(len(atoms)), comment]
    for elem, x, y, z in atoms:
        lines.append(f"{elem:<2s} {x:16.10f} {y:16.10f} {z:16.10f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_xyz_ensemble(path: Path, frames: list[tuple[str, list[tuple[str, float, float, float]]]]) -> None:
    chunks = []
    for comment, atoms in frames:
        lines = [str(len(atoms)), comment]
        for elem, x, y, z in atoms:
            lines.append(f"{elem:<2s} {x:16.10f} {y:16.10f} {z:16.10f}")
        chunks.append("\n".join(lines))
    path.write_text("\n".join(chunks) + "\n", encoding="utf-8")


def read_xyz_ensemble(path: Path) -> list[tuple[str, list[tuple[str, float, float, float]]]]:
    """Read a single- or multi-frame XYZ file via the strict shared XYZ parser."""
    import sys

    shared_dir = str(Path(__file__).resolve().parent)
    if shared_dir not in sys.path:
        sys.path.insert(0, shared_dir)
    from xyz import read_xyz_frames

    return read_xyz_frames(path)


def displace_geometry(
    atoms: list[tuple[str, float, float, float]],
    vector: list[tuple[float, float, float]],
    step_angstrom: float,
    sign: float = 1.0,
) -> list[tuple[str, float, float, float]]:
    if len(atoms) != len(vector):
        raise ValueError("normal mode eigenvector length does not match atom count")
    max_norm = max((math.sqrt(dx * dx + dy * dy + dz * dz) for dx, dy, dz in vector), default=0.0)
    if max_norm <= 1e-12:
        raise ValueError("normal mode eigenvector is zero")
    scale = (sign * step_angstrom) / max_norm
    return [
        (elem, x + scale * dx, y + scale * dy, z + scale * dz)
        for (elem, x, y, z), (dx, dy, dz) in zip(atoms, vector)
    ]


def rmsd_atoms(
    a: list[tuple[str, float, float, float]],
    b: list[tuple[str, float, float, float]],
    *,
    align: bool = False,
) -> float:
    if not a or len(a) != len(b):
        raise ValueError("rmsd_atoms requires non-empty geometries of equal length")
    if [atom[0] for atom in a] != [atom[0] for atom in b]:
        raise ValueError("rmsd_atoms requires identical element ordering")
    if not align:
        acc = sum(
            (xa - xb) ** 2 + (ya - yb) ** 2 + (za - zb) ** 2
            for (_, xa, ya, za), (_, xb, yb, zb) in zip(a, b)
        )
        return math.sqrt(acc / len(a))
    import numpy as np

    pa = np.array([[x, y, z] for _, x, y, z in a], dtype=float)
    pb = np.array([[x, y, z] for _, x, y, z in b], dtype=float)
    pa = pa - pa.mean(axis=0, keepdims=True)
    pb = pb - pb.mean(axis=0, keepdims=True)
    cov = pa.T @ pb
    u, _s, vt = np.linalg.svd(cov)
    d = 1.0 if np.linalg.det(u @ vt) >= 0.0 else -1.0
    rot = u @ np.diag([1.0, 1.0, d]) @ vt
    diff = (pa @ rot) - pb
    return float(math.sqrt(float(np.mean(np.sum(diff * diff, axis=1)))))


def kabsch_align_to(
    moving: list[tuple[str, float, float, float]],
    reference: list[tuple[str, float, float, float]],
) -> list[tuple[str, float, float, float]]:
    """Properly rotate and translate `moving` onto `reference`'s coordinate frame."""
    import numpy as np

    if not moving or len(moving) != len(reference):
        raise ValueError("kabsch_align_to requires non-empty geometries of equal length")
    if [atom[0] for atom in moving] != [atom[0] for atom in reference]:
        raise ValueError("kabsch_align_to requires identical element ordering")
    pm = np.array([[x, y, z] for _, x, y, z in moving], dtype=float)
    pr = np.array([[x, y, z] for _, x, y, z in reference], dtype=float)
    cm = pm.mean(axis=0, keepdims=True)
    cr = pr.mean(axis=0, keepdims=True)
    cov = (pm - cm).T @ (pr - cr)
    u, _s, vt = np.linalg.svd(cov)
    d = 1.0 if np.linalg.det(u @ vt) >= 0.0 else -1.0
    rot = u @ np.diag([1.0, 1.0, d]) @ vt
    aligned = (pm - cm) @ rot + cr
    return [
        (elem, float(coord[0]), float(coord[1]), float(coord[2]))
        for (elem, *_), coord in zip(moving, aligned)
    ]


def deduplicate_conformers(
    frames: list[tuple[str, list[tuple[str, float, float, float]]]],
    *,
    rmsd_threshold: float = 0.25,
    max_conformers: int | None = None,
) -> list[tuple[int, str, list[tuple[str, float, float, float]]]]:
    """Keep unique conformers (same element ordering) by Kabsch-aligned RMSD."""
    if not frames:
        return []
    expected_elements = [a[0] for a in frames[0][1]]
    unique: list[tuple[int, str, list[tuple[str, float, float, float]]]] = []
    for idx, (comment, atoms) in enumerate(frames):
        if [a[0] for a in atoms] != expected_elements:
            raise ValueError(f"conformer {idx} has mismatched element ordering")
        if any(rmsd_atoms(atoms, kept_atoms, align=True) < rmsd_threshold for _, _, kept_atoms in unique):
            continue
        unique.append((idx, comment, atoms))
        if max_conformers is not None and len(unique) >= max_conformers:
            break
    return unique


def build_ts_diagnostics(
    *,
    ts_energy: float,
    ts_free_energy: float | None,
    imag_freqs: list[float],
    plus_energy: float | None = None,
    plus_free_energy: float | None = None,
    plus_imag_count: int | None = None,
    minus_energy: float | None = None,
    minus_free_energy: float | None = None,
    minus_imag_count: int | None = None,
    plus_atoms: list[tuple[str, float, float, float]] | None = None,
    minus_atoms: list[tuple[str, float, float, float]] | None = None,
    endpoint_source: str = "mode_displacement",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the unified ts_diagnostics payload shared across xTB, Gaussian, and PySCF."""
    verification: dict[str, Any] = {
        "schema_version": "chemical-ts-diagnostics/1",
        "scientific_validation": "not_assessed",
        "stationarity": "not_assessed",
        "connectivity": "not_assessed",
        "scope": "Frequency and energy observations only; use the canonical stationary and IRC validators with mapped target materials.",
        "has_one_imaginary_mode": len(imag_freqs) == 1,
        "imaginary_frequency_count": len(imag_freqs),
        "imaginary_frequencies_cm-1": list(imag_freqs),
        "ts_energy_hartree": ts_energy,
        "ts_free_energy_hartree": ts_free_energy,
        "endpoint_source": endpoint_source,
    }
    if plus_energy is not None and minus_energy is not None:
        ep_rmsd = rmsd_atoms(plus_atoms, minus_atoms, align=True) if (plus_atoms and minus_atoms) else None
        endpoints_are_minima = (
            type(plus_imag_count) is int
            and plus_imag_count == 0
            and type(minus_imag_count) is int
            and minus_imag_count == 0
        )
        positive_barriers = ts_energy > plus_energy and ts_energy > minus_energy
        verification.update(
            {
                "endpoint_plus": {
                    "energy_hartree": plus_energy,
                    "free_energy_hartree": plus_free_energy,
                    "imaginary_frequency_count": plus_imag_count,
                    "delta_e_barrier_kcal": (ts_energy - plus_energy) * HARTREE_TO_KCAL,
                    "delta_g_barrier_kcal": (
                        (ts_free_energy - plus_free_energy) * HARTREE_TO_KCAL
                        if (ts_free_energy is not None and plus_free_energy is not None)
                        else None
                    ),
                },
                "endpoint_minus": {
                    "energy_hartree": minus_energy,
                    "free_energy_hartree": minus_free_energy,
                    "imaginary_frequency_count": minus_imag_count,
                    "delta_e_barrier_kcal": (ts_energy - minus_energy) * HARTREE_TO_KCAL,
                    "delta_g_barrier_kcal": (
                        (ts_free_energy - minus_free_energy) * HARTREE_TO_KCAL
                        if (ts_free_energy is not None and minus_free_energy is not None)
                        else None
                    ),
                },
                "endpoint_delta_e_kcal": (plus_energy - minus_energy) * HARTREE_TO_KCAL,
                "endpoint_delta_g_kcal": (
                    (plus_free_energy - minus_free_energy) * HARTREE_TO_KCAL
                    if (plus_free_energy is not None and minus_free_energy is not None)
                    else None
                ),
                "endpoint_rmsd_angstrom": round(ep_rmsd, 6) if ep_rmsd is not None else None,
                "endpoints_have_no_imaginary_modes": endpoints_are_minima,
                "positive_barriers": positive_barriers,
                "geometrically_distinct_endpoints": ep_rmsd > 0.15 if plus_atoms and minus_atoms else None,
            }
        )
    if extra:
        verification.update(extra)
    return verification


def compute_boltzmann_ensemble(
    conformers: list[dict[str, Any]],
    *,
    temperature_k: float = 298.15,
) -> dict[str, Any]:
    """Compute relative energies, Boltzmann populations, and ensemble free energy."""
    if isinstance(temperature_k, bool) or not isinstance(temperature_k, (int, float)) or not math.isfinite(temperature_k) or temperature_k <= 0.0:
        raise ValueError("temperature_k must be a positive finite number")
    valid = [
        c
        for c in conformers
        if c.get("converged") is True
        and type(c.get("imaginary_frequency_count")) is int
        and c["imaginary_frequency_count"] == 0
        and not c.get("duplicate_of")
    ]
    if not valid:
        return {
            "temperature_k": temperature_k,
            "n_evaluated": len(conformers),
            "n_valid_minima": 0,
            "lowest_energy_hartree": None,
            "lowest_free_energy_hartree": None,
            "boltzmann_energy_hartree": None,
            "boltzmann_free_energy_hartree": None,
            "ensemble_free_energy_hartree": None,
            "conformers": conformers,
        }
    use_gibbs = all(c.get("free_energy_hartree") is not None for c in valid)
    key = "free_energy_hartree" if use_gibbs else "energy_hartree"
    e_min = min(c["energy_hartree"] for c in valid)
    ref_min = min(c[key] for c in valid)
    kt = KB_HARTREE_PER_K * temperature_k
    raw_weights = [math.exp(-(c[key] - ref_min) / kt) for c in valid]
    z_part = sum(raw_weights)
    ranked: list[dict[str, Any]] = []
    for c, raw_w in zip(valid, raw_weights):
        w = raw_w / z_part
        entry = {
            **c,
            "rel_energy_kcal": (c["energy_hartree"] - e_min) * HARTREE_TO_KCAL,
            "rel_free_energy_kcal": (
                (c["free_energy_hartree"] - ref_min) * HARTREE_TO_KCAL if use_gibbs else None
            ),
            "boltzmann_weight": w,
        }
        ranked.append(entry)
    ranked.sort(key=lambda item: item[key])
    avg_e = sum(item["boltzmann_weight"] * item["energy_hartree"] for item in ranked)
    avg_g = sum(item["boltzmann_weight"] * item["free_energy_hartree"] for item in ranked) if use_gibbs else None
    g_ens = (ref_min - kt * math.log(z_part)) if use_gibbs else None
    invalid = [c for c in conformers if c not in valid]
    return {
        "temperature_k": temperature_k,
        "weighting_basis": key,
        "n_evaluated": len(conformers),
        "n_valid_minima": len(valid),
        "lowest_conformer_id": ranked[0].get("conformer_id"),
        "lowest_energy_hartree": e_min,
        "lowest_free_energy_hartree": ref_min if use_gibbs else None,
        "boltzmann_energy_hartree": avg_e,
        "boltzmann_free_energy_hartree": avg_g,
        "ensemble_free_energy_hartree": g_ens,
        "conformers": ranked + invalid,
    }


def _internal_basis(coords_bohr):
    """Build orthonormal basis orthogonal to global translations and rotations."""
    import numpy as np

    n_atoms = coords_bohr.shape[0]
    dim = 3 * n_atoms
    centered = coords_bohr - coords_bohr.mean(axis=0, keepdims=True)
    tr_cols = []
    for axis in range(3):
        vec = np.zeros((n_atoms, 3), dtype=float)
        vec[:, axis] = 1.0
        tr_cols.append(vec.reshape(dim))
    for axis in range(3):
        unit = np.zeros(3, dtype=float)
        unit[axis] = 1.0
        rot = np.cross(centered, unit)
        if np.linalg.norm(rot) > 1e-8:
            tr_cols.append(rot.reshape(dim))
    tr_mat = np.column_stack(tr_cols)
    u, s, _vt = np.linalg.svd(tr_mat, full_matrices=True)
    rank = int(np.sum(s > 1e-7))
    return u[:, rank:]


def prfo_step(coords_bohr, grad_au, hess_au, *, max_step_bohr: float = 0.15, follow_vec=None):
    """Compute one Partitioned-RFO first-order saddle step in Cartesian Bohr."""
    import numpy as np

    coords = np.asarray(coords_bohr, dtype=float)
    grad = np.asarray(grad_au, dtype=float).reshape(-1)
    hess = 0.5 * (np.asarray(hess_au, dtype=float) + np.asarray(hess_au, dtype=float).T)
    basis = _internal_basis(coords)
    if basis.shape[1] < 1:
        raise ValueError("system has no internal degrees of freedom")

    h_int = basis.T @ hess @ basis
    h_int = 0.5 * (h_int + h_int.T)
    g_int = basis.T @ grad
    eigvals, eigvecs = np.linalg.eigh(h_int)
    f = eigvecs.T @ g_int

    cart_modes = basis @ eigvecs
    max_idx = 0
    if follow_vec is not None:
        ref = np.asarray(follow_vec, dtype=float).reshape(-1)
        ref_norm = float(np.linalg.norm(ref))
        if ref_norm > 1e-12:
            overlaps = np.abs(cart_modes.T @ (ref / ref_norm))
            max_idx = int(np.argmax(overlaps))
    followed_mode = cart_modes[:, max_idx].copy()

    # Maximize along the selected TS internal eigenmode (max_idx)
    b0 = float(eigvals[max_idx])
    f0 = float(f[max_idx])
    lambda_p = 0.5 * (b0 + math.sqrt(b0 * b0 + 4.0 * f0 * f0))
    denom0 = b0 - lambda_p
    if abs(denom0) < 1e-8:
        denom0 = -1e-8 if denom0 <= 0.0 else 1e-8

    step_eig = np.zeros_like(f)
    step_eig[max_idx] = -f0 / denom0

    # Minimize along all other internal eigenmodes
    min_indices = [idx for idx in range(len(eigvals)) if idx != max_idx]
    if min_indices:
        b_min = eigvals[min_indices]
        f_min = f[min_indices]
        m_dim = len(b_min) + 1
        aug = np.zeros((m_dim, m_dim), dtype=float)
        aug[:-1, :-1] = np.diag(b_min)
        aug[:-1, -1] = f_min
        aug[-1, :-1] = f_min
        lambda_n = float(np.linalg.eigvalsh(aug)[0])
        denoms = b_min - lambda_n
        denoms = np.where(np.abs(denoms) < 1e-8, 1e-8, denoms)
        step_eig[min_indices] = -f_min / denoms

    dx = basis @ (eigvecs @ step_eig)
    step_norm = float(np.linalg.norm(dx))
    if step_norm > max_step_bohr:
        dx = dx * (max_step_bohr / step_norm)
    return dx.reshape(coords.shape), {
        "lowest_eigenvalue_au": float(eigvals[0]),
        "second_eigenvalue_au": float(eigvals[1]) if len(eigvals) > 1 else None,
        "followed_mode_index": max_idx,
        "followed_eigenvalue_au": float(eigvals[max_idx]),
        "followed_mode_vector": followed_mode,
        "negative_eigenvalue_count": int(np.sum(eigvals < -1e-6)),
        "step_norm_bohr": float(np.linalg.norm(dx)),
        "grad_norm_au": float(np.linalg.norm(grad)),
        "grad_max_au": float(np.max(np.abs(grad))),
    }


def bofill_update(hess_au, dx_bohr, dg_au):
    """Symmetric Bofill (SR1/PSB hybrid) Hessian update for saddle-point search."""
    import numpy as np

    h = 0.5 * (np.asarray(hess_au, dtype=float) + np.asarray(hess_au, dtype=float).T)
    dx = np.asarray(dx_bohr, dtype=float).reshape(-1)
    dg = np.asarray(dg_au, dtype=float).reshape(-1)
    dx2 = float(dx @ dx)
    if dx2 < 1e-16:
        return h
    y = dg - h @ dx
    y2 = float(y @ y)
    ydx = float(y @ dx)
    if y2 < 1e-20:
        return h
    phi = (ydx * ydx) / (y2 * dx2)
    dh_psb = (np.outer(y, dx) + np.outer(dx, y)) / dx2 - (ydx / (dx2 * dx2)) * np.outer(dx, dx)
    # Algebraically identical to phi * (y y^T / ydx) without a singularity at ydx -> 0.
    dh = (ydx / (y2 * dx2)) * np.outer(y, y) + (1.0 - phi) * dh_psb
    updated = h + dh
    return 0.5 * (updated + updated.T)
