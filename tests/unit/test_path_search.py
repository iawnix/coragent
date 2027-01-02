"""Synthetic potentials and native fixtures exercise path contracts, not chemistry accuracy."""
import copy
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import tomllib

import pytest

np = pytest.importorskip('numpy')

SKILLS = Path(__file__).resolve().parents[2] / 'packs/chemical'
from tests.unit.chemical_paths import configure
configure()
import search
from ensemble_material import canonical, checked, xyz_text
from gradient_contract import calculation, evaluate_evidence
from input_job import inspect_input
from material import build_material
from ase_neb import neb
from path_contract import BOHR_ANGSTROM, material, qst
from path_xtb import XtbCalculator, gradient_file
from path_gaussian import GaussianOptimizer, constrained_start
from scan_engine import axes_for, scan


def molecule(x=1., n=2, permutation=None, center=False):
    coords = [[0.,0.,0.],[x,0.,0.]] + ([[0.,1.,0.]] if n == 3 else [])
    if center: coords = [[p[0]-x/2,p[1],p[2]] for p in coords]
    spec = {'schema_version':'chemical-material-input/1','format':'xyz',
            'text':xyz_text([{'element':'H'}]*n,coords), 'charge':0,'multiplicity':1 if n==2 else 2,
            'electronic_state':{'kind':'ground'}}
    if permutation: spec['new_to_old']=permutation
    return build_material(spec,'sha256:'+'a'*64)[0]


def settings(backend='xtb'):
    s={'method':'gfn2','threads':1,'timeout_seconds':2.,'solvent':None,'solvent_model':'gas'}
    if backend=='gaussian': s.update(method='HF',basis='STO-3G',memory_mb=256,max_cycles=10)
    return s


def endpoints():
    return {'reactant':molecule(),'product':molecule(3.,permutation=[1,0]),
            'mapping':[['atom_1','atom_1'],['atom_2','atom_2']]}


def qst_input(guess=False):
    s={'schema_version':'chemical-qst-input/1',**endpoints(),'settings':settings('gaussian')}
    if guess: s.update(guess=molecule(2.),guess_mapping=copy.deepcopy(s['mapping']))
    return s


@pytest.mark.parametrize('guess',[False,True])
def test_qst_reorders_endpoints_and_preserves_separate_guess(tmp_path,guess):
    s=qst_input(guess); before=copy.deepcopy(s); text,result,m=qst(s)
    assert s==before and result['kind']==('QST3' if guess else 'QST2')
    inp=tmp_path/'input.gjf';inp.write_text(text)
    assert inspect_input(inp,'HF','STO-3G',0,1,1,256)['routes']
    assert result['correspondence']['product_to_reactant_order']==[1,0]
    assert text.count('\n0 1\n')==(3 if guess else 2)
    assert '3.0 0.0 0.0' in text and ('2.0 0.0 0.0' in text)==guess


@pytest.mark.parametrize('fault',['missing_mapping','duplicate','wrong_element','spin','excited','isotope','missing_guess_mapping'])
def test_qst_rejects_ambiguous_or_incompatible_inputs(fault):
    s=qst_input(fault=='missing_guess_mapping')
    if fault=='missing_mapping': s.pop('mapping')
    if fault=='duplicate': s['mapping'][1]=s['mapping'][0]
    if fault=='wrong_element': s['product']['atoms'][0]['element']='F'
    if fault=='spin': s['product']['multiplicity']=3
    if fault=='excited': s['product']['electronic_state']['kind']='excited'
    if fault=='isotope': s['product']['atoms'][0]['isotope']=2
    if fault=='missing_guess_mapping': s.pop('guess_mapping')
    with pytest.raises(ValueError): qst(s)


def model(m):
    return {'method':'synthetic_double_well','charge':0,'multiplicity':m['value']['multiplicity'],'constraints':[]}


def potential(xyz):
    delta=xyz[1,0]-2.; energy=(delta*delta-1.)**2 + float(np.sum(xyz[0]**2))+xyz[1,1]**2+xyz[1,2]**2
    grad=np.zeros_like(xyz);grad[0]=2*xyz[0];grad[1]=[4*delta*(delta*delta-1),2*xyz[1,1],2*xyz[1,2]]
    return float(energy),grad


class Analytic:
    def __init__(self,m,s): self.material=m;self.model=model(m);self.calls=0
    def evaluate(self,xyz,directory):
        self.calls+=1;energy,grad=potential(xyz)
        return calculation(self.material,xyz,self.model,energy,grad*BOHR_ANGSTROM,{'kind':'synthetic_fixture'})


def test_calculator_units_sign_and_geometry_binding_against_finite_difference():
    m=material(molecule(1.4));xyz=m['coordinates'];xyz[1,1]=.2
    e,g=potential(xyz);evidence=calculation(m,xyz,model(m),e,g*BOHR_ANGSTROM,{'kind':'synthetic'})
    energy,force=evaluate_evidence(evidence,m,xyz,model(m))
    numerical=np.zeros_like(xyz)
    for i in range(2):
        for j in range(3):
            plus=xyz.copy();minus=xyz.copy();plus[i,j]+=1e-5;minus[i,j]-=1e-5
            numerical[i,j]=(potential(plus)[0]-potential(minus)[0])/2e-5
    assert energy==e and np.allclose(force,-numerical,atol=1e-8)
    evidence['gradient']['unit']='hartree/angstrom';evidence['gradient']['values']=g.tolist()
    assert np.allclose(evaluate_evidence(evidence,m,xyz,model(m))[1],force)


@pytest.mark.parametrize('fault',['energy_only','forces','unit','permutation','geometry','model','nan','not_converged'])
def test_bad_calculator_evidence_cannot_drive_neb(fault):
    m=material(molecule());xyz=m['coordinates'];e,g=potential(xyz)
    ev=calculation(m,xyz,model(m),e,g*BOHR_ANGSTROM,{'kind':'synthetic'})
    if fault=='energy_only':ev.pop('gradient')
    if fault=='forces':ev['gradient']['quantity']='force'
    if fault=='unit':ev['gradient']['unit']='eV/angstrom'
    if fault=='permutation':ev['atom_ids'].reverse()
    if fault=='geometry':ev['coordinates'][1][0]+=.2
    if fault=='model':ev['model']={}
    if fault=='nan':ev['gradient']['values'][1][0]=float('nan')
    if fault=='not_converged':ev['converged']=False
    with pytest.raises(ValueError): evaluate_evidence(ev,m,xyz,model(m))


def neb_input():
    spec={'schema_version':'chemical-neb-input/2',**endpoints(),'settings':settings(),'image_count':3,
          'images':[[[0,0,0],[1,0,0]],[[0,0,0],[2,.3,0]],[[0,0,0],[3,0,0]]],
          'max_steps':200,'fmax_ev_per_angstrom':1e-5,'max_step_angstrom':.05,'climb_after':0}
    return spec


def test_climbing_neb_converges_on_independent_analytic_potential(tmp_path):
    spec=neb_input();result=neb(spec,tmp_path/'neb',Analytic)
    assert result['status']=='converged'
    assert result['max_neb_force_ev_per_angstrom']<=1e-5
    assert np.allclose(result['images'][1],[[0,0,0],[2,0,0]],atol=1e-5)
    assert result['images'][0]==spec['images'][0] and result['images'][-1]==spec['images'][-1]
    assert result['candidate']['validated_ts'] is False
    assert result['iterations'][-1]['climbing_image']==1


def test_neb_limit_and_partial_calculator_failure_keep_only_evaluated_candidate(tmp_path):
    s=neb_input();s['max_steps']=0
    result=neb(s,tmp_path/'limited',Analytic)
    assert result['status']=='step_limit' and result['candidate']
    class Fails(Analytic):
        def evaluate(self,xyz,directory):
            if self.calls>=3: raise ValueError('synthetic calculator failure')
            return super().evaluate(xyz,directory)
    s['max_steps']=2
    result=neb(s,tmp_path/'failed',Fails)
    assert result['status']=='failed' and len(result['iterations'])==1
    assert result['images']==s['images'] and result['pending_images']!=s['images']


