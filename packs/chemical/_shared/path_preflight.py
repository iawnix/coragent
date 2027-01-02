"""Structural checks before staging a path Job. No scientific imports or inference."""
import math


def _order(order, ids, atoms, role):
    n = len(ids)
    indexes = list(range(n))
    forward, inverse = order.get('new_to_old'), order.get('old_to_new')
    for name, permutation in (('new_to_old', forward), ('old_to_new', inverse)):
        if (not isinstance(permutation, list) or len(permutation) != n
                or any(type(i) is not int for i in permutation) or sorted(permutation) != indexes):
            raise ValueError(f'{role}.atom_order.{name}: zero-based permutation required')
    if (len(ids) != len(atoms) or ids != order.get('output_atom_ids')
            or [ids[i] for i in inverse] != order.get('input_atom_ids')
            or [inverse[i] for i in forward] != indexes
            or [a.get('input_index') for a in atoms] != forward):
        raise ValueError(f'{role}.atom_order: atom IDs, input indexes or inverse permutation disagree')


def _material(value, role):
    if not isinstance(value, dict) or value.get('schema_version') != 'chemical-material/1':
        raise ValueError(f'{role}: embed the complete chemical.material@1 output (chemical-material/1)')
    atoms = value.get('atoms')
    order = value.get('atom_order')
    if not isinstance(atoms, list) or not 2 <= len(atoms) <= 256:
        raise ValueError(f'{role}.atoms: expected 2..256 atoms')
    if (not isinstance(order, dict) or order.get('schema_version') != 'chemical-material-order/1'
            or order.get('index_base') != 0):
        raise ValueError(f'{role}.atom_order: chemical-material-order/1 with index_base=0 required')
    if not isinstance(value.get('geometry'), dict) or value['geometry'].get('unit') != 'angstrom':
        raise ValueError(f'{role}.geometry: expected angstrom coordinates')
    if not isinstance(value.get('electronic_state'), dict) or value['electronic_state'].get('kind') != 'ground':
        raise ValueError(f'{role}.electronic_state.kind: explicit ground state required')
    if type(value.get('charge')) is not int or type(value.get('multiplicity')) is not int or value['multiplicity'] < 1:
        raise ValueError(f'{role}: integer charge and positive multiplicity required')
    elements = {}
    for i, atom in enumerate(atoms):
        if not isinstance(atom, dict) or not isinstance(atom.get('atom_id'), str) or not atom['atom_id']:
            raise ValueError(f'{role}.atoms[{i}].atom_id: local identifier required')
        xyz = atom.get('coordinates')
        if (not isinstance(xyz, list) or len(xyz) != 3
                or any(type(x) not in (int, float) or not math.isfinite(x) for x in xyz)):
            raise ValueError(f'{role}.atoms[{i}].coordinates: three finite numbers required')
        if not isinstance(atom.get('element'), str) or not atom['element'] or atom.get('isotope') is not None:
            raise ValueError(f'{role}.atoms[{i}]: expected an element without explicit isotope mass')
        elements[atom['atom_id']] = atom['element']
    _order(order, list(elements), atoms, role)
    return elements


def _mapping(spec, role, field, reference):
    other = _material(spec.get(role), role)
    pairs = spec.get(field)
    if (not isinstance(pairs, list) or len(pairs) != len(reference) or len(other) != len(reference)
            or any(not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(x, str) for x in pair)
                   for pair in pairs)
            or {a for a, b in pairs} != set(reference) or {b for a, b in pairs} != set(other)):
        raise ValueError(f'{field}: expected a complete bijection of local atom IDs including hydrogens')
    if any(reference[a] != other[b] for a, b in pairs):
        raise ValueError(f'{field}: mapped elements differ')
    for key in ('charge', 'multiplicity'):
        if spec['reactant'][key] != spec[role][key]:
            raise ValueError(f'{role}.{key}: differs from reactant')


def inspect_path(spec, operation):
    schema = {'qst': 'chemical-qst-input/1', 'scan': 'chemical-scan-input/1', 'neb': 'chemical-neb-input/2'}[operation]
    if not isinstance(spec, dict) or spec.get('schema_version') != schema:
        raise ValueError(f'{schema} required')
    if not isinstance(spec.get('settings'), dict):
        raise ValueError('settings object required')
    role = 'material' if operation == 'scan' else 'reactant'
    reference = _material(spec.get(role), role)
    if operation == 'scan':
        axes = spec.get('axes')
        if not isinstance(axes, list) or not 1 <= len(axes) <= 2:
            raise ValueError('axes: expected one or two scan axes')
        for i, axis in enumerate(axes):
            ids = axis.get('atoms') if isinstance(axis, dict) else None
            if (not isinstance(ids, list) or any(not isinstance(x, str) or x not in reference for x in ids)
                    or len(ids) != len(set(ids))
                    or len(ids) != {'distance': 2, 'angle': 3, 'dihedral': 4}.get(str(axis.get('kind')))):
                raise ValueError(f'axes[{i}].atoms: use distinct local atom IDs for distance, angle or dihedral')
    else:
        _mapping(spec, 'product', 'mapping', reference)
        if operation == 'qst' and (spec.get('guess') is not None or 'guess_mapping' in spec):
            _mapping(spec, 'guess', 'guess_mapping', reference)
    if operation != 'qst':
        template = spec[role]
        if template.get('arrangement') not in ('unspecified', 'isolated_species', 'separate_reactants', 'complex'):
            raise ValueError(f'{role}.arrangement: preserve the complete chemical.material@1 output')
        if not isinstance(template.get('fragments'), dict) or 'groups' not in template['fragments']:
            raise ValueError(f'{role}.fragments.groups: preserve the complete chemical.material@1 output')
        groups = template['fragments']['groups']
        if groups is not None and (
                not isinstance(groups, list) or any(not isinstance(g, list) or not g for g in groups)
                or any(not isinstance(x, str) for g in groups for x in g)
                or sorted(x for g in groups for x in g) != sorted(reference)):
            raise ValueError(f'{role}.fragments.groups: partition every local atom ID exactly once')
    return {'status': 'checked', 'schema_version': schema, 'atom_count': len(reference),
            'scope': 'material structure and local atom correspondence only'}
