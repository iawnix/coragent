"""High-signal physical diagnostics for LLM counterfactual TS revision.

Extracts observational trajectory bond-length drift, force projections along
forming/breaking pairs, dominant imaginary-mode atom participation and bond
responses, unintended spectator bond shifts, and electronic/spin cues.
Never prescribes a mechanism verdict or certifies a transition state.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
import sys

import numpy as np

_PACK_ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "_shared").is_dir())
for _path in (_PACK_ROOT / "_shared", Path(__file__).resolve().parent):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from attempt_diagnostics_cli import parse_arguments  # noqa: E402
from geometry_safety import (  # noqa: E402
    COVALENT_RADII, _symbol as _normalize_element_symbol, assess, parse_gaussian_coordinate_blocks,
)
from ts_geometry_primitives import (  # noqa: E402
    audit_ts_seed,
    kabsch_align,
    internal_angle,
    internal_dihedral,
    internal_distance,
)


SCHEMA_INPUT = "chemical-attempt-diagnostics-input/1"
SCHEMA_OUTPUT = "chemical-attempt-diagnostics/1"

_DEFAULT_THRESHOLDS = {
    "imaginary_cutoff_cm-1": 10.0,
    "drift_angstrom": 0.05,
    "unexpected_change_angstrom": 0.35,
    "mode_step_angstrom": 0.05,
    "top_atoms": 5,
    "spin_contamination_delta": 0.10,
}


def _finite_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return float(value)


def _coords(value: object, count: int, name: str) -> np.ndarray:
    arr = np.asarray(value, dtype=float)
    if arr.shape != (count, 3) or not np.isfinite(arr).all():
        raise ValueError(f"{name} must be a finite ({count}, 3) array")
    return arr


def _radius(element: str) -> float:
    symbol = _normalize_element_symbol(element.strip()) if isinstance(element, str) else None
    if not symbol or symbol not in COVALENT_RADII:
        raise ValueError(f"unknown element symbol for covalent radius: {element!r}")
    return float(COVALENT_RADII[symbol])


def _coord_value(xyz: np.ndarray, indices: list[int]) -> tuple[float | None, str, str | None]:
    size = len(indices)
    if size == 2:
        return internal_distance(xyz[indices[0]], xyz[indices[1]]), "angstrom", None
    if size == 3:
        try:
            return internal_angle(xyz[indices[0]], xyz[indices[1]], xyz[indices[2]]), "degree", None
        except ValueError as exc:
            return None, "degree", str(exc)
    try:
        return internal_dihedral(xyz[indices[0]], xyz[indices[1]], xyz[indices[2]], xyz[indices[3]]), "degree", None
    except ValueError as exc:
        return None, "degree", str(exc)


def _angle_diff(final: float | None, initial: float | None, size: int) -> float | None:
    if final is None or initial is None:
        return None
    if size == 4:
        return float((final - initial + 180.0) % 360.0 - 180.0)
    return float(final - initial)


def _validate(spec: object) -> dict:
    if not isinstance(spec, dict) or spec.get("schema_version") != SCHEMA_INPUT:
        raise ValueError(f"{SCHEMA_INPUT} required")
    atom_ids = spec.get("atom_ids")
    elements = spec.get("elements")
    if (
        not isinstance(atom_ids, list)
        or not 2 <= len(atom_ids) <= 512
        or any(not isinstance(item, str) or not item for item in atom_ids)
        or len(set(atom_ids)) != len(atom_ids)
    ):
        raise ValueError("atom_ids must contain 2..512 distinct non-empty strings")
    if (
        not isinstance(elements, list)
        or len(elements) != len(atom_ids)
        or any(not isinstance(item, str) or not item.strip() for item in elements)
    ):
        raise ValueError("elements must match atom_ids length with element symbols")
    count = len(atom_ids)
    id_to_idx = {aid: i for i, aid in enumerate(atom_ids)}

    bond_changes_raw = spec.get("bond_changes")
    if not isinstance(bond_changes_raw, list) or not 1 <= len(bond_changes_raw) <= 64:
        raise ValueError("bond_changes must contain 1..64 entries")
    bond_changes = []
    seen_pairs: set[tuple[int, int]] = set()
    for row in bond_changes_raw:
        if not isinstance(row, dict):
            raise ValueError("bond_changes entries must be objects")
        pair_ids = row.get("atoms")
        if (
            not isinstance(pair_ids, list)
            or len(pair_ids) != 2
            or pair_ids[0] == pair_ids[1]
            or any(aid not in id_to_idx for aid in pair_ids)
        ):
            raise ValueError("each bond change requires two distinct known atom_ids")
        before = _finite_float(row.get("before"), "bond_changes.before")
        after = _finite_float(row.get("after"), "bond_changes.after")
        if before == after or not (0.0 <= before <= 3.0 and 0.0 <= after <= 3.0):
            raise ValueError("bond_changes before/after must differ and lie in [0, 3]")
        idx_pair = (id_to_idx[pair_ids[0]], id_to_idx[pair_ids[1]])
        canonical_pair = (min(idx_pair), max(idx_pair))
        if canonical_pair in seen_pairs:
            raise ValueError("duplicate atom pair in bond_changes")
        seen_pairs.add(canonical_pair)
        bond_changes.append({
            "atoms": [pair_ids[0], pair_ids[1]],
            "indices": list(idx_pair),
            "canonical_pair": canonical_pair,
            "before": before,
            "after": after,
            "role": "forming" if after > before else "breaking",
        })

    frames: list[np.ndarray] = []
    traj_raw = spec.get("trajectory_coordinates")
    if traj_raw is not None:
        if not isinstance(traj_raw, list) or not traj_raw:
            raise ValueError("trajectory_coordinates must be a non-empty list when supplied")
        frames = [_coords(frame, count, f"trajectory_coordinates[{i}]") for i, frame in enumerate(traj_raw)]
    initial = _coords(spec["initial_coordinates"], count, "initial_coordinates") if spec.get("initial_coordinates") is not None else None
    final = _coords(spec["final_coordinates"], count, "final_coordinates") if spec.get("final_coordinates") is not None else None
    if not frames:
        if initial is not None:
            frames.append(initial)
        if final is not None:
            frames.append(final)
    if not frames:
        raise ValueError("at least one of initial_coordinates, final_coordinates, or trajectory_coordinates is required")
    if initial is None:
        initial = frames[0]
    if final is None:
        final = frames[-1]

    gradients = _coords(spec["gradients"], count, "gradients") if spec.get("gradients") is not None else None

    energies = None
    if spec.get("energies_hartree") is not None:
        raw_e = spec["energies_hartree"]
        if not isinstance(raw_e, list) or not raw_e:
            raise ValueError("energies_hartree must be a non-empty list")
        energies = [_finite_float(v, f"energies_hartree[{i}]") for i, v in enumerate(raw_e)]

    max_forces = None
    if spec.get("max_forces") is not None:
        raw_f = spec["max_forces"]
        if not isinstance(raw_f, list) or not raw_f:
            raise ValueError("max_forces must be a non-empty list")
        max_forces = [_finite_float(v, f"max_forces[{i}]") for i, v in enumerate(raw_f)]

    frequencies = None
    normal_modes = None
    if spec.get("frequencies_cm-1") is not None:
        raw_freq = spec["frequencies_cm-1"]
        if not isinstance(raw_freq, list):
            raise ValueError("frequencies_cm-1 must be a list")
        frequencies = [_finite_float(v, f"frequencies_cm-1[{i}]") for i, v in enumerate(raw_freq)]
        if spec.get("normal_modes") is not None:
            raw_modes = spec["normal_modes"]
            if not isinstance(raw_modes, list) or len(raw_modes) != len(frequencies):
                raise ValueError("normal_modes length must match frequencies_cm-1")
            normal_modes = [_coords(m, count, f"normal_modes[{i}]") for i, m in enumerate(raw_modes)]

    tracked = []
    if spec.get("tracked_coordinates") is not None:
        raw_tracked = spec["tracked_coordinates"]
        if not isinstance(raw_tracked, list) or len(raw_tracked) > 64:
            raise ValueError("tracked_coordinates must be a list of at most 64 entries")
        for idx, item in enumerate(raw_tracked):
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
                raise ValueError(f"tracked_coordinates[{idx}] requires a non-empty name")
            aids = item.get("atoms")
            if (
                not isinstance(aids, list)
                or len(aids) not in (2, 3, 4)
                or len(set(aids)) != len(aids)
                or any(a not in id_to_idx for a in aids)
            ):
                raise ValueError(f"tracked_coordinates[{idx}] requires 2..4 distinct known atom_ids")
            tracked.append({"name": item["name"].strip(), "atoms": list(aids), "indices": [id_to_idx[a] for a in aids]})

    thresholds = dict(_DEFAULT_THRESHOLDS)
    if spec.get("thresholds") is not None:
        raw_t = spec["thresholds"]
        if not isinstance(raw_t, dict):
            raise ValueError("thresholds must be an object")
        for key, value in raw_t.items():
            if key not in thresholds:
                raise ValueError(f"unknown threshold: {key}")
            if key == "top_atoms":
                if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= count:
                    raise ValueError("thresholds.top_atoms must be an integer in 1..N")
                thresholds[key] = value
            else:
                num = _finite_float(value, f"thresholds.{key}")
                if num <= 0.0:
                    raise ValueError(f"thresholds.{key} must be positive")
                thresholds[key] = num

    electronic = spec.get("electronic")
    if electronic is not None and not isinstance(electronic, dict):
        raise ValueError("electronic must be an object when supplied")

    return {
        "atom_ids": atom_ids,
        "elements": elements,
        "bond_changes": bond_changes,
        "declared_pairs": seen_pairs,
        "frames": frames,
        "initial": initial,
        "final": final,
        "gradients": gradients,
        "energies": energies,
        "max_forces": max_forces,
        "frequencies": frequencies,
        "normal_modes": normal_modes,
        "tracked": tracked,
        "thresholds": thresholds,
        "electronic": electronic or {},
    }


def _energy_trend(energies: list[float] | None) -> dict | None:
    if not energies:
        return None
    if len(energies) == 1:
        return {"count": 1, "initial_hartree": energies[0], "final_hartree": energies[0], "delta_hartree": 0.0, "trend": "single_point"}
    diffs = [energies[i + 1] - energies[i] for i in range(len(energies) - 1)]
    peak_idx = int(np.argmax(energies))
    tol = 1e-6
    if all(d <= tol for d in diffs):
        trend = "flat" if abs(energies[-1] - energies[0]) <= tol else "decreasing"
    elif all(d >= -tol for d in diffs):
        trend = "increasing"
    elif 0 < peak_idx < len(energies) - 1 and energies[peak_idx] - max(energies[0], energies[-1]) > 1e-4:
        trend = "interior_peak"
    else:
        trend = "oscillating"
    return {
        "count": len(energies),
        "initial_hartree": energies[0],
        "final_hartree": energies[-1],
        "min_hartree": float(min(energies)),
        "max_hartree": float(max(energies)),
        "peak_index": peak_idx,
        "delta_hartree": float(energies[-1] - energies[0]),
        "trend": trend,
    }


def _force_trend(max_forces: list[float] | None) -> dict | None:
    if not max_forces:
        return None
    if len(max_forces) == 1:
        return {"count": 1, "initial": max_forces[0], "final": max_forces[0], "trend": "single_point"}
    ratio = max_forces[-1] / max(max_forces[0], 1e-12)
    if ratio < 0.7:
        trend = "decreasing"
    elif ratio > 1.3:
        trend = "increasing"
    else:
        trend = "plateau_or_oscillating"
    return {
        "count": len(max_forces),
        "initial": max_forces[0],
        "final": max_forces[-1],
        "min": float(min(max_forces)),
        "max": float(max(max_forces)),
        "trend": trend,
    }


def _angstrom_route(route: str) -> bool:
    """Only audit Cartesian lengths known to be in angstroms."""
    declarations = list(re.finditer(r"\bunits\b", route, re.I))
    if not declarations:
        return True
    if len(declarations) != 1:
        return False
    value = re.match(r"\s*=\s*(?:\(([^()]*)\)|(\w+))(?=\s|$)", route[declarations[0].end():])
    if not value:
        return False
    options = {option.strip().lower() for option in (value[1] or value[2] or "").split(",")}
    lengths = {"ang", "angstrom", "angstroms"}
    angles = {"deg", "degrees", "rad", "radians"}
    return bool(options & lengths) and options <= lengths | angles


def _seed_audit(request, data):
    """Review the actual input in the declared atom order, independently of optimizer drift."""
    if not isinstance(request, dict):
        raise ValueError("seed_audit must be an object")
    elements = [_normalize_element_symbol(e.strip()) for e in data["elements"]]
    count = len(elements)
    reference = _coords(request.get("reactant_coordinates"), count, "reactant_coordinates")
    seed = data["initial"]
    tags = []
    if "gaussian_input" in request:
        text = request["gaussian_input"]
        # A whitespace-only line terminates the route, including in CRLF inputs.
        route = re.search(r"(?m)^[ \t]*#[^\n]*(?:\n(?=[ \t]*\S)[^\n]+)*", text) if isinstance(text, str) else None
        if not route or re.search(r"(?im)^\s*--link1--", text) or not _angstrom_route(route[0]):
            raise ValueError("use a single Gaussian input with default or explicit angstrom units")
        blocks = parse_gaussian_coordinate_blocks(text)
        # QST2 has no TS seed. QST3 puts the guess after the two endpoints.
        if re.search(r"\bqst2\b", route[0], re.I):
            raise ValueError("QST2 supplies endpoints, not an explicit TS seed")
        expected = 3 if re.search(r"\bqst3\b", route[0], re.I) else 1
        if len(blocks) != expected or any([row[0] for row in block] != elements for block in blocks):
            raise ValueError("expected one Cartesian seed or QST3 with matching element order")
        seed = _coords([row[1:] for row in blocks[-1]], count, "solver coordinates")
        if not np.allclose(seed, data["initial"], rtol=0, atol=1e-5):
            tags.append("solver_seed_mismatch")

    changes = data["bond_changes"]
    pairs = {role: [row["indices"] for row in changes if row["role"] == role] for role in ("forming", "breaking")}
    spectators = request.get("spectators", [])
    if not isinstance(spectators, list) or any(not isinstance(pair, list) or len(pair) != 2 for pair in spectators):
        raise ValueError("spectators must be an array of zero-based index pairs")
    edits = audit_ts_seed(reference, seed, **pairs, spectators=spectators,
                          direction_tol=request.get("direction_tol", 0.01),
                          spectator_tol=request.get("spectator_tol", 0.15))
    for status in ("unchanged", "reversed", "distorted"):
        if any(row["status"] == status for row in edits):
            tags.append("seed_pair_" + status)
    hydrogen_issues = []
    for i, element in enumerate(elements):
        if element != "H":
            continue
        transfers = [row for row in changes if i in row["indices"]]
        partners = {row["role"]: j for row in transfers for j in row["indices"] if j != i}
        if not transfers:
            continue
        if len(transfers) != 2 or len(partners) != 2:
            reason = "expected_one_breaking_and_one_forming_bond"
        elif (internal_distance(reference[i], reference[partners["breaking"]]) >=
              internal_distance(reference[i], reference[partners["forming"]])):
            reason = "reactant_donor_not_closer_than_acceptor"
        else:
            continue
        hydrogen_issues.append({"atom_id": data["atom_ids"][i], "reason": reason})
    if hydrogen_issues:
        tags.append("review_hydrogen_ownership")

    previous = request.get("previous_seeds", {})
    if (not isinstance(previous, dict) or "reactant" in previous
            or any(not isinstance(label, str) or not label.strip() for label in previous)):
        raise ValueError("previous_seeds must map distinct labels other than reactant to mapped coordinates")
    tol = _finite_float(request.get("equivalence_tol", 1e-4), "equivalence_tol")
    if tol < 0:
        raise ValueError("equivalence_tol must be non-negative")
    comparisons = {}
    for label, coords in {"reactant": reference, **previous}.items():
        target = _coords(coords, count, "comparison coordinates")
        if count == 2:
            # Also report coincident atoms, for which a rotation axis is undefined.
            maximum = rmsd = abs(internal_distance(*seed) - internal_distance(*target)) / 2
        else:
            aligned, rmsd = kabsch_align(seed, range(count), target)
            # A single moving hydrogen can be diluted in a whole-molecule RMSD.
            maximum = float(np.linalg.norm(aligned - target, axis=1).max())
        comparisons[label] = {"rmsd": rmsd, "max_displacement": maximum, "equivalent": maximum <= tol}
    if comparisons["reactant"]["equivalent"]:
        tags.append("seed_matches_reactant")
    if any(comparisons[label]["equivalent"] for label in previous):
        tags.append("seed_repeats_previous")
    safety = assess(elements, seed.tolist(), profile="ts_candidate", reaction_pairs=data["declared_pairs"])
    if safety["verdict"] != "safe":
        tags.append("unsafe_seed_geometry")
    return {"edits": edits, "comparisons": comparisons, "geometry_safety": safety,
            "hydrogen_issues": hydrogen_issues, "review_flags": tags}


def diagnose(spec: dict) -> dict:
    """Produce observational trajectory, gradient, mode, and spectator diagnostics."""
    data = _validate(spec)
    atom_ids = data["atom_ids"]
    elements = data["elements"]
    frames = data["frames"]
    initial = data["initial"]
    final = data["final"]
    thresholds = data["thresholds"]
    drift_tol = thresholds["drift_angstrom"]
    mid = frames[len(frames) // 2]

    center_indices = sorted({idx for bc in data["bond_changes"] for idx in bc["indices"]})
    center_set = set(center_indices)

    bond_evolution = []
    for bc in data["bond_changes"]:
        i, j = bc["indices"]
        series = [internal_distance(frame[i], frame[j]) for frame in frames]
        r_init = internal_distance(initial[i], initial[j])
        r_mid = internal_distance(mid[i], mid[j])
        r_final = internal_distance(final[i], final[j])
        delta = r_final - r_init
        if delta < -drift_tol:
            direction = "approaching"
        elif delta > drift_tol:
            direction = "receding"
        else:
            direction = "stable"
        if bc["role"] == "forming":
            trend = "toward_product" if direction == "approaching" else "toward_reactant" if direction == "receding" else "unchanged"
        else:
            trend = "toward_product" if direction == "receding" else "toward_reactant" if direction == "approaching" else "unchanged"
        entry = {
            "atoms": bc["atoms"],
            "role": bc["role"],
            "before": bc["before"],
            "after": bc["after"],
            "initial_angstrom": r_init,
            "mid_angstrom": r_mid,
            "final_angstrom": r_final,
            "min_angstrom": float(min(series)),
            "max_angstrom": float(max(series)),
            "delta_angstrom": float(delta),
            "direction": direction,
            "trend": trend,
        }
        if data["gradients"] is not None:
            grad = data["gradients"]
            bond_vec = final[j] - final[i]
            bond_norm = float(np.linalg.norm(bond_vec))
            if bond_norm > 1e-10:
                u = bond_vec / bond_norm
                # Physical force F = -dE/dR; relative force along stretching axis u is (F_j - F_i) . u / 2.
                rel_force = float(np.dot((-grad[j]) - (-grad[i]), u) * 0.5)
                entry["force_along_stretch"] = rel_force
                entry["force_tendency"] = (
                    "pulling_together" if rel_force < -1e-4 else "pushing_apart" if rel_force > 1e-4 else "near_zero"
                )
        bond_evolution.append(entry)

    tracked_evolution = []
    for item in data["tracked"]:
        idxs = item["indices"]
        v_init, unit_name, err_init = _coord_value(initial, idxs)
        v_mid, _, err_mid = _coord_value(mid, idxs)
        v_final, _, err_final = _coord_value(final, idxs)
        entry = {
            "name": item["name"],
            "atoms": item["atoms"],
            "unit": unit_name,
            "initial": v_init,
            "mid": v_mid,
            "final": v_final,
            "delta": _angle_diff(v_final, v_init, len(idxs)),
        }
        undefined = {label: err for label, err in (("initial", err_init), ("mid", err_mid), ("final", err_final)) if err}
        if undefined:
            entry["undefined_frames"] = undefined
        tracked_evolution.append(entry)

    imaginary_modes = []
    cutoff = thresholds["imaginary_cutoff_cm-1"]
    step = thresholds["mode_step_angstrom"]
    top_k = thresholds["top_atoms"]
    if data["frequencies"] is not None:
        for mode_idx, freq in enumerate(data["frequencies"]):
            if freq >= -cutoff:
                continue
            mode_entry: dict = {"mode_index": mode_idx, "frequency_cm-1": freq}
            if data["normal_modes"] is not None:
                vec = data["normal_modes"][mode_idx]
                total_norm = float(np.linalg.norm(vec))
                if total_norm > 1e-12:
                    normed = vec / total_norm
                    per_atom = np.linalg.norm(normed, axis=1)
                    sq = per_atom ** 2
                    order = np.argsort(-per_atom)[:top_k]
                    mode_entry["top_displaced_atoms"] = [
                        {
                            "atom_id": atom_ids[int(idx)],
                            "element": elements[int(idx)],
                            "displacement_norm": float(per_atom[int(idx)]),
                            "squared_norm_fraction": float(sq[int(idx)]),
                            "in_reaction_center": int(idx) in center_set,
                        }
                        for idx in order
                    ]
                    center_fraction = float(sq[center_indices].sum())
                    mode_entry["reaction_center_fraction"] = center_fraction
                    if center_fraction >= 0.50:
                        character = "reaction_center_dominated"
                    elif center_fraction >= 0.20:
                        character = "mixed_center_and_spectator"
                    else:
                        character = "spectator_or_torsion_dominated"
                    mode_entry["character_hint"] = character
                    plus = final + step * normed
                    minus = final - step * normed
                    responses = []
                    for bc in data["bond_changes"]:
                        i, j = bc["indices"]
                        dr = (internal_distance(plus[i], plus[j]) - internal_distance(minus[i], minus[j])) / (2.0 * step)
                        responses.append({
                            "atoms": bc["atoms"],
                            "role": bc["role"],
                            "response_per_angstrom": float(dr),
                        })
                    mode_entry["bond_change_responses"] = responses
            imaginary_modes.append(mode_entry)

    # Detect unintended bond shifts or severe collapses outside declared bond_changes.
    unintended = []
    shift_tol = thresholds["unexpected_change_angstrom"]
    radii = [_radius(el) for el in elements]
    n_atoms = len(atom_ids)
    for a in range(n_atoms):
        for b in range(a + 1, n_atoms):
            if (a, b) in data["declared_pairs"]:
                continue
            r0 = internal_distance(initial[a], initial[b])
            r1 = internal_distance(final[a], final[b])
            rsum = radii[a] + radii[b]
            delta = r1 - r0
            if r1 < max(0.35, 0.5 * rsum):
                unintended.append({
                    "atoms": [atom_ids[a], atom_ids[b]],
                    "elements": [elements[a], elements[b]],
                    "kind": "atomic_collapse",
                    "initial_angstrom": r0,
                    "final_angstrom": r1,
                    "delta_angstrom": float(delta),
                })
            elif r1 < 1.25 * rsum and delta < -shift_tol:
                unintended.append({
                    "atoms": [atom_ids[a], atom_ids[b]],
                    "elements": [elements[a], elements[b]],
                    "kind": "unexpected_bond_formation_or_close_contact",
                    "initial_angstrom": r0,
                    "final_angstrom": r1,
                    "delta_angstrom": float(delta),
                })
            elif r0 < 1.25 * rsum and delta > shift_tol:
                unintended.append({
                    "atoms": [atom_ids[a], atom_ids[b]],
                    "elements": [elements[a], elements[b]],
                    "kind": "unexpected_bond_elongation_or_cleavage",
                    "initial_angstrom": r0,
                    "final_angstrom": r1,
                    "delta_angstrom": float(delta),
                })

    electronic = dict(data["electronic"])
    spin_delta = None
    if electronic.get("s2_actual") is not None and electronic.get("s2_expected") is not None:
        spin_delta = _finite_float(electronic["s2_actual"], "electronic.s2_actual") - _finite_float(
            electronic["s2_expected"], "electronic.s2_expected"
        )
        electronic["spin_contamination_delta"] = float(spin_delta)

    observation_tags: list[str] = []
    trends = [row["trend"] for row in bond_evolution]
    if trends and all(t == "toward_reactant" for t in trends):
        observation_tags.append("all_bond_changes_receding_toward_reactant")
    elif trends and all(t == "toward_product" for t in trends):
        observation_tags.append("all_bond_changes_advancing_toward_product")
    elif any(t == "toward_reactant" for t in trends) and any(t == "toward_product" for t in trends):
        observation_tags.append("mixed_bond_evolution_directions")
    elif trends and all(t == "unchanged" for t in trends):
        observation_tags.append("reaction_center_distances_nearly_unchanged")

    if any(m.get("character_hint") == "reaction_center_dominated" for m in imaginary_modes):
        observation_tags.append("reaction_center_imaginary_mode_present")
    if any(m.get("character_hint") == "spectator_or_torsion_dominated" for m in imaginary_modes):
        observation_tags.append("spectator_imaginary_mode_present")
    if len(imaginary_modes) > 1:
        observation_tags.append("multiple_imaginary_modes_present")
    if data["frequencies"] is not None and len(imaginary_modes) == 0:
        observation_tags.append("no_imaginary_mode_above_cutoff")
    if unintended:
        observation_tags.append("unexpected_spectator_geometry_shift")
    if spin_delta is not None and abs(spin_delta) > thresholds["spin_contamination_delta"]:
        observation_tags.append("elevated_spin_contamination")

    audit = {}
    if "seed_audit" in spec:
        if spec.get("initial_coordinates") is None:
            raise ValueError("seed_audit requires explicit initial_coordinates")
        audit["seed_audit"] = _seed_audit(spec["seed_audit"], data)
        observation_tags.extend(audit["seed_audit"]["review_flags"])

    return {
        "schema_version": SCHEMA_OUTPUT,
        **audit,
        "frame_count": len(frames),
        "reaction_center_atoms": [atom_ids[i] for i in center_indices],
        "bond_evolution": bond_evolution,
        "tracked_coordinate_evolution": tracked_evolution,
        "imaginary_modes": imaginary_modes,
        "unintended_contacts_or_bond_shifts": unintended,
        "energy_summary": _energy_trend(data["energies"]),
        "force_summary": _force_trend(data["max_forces"]),
        "electronic": electronic,
        "observation_tags": observation_tags,
        "scope": (
            "Observational trajectory, gradient, imaginary-mode, and spectator-shift diagnostics for LLM "
            "counterfactual revision. Does not certify a saddle point, reaction mechanism, or recovery route."
        ),
    }


def run(args) -> dict:
    output = args.output_dir
    if output.exists():
        raise ValueError("new output directory required")
    spec = json.loads(args.input.read_text(encoding="utf-8"))
    result = diagnose(spec)
    output.mkdir(parents=True)
    (output / "result.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return result


if __name__ == "__main__":
    run(parse_arguments())
