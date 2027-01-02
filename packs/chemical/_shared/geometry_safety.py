"""Small, reaction-aware geometry safety checks shared by chemical runners.

This module deliberately checks only catastrophic input failures.  It does not
require reaction-center distances or angles to look like a minimum: those are
allowed to be non-equilibrium for a transition-state candidate.
"""
from __future__ import annotations

import math
from numbers import Integral
import re


# Cordero/Slater-style covalent radii (angstrom) for the elements commonly
# encountered by the bundled molecular workflows.  The fallback keeps the
# safety check conservative for less common elements without importing RDKit in
# Gaussian-only environments.
COVALENT_RADII = {
    "H": 0.31, "He": 0.28, "Li": 1.28, "Be": 0.96, "B": 0.84,
    "C": 0.76, "N": 0.71, "O": 0.66, "F": 0.57, "Ne": 0.58,
    "Na": 1.66, "Mg": 1.41, "Al": 1.21, "Si": 1.11, "P": 1.07,
    "S": 1.05, "Cl": 1.02, "Ar": 1.06, "K": 2.03, "Ca": 1.76,
    "Sc": 1.70, "Ti": 1.60, "V": 1.53, "Cr": 1.39, "Mn": 1.39,
    "Fe": 1.32, "Co": 1.26, "Ni": 1.24, "Cu": 1.32, "Zn": 1.22,
    "Ga": 1.22, "Ge": 1.20, "As": 1.19, "Se": 1.20, "Br": 1.20,
    "Kr": 1.16, "Rb": 2.20, "Sr": 1.95, "Y": 1.90, "Zr": 1.75,
    "Nb": 1.64, "Mo": 1.54, "Tc": 1.47, "Ru": 1.46, "Rh": 1.42,
    "Pd": 1.39, "Ag": 1.45, "Cd": 1.44, "In": 1.42, "Sn": 1.39,
    "Sb": 1.39, "Te": 1.38, "I": 1.39, "Xe": 1.40, "Cs": 2.44,
    "Ba": 2.15, "La": 2.07, "Ce": 2.04, "Pr": 2.03, "Nd": 2.01,
    "Sm": 1.98, "Eu": 1.98, "Gd": 1.96, "Tb": 1.94, "Dy": 1.92,
    "Ho": 1.92, "Er": 1.89, "Tm": 1.90, "Yb": 1.87, "Lu": 1.87,
    "Hf": 1.75, "Ta": 1.70, "W": 1.62, "Re": 1.51, "Os": 1.44,
    "Ir": 1.41, "Pt": 1.36, "Au": 1.36, "Hg": 1.32, "Tl": 1.45,
    "Pb": 1.46, "Bi": 1.48,
}

_ATOMIC_NUMBER_TO_SYMBOL = {
    index + 1: symbol for index, symbol in enumerate(
        "H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni Cu Zn "
        "Ga Ge As Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe Cs Ba La Ce Pr Nd "
        "Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re Os Ir Pt Au Hg Tl Pb Bi Po At Rn Fr Ra Ac Th "
        "Pa U Np Pu Am Cm Bk Cf Es Fm Md No Lr Rf Db Sg Bh Hs Mt Ds Rg Cn Nh Fl Mc Lv Ts Og".split()
    )
}
_KNOWN_SYMBOLS = {symbol.lower(): symbol for symbol in _ATOMIC_NUMBER_TO_SYMBOL.values()}
_ELEMENT = re.compile(r"^[A-Za-z]{1,2}$")
_FLOAT = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][-+]?\d+)?"
_INTEGER = re.compile(r"^-?\d+$")


def _symbol(value):
    if isinstance(value, str) and value.isdigit():
        return _ATOMIC_NUMBER_TO_SYMBOL.get(int(value))
    if isinstance(value, str) and _ELEMENT.fullmatch(value):
        return _KNOWN_SYMBOLS.get(value.lower())
    return None


def _gaussian_atom_symbol(token):
    if not isinstance(token, str) or not token:
        return None
    base = re.split(r"[(-]", token, 1)[0]
    return _symbol(base)


def _radii(elements):
    values = []
    unknown = []
    for index, element in enumerate(elements):
        symbol = _symbol(element)
        if symbol is None:
            unknown.append({'index': index, 'element': element})
            values.append(1.0)
        else:
            values.append(COVALENT_RADII.get(symbol, 1.0))
    return values, unknown


def _pair_set(pairs, atom_count):
    result = set()
    for pair in pairs or ():
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError('atom pairs must contain two zero-based indexes')
        a, b = pair
        if (isinstance(a, bool) or isinstance(b, bool)
                or not isinstance(a, Integral) or not isinstance(b, Integral)
                or not 0 <= a < atom_count or not 0 <= b < atom_count or a == b):
            raise ValueError('atom pair indexes must be distinct and within the geometry')
        result.add(tuple(sorted((int(a), int(b)))))
    return result


