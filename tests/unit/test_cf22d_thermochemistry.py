"""Keep the workflow real while replacing only quantum-engine calls."""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]


def load_runner(monkeypatch):
    directory = ROOT / 'packs/chemical/scripts/cf22d'
    monkeypatch.syspath_prepend(str(directory))
    monkeypatch.syspath_prepend(str(ROOT / 'packs/chemical/_shared'))
    settings_spec = importlib.util.spec_from_file_location('settings', directory / 'settings.py')
    settings = importlib.util.module_from_spec(settings_spec)
    monkeypatch.setitem(sys.modules, 'settings', settings); settings_spec.loader.exec_module(settings)
    spec = importlib.util.spec_from_file_location('cf22d_thermo_runner', directory / 'runner.py')
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module); spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('au_neg', [-0.01, 0.01j])
@pytest.mark.parametrize('task,frequencies,valid', [
    ('opt_freq', [300., 400., 500.], True),
    ('ts_freq', [-500., 400., 500.], True),
    ('opt_freq', [-5., 400., 500.], False),
    ('ts_freq', [-500., -100., 500.], False),
    ('opt_freq', [0., 400., 500.], False),
    ('opt_freq', [400., 500.], False),
    ('ts_freq', [300., 400., 500.], False),
    ('thermo', [-5., 400., 500.], False),
])
def test_combined_task_evaluates_thermo_at_requested_conditions(tmp_path, monkeypatch, task, frequencies, valid, au_neg):
    module = load_runner(monkeypatch)
    calls = []
    au = np.array([au_neg if value < 0 else value / 10000 for value in frequencies])
    class Mole:
        natm = 3
        def atom_coords(self): return np.array([[0., 0., 0.], [0., 0., 1.], [1., 0., 0.]])
        def build(self, **_): return self
        def tofile(self, path, **_): Path(path).write_text('3\nfixture\nO 0 0 0\nH 0 0 1\nH 1 0 0\n')
    method = SimpleNamespace(converged=True, kernel=lambda: -1.0,
                             Hessian=lambda: SimpleNamespace(kernel=lambda: np.zeros((3,3,3,3))))
    def thermo(_method, frequencies, **conditions):
        calls.append((frequencies.tolist(), conditions))
        return {'E_tot':-.99,'H_tot':-.98,'G_tot':-.97,'ZPE':.01,'E_0K':-.99,'S_tot':.001}
    harmonic = SimpleNamespace(harmonic_analysis=lambda *_a, **_k: {
        'freq_wavenumber': frequencies,
        'freq_au': au}, thermo=thermo)
    lib = SimpleNamespace(num_threads=lambda *_: 1, param=SimpleNamespace(MAX_MEMORY=100, TMPDIR=str(tmp_path)))
    monkeypatch.setitem(sys.modules, 'pyscf', SimpleNamespace(lib=lib))
    monkeypatch.setattr(module, '_load_runtime', lambda: ((SimpleNamespace(Mole=Mole), None, harmonic, None), 'fixture', 'fixture', None))
    monkeypatch.setattr(module, '_build_method', lambda *_: method)
    def optimize(mol, *_a, **_k):
        return mol, {'optimization_convergence_satisfied':True,'optimization_convergence_evidence_present':True}
    monkeypatch.setattr(module, '_run_optimization', optimize)
    xyz = tmp_path / 'input.xyz'; xyz.write_text('3\nfixture\nO 0 0 0\nH 0 0 1\nH 1 0 0\n')
    result = module.run_pyscf(module.PyscfRunConfig(xyz, task, tmp_path / 'out', temperature=350.,pressure=200000.))
    if valid:
        assert calls == [([float(v.real) for v, cm in zip(au, frequencies) if cm > 0], {'temperature':350.,'pressure':200000.})]
        assert result['summary']['gibbs_hartree'] == -.97
    else:
        assert calls == []
        assert result['summary']['gibbs_hartree'] is None
    assert result['execution_completed'] is True
    assert result['summary']['imaginary_frequency_count'] == sum(v < 0 for v in frequencies)
    assert result['summary']['thermochemistry_complete'] is valid
    import json
    settings = sys.modules[module.normalize_pyscf_settings.__module__]
    settings._validate_frequency_payload(json.loads((tmp_path / 'out/pyscf_frequencies.json').read_text()))
    settings._validate_thermo_payload(json.loads((tmp_path / 'out/pyscf_thermo.json').read_text()))


@pytest.mark.parametrize('coordinates,frequencies,kind,expected', [
    ([[0., 0., 0.]], [], None, 'atom'),
    ([[0., 0., 0.], [0., 0., 1.]], [100.], 'opt', 'linear'),
    ([[0., 0., -1.], [0., 0., 0.], [0., 0., 1.]], [100., 200., 300., 400.], 'opt', 'linear'),
    # Slightly bent CO2-scale linear geometry (~1e-4 Bohr residual from geomeTRIC) stays linear.
    ([[0., 0., -2.2], [1e-4, 0., 0.], [0., 0., 2.2]], [100., 200., 300., 400.], 'opt', 'linear'),
])
def test_rrho_mode_count_uses_final_atom_coordinates(monkeypatch, coordinates, frequencies, kind, expected):
    module = load_runner(monkeypatch)
    mol = SimpleNamespace(natm=len(coordinates), atom_coords=lambda: np.array(coordinates))
    result = module._rrho_eligibility(mol, frequencies, np.array(frequencies) / 10000, kind, optimization_converged=True)
    assert result['status'] == 'applicable'
    assert result['geometry_class'] == expected
    assert result['expected_modes'] == len(frequencies)
    result = module._rrho_eligibility(mol, frequencies + [100.], np.array(frequencies + [100.]) / 10000, kind, optimization_converged=True)
    assert result['status'] == 'not_applicable'


def test_rrho_rejects_unconverged_opt_invalid_au_and_mismatched_thermo_summary(monkeypatch):
    module = load_runner(monkeypatch)
    settings = sys.modules[module.normalize_pyscf_settings.__module__]
    mol = SimpleNamespace(natm=3, atom_coords=lambda: np.array([[0., 0., 0.], [0., 0., 1.], [1., 0., 0.]]))
    unconv = module._rrho_eligibility(mol, [300., 400., 500.], np.array([0.03, 0.04, 0.05]), 'opt', optimization_converged=False)
    assert unconv['status'] == 'not_applicable' and 'optimization_not_converged' in unconv['reasons']
    mixed_au = module._rrho_eligibility(mol, [-500., 400., 500.], np.array([0.01 + 1e-5j, 0.04, 0.05]), 'ts', optimization_converged=True)
    assert mixed_au['status'] == 'not_applicable' and 'invalid_atomic_frequency' in mixed_au['reasons']

    inapplicable = {
        'schema_version': 'pyscf-thermo/1', 'status': 'not_applicable',
        'temperature_K': 298.15, 'pressure_Pa': 101325.0,
        'electronic_energy_hartree': -1.0, 'gibbs_hartree': None,
        'rrho': {'status': 'not_applicable', 'reasons': ['stationary_type_mismatch']},
    }
    settings._validate_thermo_payload(inapplicable)
    with pytest.raises(ValueError):
        settings._validate_thermo_payload({**inapplicable, 'zpe_hartree': 0.01})
    with pytest.raises(ValueError):
        settings._validate_thermo_payload({**inapplicable, 'rrho': None})
    with pytest.raises(ValueError):
        settings._check_thermo_summary({'gibbs_hartree': -0.97}, inapplicable)
    with pytest.raises(ValueError):
        settings._check_thermo_summary({'thermochemistry_complete': True, 'gibbs_hartree': None}, inapplicable)
