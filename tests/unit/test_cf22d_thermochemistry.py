"""Keep the workflow real while replacing only quantum-engine calls."""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize('task,negative', [('opt_freq', False), ('ts_freq', True)])
def test_combined_task_evaluates_thermo_at_requested_conditions(tmp_path, monkeypatch, task, negative):
    directory = ROOT / 'packs/chemical/scripts/cf22d'
    monkeypatch.syspath_prepend(str(directory))
    monkeypatch.syspath_prepend(str(ROOT / 'packs/chemical/_shared'))
    spec = importlib.util.spec_from_file_location('cf22d_thermo_runner', directory / 'runner.py')
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module); spec.loader.exec_module(module)
    calls = []
    class Mole:
        natm = 2
        def build(self, **_): return self
        def tofile(self, path, **_): Path(path).write_text('2\nfixture\nH 0 0 0\nH 0 0 1\n')
    method = SimpleNamespace(converged=True, kernel=lambda: -1.0,
                             Hessian=lambda: SimpleNamespace(kernel=lambda: np.zeros((2,2,3,3))))
    def thermo(_method, frequencies, **conditions):
        calls.append((frequencies.tolist(), conditions))
        return {'E_tot':-.99,'H_tot':-.98,'G_tot':-.97,'ZPE':.01,'E_0K':-.99,'S_tot':.001}
    harmonic = SimpleNamespace(harmonic_analysis=lambda *_a, **_k: {
        'freq_wavenumber': [-500., 400.] if negative else [300.,400.],
        'freq_au': np.array([.01j, .02]) if negative else np.array([.01,.02])}, thermo=thermo)
    lib = SimpleNamespace(num_threads=lambda *_: 1, param=SimpleNamespace(MAX_MEMORY=100, TMPDIR=str(tmp_path)))
    monkeypatch.setitem(sys.modules, 'pyscf', SimpleNamespace(lib=lib))
    monkeypatch.setattr(module, '_load_runtime', lambda: ((SimpleNamespace(Mole=Mole), None, harmonic, None), 'fixture', 'fixture', None))
    monkeypatch.setattr(module, '_build_method', lambda *_: method)
    def optimize(mol, *_a, **_k):
        return mol, {'optimization_convergence_satisfied':True,'optimization_convergence_evidence_present':True}
    monkeypatch.setattr(module, '_run_optimization', optimize)
    xyz = tmp_path / 'input.xyz'; xyz.write_text('2\nfixture\nH 0 0 0\nH 0 0 1\n')
    result = module.run_pyscf(module.PyscfRunConfig(xyz, task, tmp_path / 'out', temperature=350.,pressure=200000.))
    assert calls == [([.02] if negative else [.01,.02], {'temperature':350.,'pressure':200000.})]
    assert result['summary']['gibbs_hartree'] == -.97
    assert result['summary']['imaginary_frequency_count'] == int(negative)
    assert result['summary']['thermochemistry_complete'] is True