def _coordinates(value):
    # Accept both JSON rows and arrays used by scientific runners, without
    # importing their numerical runtime into the submission process.
    if value is None:
        return [], [0, 3]
    if isinstance(value, (str, bytes)):
        return [], []
    try:
        rows = list(value)
    except TypeError:
        return [], []
    vectors = []
    for row in rows:
        if isinstance(row, (str, bytes)):
            return rows, [len(rows)]
        try:
            vectors.append(list(row))
        except TypeError:
            return rows, [len(rows)]
    widths = {len(row) for row in vectors}
    shape = [len(rows), widths.pop()] if len(widths) == 1 else [len(rows)]
    if shape != [len(rows), 3]:
        return rows, shape
    return [[float(component) for component in row] for row in vectors], shape


def _angle(coordinates, left, center, right):
    a = [x - y for x, y in zip(coordinates[left], coordinates[center])]
    b = [x - y for x, y in zip(coordinates[right], coordinates[center])]
    length = math.hypot(*a) * math.hypot(*b)
    if length == 0:
        return None
    cosine = sum(x * y for x, y in zip(a, b)) / length
    return math.degrees(math.acos(max(-1., min(1., cosine))))


def _angle_changes(coordinates, reference, bonded, reaction):
    neighbors = {}
    for left, right in sorted(bonded):
        neighbors.setdefault(left, []).append(right)
        neighbors.setdefault(right, []).append(left)
    changes = []
    for center, atoms in sorted(neighbors.items()):
        for index, left in enumerate(atoms):
            for right in atoms[index + 1:]:
                before = _angle(reference, left, center, right)
                after = _angle(coordinates, left, center, right)
                if before is not None and after is not None and abs(after - before) > 30.:
                    changes.append({'atoms': [left, center, right], 'angle_degrees': after,
                                    'reference_angle_degrees': before, 'delta_degrees': after - before,
                                    'reaction_pairs': [list(pair) for pair in sorted(reaction)
                                                       if pair in {tuple(sorted((left, center))),
                                                                   tuple(sorted((center, right)))}]})
    return changes