def test_neb_requires_no_collisions_and_no_duplicate_images(tmp_path):
    s=neb_input();s['images'][1]=s['images'][0]
    with pytest.raises(ValueError,match='duplicate'):neb(s,tmp_path/'bad',Analytic)
    s=neb_input();s['images'][1][1]=[0,0,0]
    with pytest.raises(ValueError,match='coincident'):neb(s,tmp_path/'bad',Analytic)


def scan_input(two=False,backend='xtb'):
    axes=[{'kind':'distance','atoms':['atom_1','atom_2'],'values':[1.,1.5,2.], 'unit':'angstrom','tolerance':.01}]
    if two: axes.append({'kind':'distance','atoms':['atom_1','atom_3'],'values':[1.,2.], 'unit':'angstrom','tolerance':.01})
    return {'schema_version':'chemical-scan-input/1','material':molecule(n=3 if two else 2),'settings':settings(backend),'axes':axes}


class Optimizer:
    def __init__(self,m,s):self.m=m
    def optimize(self,xyz,axes,targets,directory):
        directory.mkdir(parents=True);(directory/'evidence.txt').write_text('synthetic fixture')
        xyz[1,0]=targets[0]
        if len(targets)>1:xyz[2,1]=targets[1]
        return xyz,float(sum(t*t for t in targets)),{'converged':True,'kind':'synthetic_fixture'}


def test_2d_scan_and_terminal_continuation_do_not_repeat_successes(tmp_path):
    s=scan_input(True);first=scan(s,tmp_path/'first','xtb',Optimizer,max_points=2)
    assert first['status']=='partial' and first['executed_points']==2 and len(first['points'])==6
    assert first['stop_reason'] == 'max_points'
    assert first['points'][1]['targets']==[1.,2.]
    resumed=scan({**s,'previous':first},tmp_path/'resumed','xtb',Optimizer)
    assert resumed['status']=='completed' and resumed['executed_points']==4
    assert 'stop_reason' not in resumed
    assert all(p['status']=='succeeded' for p in resumed['points'])
    assert resumed['candidate']['point_index']==5
    assert resumed['points'][0]['reused_from_sha256']==canonical(first)


@pytest.mark.parametrize('fault',['running','changed_settings','tampered_record','unknown_point'])
def test_scan_does_not_replay_unknown_or_mismatched_dispatch(tmp_path,fault):
    s=scan_input();first=scan(s,tmp_path/'first','xtb',Optimizer,max_points=1)
    if fault=='running':first['status']='running'
    if fault=='changed_settings':s['settings']['method']='gfn1'
    if fault=='tampered_record':first['points'][0]['energy_hartree']=-100
    if fault=='unknown_point':first['points'][1]['status']='running'
    with pytest.raises(ValueError):scan({**s,'previous':first},tmp_path/'resumed','xtb',Optimizer)


def test_failed_scan_targets_are_retained_and_retry_is_explicit(tmp_path):
    class Wrong(Optimizer):
        def optimize(self,xyz,axes,targets,directory):
            coords,e,ev=super().optimize(xyz,axes,targets,directory)
            coords[1,0]+=.5;return coords,e,ev
    s=scan_input();first=scan(s,tmp_path/'first','xtb',Wrong)
    assert first['status']=='failed' and 'candidate' not in first
    assert first['points'][0]['actual']==[1.5] and first['points'][0]['energy_hartree']==1.
    second=scan({**s,'previous':first},tmp_path/'second','xtb',Optimizer)
    assert second['status']=='failed' and second['executed_points']==0
    third=scan({**s,'previous':first,'retry_failed':True},tmp_path/'third','xtb',Optimizer)
    assert third['status']=='completed'


def fake_xtb(path,mode='normal'):
    path.write_text(f'''#!{sys.executable}
import math, subprocess, sys, time
from pathlib import Path
args=sys.argv
if {mode!r} == 'timeout':
    child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])
    Path('child.pid').write_text(str(child.pid))
    time.sleep(60)
lines=Path('input.xyz').read_text().splitlines()
coords=[[float(v) for v in line.split()[1:]] for line in lines[2:]]
if '--opt' in args:
    row=next(l for l in Path('constraints.inp').read_text().splitlines() if 'distance:' in l)
    target=float(row.split(',')[-1]);coords[1]=[target,0.,0.]
    Path('xtbopt.xyz').write_text('2\\noptimized fixture\\n'+''.join('H '+' '.join(str(v) for v in p)+'\\n' for p in coords))
r=math.sqrt(sum((b-a)**2 for a,b in zip(coords[0],coords[1])))
e=-1.+.5*(r-1.)**2
print('* xtb version 6.7.1')
print('Hamiltonian GFN2-xTB')
print('convergence criteria satisfied after 4 iterations')
print('| TOTAL ENERGY',e+(99 if '--opt' in args else 0),'Eh')
if '--opt' in args: print('GEOMETRY OPTIMIZATION CONVERGED AFTER 4 ITERATIONS')
print('* finished run on fixture')
if '--grad' in args:
    g=[[(r-1)*(b-a)/r for a,b in zip(coords[0],coords[1])]]
    g=[[-v for v in g[0]],g[0]]
    text='$grad\\n cycle = 1 SCF energy = '+str(e)+' |dE/dxyz| = 0\\n'
    text+=''.join(' '.join(str(v/{BOHR_ANGSTROM}) for v in p)+' h\\n' for p in coords)
    text+=''.join(' '.join(str(v*{BOHR_ANGSTROM}) for v in p)+'\\n' for p in g)+'$end\\n'
    if {mode!r}=='bad_gradient': text=text.replace('$end','')
    Path('gradient').write_text(text)
''');path.chmod(0o755);return path


def fake_gaussian(path):
    path.write_text(f'''#!{sys.executable}
import sys
text=sys.stdin.read();route=next(l for l in text.splitlines() if l.startswith('#'))
atoms=[list(map(float,l.split()[1:])) for l in text.splitlines() if l.startswith('H ')]
target=sum((a-b)**2 for a,b in zip(atoms[0],atoms[1]))**.5
assert next(l for l in text.splitlines() if l.startswith('B ')).split() == ['B','1','2','F']
print(route+'\\n ----------------')
print(' Charge = 0 Multiplicity = 1')
print(' Standard orientation:\\n ----\\n Center Atomic Atomic Coordinates (Angstroms)\\n Number Number Type X Y Z\\n ----')
print(' 1 1 0 0.0 0.0 0.0')
print(' 2 1 0',target,'0.0 0.0\\n ----')
print(' SCF Done: E(RHF) = -1.000000 A.U.')
print(' Maximum Force 0.00001 0.00045 YES\\n RMS     Force 0.00001 0.00030 YES')
print(' Maximum Displacement 0.00001 0.0018 YES\\n RMS     Displacement 0.00001 0.0012 YES')
print(' Stationary point found.\\n Normal termination of Gaussian')
''');path.chmod(0o755);return path


def test_xtb_adapter_geometry_gradient_and_restraint_energy_separation(tmp_path):
    native=fake_xtb(tmp_path/'xtb');m=material(molecule(1.5));calc=XtbCalculator(m,settings(),str(native))
    ev=calc.evaluate(m['coordinates'],tmp_path/'gradient')
    energy,forces=evaluate_evidence(ev,m,m['coordinates'],calc.model)
    assert energy==pytest.approx(-.875) and forces[1,0]==pytest.approx(-.5)
    result=scan(scan_input(),tmp_path/'scan','xtb',lambda m,s:XtbCalculator(m,s,str(native)))
    assert result['status']=='completed'
    assert result['points'][-1]['energy_hartree']==pytest.approx(-.5)
    assert result['points'][-1]['evidence']['optimization']['total_energy_hartree']==pytest.approx(98.5)


@pytest.mark.parametrize('fault',['truncated','wrong_geometry','energy','nonfinite','element'])
def test_native_gradient_rejects_inconsistent_primary_data(tmp_path,fault):
    native=fake_xtb(tmp_path/'xtb');m=material(molecule(1.5));calc=XtbCalculator(m,settings(),str(native))
    ev=calc.evaluate(m['coordinates'],tmp_path/'gradient');text=(tmp_path/'gradient/gradient').read_text()
    xyz=m['coordinates'].copy();energy=ev['energy']['value']
    if fault=='truncated':text=text.replace('$end','')
    if fault=='wrong_geometry':xyz[1,0]+=.1
    if fault=='energy':energy+=.1
    if fault=='nonfinite':text=text.replace('0.0','nan',1)
    if fault=='element':text=text.replace(' h',' f',1)
    with pytest.raises(ValueError):gradient_file(text,m,xyz,energy)


