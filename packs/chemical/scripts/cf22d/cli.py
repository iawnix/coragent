"""Pure argument contract shared by request preparation and execution."""
import math
import argparse


def build_parser(*, allow_any_xc: bool = False) -> argparse.ArgumentParser:
    description = "Run one CoRAgent PySCF workflow" if allow_any_xc else "Run one CoRAgent PySCF/CF22D workflow"
    parser = argparse.ArgumentParser(description=description, allow_abbrev=False)
    parser.add_argument("--xyz", required=True)
    parser.add_argument(
        "--task",
        choices=("sp", "opt", "ts", "freq", "thermo", "opt_freq", "ts_freq", "opt-sp", "opt_freq_refine", "ts_verify"),
        required=True,
    )
    parser.add_argument("--output-dir", default=".")
    parser.add_argument("--basis", default="def2-tzvp")
    parser.add_argument("--charge", type=int, default=0)
    parser.add_argument("--multiplicity", type=int, default=1, help="spin multiplicity 2S+1")
    parser.add_argument("--unit", choices=("angstrom",), default="angstrom")
    parser.add_argument("--verbose", type=int, default=4)
    if allow_any_xc:
        parser.add_argument("--xc", required=True, help="PySCF/Libxc exchange-correlation functional (e.g. b3lyp, pbe0, m06-2x, CF22D)")
    else:
        parser.add_argument("--xc", default="CF22D")
    parser.add_argument("--density-fit", action="store_true", default=False, help="enable density fitting (DF) for SCF and gradients/Hessians")
    parser.add_argument("--disp", default=None, help="optional PySCF dispersion tag (e.g. d3bj, d3zero, d4)")
    parser.add_argument("--grid-level", type=int, default=6)
    parser.add_argument("--conv-tol", type=float, default=1.0e-10)
    parser.add_argument("--max-cycle", type=int, default=400)
    parser.add_argument("--max-steps", type=int, default=100)
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--memory-mb", type=int, default=4000)
    parser.add_argument("--imaginary-threshold-cm", type=float, default=-20.0)
    parser.add_argument("--temperature", type=float, default=298.15)
    parser.add_argument("--pressure", type=float, default=101325.0)
    parser.add_argument("--max-refine", type=int, default=2, help="max imaginary-mode refinement cycles for opt_freq_refine")
    parser.add_argument("--disp-step", type=float, default=0.15, help="max atomic displacement in Angstrom along imaginary mode")
    hessian_group = parser.add_mutually_exclusive_group()
    hessian_group.add_argument("--use-initial-hessian", dest="use_initial_hessian", action="store_true")
    hessian_group.add_argument("--no-use-initial-hessian", dest="use_initial_hessian", action="store_false")
    parser.set_defaults(use_initial_hessian=None)
    return parser


def parse_arguments(argv=None, *, allow_any_xc: bool = False):
    parser = build_parser(allow_any_xc=allow_any_xc)
    args = parser.parse_args(argv)
    if not allow_any_xc and args.xc.upper() != "CF22D":
        parser.error("CF22D Skill only permits xc=CF22D")
    if allow_any_xc and (not args.xc.strip() or args.xc.strip().startswith("-")):
        parser.error("invalid PySCF --xc functional")
    if args.multiplicity < 1 or args.threads < 1 or args.memory_mb < 1:
        parser.error("invalid multiplicity/resources")
    if args.max_refine < 0:
        parser.error("max-refine must be non-negative")
    if not math.isfinite(args.disp_step) or args.disp_step <= 0:
        parser.error("disp-step must be positive and finite")
    return args