def assess(elements, coordinates, *, bonded_pairs=None, reaction_pairs=(), profile='general',
           clash_scale=None, max_coordinate=1e4, fragment_groups=None, reference_coordinates=None):
    """Return a machine-readable safety assessment for one geometry.

    ``bonded_pairs`` and ``reaction_pairs`` use zero-based atom indexes.  The
    latter are exempt from non-bonded short-contact checks, but never from the
    absolute collapse check.  This is the distinction that permits an
    elongated/forming TS bond while rejecting the 0.15 angstrom overlap seen in
    T001.
    """
    elements = list(elements) if isinstance(elements, (list, tuple)) else []
    hard = []
    warnings = []
    checks = {
        'finite_coordinates': 'fail',
        'atom_identity': 'fail',
        'catastrophic_overlap': 'not_assessed',
        'nonreaction_contacts': 'not_assessed',
        'reaction_center': 'not_assessed',
        'bond_lengths': 'not_assessed',
        'bond_angles': 'not_assessed',
    }
    array, shape = _coordinates(coordinates)
    if shape != [len(elements), 3]:
        hard.append({'kind': 'atom_coordinate_shape', 'expected': [len(elements), 3], 'actual': shape})
        return _result('unsafe', checks, hard, warnings, array, None)
    maximum = max((abs(component) for row in array for component in row), default=0.)
    if not all(math.isfinite(component) for row in array for component in row):
        hard.append({'kind': 'nonfinite_coordinates'})
    elif maximum > max_coordinate:
        hard.append({'kind': 'coordinates_out_of_bounds', 'maximum_abs_coordinate': maximum})
    else:
        checks['finite_coordinates'] = 'pass'
    radii, unknown = _radii(elements)
    if unknown:
        warnings.append({'kind': 'unknown_element_radius', 'atoms': unknown})
    checks['atom_identity'] = 'pass' if elements and not any(_symbol(e) is None for e in elements) else 'warning'
    if hard or len(elements) < 2:
        return _result('unsafe' if hard else 'safe', checks, hard, warnings, array, None)

    bonded = _pair_set(bonded_pairs, len(elements))
    reaction = _pair_set(reaction_pairs, len(elements))
    owners = {}
    if fragment_groups is not None:
        for group_index, group in enumerate(fragment_groups):
            for atom in group:
                if type(atom) is not int or not 0 <= atom < len(elements) or atom in owners:
                    raise ValueError('fragment groups must partition the atom indexes')
                owners[atom] = group_index
        if len(owners) != len(elements):
            raise ValueError('fragment groups must partition the atom indexes')
    reference = None
    if reference_coordinates is not None:
        reference, reference_shape = _coordinates(reference_coordinates)
        if (reference_shape != shape
                or not all(math.isfinite(component) for row in reference for component in row)):
            raise ValueError('reference coordinates must be finite and match the atom order/shape')
    if bonded_pairs is None:
        warnings.append({'kind': 'bond_connectivity_not_supplied',
                         'detail': 'Supply bonded_pairs to distinguish bonded and nonbonded close contacts.'})
    if clash_scale is None:
        clash_scale = {'general': .75, 'reaction_seed': .72, 'ts_candidate': .70,
                       'path_image': .72}.get(profile, .75)
    if not isinstance(clash_scale, (int, float)) or not 0.1 <= clash_scale <= 1.5:
        raise ValueError('clash_scale must be between 0.1 and 1.5')
    distances = [[math.dist(a, b) for b in array] for a in array]
    short_contacts = []
    collapse_pairs = []
    bond_outliers = []
    for i in range(len(elements)):
        for j in range(i):
            pair = (j, i)
            distance = distances[i][j]
            radius_sum = float(radii[i] + radii[j])
            hydrogen_pair = _symbol(elements[i]) == _symbol(elements[j]) == 'H'
            known_nonbonded = bonded_pairs is not None or (owners and owners[i] != owners[j])
            contact_limit = 1.20 if known_nonbonded else .70
            # A reaction pair may be elongated or unformed, but no chemistry
            # makes two nuclei occupying the same point a valid TS guess.
            if distance < max(.35, .50 * radius_sum):
                collapse_pairs.append({'atoms': [j, i], 'distance_angstrom': distance,
                                       'reaction_pair': pair in reaction})
            elif pair not in bonded and pair not in reaction and hydrogen_pair and distance < contact_limit:
                short_contacts.append({'atoms': [j, i], 'distance_angstrom': distance,
                                       'threshold_angstrom': contact_limit,
                                       'context': 'declared_nonbonded' if known_nonbonded else 'connectivity_unknown',
                                       'radius_sum_angstrom': radius_sum, 'kind': 'short_hydrogen_contact'})
            elif pair not in bonded and pair not in reaction and distance < clash_scale * radius_sum:
                short_contacts.append({'atoms': [j, i], 'distance_angstrom': distance,
                                         'radius_sum_angstrom': radius_sum})
            elif hydrogen_pair and pair not in bonded and pair not in reaction and distance < 1.20:
                warnings.append({'kind': 'hydrogen_contact_needs_connectivity', 'atoms': [j, i],
                                 'distance_angstrom': distance})
            if pair in bonded and pair not in reaction:
                observed = {'atoms': [j, i], 'distance_angstrom': distance}
                if reference is not None:
                    before = math.dist(reference[i], reference[j])
                    observed.update(reference_distance_angstrom=before, delta_angstrom=distance-before)
                    unusual = abs(distance-before) > max(.20, .20 * before)
                else:
                    unusual = distance < .65 * radius_sum or distance > 1.6 * radius_sum
                if unusual:
                    bond_outliers.append(observed)
    if bonded_pairs is not None:
        checks['bond_lengths'] = 'warning' if bond_outliers else 'pass'
    if bond_outliers:
        warnings.append({'kind': 'nonreaction_bond_length_change', 'pairs': bond_outliers})
    if bonded_pairs is not None and reference is not None:
        angle_changes = _angle_changes(array, reference, bonded, reaction)
        checks['bond_angles'] = 'warning' if angle_changes else 'pass'
        if angle_changes:
            warnings.append({'kind': 'bond_angle_change', 'angles': angle_changes})
    if collapse_pairs:
        hard.append({'kind': 'catastrophic_overlap', 'pairs': collapse_pairs})
        checks['catastrophic_overlap'] = 'fail'
    else:
        checks['catastrophic_overlap'] = 'pass'
    if short_contacts:
        hard.append({'kind': 'nonreaction_short_contact', 'pairs': short_contacts})
        checks['nonreaction_contacts'] = 'fail'
    else:
        checks['nonreaction_contacts'] = 'pass'
    if reaction:
        checks['reaction_center'] = 'warning'
        warnings.append({'kind': 'reaction_center_not_normality_checked',
                         'pairs': [list(pair) for pair in sorted(reaction)]})
    else:
        checks['reaction_center'] = 'not_assessed'
    return _result('unsafe' if hard else 'safe', checks, hard, warnings, array, distances)


def _result(verdict, checks, hard, warnings, array, distances):
    minimum = None
    if distances is not None and len(array) > 1:
        minimum = min(distances[i][j] for i in range(len(array)) for j in range(i))
    return {'verdict': verdict, 'hard_failures': hard, 'warnings': warnings,
            'checks': checks, 'minimum_pair_distance_angstrom': minimum,
            'atom_count': int(len(array)), 'scope':
            'Catastrophic input geometry only; reaction-center non-equilibrium is not a TS validation.'}