@pytest.mark.parametrize('completion', ['all_criteria', 'negligible_forces'])
def test_gaussian_scan_uses_native_constraints_and_checks_actual_coordinates(tmp_path, completion):
    native=fake_gaussian(tmp_path/'g16')
    if completion == 'negligible_forces':
        native.write_text(native.read_text().replace('0.00001 0.0018 YES', '0.002 0.0018 NO').replace(
            ' Stationary point found.', ' Optimization completed on the basis of negligible forces.\\n Stationary point found.'))
    result=scan(scan_input(backend='gaussian'),tmp_path/'scan','gaussian',lambda m,s:GaussianOptimizer(m,s,str(native)))
    assert result['status']=='completed'
    assert result['points'][-1]['actual'] == pytest.approx([2.], abs=1e-7)
    text = (tmp_path/'scan/points/0002/input.gjf').read_text()
    assert '\nB 1 2 F\n' in text and 'B 1 2 2 F' not in text
    assert result['points'][-1]['evidence']['start_coordinates']


def test_failed_gaussian_scan_preserves_parsed_last_geometry(tmp_path):
    native = fake_gaussian(tmp_path / 'g16')
    native.write_text(native.read_text().replace('Stationary point found.', 'Optimization stopped.').replace(
        'Normal termination of Gaussian', 'Error termination via Lnk1e') + '\nsys.exit(1)\n')
    result = scan(scan_input(backend='gaussian'), tmp_path / 'scan', 'gaussian',
                  lambda m, s: GaussianOptimizer(m, s, str(native)))
    assert result['status'] == 'failed'
    assert 'candidate' not in result
    folder = tmp_path / 'scan/points/0000'
    assert (folder / 'last_geometry.xyz').is_file()
    assert not json.loads((folder / 'parsed.json').read_text())['summary']['optimization_completed']


@pytest.mark.parametrize('kind,indexes,target', [
    ('distance', [0, 1], 2.5), ('angle', [0, 1, 2], 115.), ('dihedral', [0, 1, 2, 3], -179.),
])
def test_gaussian_seed_projection_matches_internal_coordinates(kind, indexes, target):
    from conformers import internal_value
    xyz = np.array([[1., 0, 0], [0, 0, 0], [0, 0, 1], [1., 1, 1]])
    before = xyz.copy()
    result = constrained_start(xyz, [{'kind': kind, 'indexes': indexes}], [target])
    assert internal_value(result[indexes]) == pytest.approx(target, abs=1e-5)
    assert np.array_equal(xyz, before)


def test_gaussian_projection_handles_coupled_axes_and_rejects_inconsistent_targets():
    xyz = np.array([[0., 0, 0], [1., 0, 0], [1., 1, 0]])
    axes = [{'kind': 'distance', 'indexes': [0, 1]}, {'kind': 'distance', 'indexes': [1, 2]}]
    result = constrained_start(xyz, axes, [2., 3.])
    assert np.linalg.norm(result[0] - result[1]) == pytest.approx(2.)
    assert np.linalg.norm(result[1] - result[2]) == pytest.approx(3.)
    with pytest.raises(ValueError, match='cannot satisfy'):
        constrained_start(xyz, [axes[0], axes[0]], [2., 3.])


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize('operation',['qst-prepare','scan-xtb','scan-gaussian','neb-xtb','gradient-xtb'])
def test_registered_path_operations_through_jobs(tmp_path,monkeypatch,operation):
    from research_agent.application.api import execute
    from research_agent.application.executors import prepare
    from tests.unit.test_job_recovery import workspace
    root=tmp_path/'work';workspace(root)
    config=Path(os.environ['CORAGENT_JOB_CONFIG']);text=config.read_text();data=tomllib.loads(text)
    binding=data['execution']['platforms']['local']['bindings']['structure']['python']
    for backend,program in [('path_xtb',fake_xtb(tmp_path/'xtb')),('path_gaussian',fake_gaussian(tmp_path/'g16'))]:
        text=re.sub(r'(?ms)^\[execution\.targets\.local\.bindings\.'+backend+r'\]\n.*?(?=^\[|\Z)','',text)
        text+='\n[execution.platforms.local.bindings.'+backend+']\ncommand = '+json.dumps(str(program))+'\n'
        text+='[execution.platforms.local.bindings.'+backend+'.python]\n'+''.join(k+' = '+json.dumps(v)+'\n' for k,v in binding.items())
    config=tmp_path/'job.toml';config.write_text(text);monkeypatch.setenv('CORAGENT_JOB_CONFIG',str(config))
    if operation=='qst-prepare':spec=qst_input(True)
    elif operation.startswith('scan'):spec=scan_input(backend=operation.split('-')[1])
    elif operation=='gradient-xtb':spec={'schema_version':'chemical-gradient-input/1','material':molecule(1.5),'settings':settings()}
    else:
        spec={'schema_version':'chemical-neb-input/2',**endpoints(),'settings':settings(),'image_count':3,'max_steps':0}
        spec.update(reactant=molecule(center=True),product=molecule(3.,permutation=[1,0],center=True))
    source=root/'input.json';source.write_text(json.dumps(spec))
    prepared=prepare(config,{'platform': 'local', 'scheduler_entry': 'main'},'chemical.'+operation,'2' if operation=='neb-xtb' else '1',{'input':source})
    node=execute('research_create',root,{'goal':'Independent path operation fixture'})['node']
    receipt=execute('job_start',root,{**prepared,'node_id':node['id']})
    try:
        for _ in range(600):
            status=execute('job_status',root,{'job_id':receipt['job_id']})
            if status['state'] in ('succeeded','failed'):break
            time.sleep(.01)
        # This monotonic synthetic path has nonzero climbing force. With no
        # optimizer steps it must remain limited, while retaining collectable evidence.
        assert status['state']==('failed' if operation=='neb-xtb' else 'succeeded')
        assert execute('job_collect',root,{'job_id':receipt['job_id']})['output_validation']['complete']
        result=json.loads((Path(receipt['cwd'])/'results/result.json').read_text())
        if operation=='neb-xtb':assert result['status']=='step_limit' and not result['candidate']['validated_ts']
        if operation=='qst-prepare':assert result['kind']=='QST3'
    finally:execute('job_cancel',root,{'job_id':receipt['job_id']})


@pytest.mark.parametrize('backend', ['xtb', 'gaussian'])
def test_scan_angle_and_dihedral_contracts(backend):
    from scan_engine import measure
    from tests.unit.test_crest_ensembles import water
    m=water()
    axis={'kind':'angle','atoms':['atom_2','atom_1','atom_3'],'values':[104.5],'unit':'degree','tolerance':1.}
    parsed=axes_for([axis],m)
    assert measure(parsed,m['coordinates'],[104.5])[2]
    points=np.array([[1.,0,0],[0,0,0],[0,1,0],[-1,1,.001]])
    axis={'kind':'dihedral','indexes':[0,1,2,3],'tolerance':1.}
    actual,deviation,matched=measure([axis],points,[180.])
    assert matched and deviation[0]<.1


def test_native_timeout_retains_failed_point_and_reaps_descendants(tmp_path):
    native=fake_xtb(tmp_path/'xtb','timeout');s=scan_input();s['axes'][0]['values']=[1.]
    s['settings']['timeout_seconds']=.4
    result=scan(s,tmp_path/'out','xtb',lambda m,s:XtbCalculator(m,s,str(native)))
    assert result['status']=='failed' and result['points'][0]['error']['type']=='TimeoutExpired'
    from tests.support.processes import assert_stopped
    assert_stopped(int((tmp_path/'out/points/0000/child.pid').read_text()))
    assert json.loads((tmp_path/'out/result.json').read_text())==result


