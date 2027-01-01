"""Gaussian TS/Freq input preparation and artifact parsing."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import List, Tuple
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "_shared"))

def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return path


Coord = Tuple[str, float, float, float]
Frame = Tuple[str, List[Coord]]

ROUTE_KEYWORDS_WITH_KNOWN_LINE_WRAPS = (
    ("noeigentest", "NoEigenTest"),
    ("maxcycles", "MaxCycles"),
    ("maxcycle", "MaxCycle"),
    ("ultrafine", "UltraFine"),
    ("verytight", "VeryTight"),
    ("tight", "Tight"),
    ("calcfc", "CalcFC"),
    ("nosymm", "NoSymm"),
    ("freq", "Freq"),
    ("xqc", "XQC"),
    ("qc", "QC"),
)


# Validators stage this module together with the same shared XYZ reader.
from xyz import PERIODIC_TABLE, read_xyz_frames, select_frame
from gaussian_input import serialize_structures


_WRONG_CURVATURE = r"Wrong number of Negative eigenvalues:\s*Desired=\s*(\d+)\s+Actual=\s*(\d+)"


def classify_gaussian_failure(output: str, returncode: int | None = None) -> dict[str, object] | None:
    """Classify a Gaussian backend failure from its captured output.

    The execution wrapper also runs an environment guard. Keeping this
    classifier in the Gaussian skill makes a Link 101 coordinate-transform
    failure visible as a backend/scientific failure instead of an environment
    probe failure.
    """
    text = output if isinstance(output, str) else str(output or "")
    # Gaussian may concatenate several Link1 jobs in one output file.  The
    # parser treats the final section as the authoritative result, so failure
    # classification must use the same scope.  Otherwise an earlier failed
    # section can leave a stale diagnostic on a later successful calculation.
    selected = select_job_section(text.splitlines())
    section_lines = selected.get("lines")
    if isinstance(section_lines, list):
        text = "\n".join(section_lines)
    mismatch = re.search(_WRONG_CURVATURE, text, re.IGNORECASE)
    if mismatch:
        return {
            "code": "gaussian_wrong_negative_eigenvalues",
            "stage": "backend_execution",
            "retryable": False,
            "detail": f"Optimizer Hessian expected {mismatch[1]} negative eigenvalues and found {mismatch[2]}. "
                      "Inspect the mode and reaction center, then revise the seed or Hessian. "
                      "This count is not an analytical frequency result.",
        }
    if re.search(r"RedCar/ORedCr failed for GTrans", text, re.IGNORECASE):
        detail = "Gaussian Link 101 failed during redundant-coordinate transformation (RedCar/ORedCr)"
        if re.search(r"segmentation violation", text, re.IGNORECASE):
            detail += " and reported a segmentation violation"
        return {
            "code": "gaussian_link101_coordinate_transform",
            "stage": "backend_execution",
            "retryable": False,
            "detail": detail,
        }
    if re.search(r"Maximum number of corrector steps exce(?:e)?ded|Delta-x Convergence NOT Met", text, re.IGNORECASE):
        return {
            "code": "gaussian_link123_irc_corrector_limit",
            "stage": "backend_execution",
            "retryable": False,
            "detail": "Gaussian Link 123 IRC corrector integration failed to converge; use LQA, smaller StepSize, or endpoint_relaxation from the last accepted point",
        }
    if re.search(r"PESDtA:\s*Invalid IPoint", text, re.IGNORECASE):
        return {
            "code": "gaussian_link123_irc_invalid_point",
            "stage": "backend_execution",
            "retryable": False,
            "detail": "Gaussian Link 123 reported PESDtA invalid IPoint during IRC integration",
        }
    if re.search(r"You must use ReadCartesianFC,(?:\s*ReadFC,)?\s*FCCards,\s*or CalcFC with IRC", text, re.IGNORECASE):
        return {
            "code": "gaussian_irc_hessian_missing",
            "stage": "backend_execution",
            "retryable": False,
            "detail": "Gaussian IRC requires CalcFC, RCFC/ReadCartesianFC, ReadFC, or FCCards",
        }
    if re.search(r"Old file\s+\"[^\"]+\"\s+could not be opened|FileIO operation on non-existent file", text, re.IGNORECASE):
        return {
            "code": "gaussian_checkpoint_or_fileio_error",
            "stage": "backend_execution",
            "retryable": False,
            "detail": "Gaussian could not open the referenced checkpoint or FileIO file",
        }
    if re.search(r"QPErr", text, re.IGNORECASE):
        return {
            "code": "gaussian_route_syntax_error",
            "stage": "backend_execution",
            "retryable": False,
            "detail": "Gaussian Link 1 rejected the route card with a QPErr syntax error",
        }
    if re.search(r"FormBX had a problem|Bend failed for angle|Error in internal coordinate system", text, re.IGNORECASE):
        return {
            "code": "gaussian_link103_internal_coordinate_error",
            "stage": "backend_execution",
            "retryable": False,
            "detail": "Gaussian Link 103 failed in redundant internal coordinates (FormBX/Bend)",
        }
    if re.search(r"Convergence failure", text, re.IGNORECASE):
        return {
            "code": "gaussian_link502_scf_convergence",
            "stage": "backend_execution",
            "retryable": False,
            "detail": "Gaussian SCF failed to converge",
        }
    if re.search(r"Number of steps exceeded", text, re.IGNORECASE):
        return {
            "code": "gaussian_link9999_optimization_limit",
            "stage": "backend_execution",
            "retryable": False,
            "detail": "Gaussian optimization exceeded its maximum step count",
        }
    if re.search(r"galloc:\s*could not allocate memory", text, re.IGNORECASE):
        return {
            "code": "gaussian_memory_allocation_error",
            "stage": "backend_execution",
            "retryable": False,
            "detail": "Gaussian failed to allocate requested memory (galloc)",
        }
    # Gaussian 09/16 prints "Error termination via Lnk1e in /path/g16/l123.exe":
    # Lnk1e is the common error-exit routine; the actual failing link is l<N>.exe.
    exe_link = re.search(r"Error termination via Lnk\d+e\s+in\s+[^\r\n]*?[/\\]l(\d+)\.exe", text, re.IGNORECASE)
    if exe_link:
        link_num = int(exe_link.group(1))
        return {
            "code": f"gaussian_link{link_num:03d}_error",
            "stage": "backend_execution",
            "retryable": False,
            "detail": f"Gaussian terminated in Link {link_num}",
        }
    link = re.search(r"Error termination via Lnk(\d+)e", text, re.IGNORECASE)
    if link:
        return {
            "code": f"gaussian_link{int(link.group(1)):03d}_error",
            "stage": "backend_execution",
            "retryable": False,
            "detail": f"Gaussian terminated in Link {int(link.group(1))}",
        }
    if re.search(r"segmentation violation", text, re.IGNORECASE):
        return {
            "code": "gaussian_segmentation_violation",
            "stage": "backend_execution",
            "retryable": False,
            "detail": "Gaussian reported a segmentation violation",
        }
    if returncode not in (None, 0):
        return {
            "code": "gaussian_backend_exit",
            "stage": "backend_execution",
            "retryable": False,
            "detail": f"Gaussian exited with code {returncode}",
        }
    return None


def read_xyz(path: Path, frame: str = "only") -> tuple[int, str, list[Coord]]:
    return select_frame(read_xyz_frames(path), frame)


def normalize_route(route: str) -> str:
    route = route.strip()
    if not route:
        raise ValueError("Gaussian route section cannot be empty")
    if route.startswith("#"):
        return route
    return f"#P {route}"


def write_gjf(
    path: Path,
    title: str,
    coords: list[Coord],
    route: str,
    charge: int,
    multiplicity: int,
    nproc: int,
    mem: str,
    chk: str,
    extra_sections: list[str],
) -> None:
    if nproc <= 0:
        raise ValueError("--nproc must be positive")
    if multiplicity <= 0:
        raise ValueError("--multiplicity must be positive")

    lines = [
        f"%chk={chk}",
        f"%nprocshared={nproc}",
        f"%mem={mem}",
        normalize_route(route),
    ]
    body = serialize_structures([{'title': title, 'charge': charge, 'multiplicity': multiplicity, 'atoms': coords}])
    text = '\n'.join(lines) + '\n\n' + body
    for section in extra_sections:
        if section.strip():
            text += section.rstrip() + '\n\n'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def read_extra_sections(paths: list[Path]) -> list[str]:
    return [path.read_text(encoding="utf-8") for path in paths]


def route_requires_extra_section(route: str) -> bool:
    normalized = normalize_route(route).lower()
    return bool(re.search(r"(^|[\s/#(),])gen(ecp)?($|[\s/#(),])", normalized))


def compact_route(route: str) -> str:
    route = normalize_route_readback(route).strip()
    route = re.sub(r"^\s*#\s*[pnPN]?\s*", "", route)
    route = re.sub(r"\s*=\s*", "=", route)
    route = re.sub(r"\(\s+", "(", route)
    route = re.sub(r"\s+\)", ")", route)
    return re.sub(r"\s+", " ", route).strip().lower()


def normalize_route_readback(route: str) -> str:
    """Repair Gaussian fixed-width line wraps inside known route keywords."""

    normalized = route
    for keyword, canonical in ROUTE_KEYWORDS_WITH_KNOWN_LINE_WRAPS:
        pattern = r"\b" + r"\s*".join(re.escape(character) for character in keyword) + r"\b"
        normalized = re.sub(pattern, canonical, normalized, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", normalized).strip()


def read_gjf_route(path: Path) -> str:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    route_lines: list[str] = []
    in_route = False
    for line in lines:
        stripped = line.strip()
        if not in_route:
            if stripped.startswith("#"):
                route_lines.append(stripped)
                in_route = True
            continue
        if not stripped:
            break
        route_lines.append(stripped)
    return normalize_route_readback(" ".join(route_lines))


GAUSSIAN_ROUTE_WRAP_WIDTH = 70


def _strip_gaussian_margin(line: str) -> str:
    raw = line.rstrip("\r\n")
    return raw[1:] if raw.startswith(" ") else raw


def _join_log_route_lines(raw_lines: list[str]) -> str:
    """Reconstruct Gaussian route lines, unwrapping 70-column hard wraps."""
    parts: list[str] = []
    prev_wrapped = False
    for index, raw in enumerate(raw_lines):
        chunk = _strip_gaussian_margin(raw)
        if index > 0:
            parts.append("" if prev_wrapped else " ")
        parts.append(chunk)
        prev_wrapped = len(chunk) == GAUSSIAN_ROUTE_WRAP_WIDTH
    return "".join(parts)


def extract_log_route(lines: list[str]) -> str | None:
    route_lines: list[str] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("#"):
            continue
        route_lines.append(line)
        for following in lines[index + 1 :]:
            next_line = following.strip()
            if not next_line or next_line.startswith("----"):
                break
            route_lines.append(following)
        break
    if not route_lines:
        return None
    return normalize_route_readback(_join_log_route_lines(route_lines))


def route_settings(route: str | None) -> dict[str, object]:
    if not route:
        return {}
    compacted = compact_route(route)
    settings: dict[str, object] = {
        "route_compact": compacted,
        "has_opt": "opt" in compacted,
        "has_ts": _route_has_opt_option(compacted, "ts"),
        "has_irc": "irc" in compacted,
        "has_scan": _route_has_opt_option(compacted, "scan") or re.search(r"\bscan\b", compacted) is not None,
        "has_freq": "freq" in compacted,
        "has_qst2": "qst2" in compacted,
        "has_qst3": "qst3" in compacted,
    }
    for key in ("maxcycle", "maxcycles", "maxpoints", "stepsize"):
        match = re.search(rf"\b{key}\s*=\s*(\d+)", compacted)
        if match:
            canonical = "maxcycle" if key == "maxcycles" else key
            settings[canonical] = int(match.group(1))
    return settings


def _route_has_opt_option(compacted_route: str, option: str) -> bool:
    """Return whether an option is explicitly selected inside ``Opt``."""

    match = re.search(r"\bopt\b(?:\s*=\s*(?:\(([^)]*)\)|([^\s]+)))?", compacted_route)
    if not match:
        return False
    options = match.group(1) or match.group(2) or ""
    return re.search(rf"\b{re.escape(option)}\b", options) is not None


def route_expectation(expected_route: str | None, log_route: str | None, text: str) -> dict[str, object]:
    if not expected_route:
        return {"checked": False, "reason": "no_expected_route"}
    expected_compact = compact_route(expected_route)
    log_compact = compact_route(log_route or "")
    expected_settings = route_settings(expected_route)
    log_settings = route_settings(log_route)
    mismatches: list[str] = []
    if not log_compact:
        mismatches.append("missing_log_route")
    elif expected_compact != log_compact:
        mismatches.append("route_text_differs")
    for key in ("maxcycle", "maxpoints", "stepsize"):
        if key in expected_settings and key in log_settings and expected_settings[key] != log_settings[key]:
            mismatches.append(f"{key}_differs")
    effective_maxima = sorted({int(value) for value in re.findall(r"out of a maximum of\s+(\d+)", text, flags=re.I)})
    return {
        "checked": True,
        "matched": not mismatches,
        "mismatches": mismatches,
        "expected_route": expected_route,
        "log_route": log_route,
        "expected_settings": expected_settings,
        "log_settings": log_settings,
        "effective_step_maxima": effective_maxima,
        "effective_step_limits_are_route_validation": False,
    }


def split_job_sections(lines: list[str]) -> list[dict[str, object]]:
    sections: list[dict[str, object]] = []
    start = 0
    for i, line in enumerate(lines):
        is_link1_separator = re.match(r"^\s*--Link1--\s*$", line) is not None
        is_concatenated_start = (
            i > start
            and re.match(r"^\s*Entering Link 1\b", line) is not None
            and any("Normal termination of Gaussian" in prior or "Error termination" in prior
                    for prior in lines[start:i])
        )
        if not is_link1_separator and not is_concatenated_start:
            continue
        if any(part.strip() for part in lines[start:i]):
            sections.append({"index": len(sections), "start_line": start + 1, "end_line": i, "lines": lines[start:i]})
        start = i + 1 if is_link1_separator else i
    if any(part.strip() for part in lines[start:]):
        sections.append({"index": len(sections), "start_line": start + 1, "end_line": len(lines), "lines": lines[start:]})
    return sections or [{"index": 0, "start_line": 1, "end_line": len(lines), "lines": lines}]


def select_job_section(lines: list[str], section_index: int | None = None) -> dict[str, object]:
    sections = split_job_sections(lines)
    if section_index is None:
        section = dict(sections[-1])
        section["selection_reason"] = "default_final_section"
        section["section_count"] = len(sections)
        return section
    if section_index < 0 or section_index >= len(sections):
        raise ValueError(f"section index {section_index} out of range for {len(sections)} section(s)")
    section = dict(sections[section_index])
    section["selection_reason"] = "explicit_section_index"
    section["section_count"] = len(sections)
    return section


def parse_float(pattern: str, text: str) -> float | None:
    matches = re.findall(pattern, text)
    if not matches:
        return None
    value = matches[-1]
    if isinstance(value, tuple):
        value = value[-1]
    return float(value.replace("D", "E"))


def parse_frequencies(lines: list[str]) -> list[float]:
    freqs: list[float] = []
    for line in lines:
        freq_match = re.search(r"Frequencies\s+---?\s*(.+)", line)
        if not freq_match:
            continue
        values = freq_match.group(1)
        freqs.extend(float(part.replace('D', 'E').replace('d', 'e')) for part in values.split())
    return freqs


def parse_frequency_tables(lines: list[str]) -> list[dict[str, object]]:
    """Return contiguous Gaussian frequency tables in a job section.

    Opt=CalcAll jobs can print force-constant frequency tables during
    optimization and then print the final harmonic Freq section. TS/Freq gating
    must use the final frequency table, while earlier tables remain audit data.
    """

    tables: list[dict[str, object]] = []
    current: dict[str, object] | None = None
    for index, line in enumerate(lines):
        if _starts_frequency_section(line):
            if current is not None:
                current["end_line"] = index
            # An unfinished final Freq section must not expose an earlier table
            # from Opt=CalcAll as the final frequency evidence.
            current = {"index": len(tables), "start_line": index + 1, "end_line": index + 1, "frequencies": []}
            tables.append(current)
            continue
        freq_match = re.search(r"Frequencies\s+---?\s*(.+)", line)
        if not freq_match:
            if current is not None and _ends_frequency_table(line):
                current["end_line"] = index
                current = None
            continue
        values = freq_match.group(1)
        freqs = [float(part.replace('D', 'E').replace('d', 'e')) for part in values.split()]
        if current is None:
            current = {"index": len(tables), "start_line": index + 1, "end_line": index + 1, "frequencies": []}
            tables.append(current)
        current["end_line"] = index + 1
        current_frequencies = current["frequencies"]
        if not isinstance(current_frequencies, list):
            raise TypeError("internal parser error: frequency table has unexpected shape")
        current_frequencies.extend(freqs)
    return tables


def selected_frequency_table(lines: list[str]) -> dict[str, object]:
    tables = parse_frequency_tables(lines)
    if not tables:
        return {
            "index": None,
            "start_line": None,
            "end_line": None,
            "selection_reason": "no_frequency_table",
            "table_count": 0,
            "frequencies": [],
        }
    table = dict(tables[-1])
    table["selection_reason"] = "default_final_frequency_table"
    table["table_count"] = len(tables)
    return table


def parse_normal_modes(lines: list[str], atom_count: int) -> list[dict[str, object]]:
    """Extract the final harmonic table's unweighted Cartesian displacements."""
    import math
    table = selected_frequency_table(lines)
    if not table['frequencies'] or atom_count < 1:
        return []
    modes = []
    for index in range(table['start_line'] - 1, len(lines)):
        line = lines[index]
        if 'Frequencies --' not in line:
            continue
        frequencies = [float(x.replace('D', 'E').replace('d', 'e')) for x in line.split('--', 1)[1].split()]
        if len(modes) + len(frequencies) > len(table['frequencies']):
            break
        header = None
        for j in range(index + 1, min(index + 12, len(lines))):
            if re.match(r'\s*Atom\s+AN\s+', lines[j]):
                header = j
                break
            if 'Frequencies --' in lines[j]:
                break
        if header is None:
            return []
        displacements = [[] for _ in frequencies]
        atomic_numbers = []
        for atom_index, row in enumerate(lines[header + 1:header + 1 + atom_count], 1):
            fields = row.split()
            if len(fields) != 2 + 3 * len(frequencies) or int(fields[0]) != atom_index:
                return []
            atomic_numbers.append(int(fields[1]))
            values = [float(x.replace('D', 'E').replace('d', 'e')) for x in fields[2:]]
            if not all(math.isfinite(x) for x in values):
                return []
            for k in range(len(frequencies)):
                displacements[k].append(values[3*k:3*k+3])
        if len(atomic_numbers) != atom_count:
            return []
        modes.extend({'frequency_cm-1': frequency, 'displacements': vector, 'atomic_numbers': atomic_numbers}
                     for frequency, vector in zip(frequencies, displacements))
        if len(modes) == len(table['frequencies']):
            return modes
    return []


