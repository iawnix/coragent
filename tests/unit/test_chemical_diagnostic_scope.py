"""Frequency/geometry observations must not masquerade as chemical validation."""
import importlib.util
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[2] / 'packs/chemical'

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module); return module


def test_single_imaginary_mode_and_energy_difference_do_not_validate_ts_or_products():
    ops = load('workflow_diagnostics', ROOT / '_shared/workflow_ops.py')
    atoms = [('H',0.,0.,0.),('H',0.,0.,1.)]
    result = ops.build_ts_diagnostics(ts_energy=-1., ts_free_energy=None, imag_freqs=[-500.],
        plus_energy=-2., minus_energy=-3., plus_atoms=atoms, minus_atoms=atoms,
        plus_imag_count=0, minus_imag_count=0, extra={'ts_gradient_norm_hartree_per_bohr':1.})
    assert result['has_one_imaginary_mode'] is True
    assert result['scientific_validation'] == result['stationarity'] == result['connectivity'] == 'not_assessed'
    assert result['geometrically_distinct_endpoints'] is False
    assert result['endpoint_plus']['delta_g_barrier_kcal'] is None


def test_xTB_budgets_are_explicit_and_not_artificial_scientific_limits():
    cli = load('xtb_budget_cli', ROOT / 'scripts/xtb/cli.py')
    base = ['--xyz','input.xyz','--task','conformer-screen','--executable','xtb','--output-dir','out']
    assert cli.parse_arguments(base).max_conformers is None
    args = cli.parse_arguments(base + ['--max-conformers','1000','--max-ts-steps','500','--hess-recalc','30','--max-refine','20','--disp-step','0.001'])
    assert args.max_conformers == 1000 and args.max_ts_steps == 500
    with pytest.raises(SystemExit): cli.parse_arguments(base + ['--max-conformers','0'])
    ops = load('workflow_ensemble', ROOT / '_shared/workflow_ops.py')
    frames = [(str(i), [('H',0.,0.,0.),('H',0.,0.,1.+i)]) for i in range(70)]
    assert len(ops.deduplicate_conformers(frames, rmsd_threshold=.01)) == 70