def test_gradient_entrypoint_retains_failure_receipt(tmp_path):
    from search_cli import parse_arguments
    native=fake_xtb(tmp_path/'xtb','bad_gradient')
    spec={'schema_version':'chemical-gradient-input/1','material':molecule(1.5),'settings':settings()}
    source=tmp_path/'input.json';source.write_text(json.dumps(spec))
    result=search.run(parse_arguments(['--input',str(source),'--output-dir',str(tmp_path/'out'),'gradient-xtb','--executable',str(native)]))
    assert result['status']=='failed' and result['error']['type']=='ValueError'
    assert (tmp_path/'out/evaluation/gradient').is_file()


def test_core_neb_accepts_independent_calculator_settings(tmp_path):
    s=neb_input();s['settings']={'analytic_fixture':True}
    result=neb(s,tmp_path/'out',Analytic)
    assert result['status']=='converged' and result['model']['method']=='synthetic_double_well'


def test_path_environment_profile_is_opt_in_and_preserves_wrapper_bindings(tmp_path):
    from coragent_packaging.installer import _job_install as jobs
    from tests.unit.test_job_installation import options
    config=tmp_path/'job.toml'
    config.write_text('[execution]\nschema_version = 2\ndefault_platform="local"\n[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\ntransport = "local"\nstorage.work_root = "/fixture/qrun/jobs"\nsubmission = {resources = {cpus = 1, memory_mb = 512}}\n[execution.platforms.local.bindings.xtb]\ncommand="/native/xtb"\n[execution.platforms.local.bindings.path_xtb]\ncommand="/native/xtb"\n')
    value=jobs.plan(options(tmp_path,'--job-config',str(config),'--job-profile','local/main:chemical.path'))
    assert len(value['environments'])==1
    row=value['environments'][0]
    assert row['backends']==['path_xtb']
    assert row['profile']=='chemical.path'


@pytest.mark.parametrize('backend',['xtb','gaussian'])
def test_native_output_cannot_silently_change_charge_or_spin(tmp_path,backend):
    if backend=='xtb':
        native=fake_xtb(tmp_path/'xtb')
        text=native.read_text().replace("print('Hamiltonian GFN2-xTB')", "print('Hamiltonian GFN2-xTB'); print('net charge 1')")
        cls=XtbCalculator
    else:
        native=fake_gaussian(tmp_path/'g16');text=native.read_text().replace('Charge = 0 Multiplicity = 1','Charge = 0 Multiplicity = 3')
        cls=GaussianOptimizer
    native.write_text(text)
    result=scan(scan_input(backend=backend),tmp_path/'out',backend,lambda m,s:cls(m,s,str(native)))
    assert result['status']=='failed' and not result.get('candidate')


def test_path_candidates_do_not_assert_reactant_connectivity():
    from path_contract import candidate_material
    source={'schema_version':'chemical-material-input/1','format':'xyz',
            'text':'2\nfixture\nH 0 0 0\nH .74 0 0\n','charge':0,'multiplicity':1,
            'electronic_state':{'kind':'ground'},'graph':{'smiles':'[H:7][H:9]','source':'user','note':'reactant'},'graph_to_input':[0,1]}
    m=material(build_material(source,'sha256:'+'a'*64)[0])
    candidate=candidate_material(m,[[0,0,0],[2,0,0]],{'operation':'synthetic_path'})
    checked_candidate=checked(candidate)
    assert checked_candidate['ids']==m['ids'] and checked_candidate['mol'] is None
    assert candidate['graph'] is None and candidate['identity'] is None
    assert candidate['derivation']['source_atom_maps']=={'atom_1':7,'atom_2':9}
    assert candidate['derivation']['reference_graph']['smiles']=='[H:7][H:9]'
    assert candidate['fragments']['groups'] is None and m['mol'] is not None


def test_scan_sequential_seeding_propagates_across_points_and_continuation(tmp_path):
    seen_seeds = []

    class TrackingOptimizer:
        def __init__(self, m, s):
            self.m = m

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('tracked')
            seen_seeds.append(xyz.copy())
            out = xyz.copy()
            out[1, 0] = targets[0]
            out[2, 1] = 1.0 + targets[0] * 0.25
            return out, -float((targets[0] - 1.5) ** 2), {'converged': True}

    s = scan_input()
    s['material'] = molecule(n=3)
    first = scan(s, tmp_path / 'first', 'xtb', TrackingOptimizer, max_points=2)
    assert first['seed_policy'] == 'sequential'
    assert first['points'][0]['status'] == 'succeeded'
    assert first['points'][0]['seed_source'] == {'kind': 'original_material'}
    assert first['points'][1]['seed_source'] == {'kind': 'previous_point', 'point_index': 0}
    assert seen_seeds[1][2, 1] == pytest.approx(1.25)

    resumed = scan({**s, 'previous': first}, tmp_path / 'resumed', 'xtb', TrackingOptimizer)
    assert resumed['points'][2]['seed_source'] == {'kind': 'previous_point', 'point_index': 1}
    assert seen_seeds[2][2, 1] == pytest.approx(1.375)
    assert resumed['candidate']['point_index'] == 1
    assert resumed['candidate']['kind'] == 'highest_interior_peak'
    assert resumed['candidate']['is_interior_peak'] is True
    assert resumed['candidate']['is_boundary'] is False
    assert resumed['candidate']['interior_peak_indices'] == [1]
    assert 'warning' not in resumed['candidate']