def require_safe(result):
    if result.get('verdict') != 'safe':
        kinds = ', '.join(row.get('kind', 'geometry_error') for row in result.get('hard_failures', []))
        detail = ': ' + kinds if kinds else ''
        # Keep the long-standing path-contract diagnostic recognizable while
        # exposing the machine-readable safety category in the report.
        if any(row.get('kind') == 'catastrophic_overlap' for row in result.get('hard_failures', [])):
            detail += ' (coincident or near-coincident atoms)'
        raise ValueError('geometry safety failed' + detail)
    return result


def parse_gaussian_coordinate_blocks(text):
    """Extract explicit Cartesian blocks from a Gaussian input.

    ``Geom=AllCheck`` inputs intentionally return no blocks: the checkpoint
    geometry is outside this text-level parser and must be assessed separately.
    """
    lines = str(text).splitlines()
    blocks = []
    header = re.compile(r'^\s*-?\d+\s+\d+\s*$')
    number = re.compile(r'^' + _FLOAT + r'$')
    for index, line in enumerate(lines):
        if not header.fullmatch(line):
            continue
        rows = []
        for candidate in lines[index + 1:]:
            if not candidate.strip():
                break
            fields = candidate.split()
            if len(fields) == 4 and all(number.fullmatch(value) for value in fields[1:]):
                coord_fields = fields[1:]
            elif len(fields) == 5 and _INTEGER.fullmatch(fields[1]) and all(number.fullmatch(value) for value in fields[2:]):
                coord_fields = fields[2:]
            else:
                break
            symbol = _gaussian_atom_symbol(fields[0])
            if symbol is None:
                break
            rows.append((symbol, *[float(value.replace('D', 'E').replace('d', 'e')) for value in coord_fields]))
        if rows:
            blocks.append(rows)
    return blocks


def assess_gaussian_input(text, *, profile='general'):
    blocks = parse_gaussian_coordinate_blocks(text)
    assessments = []
    for rows in blocks:
        assessments.append(assess([row[0] for row in rows], [row[1:] for row in rows], profile=profile))
    return assessments


def assess_qst_interpolations(structures, *, samples=9, profile='path_image'):
    """Check linear interpolation images between QST structures.

    Gaussian's QST2/QST3 machinery builds an internal-coordinate path from
    the supplied endpoint structures.  Each endpoint can be individually
    valid while the interpolation folds atoms onto one another.  Sampling the
    path catches those catastrophic images before Gaussian Link 101 sees the
    input.  The check is deliberately limited to hard geometry failures.  A
    reaction bond may be far from equilibrium and remains a warning-free
    candidate unless atoms actually collapse or form an implausibly short
    nonreaction contact.
    """
    if not isinstance(structures, (list, tuple)) or len(structures) < 2:
        return {'status': 'not_assessed', 'segments': [], 'hard_failures': [],
                'scope': 'QST interpolation geometry only'}
    if type(samples) is not int or not 1 <= samples <= 99:
        raise ValueError('QST interpolation samples must be an integer from 1 to 99')

    normalized = []
    for index, structure in enumerate(structures):
        atoms = structure.get('atoms') if isinstance(structure, dict) else None
        if not isinstance(atoms, (list, tuple)):
            raise ValueError(f'QST structure {index + 1} has no atom rows')
        elements = [row[0] for row in atoms]
        coordinates = [row[1:] for row in atoms]
        if any(len(row) != 4 for row in atoms):
            raise ValueError(f'QST structure {index + 1} has invalid atom rows')
        normalized.append((elements, coordinates))

    hard_failures = []
    segments = []
    for start in range(len(normalized) - 1):
        for end in range(start + 1, len(normalized)):
            left_elements, left = normalized[start]
            right_elements, right = normalized[end]
            if left_elements != right_elements or len(left) != len(right):
                raise ValueError('QST interpolation structures must have identical atom order')
            segment = {'start_structure': start + 1, 'end_structure': end + 1,
                       'samples': samples, 'failed_images': []}
            for step in range(1, samples + 1):
                fraction = step / (samples + 1)
                image = [[a + fraction * (b - a) for a, b in zip(row, other)]
                         for row, other in zip(left, right)]
                report = assess(elements, image, profile=profile)
                if report['verdict'] != 'safe':
                    failure = {'fraction': fraction, 'assessment': report}
                    segment['failed_images'].append(failure)
                    hard_failures.append({'start_structure': start + 1,
                                          'end_structure': end + 1,
                                          'fraction': fraction,
                                          'assessment': report})
            segments.append(segment)
    return {'status': 'failed' if hard_failures else 'passed',
            'segments': segments, 'hard_failures': hard_failures,
            'samples_per_segment': samples,
            'scope': 'Catastrophic geometry on sampled linear QST images; not TS validation'}

