"""Pure argument contract shared by request preparation and execution."""
import argparse

def parse_arguments(argv=None):
    p = argparse.ArgumentParser(description="GFN2-xTB opt/SP/Hessian/refinement/TS-verify", allow_abbrev=False)
    p.add_argument('--xyz', required=True)
    p.add_argument('--task', choices=['opt', 'sp', 'opt-sp', 'hess', 'ohess', 'ohess-refine', 'ts-verify'], required=True)
    p.add_argument('--executable', required=True, help='configured xTB executable, resolved after activation')
    p.add_argument('--output-dir', required=True)
    p.add_argument('--charge', type=int, default=0)
    p.add_argument('--multiplicity', type=int, default=1, help='spin multiplicity 2S+1')
    p.add_argument('--opt-level', default='tight', choices=['normal', 'tight', 'verytight'])
    p.add_argument('--solvent', default=None, help='optional ALPB implicit solvent name (e.g. water)')
    p.add_argument('--max-refine', type=int, default=2, help='max imaginary-mode refinement cycles for ohess-refine (0-5)')
    p.add_argument('--disp-step', type=float, default=0.15, help='max atomic displacement in Angstrom along imaginary mode (0.02-0.5)')
    a = p.parse_args(argv)
    if a.multiplicity < 1: p.error("multiplicity must be positive")
    if a.max_refine < 0 or a.max_refine > 5: p.error("max-refine must be between 0 and 5")
    if a.disp_step < 0.02 or a.disp_step > 0.5: p.error("disp-step must be between 0.02 and 0.5")
    return a