def _ends_frequency_table(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    return (
        stripped.startswith("Thermochemistry")
        or stripped.startswith("Zero-point correction=")
        or stripped.startswith("Entering Link 1")
        or stripped.startswith("Leave Link")
        or stripped.startswith("Step number")
        or stripped.startswith("Optimization completed")
        or stripped.startswith("GradGradGrad")
        or stripped.startswith("Input orientation:")
        or stripped.startswith("Standard orientation:")
        or stripped.startswith("SCF Done:")
    )


def _starts_frequency_section(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("Harmonic frequencies")


def _parse_convergence_number(token: str) -> float | str:
    try:
        return float(token.replace("D", "E"))
    except ValueError:
        return token


def optimization_phase(lines: list[str]):
    """Separate the one-shot Hessian diagnostic after an Opt+Freq calculation.

    Gaussian's automatic frequency link runs Berny once with a maximum of two
    steps after Link 716. This is not a new geometry optimization. Only exclude
    that block when no subsequent SCF/geometry iteration or explicit route is
    present; a real restart must still invalidate an earlier stationary point.
    """
    harmonic = [i for i, line in enumerate(lines) if line.strip().startswith('Harmonic frequencies')]
    if harmonic:
        start = harmonic[-1]
        for i in range(start + 1, len(lines)):
            if not re.search(r'Step number\s+1\s+out of a maximum of\s+2\s*$', lines[i]):
                continue
            tail = lines[i:]
            # Under #/#N (non-#P), Gaussian omits "Leave Link 716" lines while
            # still running the post-frequency 2-step Berny diagnostic.
            if (any('Stationary point found' in line for line in lines[:start])
                    and not any(re.search(r'SCF Done:|^\s*#|Step number\s+(?:[2-9]\b|\d{2,}\b)|Optimization stopped', line)
                                for line in tail)):
                return lines[:i], tail
    return lines, []


def parse_optimization(lines: list[str]):
    """Read the final optimization attempt, retaining the solver's completion rule."""
    lines, _ = optimization_phase(lines)
    convergence_rows: dict[str, dict[str, str | float]] = {}
    stationary_convergence_rows: dict[str, dict[str, str | float]] | None = None
    completion_rule = None
    labels = (
        "Maximum Force",
        "RMS     Force",
        "Maximum Displacement",
        "RMS     Displacement",
    )
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("Step number", "Maximum Force")):
            convergence_rows = {}
            stationary_convergence_rows = None
            completion_rule = None
        if stripped.startswith(labels):
            parts = stripped.split()
            if len(parts) >= 5:
                label = " ".join(parts[:2])
                convergence_rows[label] = {
                    "value": _parse_convergence_number(parts[2]),
                    "threshold": _parse_convergence_number(parts[3]),
                    "converged": parts[4],
                }
        elif stripped == "Optimization completed on the basis of negligible forces.":
            completion_rule = 'gaussian_negligible_forces'
        elif "Stationary point found" in stripped and convergence_rows:
            stationary_convergence_rows = {key: dict(value) for key, value in convergence_rows.items()}
        elif stripped.startswith('Optimization stopped'):
            stationary_convergence_rows = None
            completion_rule = None
    if stationary_convergence_rows is not None:
        return stationary_convergence_rows, "stationary_point", completion_rule
    if convergence_rows:
        return convergence_rows, "last_section_rows", None
    return {}, None, None


def parse_convergence(lines: list[str]) -> tuple[dict[str, dict[str, str | float]], str | None]:
    rows, source, _ = parse_optimization(lines)
    return rows, source


def convergence_row_satisfied(row):
    return (str(row['converged']).upper() == 'YES'
            and all(type(row[key]) in (int, float) and math.isfinite(row[key])
                    for key in ('value', 'threshold'))
            and 0 <= row['value'] <= row['threshold'] and row['threshold'] > 0)


def optimization_completion(convergence, source, completion_rule):
    """Return strict table satisfaction and the accepted solver completion reason."""
    complete_convergence = set(convergence) == {
        "Maximum Force", "RMS Force", "Maximum Displacement", "RMS Displacement",
    }
    final_convergence_satisfied = complete_convergence and all(map(convergence_row_satisfied, convergence.values()))
    valid_table = complete_convergence and all(
        all(type(row[key]) in (int, float) and math.isfinite(row[key]) for key in ('value', 'threshold'))
        and row['value'] >= 0 and row['threshold'] > 0 for row in convergence.values())
    negligible_forces = (completion_rule == 'gaussian_negligible_forces' and valid_table
                         and all(convergence_row_satisfied(convergence[key]) for key in ('Maximum Force', 'RMS Force')))
    completion_reason = (completion_rule if negligible_forces else 'all_criteria'
                         if final_convergence_satisfied else None) if source == "stationary_point" else None
    return final_convergence_satisfied, completion_reason


def orientation_blocks(lines: list[str], marker: str) -> list[list[Coord]]:
    blocks: list[list[Coord]] = []
    for i, line in enumerate(lines):
        if marker not in line:
            continue
        j = i + 1
        dash_count = 0
        while j < len(lines):
            if lines[j].strip().startswith("----"):
                dash_count += 1
                if dash_count == 2:
                    j += 1
                    break
            j += 1
        atoms: list[Coord] = []
        while j < len(lines) and not lines[j].strip().startswith("----"):
            parts = lines[j].split()
            if len(parts) >= 6:
                try:
                    atomic_number = int(parts[1])
                    element = (
                PERIODIC_TABLE[atomic_number]
                if 1 <= atomic_number < len(PERIODIC_TABLE)
                else ("Bq" if atomic_number == 0 else f"X{atomic_number}")
            )
                    atoms.append((element, float(parts[3]), float(parts[4]), float(parts[5])))
                except (ValueError, IndexError):
                    pass
            j += 1
        if atoms:
            blocks.append(atoms)
    return blocks


def final_geometry(lines: list[str]) -> list[Coord]:
    positions = [i for i, line in enumerate(lines)
                 if "Standard orientation:" in line or "Input orientation:" in line]
    if not positions:
        return []
    blocks = orientation_blocks(lines[positions[-1]:], "orientation:")
    return blocks[-1] if blocks else []


IRC_POINT_RE = re.compile(r"Point Number:\s*(\d+)\s+Path Number:\s*(\d+)")
IRC_DIRECTION_RE = re.compile(
    r"(?:Point Number\s+\d+\s+in\s+(FORWARD|REVERSE)\s+path direction|Beginning calculation of the\s+(FORWARD|REVERSE)\s+path\b)",
    re.I,
)
IRC_COORD_RE = re.compile(
    r"^\s*(\d+)\s+(\d+)\s+([-+0-9.DEde]+)\s+([-+0-9.DEde]+)\s+([-+0-9.DEde]+)\s*$"
)
IRC_REACTION_COORDINATE_RE = re.compile(
    r"NET REACTION COORDINATE UP TO THIS POINT\s*=\s*([-+0-9.DEde]+)", re.I
)
SCF_ENERGY_RE = re.compile(r"SCF Done:\s+E\([^)]+\)\s*=\s*([-+0-9.DEde]+)", re.I)
SCAN_STEP_RE = re.compile(r"\bStep number\s+(\d+)\s+out of a maximum of\s+(\d+)", re.I)
RELAXED_SCAN_POINT_RE = re.compile(r"\bon scan point\s+(\d+)\s+out of\s+(\d+)", re.I)


def parse_irc_path(lines: list[str], route: str | None = None) -> dict[str, object]:
    """Parse Gaussian IRC path points; point 0 is a coordinate-free TS marker."""

    points: list[dict[str, object]] = []
    energy_evidence = electronic_energy_evidence(lines, route)['energy_evidence']
    last_scf_energy: float | None = None
    point_zero_marker_present = False
    direction = None
    directions_seen: list[str] = []
    path_directions: dict[int, str] = {}
    current_direction: str | None = None
    for index, line in enumerate(lines):
        energy_match = SCF_ENERGY_RE.search(line)
        if energy_match:
            last_scf_energy = float(energy_match.group(1).replace("D", "E").replace("d", "e"))
        direction_match = IRC_DIRECTION_RE.search(line)
        if direction_match:
            current_direction = (direction_match.group(1) or direction_match.group(2)).lower()
            if current_direction not in directions_seen:
                directions_seen.append(current_direction)
            if direction is None:
                direction = current_direction
        point_match = IRC_POINT_RE.search(line)
        if point_match is None:
            continue
        point_number = int(point_match.group(1))
        path_number = int(point_match.group(2))
        if current_direction and path_number not in path_directions:
            path_directions[path_number] = current_direction
        if point_number == 0:
            point_zero_marker_present = True
            continue
        if last_scf_energy is None:
            raise ValueError(f"Gaussian IRC point {point_number} has no preceding SCF energy")
        atoms, reaction_coordinate = _parse_irc_current_structure(lines, index, point_number)
        points.append(
            {
                "point_number": point_number,
                "path_number": path_number,
                "reaction_coordinate": reaction_coordinate,
                "reference_scf_energy_hartree": last_scf_energy,
                "electronic_energy_hartree": last_scf_energy if energy_evidence['status'] == 'supported' else None,
                "atoms": atoms,
            }
        )

    if not points:
        raise ValueError("Gaussian IRC log contains no coordinate-bearing path points")
    by_path: dict[int, list[dict[str, object]]] = {}
    for point in points:
        by_path.setdefault(int(point["path_number"]), []).append(point)
    is_restart = bool(re.search(r'\brestart\b', route or '', re.I))
    for path_id, path_points in by_path.items():
        seq = [int(point["point_number"]) for point in path_points]
        if seq != list(range(seq[0], seq[-1] + 1)):
            raise ValueError(f"Gaussian IRC point sequence is not contiguous for path {path_id}: {seq}")
        if seq[0] != 1 and not is_restart:
            raise ValueError('IRC sequence does not start at 1 and is not a declared restart')
    point_numbers = [int(point["point_number"]) for point in points]
    last_path_numbers = [int(point["point_number"]) for point in by_path[max(by_path)]]
    route_values = route_settings(route)
    max_points = route_values.get("maxpoints")
    endpoint_atoms = points[-1]["atoms"]
    if not isinstance(endpoint_atoms, list):
        raise TypeError("internal parser error: IRC endpoint atoms have unexpected shape")
    compact_points = [
        {key: point[key] for key in ("point_number", "path_number", "reaction_coordinate", "electronic_energy_hartree", "reference_scf_energy_hartree")}
        for point in points
    ]
    text = '\n'.join(lines)
    failure = failure_diagnostics(lines)['primary_failure']
    if len(directions_seen) > 1 or len(by_path) > 1:
        effective_direction = "both" if {"forward", "reverse"}.issubset(set(directions_seen)) else direction
        path_complete_marker = all(
            f"Calculation of {d.upper()} path complete." in text for d in directions_seen
        ) if directions_seen else False
        reached = isinstance(max_points, int) and any(
            int(path_pts[-1]["point_number"]) >= max_points for path_pts in by_path.values()
        )
    else:
        effective_direction = direction
        path_complete_marker = bool(
            direction and f"Calculation of {direction.upper()} path complete." in text
        )
        reached = isinstance(max_points, int) and last_path_numbers[-1] >= max_points
    reason = (failure['kind'] if failure else 'max_points' if reached or 'Maximum number of steps reached' in text
              else 'pes_minimum' if 'PES minimum detected' in text else 'unknown')
    origin_blocks = orientation_blocks(lines, 'orientation:')
    origin_atoms = origin_blocks[0] if origin_blocks else []
    expected_elements = [atom[0] for atom in (origin_atoms or points[0]["atoms"])]
    for point in points:
        point_elements = [atom[0] for atom in point["atoms"]]
        if point_elements != expected_elements:
            raise ValueError(
                f"Gaussian IRC point {point['point_number']} atom count/elements ({len(point_elements)}) "
                f"do not match expected structure ({len(expected_elements)})"
            )
    return {
        "schema_version": "gaussian-irc-path/1",
        "energy_evidence": energy_evidence,
        "direction": effective_direction,
        "path_directions": {str(k): v for k, v in sorted(path_directions.items())},
        "point_zero_policy": "coordinate_free_ts_marker_excluded",
        "point_zero_marker_present": point_zero_marker_present,
        "origin_atoms": origin_atoms,
        "restart_segment": point_numbers[0] != 1 or bool(re.search(r'\brestart\b', route or '', re.I)),
        "stop_reason": reason,
        "scientific_validation": "not_assessed",
        "next_action": ('correct_input_before_retry' if reason == 'input_syntax' else
                        'inspect_last_accepted_point_then_optimize_endpoint_or_continue'),
        "first_point_number": point_numbers[0],
        "last_point_number": point_numbers[-1],
        "point_count": len(points),
        "max_points_requested": max_points,
        "max_points_reached": reached,
        "path_complete_marker": path_complete_marker,
        "points": compact_points,
        "endpoint_atoms": endpoint_atoms,
        "coordinate_points": points,
    }


def _parse_irc_current_structure(
    lines: list[str],
    point_line_index: int,
    point_number: int,
) -> tuple[list[Coord], float | None]:
    next_point_index = len(lines)
    structure_index = None
    for index in range(point_line_index + 1, len(lines)):
        if IRC_POINT_RE.search(lines[index]):
            next_point_index = index
            break
        if structure_index is None and "CURRENT STRUCTURE" in lines[index]:
            structure_index = index
    if structure_index is None:
        raise ValueError(f"Gaussian IRC point {point_number} has no CURRENT STRUCTURE block")

    atoms: list[Coord] = []
    reaction_coordinate = None
    for line in lines[structure_index + 1 : next_point_index]:
        match = IRC_COORD_RE.match(line)
        if match:
            center = int(match.group(1))
            atomic_number = int(match.group(2))
            if center != len(atoms) + 1:
                raise ValueError(f"Gaussian IRC point {point_number} has non-contiguous atom centers")
            element = (
                PERIODIC_TABLE[atomic_number]
                if 1 <= atomic_number < len(PERIODIC_TABLE)
                else ("Bq" if atomic_number == 0 else f"X{atomic_number}")
            )
            atoms.append(
                (
                    element,
                    float(match.group(3).replace("D", "E").replace("d", "e")),
                    float(match.group(4).replace("D", "E").replace("d", "e")),
                    float(match.group(5).replace("D", "E").replace("d", "e")),
                )
            )
            continue
        coordinate_match = IRC_REACTION_COORDINATE_RE.search(line)
        if coordinate_match:
            reaction_coordinate = float(
                coordinate_match.group(1).replace("D", "E").replace("d", "e")
            )
            if atoms:
                break
        if atoms and IRC_POINT_RE.search(line):
            break
    if not atoms:
        raise ValueError(f"Gaussian IRC point {point_number} CURRENT STRUCTURE has no coordinates")
    return atoms, reaction_coordinate


def write_xyz(path: Path, atoms: list[Coord], comment: str) -> None:
    lines = [str(len(atoms)), comment]
    for element, x, y, z in atoms:
        lines.append(f"{element:<3s} {x:16.8f} {y:16.8f} {z:16.8f}")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def parse_irc_log(log_path: Path, section_index: int | None = None) -> dict[str, object]:
    text = log_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    section = select_job_section(lines, section_index)
    section_lines = section["lines"]
    if not isinstance(section_lines, list):
        raise TypeError("internal parser error: section lines are unavailable")
    section_text = "\n".join(section_lines)
    route = extract_log_route(section_lines)
    path = parse_irc_path(section_lines, route)
    endpoint_atoms = path.pop("endpoint_atoms")
    coordinate_points = path.pop("coordinate_points")
    summary = {
        **path,
        "log": str(log_path),
        "section_count": section["section_count"],
        "selected_section_index": section["index"],
        "gaussian_route": route,
        "gaussian_route_settings": route_settings(route),
        "normal_termination": "Normal termination of Gaussian" in section_text,
        "error_termination": "Error termination" in section_text,
        "endpoint_geometry_atoms": len(endpoint_atoms),
    }
    return {"summary": summary, "points": coordinate_points, "atoms": endpoint_atoms}


def write_irc_parse_artifacts(parsed: dict[str, object], output_dir: Path, log_stem: str, log_name: str) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = parsed["summary"]
    points = parsed["points"]
    atoms = parsed["atoms"]
    if not isinstance(summary, dict) or not isinstance(points, list) or not isinstance(atoms, list):
        raise TypeError("parsed Gaussian IRC artifact has unexpected shape")
    write_json(output_dir / "irc_path_summary.json", summary)
    write_json(
        output_dir / "irc_path_points.json",
        {"schema_version": "gaussian-irc-points/1", "points": points},
    )
    write_xyz(output_dir / f"{log_stem}_endpoint.xyz", atoms, f"IRC endpoint extracted from {log_name}")


def electronic_energy_evidence(lines: list[str], route: str | None = None) -> dict[str, object]:
    """Keep a reference SCF value separate from a supported target energy.

    This parser supports matching HF/DFT SCF energies, not arbitrary energies
    executable by Gaussian. Route and output evidence must both agree. Missing
    or unsupported evidence remains available for method-specific analysis.
    """
    route = route if route is not None else extract_log_route(lines)
    text = "\n".join(lines)
    records = re.findall(r"SCF Done:\s+E\(([^)]+)\)\s*=\s*([^\s]+)", text, re.I)
    label, raw = records[-1] if records else (None, None)
    reference = None
    if raw is not None:
        try:
            value = float(raw.replace('D', 'E').replace('d', 'e'))
            reference = value if math.isfinite(value) else None
        except ValueError:
            pass
    normalized = compact_route(route or '')
    methods = re.findall(r'(?:^|\s)([a-z][a-z0-9+*(),._-]*)\s*/', normalized)
    method = methods[0] if len(methods) == 1 else None
    # These modifiers change the target energy even when a reference SCF is printed.
    unsupported_route = re.search(
        r'(?<![=-])\bcis\b(?!-)|\b(?:td|tda|eom\w*|cas\w*|sac\w*|oniom|ircmax|counterpoise|'
        r'cbs\w*|g[1-4]\w*|w1\w*|mp[2-5]\w*|ccsd\w*|qcisd\w*|bd|'
        r'b2\w*|dsd\w*|pwpb95|mpw2\w*|xyg\w*|b2gpplyp|iop)\b', normalized)
    unsupported_output = re.search(
        r'Excited State\s+\d+\s*:|Total Energy,\s*E\([^)]*\)\s*=|'
        r'\bE(?:[RU]?MP[2-5]|CCSD(?:\(T\))?|QCISD(?:\(T\))?|2?PLYP)\s*=|'
        r'\bCCSD\(T\)\s*=|ONIOM:\s*extrapolated energy|Counterpoise corrected energy', text, re.I)
    # Gaussian omits punctuation in some functional labels (e.g. wB97X-D).
    canonical = lambda value: re.sub(r'[^a-z0-9]', '', value.lower())
    target = canonical(method) if method else None
    actual = canonical(label) if label else None
    labels = {target, 'r' + target, 'u' + target, 'ro' + target} if target else set()
    if unsupported_route or unsupported_output:
        status, reason = 'unsupported', 'target_energy_requires_method_specific_parser'
    elif method is None:
        status, reason = 'unresolved', 'missing_or_ambiguous_method_in_output_route'
    elif not records:
        status, reason = 'missing', 'missing_scf_energy'
    elif reference is None:
        status, reason = 'unresolved', 'invalid_final_scf_energy'
    elif actual not in labels:
        status, reason = 'unsupported', 'scf_label_does_not_match_target_method'
    else:
        status, reason = 'supported', 'matching_scf_method_without_unsupported_target_evidence'
    return {
        'reference_scf_energy_hartree': reference,
        'electronic_energy_hartree': reference if status == 'supported' else None,
        'energy_evidence': {'status': status, 'reason': reason, 'requested_method': method,
                            'scf_method': label, 'source': 'SCF Done' if records else None,
                            'quantity': 'scf_electronic_energy' if status == 'supported' else None,
                            'scope': 'Matching HF/DFT SCF energy only; does not certify electronic-state identity or convergence'},
    }


def require_supported_energy(summary: dict[str, object]) -> float:
    evidence = summary.get('energy_evidence', {})
    if evidence.get('status') != 'supported':
        raise ValueError('Gaussian target energy not assessed: ' + str(evidence.get('reason', 'missing_energy_type_evidence')))
    value = summary.get('electronic_energy_hartree')
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('missing or non-finite target electronic energy')
    return value


def parse_thermochemistry(lines: list[str]) -> dict[str, object]:
    """Read thermochemical quantities from an already selected job section."""
    text = "\n".join(lines)
    numeric = r"([-+]?\d+(?:\.\d*)?(?:[DdEe][-+]?\d+)?)"
    patterns = {
        "zero_point_correction_hartree": rf"Zero-point correction=\s*{numeric}",
        "thermal_energy_correction_hartree": rf"Thermal correction to Energy=\s*{numeric}",
        "thermal_enthalpy_correction_hartree": rf"Thermal correction to Enthalpy=\s*{numeric}",
        "thermal_gibbs_correction_hartree": rf"Thermal correction to Gibbs Free Energy=\s*{numeric}",
        "electronic_plus_zpe_hartree": rf"Sum of electronic and zero-point Energies=\s*{numeric}",
        "electronic_plus_thermal_enthalpy_hartree": rf"Sum of electronic and thermal Enthalpies=\s*{numeric}",
        "electronic_plus_thermal_free_energy_hartree": rf"Sum of electronic and thermal Free Energies=\s*{numeric}",
        "temperature_k": rf"Temperature\s+{numeric}\s+Kelvin",
        "pressure_atm": rf"Pressure\s+{numeric}\s+Atm",
    }
    result = {}
    for key, pattern in patterns.items():
        matches = re.findall(pattern, text)
        result[key] = float(matches[-1].replace("D", "E").replace("d", "e")) if matches else None
    result["entropy_cal_mol_k"] = None
    in_table = False
    for line in lines:
        if "E (Thermal)" in line and "CV" in line:
            in_table = True
        elif in_table and re.match(r"\s*Total\s", line):
            values = line.split()
            try:
                result["entropy_cal_mol_k"] = float(values[-1])
            except ValueError:
                pass
            in_table = False
    result.update(electronic_energy_evidence(lines))
    # Log totals remain observable, but cannot be presented as target-method
    # thermochemistry when that method's electronic energy has not been parsed.
    totals = ('electronic_plus_zpe_hartree', 'electronic_plus_thermal_enthalpy_hartree',
              'electronic_plus_thermal_free_energy_hartree')
    result['reported_thermochemical_totals'] = {key: result[key] for key in totals}
    if result['energy_evidence']['status'] != 'supported':
        for key in totals:
            result[key] = None
    return result


def failure_diagnostics(lines: list[str], start_line: int = 1) -> dict[str, object]:
    patterns = (
        ("wrong_negative_eigenvalues", _WRONG_CURVATURE),
        ("input_syntax", r"QPErr"),
        ("optimization_limit", r"Number of steps exceeded"),
        ("scf_convergence", r"Convergence failure"),
        ("irc_corrector_limit", r"Maximum number of corrector steps exce(?:e)?ded|Delta-x Convergence NOT Met"),
        ("irc_invalid_point", r"PESDtA:\s*Invalid IPoint"),
        ("irc_hessian_missing", r"You must use ReadCartesianFC,(?:\s*ReadFC,)?\s*FCCards,\s*or CalcFC with IRC"),
        ("checkpoint_io", r"Old file\s+\"[^\"]+\"\s+could not be opened|FileIO operation on non-existent file"),
        ("internal_coordinate", r"FormBX had a problem|Bend failed for angle|Error in internal coordinate system"),
        ("memory_allocation", r"galloc:\s*could not allocate memory"),
        ("coordinate_transform", r"RedCar/ORedCr failed for GTrans"),
        ("signal", r"segmentation violation"),
        ("execution_error", r"Error termination"),
    )
    events = []
    for index, line in enumerate(lines):
        for kind, pattern in patterns:
            if re.search(pattern, line, re.I):
                events.append({"kind": kind, "line": start_line + index, "text": line.strip()})
                break
    explicit = [event for event in events if event["kind"] not in {"signal", "execution_error"}]
    # Match classify_gaussian_failure even when another error appears earlier.
    # Keep the full diagnostic timeline in its original order.
    primary = next((event for event in explicit if event["kind"] == "wrong_negative_eigenvalues"),
                   (explicit or events or [None])[0])
    return {"primary_failure": primary, "diagnostics": events}


def parse_log(
    log_path: Path,
    section_index: int | None = None,
    expected_route: str | None = None,
) -> dict[str, object]:
    text = log_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    section = select_job_section(lines, section_index)
    section_lines = section["lines"]
    if not isinstance(section_lines, list):
        raise TypeError("internal parser error: section lines are unavailable")
    section_text = "\n".join(section_lines)
    log_route = extract_log_route(section_lines)
    raw_section_frequencies = parse_frequencies(section_lines)
    frequency_table = selected_frequency_table(section_lines)
    table_frequencies = frequency_table["frequencies"]
    if not isinstance(table_frequencies, list):
        raise TypeError("internal parser error: selected frequency table has unexpected shape")
    section_frequencies = [float(freq) for freq in table_frequencies]
    imaginary = [freq for freq in section_frequencies if freq < 0.0]
    raw_imaginary = [freq for freq in raw_section_frequencies if freq < 0.0]
    atoms = final_geometry(section_lines)
    convergence, convergence_source, completion_rule = parse_optimization(section_lines)
    normal_termination = "Normal termination of Gaussian" in section_text
    error_termination = "Error termination" in section_text
    stationary_point_found = convergence_source == "stationary_point"
    final_convergence_evidence_present = bool(convergence)
    final_convergence_satisfied, completion_reason = optimization_completion(convergence, convergence_source, completion_rule)
    optimization_completed = bool(normal_termination and not error_termination and completion_reason)
    summary: dict[str, object] = {
        "log": str(log_path),
        "section_count": section["section_count"],
        "selected_section_index": section["index"],
        "selected_section_reason": section["selection_reason"],
        "selected_section_start_line": section["start_line"],
        "selected_section_end_line": section["end_line"],
        "gaussian_route": log_route,
        "gaussian_route_settings": route_settings(log_route),
        "route_expectation": route_expectation(expected_route, log_route, section_text),
        "normal_termination": normal_termination,
        "error_termination": error_termination,
        "stationary_point_found": stationary_point_found,
        "optimization_completed": optimization_completed,
        "optimization_completion_reason": completion_reason,
        "frequency_count": len(section_frequencies),
        "imaginary_frequency_count": len(imaginary),
        "imaginary_frequencies_cm-1": imaginary,
        "lowest_frequency_cm-1": min(section_frequencies) if section_frequencies else None,
        "selected_frequency_table_index": frequency_table["index"],
        "selected_frequency_table_reason": frequency_table["selection_reason"],
        "selected_frequency_table_start_line": frequency_table["start_line"],
        "selected_frequency_table_end_line": frequency_table["end_line"],
        "frequency_table_count": frequency_table["table_count"],
        "raw_frequency_count": len(raw_section_frequencies),
        "raw_imaginary_frequency_count": len(raw_imaginary),
        "raw_imaginary_frequencies_cm-1": raw_imaginary,
        "electronic_energy_hartree": parse_float(r"SCF Done:\s+E\([RU]?\w+\)\s+=\s+([-+]?\d+\.\d+)", section_text),
        "zero_point_correction_hartree": parse_float(r"Zero-point correction=\s+([-+]?\d+\.\d+)", section_text),
        "thermal_gibbs_correction_hartree": parse_float(
            r"Thermal correction to Gibbs Free Energy=\s+([-+]?\d+\.\d+)", section_text
        ),
        "electronic_plus_zpe_hartree": parse_float(
            r"Sum of electronic and zero-point Energies=\s+([-+]?\d+\.\d+)", section_text
        ),
        "electronic_plus_thermal_free_energy_hartree": parse_float(
            r"Sum of electronic and thermal Free Energies=\s+([-+]?\d+\.\d+)", section_text
        ),
        "force_convergence": convergence,
        "force_convergence_source": convergence_source,
        "final_convergence_evidence_present": final_convergence_evidence_present,
        "final_convergence_satisfied": final_convergence_satisfied,
        "final_geometry_atoms": len(atoms),
    }
    summary.update(failure_diagnostics(section_lines, section["start_line"]))
    summary.update(parse_thermochemistry(section_lines))
    _, diagnostic = optimization_phase(section_lines)
    summary['post_frequency_diagnostic'] = ({'force_convergence': parse_optimization(diagnostic)[0],
        'scope': 'One-shot Hessian diagnostic, separate from the completed geometry optimization'} if diagnostic else None)
    from gaussian_cclib import reconcile_numerics
    return reconcile_numerics(section_lines, {"summary": summary, "frequencies": section_frequencies, "atoms": atoms,
            "normal_modes": parse_normal_modes(section_lines, len(atoms))})


def _scan_energy_points(lines: list[str]) -> list[dict[str, object]]:
    """Collect one final SCF energy for each Gaussian scan point.

    Relaxed scans print ``Step number <opt> out of a maximum of <MaxCycles> on
    scan point <k> out of <N>`` on every optimization cycle; retain only the
    final converged SCF energy per scan point rather than conflating
    optimization cycles with scan points. Rigid scans fall back to ``Step
    number`` markers or bare SCF energies.
    """

    relaxed_detected = any(RELAXED_SCAN_POINT_RE.search(line) for line in lines)
    if relaxed_detected:
        ordered_points: list[dict[str, object]] = []
        by_point: dict[int, dict[str, object]] = {}
        current: dict[str, object] | None = None
        last_scf_energy: float | None = None
        scf_precedes_step: bool | None = None
        for line in lines:
            match = SCF_ENERGY_RE.search(line)
            if match:
                energy = float(match.group(1).replace("D", "E").replace("d", "e"))
                last_scf_energy = energy
                if scf_precedes_step is None:
                    scf_precedes_step = True
                elif scf_precedes_step is False and current is not None:
                    current["energy_hartree"] = energy
                continue
            relaxed = RELAXED_SCAN_POINT_RE.search(line)
            if relaxed:
                if scf_precedes_step is None:
                    scf_precedes_step = False
                pt_num = int(relaxed.group(1))
                max_pts = int(relaxed.group(2))
                if pt_num not in by_point:
                    entry: dict[str, object] = {
                        "point_number": pt_num,
                        "maximum_point_number": max_pts,
                        "energy_hartree": None,
                    }
                    by_point[pt_num] = entry
                    ordered_points.append(entry)
                current = by_point[pt_num]
                current["maximum_point_number"] = max(int(current["maximum_point_number"]), max_pts)
                if scf_precedes_step and last_scf_energy is not None:
                    current["energy_hartree"] = last_scf_energy
                continue
        return [pt for pt in ordered_points if pt.get("energy_hartree") is not None]

    points: list[dict[str, object]] = []
    current = None
    fallback: list[float] = []
    for line in lines:
        step = SCAN_STEP_RE.search(line)
        if step:
            if current is not None and current.get("energy_hartree") is not None:
                points.append(current)
            current = {
                "point_number": int(step.group(1)),
                "maximum_point_number": int(step.group(2)),
                "energy_hartree": None,
            }
        match = SCF_ENERGY_RE.search(line)
        if not match:
            continue
        energy = float(match.group(1).replace("D", "E").replace("d", "e"))
        fallback.append(energy)
        if current is not None:
            current["energy_hartree"] = energy
    if current is not None and current.get("energy_hartree") is not None:
        points.append(current)
    if points:
        return points
    return [
        {"point_number": index, "energy_hartree": energy}
        for index, energy in enumerate(fallback, start=1)
    ]


def parse_scan_log(
    log_path: Path,
    section_index: int | None = None,
    expected_route: str | None = None,
) -> dict[str, object]:
    """Parse a Gaussian relaxed-scan profile and its completion evidence."""

    text = log_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    section = select_job_section(lines, section_index)
    section_lines = section["lines"]
    if not isinstance(section_lines, list):
        raise TypeError("internal parser error: scan section lines are unavailable")
    section_text = "\n".join(section_lines)
    route = extract_log_route(section_lines)
    points = _scan_energy_points(section_lines)
    energy = electronic_energy_evidence(section_lines, route)
    for point in points:
        point['reference_scf_energy_hartree'] = point['energy_hartree']
        if energy['energy_evidence']['status'] != 'supported':
            point['energy_hartree'] = None
    normal_termination = "Normal termination of Gaussian" in section_text
    route_scan = bool(route_settings(route).get("has_scan"))
    step_scan = bool(SCAN_STEP_RE.search(section_text))
    scan_detected = route_scan or step_scan
    expected_point_count = max(
        (int(point["maximum_point_number"]) for point in points if "maximum_point_number" in point),
        default=None,
    )
    scan_complete = bool(
        normal_termination
        and scan_detected
        and len(points) >= 2
        and (expected_point_count is None or len(points) >= expected_point_count)
    )
    summary: dict[str, object] = {
        "log": str(log_path),
        "section_count": section["section_count"],
        "selected_section_index": section["index"],
        "selected_section_reason": section["selection_reason"],
        "gaussian_route": route,
        "gaussian_route_settings": route_settings(route),
        "route_expectation": route_expectation(expected_route, route, section_text),
        "normal_termination": normal_termination,
        "error_termination": "Error termination" in section_text,
        "scan_detected": scan_detected,
        "scan_complete": scan_complete,
        "scan_point_count": len(points),
        "scan_expected_point_count": expected_point_count,
        "scan_energies_complete": bool(points) and all(
            isinstance(point.get("energy_hartree"), (int, float))
            for point in points
        ),
        **energy,
    }
    return {
        "summary": summary,
        "profile": {
            "schema_version": "gaussian-scan-profile/1",
            "energy_unit": "hartree",
            "energy_evidence": energy['energy_evidence'],
            "points": points,
        },
    }


def write_parse_artifacts(parsed: dict[str, object], output_dir: Path, log_stem: str, log_name: str) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = parsed["summary"]
    frequencies = parsed["frequencies"]
    atoms = parsed["atoms"]
    if not isinstance(summary, dict) or not isinstance(frequencies, list) or not isinstance(atoms, list):
        raise TypeError("parsed Gaussian artifact has unexpected shape")
    write_json(output_dir / "gaussian_summary.json", summary)
    (output_dir / "frequencies_cm-1.txt").write_text(
        "\n".join(f"{float(freq):.6f}" for freq in frequencies) + ("\n" if frequencies else ""),
        encoding="utf-8",
    )
    if atoms:
        write_xyz(output_dir / f"{log_stem}_final.xyz", atoms, f"Final geometry extracted from {log_name}")


def write_scan_parse_artifacts(parsed: dict[str, object], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = parsed["summary"]
    profile = parsed["profile"]
    if not isinstance(summary, dict) or not isinstance(profile, dict):
        raise TypeError("parsed Gaussian scan artifact has unexpected shape")
    write_json(output_dir / "gaussian_scan_summary.json", summary)
    write_json(output_dir / "scan_profile.json", profile)


def build_prepare_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Prepare a Gaussian TS/frequency input from an XYZ-like structure file.")
    parser.add_argument("xyz", type=Path, help="Input XYZ/extXYZ file. Extra columns are ignored.")
    parser.add_argument("output", type=Path, help="Output Gaussian .gjf/.com path.")
    parser.add_argument(
        "--frame",
        default="only",
        help="XYZ frame selector: only, first, last, or zero-based index. Default refuses multi-frame input.",
    )
    parser.add_argument("--title", help="Gaussian title line. Defaults to the XYZ comment or filename.")
    parser.add_argument("--charge", type=int, default=0)
    parser.add_argument("--multiplicity", type=int, default=1)
    parser.add_argument("--nproc", type=int, default=32)
    parser.add_argument("--mem", default="64GB")
    parser.add_argument("--chk", help="Checkpoint filename. Defaults to <output_stem>.chk.")
    parser.add_argument(
        "--route",
        default="#P B3LYP/6-31G(d) opt=(ts,calcfc,noeigen,maxcycles=100) freq",
        help="Gaussian route section. If it does not start with '#', '#P' is prepended.",
    )
    parser.add_argument(
        "--append-section",
        type=Path,
        action="append",
        default=[],
        help="Append an extra Gaussian input section, e.g. Gen/ECP basis blocks. May be repeated.",
    )
    return parser


def prepare_input_main(argv: list[str] | None = None) -> int:
    args = build_prepare_parser().parse_args(argv)
    frame_index, source_title, coords = read_xyz(args.xyz, args.frame)
    title = args.title or source_title or args.output.stem
    chk = args.chk or f"{args.output.stem}.chk"
    extra_sections = read_extra_sections(args.append_section)
    if route_requires_extra_section(args.route) and not extra_sections:
        print(
            "warning: route appears to use Gen/GenECP but no --append-section was provided",
            file=sys.stderr,
        )
    write_gjf(
        path=args.output,
        title=title,
        coords=coords,
        route=args.route,
        charge=args.charge,
        multiplicity=args.multiplicity,
        nproc=args.nproc,
        mem=args.mem,
        chk=chk,
        extra_sections=extra_sections,
    )
    print(f"Wrote {args.output} with {len(coords)} atoms from frame {frame_index}; chk={chk}")
    return 0


def build_parse_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Parse a Gaussian log and emit program facts.")
    parser.add_argument("log", type=Path, help="Gaussian .log file")
    parser.add_argument("-o", "--output-dir", type=Path, default=None, help="Directory for parsed artifacts")
    parser.add_argument("--section-index", type=int, default=None, help="Evaluate a specific zero-based job section")
    parser.add_argument("--expected-route", help="Expected Gaussian route section for log readback diagnostics")
    parser.add_argument("--input-gjf", type=Path, help="Read expected route from a Gaussian input file")
    return parser


def parse_result_main(argv: list[str] | None = None) -> int:
    args = build_parse_parser().parse_args(argv)
    expected_route = args.expected_route
    if args.input_gjf is not None:
        expected_route = read_gjf_route(args.input_gjf)
    output_dir = args.output_dir or args.log.with_suffix("").with_name(f"{args.log.stem}_parsed")
    parsed = parse_log(args.log, section_index=args.section_index, expected_route=expected_route)
    summary = parsed["summary"]
    if not isinstance(summary, dict):
        raise TypeError("parsed Gaussian summary has unexpected shape")
    write_parse_artifacts(parsed, output_dir, args.log.stem, args.log.name)

    print(
        f"parsed: section={summary['selected_section_index']}/{summary['section_count']} "
        f"normal={summary['normal_termination']} "
        f"stationary={summary['stationary_point_found']} frequencies={summary['frequency_count']}"
    )
    return 0