def test_scan_prefers_interior_peak_over_higher_boundary_wall_and_warns_when_monotonic(tmp_path):
    energies = {1.0: 0.0, 1.5: 0.12, 2.0: 0.02, 2.5: 0.80}

    class BarrierWithWall:
        def __init__(self, m, s):
            self.m = m

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('barrier')
            out = xyz.copy()
            out[1, 0] = targets[0]
            return out, energies[targets[0]], {'converged': True}

    s = scan_input()
    s['axes'][0]['values'] = [1.0, 1.5, 2.0, 2.5]
    result = scan(s, tmp_path / 'barrier', 'xtb', BarrierWithWall)
    assert result['candidate']['point_index'] == 1
    assert result['candidate']['kind'] == 'highest_interior_peak'
    assert result['candidate']['is_interior_peak'] is True
    assert result['candidate']['interior_peak_indices'] == [1]

    mono = scan(scan_input(), tmp_path / 'mono', 'xtb', Optimizer)
    assert mono['candidate']['point_index'] == 2
    assert mono['candidate']['kind'] == 'highest_successful_sampled_point'
    assert mono['candidate']['is_interior_peak'] is False
    assert mono['candidate']['is_boundary'] is True
    assert mono['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'


def test_scan_independent_seed_policy_and_sequential_failure_fallback(tmp_path):
    seen_seeds = []

    class TrackingWithFailure:
        def __init__(self, m, s):
            self.m = m

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('tracked')
            seen_seeds.append(xyz.copy())
            if targets[0] == 1.5:
                raise RuntimeError('synthetic point failure')
            out = xyz.copy()
            out[1, 0] = targets[0]
            out[2, 1] = 1.5
            return out, float(targets[0]), {'converged': True}

    s = scan_input()
    s['material'] = molecule(n=3)
    s['seed_policy'] = 'independent'
    indep = scan(s, tmp_path / 'indep', 'xtb', TrackingWithFailure)
    assert indep['seed_policy'] == 'independent'
    assert all(row['seed_source'] == {'kind': 'original_material'} for row in indep['points'])
    assert seen_seeds[2][2, 1] == pytest.approx(1.0)

    seen_seeds.clear()
    s_seq = scan_input()
    s_seq['material'] = molecule(n=3)
    seq = scan(s_seq, tmp_path / 'seq', 'xtb', TrackingWithFailure)
    assert seq['points'][0]['status'] == 'succeeded'
    assert seq['points'][1]['status'] == 'failed'
    assert seq['points'][2]['seed_source'] == {'kind': 'previous_point', 'point_index': 0}
    assert seen_seeds[2][2, 1] == pytest.approx(1.5)

    with pytest.raises(ValueError, match='seed_policy'):
        scan({**scan_input(), 'seed_policy': 'invalid'}, tmp_path / 'bad', 'xtb', Optimizer)


def test_qst_supports_optional_scf_policy():
    s = qst_input(False)
    s['settings']['scf'] = 'XQC'
    text, _, _ = qst(s)
    assert 'SCF=XQC' in text
    s['settings']['scf'] = 'Loose'
    with pytest.raises(ValueError, match='scf'):
        qst(s)


def test_scan_default_and_explicit_seed_policy_equivalence_and_legacy_continuation(tmp_path):
    s_default = scan_input()
    first = scan(s_default, tmp_path / 'first', 'xtb', Optimizer, max_points=2)
    s_explicit_seq = {**s_default, 'seed_policy': 'sequential'}
    resumed = scan({**s_explicit_seq, 'previous': first}, tmp_path / 'resumed_seq', 'xtb', Optimizer)
    assert resumed['plan_sha256'] == first['plan_sha256']
    assert resumed['status'] == 'completed' and resumed['executed_points'] == 1

    # Simulate a legacy partial result recorded with each_point_uses_original_geometry
    # and a plan_sha256 computed without seed_policy.
    indep_first = scan({**s_default, 'seed_policy': 'independent'}, tmp_path / 'indep_first', 'xtb', Optimizer, max_points=2)
    legacy = copy.deepcopy(indep_first)
    legacy['seed_policy'] = 'each_point_uses_original_geometry'
    legacy_plan = {k: v for k, v in s_default.items() if k not in ('previous', 'retry_failed')}
    legacy_sha = canonical({'backend': 'xtb', 'plan': legacy_plan})
    legacy['plan_sha256'] = legacy_sha
    for row in legacy['points']:
        if row['status'] == 'succeeded':
            row['material']['derivation']['plan_sha256'] = legacy_sha
            row['material']['derivation'].pop('seed_source', None)
            row.pop('seed_source', None)
            row['record_sha256'] = canonical({k: v for k, v in row.items() if k != 'record_sha256'})

    # Omitting seed_policy (resolves to sequential) must reject legacy independent result.
    with pytest.raises(ValueError, match='seed_policy'):
        scan({**s_default, 'previous': legacy}, tmp_path / 'legacy_mismatch', 'xtb', Optimizer)

    # Explicit seed_policy='independent' cleanly continues the legacy result without re-running points 0..1.
    legacy_resumed = scan({**s_default, 'seed_policy': 'independent', 'previous': legacy}, tmp_path / 'legacy_ok', 'xtb', Optimizer)
    assert legacy_resumed['status'] == 'completed'
    assert legacy_resumed['seed_policy'] == 'independent'
    assert legacy_resumed['executed_points'] == 1
    assert legacy_resumed['points'][2]['seed_source'] == {'kind': 'original_material'}

    # Switching from sequential to independent on continuation must also be rejected.
    with pytest.raises(ValueError, match='seed_policy'):
        scan({**s_default, 'seed_policy': 'independent', 'previous': first}, tmp_path / 'switch_fail', 'xtb', Optimizer)


def test_scan_physical_coordinate_adjacency_handles_unordered_descending_2d_and_dihedral(tmp_path):
    # 1. Unordered monotonic [1.0, 2.0, 1.5] with E(x)=x^2: 2.0 Å is a physical boundary, not an interior peak.
    s_unordered_mono = scan_input()
    s_unordered_mono['axes'][0]['values'] = [1.0, 2.0, 1.5]
    unordered_mono = scan(s_unordered_mono, tmp_path / 'unordered_mono', 'xtb', Optimizer)
    assert unordered_mono['candidate']['point_index'] == 1
    assert unordered_mono['candidate']['kind'] == 'highest_successful_sampled_point'
    assert unordered_mono['candidate']['is_interior_peak'] is False
    assert unordered_mono['candidate']['is_boundary'] is True
    assert unordered_mono['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'

    # 2. Descending and unordered barriers both locate 1.5 Å as strict interior peak despite higher wall at 2.5 Å.
    energies = {1.0: 0.0, 1.5: 0.12, 2.0: 0.02, 2.5: 0.80}

    class BarrierOptimizer:
        def __init__(self, m, s):
            self.m = m

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('barrier')
            out = xyz.copy()
            out[1, 0] = targets[0]
            return out, energies[targets[0]], {'converged': True}

    for label, values, expected_idx in (
        ('descending', [2.5, 2.0, 1.5, 1.0], 2),
        ('unordered_barrier', [1.0, 2.5, 1.5, 2.0], 2),
    ):
        s_bar = scan_input()
        s_bar['axes'][0]['values'] = values
        res = scan(s_bar, tmp_path / label, 'xtb', BarrierOptimizer)
        assert res['candidate']['point_index'] == expected_idx
        assert res['candidate']['kind'] == 'highest_interior_peak'
        assert res['candidate']['is_interior_peak'] is True
        assert res['candidate']['is_boundary'] is False

    # 3. 2D grid with unordered axes: physical center (1.5, 1.5) sits at list index 8 (last entry)
    #    yet must be identified as the interior peak over a higher corner wall at (2.0, 2.0).
    class Grid2DBarrier:
        def __init__(self, m, s):
            self.m = m

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('grid2d')
            out = xyz.copy()
            out[1, 0] = targets[0]
            out[2, 1] = targets[1]
            t = (targets[0], targets[1])
            energy = 0.20 if t == (1.5, 1.5) else (0.95 if t == (2.0, 2.0) else 0.05)
            return out, energy, {'converged': True}

    s_2d = scan_input(two=True)
    s_2d['axes'][0]['values'] = [1.0, 2.0, 1.5]
    s_2d['axes'][1]['values'] = [2.0, 1.0, 1.5]
    res_2d = scan(s_2d, tmp_path / 'grid2d', 'xtb', Grid2DBarrier)
    assert res_2d['candidate']['point_index'] == 8
    assert res_2d['candidate']['kind'] == 'highest_interior_peak'
    assert res_2d['candidate']['is_interior_peak'] is True
    assert res_2d['candidate']['is_boundary'] is False

    # 4. Periodic dihedral scans: open arc across ±180° and full 360° circle peak at -180°.
    h2o2_coords = [[1.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 1.0, 0.0], [1.0, 1.0, 0.5]]
    dihedral_mat = build_material(
        {'schema_version': 'chemical-material-input/1', 'format': 'xyz',
         'text': xyz_text([{'element': 'H'}, {'element': 'O'}, {'element': 'O'}, {'element': 'H'}], h2o2_coords),
         'charge': 0, 'multiplicity': 1, 'electronic_state': {'kind': 'ground'}},
        'sha256:' + 'b' * 64,
    )[0]

    class DihedralOptimizer:
        def __init__(self, m, s, energy_map):
            self.m = m
            self.energy_map = energy_map

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('dihedral')
            phi = math.radians(targets[0])
            out = np.array([[1.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 1.0, 0.0], [math.cos(phi), 1.0, -math.sin(phi)]])
            return out, self.energy_map[targets[0]], {'converged': True}

    arc_energies = {150.0: 0.0, 170.0: 0.05, -170.0: 0.15, -150.0: 0.02}
    s_arc = {
        'schema_version': 'chemical-scan-input/1', 'material': dihedral_mat, 'settings': settings('xtb'),
        'axes': [{'kind': 'dihedral', 'atoms': ['atom_1', 'atom_2', 'atom_3', 'atom_4'],
                  'values': [150.0, 170.0, -170.0, -150.0], 'unit': 'degree', 'tolerance': 1.0}],
    }
    res_arc = scan(s_arc, tmp_path / 'dihedral_arc', 'xtb', lambda m, s: DihedralOptimizer(m, s, arc_energies))
    assert res_arc['candidate']['point_index'] == 2
    assert res_arc['candidate']['kind'] == 'highest_interior_peak'
    assert res_arc['candidate']['is_interior_peak'] is True

    full_energies = {-180.0: 0.25, -120.0: 0.05, -60.0: 0.0, 0.0: 0.10, 60.0: 0.0, 120.0: 0.05}
    s_full = {
        'schema_version': 'chemical-scan-input/1', 'material': dihedral_mat, 'settings': settings('xtb'),
        'axes': [{'kind': 'dihedral', 'atoms': ['atom_1', 'atom_2', 'atom_3', 'atom_4'],
                  'values': [-180.0, -120.0, -60.0, 0.0, 60.0, 120.0], 'unit': 'degree', 'tolerance': 1.0,
                  'periodic': True}],
    }
    res_full = scan(s_full, tmp_path / 'dihedral_full', 'xtb', lambda m, s: DihedralOptimizer(m, s, full_energies))
    assert res_full['candidate']['point_index'] == 0
    assert res_full['candidate']['kind'] == 'highest_interior_peak'
    assert res_full['candidate']['is_interior_peak'] is True
    assert res_full['candidate']['is_boundary'] is False

    # Non-uniform open dihedral arcs must NOT auto-close (direct run and continuation).
    for label, values in (
        ('open_80', [-120.0, -60.0, 0.0, 80.0, 120.0]),
        ('open_81', [-120.0, -60.0, 0.0, 81.0, 120.0]),
    ):
        emap = {
            v: 2.0 * math.sin(math.radians(v)) - math.sin(2.0 * math.radians(v)) + 0.2 * math.sin(3.0 * math.radians(v))
            for v in values
        }
        s_open = {
            'schema_version': 'chemical-scan-input/1', 'material': dihedral_mat, 'settings': settings('xtb'),
            'axes': [{'kind': 'dihedral', 'atoms': ['atom_1', 'atom_2', 'atom_3', 'atom_4'],
                      'values': values, 'unit': 'degree', 'tolerance': 1.0}],
        }
        direct = scan(s_open, tmp_path / f'{label}_direct', 'xtb', lambda m, s, em=emap: DihedralOptimizer(m, s, em))
        assert direct['candidate']['point_index'] == 4
        assert direct['candidate']['is_interior_peak'] is False
        assert direct['candidate']['is_boundary'] is True
        assert direct['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'

        part = scan(s_open, tmp_path / f'{label}_part', 'xtb', lambda m, s, em=emap: DihedralOptimizer(m, s, em), max_points=3)
        s_open_explicit = copy.deepcopy(s_open)
        s_open_explicit['axes'][0]['periodic'] = False
        cont = scan({**s_open_explicit, 'previous': part}, tmp_path / f'{label}_cont', 'xtb', lambda m, s, em=emap: DihedralOptimizer(m, s, em))
        assert cont['plan_sha256'] == part['plan_sha256']
        assert cont['candidate']['point_index'] == 4
        assert cont['candidate']['is_interior_peak'] is False
        assert cont['candidate']['is_boundary'] is True
        assert cont['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'

        # Changing periodic from False to True on continuation must be rejected.
        s_periodic_flip = copy.deepcopy(s_open)
        s_periodic_flip['axes'][0]['periodic'] = True
        with pytest.raises(ValueError):
            scan({**s_periodic_flip, 'previous': part}, tmp_path / f'{label}_flip', 'xtb', lambda m, s, em=emap: DihedralOptimizer(m, s, em))

    # Reject periodic=True when an unsampled gap >= 180 degrees exists.
    s_bad_periodic = copy.deepcopy(s_arc)
    s_bad_periodic['axes'][0]['periodic'] = True
    with pytest.raises(ValueError, match='periodic'):
        scan(s_bad_periodic, tmp_path / 'dihedral_bad_periodic', 'xtb', lambda m, s: DihedralOptimizer(m, s, arc_energies))

    # Reject duplicate wrapped periodic dihedrals (-180 and +180).
    s_dup = copy.deepcopy(s_arc)
    s_dup['axes'][0]['values'] = [-180.0, 0.0, 180.0]
    with pytest.raises(ValueError, match='dihedral'):
        scan(s_dup, tmp_path / 'dihedral_dup', 'xtb', lambda m, s: DihedralOptimizer(m, s, {}))


def test_scan_retry_failed_point_zero_reuses_succeeded_later_neighbor(tmp_path):
    calls_first = []
    calls_retry = []

    class FailPointZero:
        def __init__(self, m, s):
            self.m = m

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('first')
            calls_first.append((targets[0], xyz.copy()))
            if targets[0] == 1.0:
                raise RuntimeError('initial guess failed at point 0')
            out = xyz.copy()
            out[1, 0] = targets[0]
            out[2, 1] = 1.0 + targets[0] * 0.4
            return out, float(targets[0]), {'converged': True}

    class SucceedRetry:
        def __init__(self, m, s):
            self.m = m

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('retry')
            calls_retry.append((targets[0], xyz.copy()))
            out = xyz.copy()
            out[1, 0] = targets[0]
            return out, float(targets[0]), {'converged': True}

    s = scan_input()
    s['material'] = molecule(n=3)
    first = scan(s, tmp_path / 'fail0', 'xtb', FailPointZero)
    assert first['points'][0]['status'] == 'failed'
    assert first['points'][1]['status'] == 'succeeded'
    assert first['points'][2]['status'] == 'succeeded'
    point1_coords = checked(first['points'][1]['material'])['coordinates']

    resumed = scan({**s, 'previous': first, 'retry_failed': True}, tmp_path / 'retry0', 'xtb', SucceedRetry)
    assert resumed['status'] == 'completed'
    assert resumed['executed_points'] == 1
    assert len(calls_retry) == 1
    assert calls_retry[0][0] == 1.0
    assert np.allclose(calls_retry[0][1], point1_coords)
    assert resumed['points'][0]['seed_source'] == {'kind': 'previous_point', 'point_index': 1}
    assert resumed['points'][1]['reused_from_sha256'] == canonical(first)
    assert resumed['points'][2]['reused_from_sha256'] == canonical(first)


def test_scan_rejects_actual_coordinate_order_inversion_as_interior_peak(tmp_path):
    actual_by_target = {1.00: 1.00, 1.05: 1.08, 1.10: 1.07}

    class InvertedActualOptimizer:
        def __init__(self, m, s):
            self.m = m

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('inverted')
            dist = actual_by_target[targets[0]]
            out = xyz.copy()
            out[1, 0] = dist
            return out, float(dist * dist), {'converged': True}

    s = scan_input()
    s['axes'][0]['values'] = [1.00, 1.05, 1.10]
    s['axes'][0]['tolerance'] = 0.04

    direct = scan(s, tmp_path / 'direct', 'xtb', InvertedActualOptimizer)
    assert direct['status'] == 'completed'
    assert direct['candidate']['point_index'] == 1
    assert direct['candidate']['kind'] == 'highest_successful_sampled_point'
    assert direct['candidate']['is_interior_peak'] is False
    assert direct['candidate']['is_boundary'] is True
    assert direct['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'

    part = scan(s, tmp_path / 'part', 'xtb', InvertedActualOptimizer, max_points=2)
    cont = scan({**s, 'previous': part}, tmp_path / 'cont', 'xtb', InvertedActualOptimizer)
    assert cont['status'] == 'completed'
    assert cont['candidate']['point_index'] == 1
    assert cont['candidate']['is_interior_peak'] is False
    assert cont['candidate']['is_boundary'] is True
    assert cont['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'


def test_scan_rejects_cross_plan_point_splice_and_allows_chained_legacy_continuation(tmp_path):
    # Plan A: gfn2 + sequential; Plan B: gfn1 + independent on identical material & grid.
    s_a = scan_input()
    s_b = copy.deepcopy(s_a)
    s_b['settings']['method'] = 'gfn1'
    s_b['seed_policy'] = 'independent'

    run_a = scan(s_a, tmp_path / 'run_a', 'xtb', Optimizer, max_points=2)
    run_b = scan(s_b, tmp_path / 'run_b', 'xtb', Optimizer, max_points=2)

    spliced = copy.deepcopy(run_a)
    spliced['points'][1] = copy.deepcopy(run_b['points'][1])

    factory_called = False

    def guarded_factory(m, s):
        nonlocal factory_called
        factory_called = True
        return Optimizer(m, s)

    with pytest.raises(ValueError, match='provenance'):
        scan({**s_a, 'previous': spliced}, tmp_path / 'spliced', 'xtb', guarded_factory)
    assert factory_called is False

    # Genuine legacy result continued TWICE in a row with seed_policy='independent' must succeed.
    s_legacy = scan_input()
    s_legacy['axes'][0]['values'] = [1.0, 1.5, 2.0]
    raw_first = scan({**s_legacy, 'seed_policy': 'independent'}, tmp_path / 'leg0', 'xtb', Optimizer, max_points=1)
    legacy_plan = {k: v for k, v in s_legacy.items() if k not in ('previous', 'retry_failed')}
    legacy_sha = canonical({'backend': 'xtb', 'plan': legacy_plan})
    legacy_run0 = copy.deepcopy(raw_first)
    legacy_run0['seed_policy'] = 'each_point_uses_original_geometry'
    legacy_run0['plan_sha256'] = legacy_sha
    legacy_run0['points'][0]['material']['derivation']['plan_sha256'] = legacy_sha
    legacy_run0['points'][0]['record_sha256'] = canonical({k: v for k, v in legacy_run0['points'][0].items() if k != 'record_sha256'})

    cont1 = scan({**s_legacy, 'seed_policy': 'independent', 'previous': legacy_run0}, tmp_path / 'leg1', 'xtb', Optimizer, max_points=1)
    assert cont1['status'] == 'partial' and cont1['executed_points'] == 1
    assert cont1['legacy_plan_sha256'] == legacy_sha

    cont2 = scan({**s_legacy, 'seed_policy': 'independent', 'previous': cont1}, tmp_path / 'leg2', 'xtb', Optimizer)
    assert cont2['status'] == 'completed' and cont2['executed_points'] == 1
    assert cont2['points'][0]['reused_from_sha256'] == canonical(cont1)
    assert cont2['points'][1]['reused_from_sha256'] == canonical(cont1)


def test_scan_ignores_singleton_auxiliary_axis_for_interior_peak_detection(tmp_path):
    energies = {1.0: 0.0, 1.5: 0.12, 2.0: 0.02, 2.5: 0.80}

    class AuxConstraintOptimizer:
        def __init__(self, m, s):
            self.m = m

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('aux')
            out = xyz.copy()
            out[1, 0] = targets[0]
            out[2, 1] = targets[1]
            return out, energies[targets[0]], {'converged': True}

    s = scan_input(two=True)
    s['axes'][0]['values'] = [1.0, 1.5, 2.0, 2.5]
    s['axes'][1]['values'] = [1.2]
    res = scan(s, tmp_path / 'aux_1d', 'xtb', AuxConstraintOptimizer)
    assert res['candidate']['point_index'] == 1
    assert res['candidate']['kind'] == 'highest_interior_peak'
    assert res['candidate']['is_interior_peak'] is True
    assert res['candidate']['is_boundary'] is False

    # All-singleton 1-point scan must never report a strict interior peak.
    s_single = scan_input(two=True)
    s_single['axes'][0]['values'] = [1.5]
    s_single['axes'][1]['values'] = [1.2]
    res_single = scan(s_single, tmp_path / 'all_single', 'xtb', AuxConstraintOptimizer)
    assert res_single['candidate']['point_index'] == 0
    assert res_single['candidate']['kind'] == 'highest_successful_sampled_point'
    assert res_single['candidate']['is_interior_peak'] is False
    assert res_single['candidate']['is_boundary'] is True
    assert res_single['candidate']['warning'] == 'single_point_scan_has_no_interior_peak'


def test_scan_explicit_dihedral_arc_prevents_internal_cut_across_orders_seeding_and_continuation(tmp_path):
    h2o2_coords = [[1.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 1.0, 0.0], [1.0, 1.0, 0.5]]
    dihedral_mat = build_material(
        {'schema_version': 'chemical-material-input/1', 'format': 'xyz',
         'text': xyz_text([{'element': 'H'}, {'element': 'O'}, {'element': 'O'}, {'element': 'H'}], h2o2_coords),
         'charge': 0, 'multiplicity': 1, 'electronic_state': {'kind': 'ground'}},
        'sha256:' + 'c' * 64,
    )[0]

    def energy_fn(deg):
        rad = math.radians(deg)
        return 2.0 * math.sin(rad) - math.sin(2.0 * rad) + 0.2 * math.sin(3.0 * rad)

    class DihedralOptimizer:
        def __init__(self, m, s):
            self.m = m

        def optimize(self, xyz, axes, targets, directory):
            directory.mkdir(parents=True)
            (directory / 'evidence.txt').write_text('dihedral')
            phi = math.radians(targets[0])
            out = np.array([[1.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 1.0, 0.0], [math.cos(phi), 1.0, -math.sin(phi)]])
            return out, energy_fn(targets[0]), {'converged': True}

    cases = (
        ('arc_80', [-120.0, -60.0, -40.0, 80.0, 120.0], 4),
        ('arc_81', [-120.0, -60.0, -40.0, 81.0, 120.0], 4),
        ('arc_81_rev', [120.0, 81.0, -40.0, -60.0, -120.0], 0),
        ('arc_81_scrambled', [81.0, -120.0, 120.0, -40.0, -60.0], 2),
    )
    for label, values, idx_120 in cases:
        spec = {
            'schema_version': 'chemical-scan-input/1', 'material': dihedral_mat, 'settings': settings('xtb'),
            'axes': [{'kind': 'dihedral', 'atoms': ['atom_1', 'atom_2', 'atom_3', 'atom_4'],
                      'values': values, 'unit': 'degree', 'tolerance': 1.0,
                      'periodic': False, 'arc': [-120.0, 120.0]}],
        }
        res = scan(spec, tmp_path / label, 'xtb', DihedralOptimizer)
        assert res['axes'][0]['dihedral_arc']['mode'] == 'explicit_arc'
        assert res['axes'][0]['dihedral_arc']['ambiguous'] is False
        assert res['candidate']['point_index'] == idx_120
        assert res['candidate']['is_interior_peak'] is False
        assert res['candidate']['is_boundary'] is True
        assert res['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'
        assert 'review_warnings' not in res['candidate']
        if label == 'arc_81_scrambled':
            # Index 2 is 120°; index 0 is 81° (direct open-arc neighbor) and index 1 is -120° (opposite endpoint).
            # Seeding for 120° must pick 81° (index 0), never -120° across the unsampled cut.
            assert res['points'][2]['seed_source'] == {'kind': 'previous_point', 'point_index': 0}

    # Continuation with identical arc succeeds; changing or dropping arc is rejected.
    spec_81 = {
        'schema_version': 'chemical-scan-input/1', 'material': dihedral_mat, 'settings': settings('xtb'),
        'axes': [{'kind': 'dihedral', 'atoms': ['atom_1', 'atom_2', 'atom_3', 'atom_4'],
                  'values': [-120.0, -60.0, -40.0, 81.0, 120.0], 'unit': 'degree', 'tolerance': 1.0,
                  'arc': [-120.0, 120.0]}],
    }
    part = scan(spec_81, tmp_path / 'arc_part', 'xtb', DihedralOptimizer, max_points=3)
    cont = scan({**spec_81, 'previous': part}, tmp_path / 'arc_cont', 'xtb', DihedralOptimizer)
    assert cont['candidate']['point_index'] == 4
    assert cont['candidate']['is_interior_peak'] is False
    assert cont['candidate']['is_boundary'] is True
    assert cont['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'

    changed_arc = copy.deepcopy(spec_81)
    changed_arc['axes'][0]['arc'] = [-130.0, 130.0]
    with pytest.raises(ValueError):
        scan({**changed_arc, 'previous': part}, tmp_path / 'arc_changed', 'xtb', DihedralOptimizer)

    dropped_arc = copy.deepcopy(spec_81)
    dropped_arc['axes'][0].pop('arc')
    with pytest.raises(ValueError):
        scan({**dropped_arc, 'previous': part}, tmp_path / 'arc_dropped', 'xtb', DihedralOptimizer)

    # Without explicit arc, ambiguous inferred cut is recorded and surfaced in review_warnings.
    inferred = scan(dropped_arc, tmp_path / 'arc_inferred', 'xtb', DihedralOptimizer)
    assert inferred['axes'][0]['dihedral_arc']['mode'] == 'inferred_arc'
    assert inferred['axes'][0]['dihedral_arc']['ambiguous'] is True
    assert inferred['axes'][0]['dihedral_arc']['cut_between'] == [-40.0, 81.0]
    assert 'inferred_dihedral_arc_cut_ambiguous_declare_arc_explicitly' in inferred['candidate']['review_warnings']

    # Invalid arc declarations are rejected.
    bad_both = copy.deepcopy(spec_81)
    bad_both['axes'][0]['periodic'] = True
    with pytest.raises(ValueError, match='arc'):
        scan(bad_both, tmp_path / 'bad_both', 'xtb', DihedralOptimizer)

    bad_outside = copy.deepcopy(spec_81)
    bad_outside['axes'][0]['arc'] = [-100.0, 100.0]
    with pytest.raises(ValueError, match='outside declared arc'):
        scan(bad_outside, tmp_path / 'bad_outside', 'xtb', DihedralOptimizer)


def test_scan_open_arc_dihedral_reports_actual_boundary_including_across_180(tmp_path):
    h2o2_coords = [[1.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 1.0, 0.0], [1.0, 1.0, 0.5]]
    dihedral_mat = build_material(
        {'schema_version': 'chemical-material-input/1', 'format': 'xyz',
         'text': xyz_text([{'element': 'H'}, {'element': 'O'}, {'element': 'O'}, {'element': 'H'}], h2o2_coords),
         'charge': 0, 'multiplicity': 1, 'electronic_state': {'kind': 'ground'}},
        'sha256:' + 'd' * 64,
    )[0]

    def make_optimizer(actual_map, energy_fn):
        class InvertedDihedralOptimizer:
            def __init__(self, m, s):
                self.m = m

            def optimize(self, xyz, axes, targets, directory):
                directory.mkdir(parents=True)
                (directory / 'evidence.txt').write_text('dihedral_inv')
                actual_deg = actual_map[targets[0]]
                phi = math.radians(actual_deg)
                out = np.array([[1.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 1.0, 0.0], [math.cos(phi), 1.0, -math.sin(phi)]])
                return out, energy_fn(actual_deg), {'converged': True}
        return InvertedDihedralOptimizer

    # 1. Ordinary open arc [0, 5, 10]° with actual [0, 8, 7]°, tolerance 4°.
    e_mono = lambda deg: 2.0 * math.sin(math.radians(deg)) - math.sin(2.0 * math.radians(deg)) + 0.2 * math.sin(3.0 * math.radians(deg))
    spec_small = {
        'schema_version': 'chemical-scan-input/1', 'material': dihedral_mat, 'settings': settings('xtb'),
        'axes': [{'kind': 'dihedral', 'atoms': ['atom_1', 'atom_2', 'atom_3', 'atom_4'],
                  'values': [0.0, 5.0, 10.0], 'unit': 'degree', 'tolerance': 4.0}],
    }
    opt_small = make_optimizer({0.0: 0.0, 5.0: 8.0, 10.0: 7.0}, e_mono)
    res_small = scan(spec_small, tmp_path / 'open_actual_small', 'xtb', opt_small)
    assert res_small['candidate']['point_index'] == 1
    assert res_small['candidate']['is_interior_peak'] is False
    assert res_small['candidate']['is_boundary'] is True
    assert res_small['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'

    # 2. Open arc crossing ±180°: target [175, -180, -175]°, actual [175, -177, -178]°, tolerance 4°.
    e_cross = lambda deg: ((deg - 170.0) % 360.0) * 0.01
    spec_cross = {
        'schema_version': 'chemical-scan-input/1', 'material': dihedral_mat, 'settings': settings('xtb'),
        'axes': [{'kind': 'dihedral', 'atoms': ['atom_1', 'atom_2', 'atom_3', 'atom_4'],
                  'values': [175.0, -180.0, -175.0], 'unit': 'degree', 'tolerance': 4.0,
                  'arc': [170.0, -170.0]}],
    }
    opt_cross = make_optimizer({175.0: 175.0, -180.0: -177.0, -175.0: -178.0}, e_cross)
    res_cross = scan(spec_cross, tmp_path / 'open_actual_cross', 'xtb', opt_cross)
    assert res_cross['candidate']['point_index'] == 1
    assert res_cross['candidate']['is_interior_peak'] is False
    assert res_cross['candidate']['is_boundary'] is True
    assert res_cross['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'

    part_cross = scan(spec_cross, tmp_path / 'open_actual_cross_part', 'xtb', opt_cross, max_points=2)
    cont_cross = scan({**spec_cross, 'previous': part_cross}, tmp_path / 'open_actual_cross_cont', 'xtb', opt_cross)
    assert cont_cross['candidate']['point_index'] == 1
    assert cont_cross['candidate']['is_interior_peak'] is False
    assert cont_cross['candidate']['is_boundary'] is True
    assert cont_cross['candidate']['warning'] == 'highest_point_is_on_scan_boundary_not_interior_peak'


@pytest.mark.parametrize('operation', ['scan', 'neb'])
@pytest.mark.parametrize('field', ['arrangement', 'fragments', 'fragments.groups'])
def test_missing_candidate_metadata_fails_before_native_work(tmp_path, operation, field):
    spec = scan_input() if operation == 'scan' else neb_input()
    template = spec['material' if operation == 'scan' else 'reactant']
    if field == 'fragments.groups':
        template['fragments']['groups'] = [['unknown']]
    else:
        del template[field]

    def unexpected(*args):
        pytest.fail('calculator constructed before template preflight')

    with pytest.raises(ValueError, match=field):
        if operation == 'scan':
            scan(spec, tmp_path / 'path', 'xtb', unexpected)
        else:
            neb(spec, tmp_path / 'path', unexpected)
    assert not (tmp_path / 'path').exists()


def test_scan_unexpected_candidate_failure_preserves_points_and_retry_state(tmp_path, monkeypatch):
    import scan_engine
    original = scan_engine.candidate_material

    def fail_second(template, xyz, provenance):
        if provenance['point_index'] == 1:
            raise KeyError('synthetic writer failure')
        return original(template, xyz, provenance)

    with monkeypatch.context() as patch:
        patch.setattr(scan_engine, 'candidate_material', fail_second)
        with pytest.raises(KeyError, match='synthetic writer failure'):
            scan(scan_input(), tmp_path / 'scan', 'xtb', Optimizer)
    result = json.loads((tmp_path / 'scan/result.json').read_text())
    assert result['status'] == 'failed' and result['executed_points'] == 2
    assert [r['status'] for r in result['points']] == ['succeeded', 'failed', 'pending']
    failed = result['points'][1]
    assert failed['error']['type'] == 'KeyError'
    assert failed['primary_sha256'] and failed['energy_hartree'] == 2.25
    resumed = scan({**scan_input(), 'previous': result, 'retry_failed': True},
                   tmp_path / 'resume', 'xtb', Optimizer)
    assert resumed['status'] == 'completed' and resumed['executed_points'] == 2


def test_neb_candidate_failure_preserves_evaluated_path_and_original_error(tmp_path, monkeypatch):
    import ase_neb

    def broken(*args):
        raise KeyError('synthetic writer failure')

    monkeypatch.setattr(ase_neb, 'candidate_material', broken)
    spec = {**neb_input(), 'max_evaluations': 3}
    with pytest.raises(KeyError, match='synthetic writer failure'):
        neb(spec, tmp_path / 'path', Analytic)
    result = json.loads((tmp_path / 'path/result.json').read_text())
    assert result['status'] == 'failed' and result['candidate'] is None
    assert result['candidate_error']['type'] == 'KeyError'
    assert 'budget exhausted' in result['error']['reason']
    assert result['images'] == spec['images'] and len(result['energies_hartree']) == 3
    assert result['evaluation_count'] == 3


def test_neb_unexpected_calculator_exception_marks_path_and_ledger_failed(tmp_path):
    class Broken(Analytic):
        def evaluate(self, xyz, directory):
            raise KeyError('synthetic calculator failure')

    with pytest.raises(KeyError, match='synthetic calculator failure'):
        neb(neb_input(), tmp_path / 'path', Broken)
    result = json.loads((tmp_path / 'path/result.json').read_text())
    ledger = json.loads((tmp_path / 'path/evaluations.json').read_text())
    assert result['status'] == ledger['evaluations'][0]['status'] == 'failed'
    assert result['error']['type'] == 'KeyError' and result['evaluation_count'] == 1


def test_scan_interruption_is_distinct_from_budget_exhaustion(tmp_path):
    class Interrupted(Optimizer):
        def optimize(self, *args):
            raise InterruptedError('test interruption')

    result = scan(scan_input(), tmp_path / 'path', 'xtb', Interrupted, max_points=1)
    assert result['status'] == 'partial' and result['stop_reason'] == 'interrupted'
    assert result['points'][0]['status'] == 'failed'
