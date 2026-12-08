"""Pure argument contract shared by request preparation and execution."""
import argparse
import math
import re


def parse_arguments(argv=None):
    p = argparse.ArgumentParser(
        description="GFN2-xTB opt/SP/Hessian/refinement/TS-opt-verify/conformer-screen",
        allow_abbrev=False,
    )
    p.add_argument('--xyz', required=True)
    p.add_argument(
        '--task',
        choices=['opt', 'sp', 'opt-sp', 'hess', 'ohess', 'ohess-refine', 'ts-verify', 'ts-opt-verify', 'conformer-screen'],
        required=True,
    )
    p.add_argument('--executable', required=True, help='configured xTB executable, resolved after activation')
    p.add_argument('--output-dir', required=True)
    p.add_argument('--charge', type=int, default=0)
    p.add_argument('--multiplicity', type=int, default=1, help='spin multiplicity 2S+1')
    p.add_argument('--opt-level', default='tight', choices=['normal', 'tight', 'verytight'])
    p.add_argument('--solvent', default=None, help='optional ALPB implicit solvent name (e.g. water)')
    p.add_argument('--max-refine', type=int, default=2, help='max imaginary-mode refinement cycles (0-5)')
    p.add_argument('--disp-step', type=float, default=0.15, help='max atomic displacement in Angstrom along imaginary mode (0.02-0.5)')
    p.add_argument('--max-ts-steps', type=int, default=30, help='max P-RFO saddle-point steps for ts-opt-verify (1-100)')
    p.add_argument('--hess-recalc', type=int, default=5, help='exact Hessian recalculation interval for ts-opt-verify (1-20)')
    p.add_argument('--grad-tol', type=float, default=5e-4, help='max Cartesian gradient component tolerance in Eh/bohr for ts-opt-verify')
    p.add_argument('--max-step-bohr', type=float, default=0.15, help='P-RFO trust radius in Bohr for ts-opt-verify (0.02-0.5)')
    p.add_argument('--rmsd-threshold', type=float, default=0.25, help='conformer deduplication RMSD threshold in Angstrom for conformer-screen')
    p.add_argument('--max-conformers', type=int, default=16, help='max unique conformers to evaluate in conformer-screen (1-64)')
    p.add_argument('--temperature', type=float, default=298.15, help='temperature in K for Boltzmann ensemble weighting')
    a = p.parse_args(argv)
    if a.multiplicity < 1: p.error("multiplicity must be positive")
    if a.solvent is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9,._-]*', a.solvent):
        p.error("solvent must be a simple alphanumeric ALPB name without leading '-'")
    if a.max_refine < 0 or a.max_refine > 5: p.error("max-refine must be between 0 and 5")
    if not math.isfinite(a.disp_step) or a.disp_step < 0.02 or a.disp_step > 0.5: p.error("disp-step must be between 0.02 and 0.5")
    if a.max_ts_steps < 1 or a.max_ts_steps > 100: p.error("max-ts-steps must be between 1 and 100")
    if a.hess_recalc < 1 or a.hess_recalc > 20: p.error("hess-recalc must be between 1 and 20")
    if not math.isfinite(a.grad_tol) or a.grad_tol <= 0 or a.grad_tol > 0.1: p.error("grad-tol must be in (0, 0.1]")
    if not math.isfinite(a.max_step_bohr) or a.max_step_bohr < 0.02 or a.max_step_bohr > 0.5: p.error("max-step-bohr must be between 0.02 and 0.5")
    if not math.isfinite(a.rmsd_threshold) or a.rmsd_threshold < 0: p.error("rmsd-threshold must be non-negative")
    if a.max_conformers < 1 or a.max_conformers > 64: p.error("max-conformers must be between 1 and 64")
    if not math.isfinite(a.temperature) or a.temperature <= 0: p.error("temperature must be a positive finite number")
    return a
