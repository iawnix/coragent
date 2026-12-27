"""IRC execution diagnostics survive parser failures."""

from argparse import Namespace
import importlib.util
from pathlib import Path
from types import SimpleNamespace

from tests.unit.chemical_paths import configure

configure()

_RUN_PATH = Path(__file__).resolve().parents[2] / "packs/chemical/scripts/gaussian/run.py"
_SPEC = importlib.util.spec_from_file_location("gaussian_run_irc_diag", _RUN_PATH)
assert _SPEC and _SPEC.loader
gaussian_run = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gaussian_run)


def test_irc_parse_failure_retains_gaussian_execution_diagnostics(tmp_path, monkeypatch):
    geometry = tmp_path / "ts.xyz"
    geometry.write_text("2\nH2\nH 0 0 0\nH 0 0 0.7\n")

    def fake_run(command, cwd, stdin, stdout, stderr):
        stdout.write(
            b"RedCar/ORedCr failed for GTrans.\n"
            b"Error termination via Lnk1e in /opt/g16/l101.exe\n"
            b"Error: segmentation violation\n"
        )
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(gaussian_run.subprocess, "run", fake_run)
    args = Namespace(
        charge=0,
        multiplicity=1,
        threads=1,
        memory_mb=128,
        method="HF",
        basis="STO-3G",
        solvent=None,
        irc_maxpoints=10,
        endpoint_policy="path_complete",
        irc_algorithm="lqa",
    )

    endpoint, info = gaussian_run._try_irc_endpoint(
        tmp_path / "irc",
        geometry,
        "irc-forward",
        args,
        "gaussian",
        ["H", "H"],
    )

    assert endpoint is None
    assert info["execution_diagnostics"]["code"] == "gaussian_link101_coordinate_transform"


def test_irc_endpoint_checks_electronic_energy_descent_and_maxpoints(tmp_path, monkeypatch):
    geometry = tmp_path / "ts.xyz"
    geometry.write_text("2\nH2\nH 0 0 0\nH 0 0 0.7\n")

    uphill_log = (
        b" #p HF/STO-3G IRC=(Forward,LQA,CalcFC,MaxPoints=2) NoSymm SCF=Tight Int=UltraFine\n"
        b" ----------------\n"
        b" Beginning calculation of the FORWARD path.\n"
        b" SCF Done:  E(RHF) =  -1.100000 A.U. after 5 cycles\n"
        b" Point Number:   1          Path Number:   1\n"
        b" CURRENT STRUCTURE\n"
        b" 1 1 0.0 0.0 0.0\n"
        b" 2 1 0.0 0.0 0.75\n"
        b" NET REACTION COORDINATE UP TO THIS POINT = 0.10\n"
        b" SCF Done:  E(RHF) =  -1.050000 A.U. after 5 cycles\n"
        b" Point Number:   2          Path Number:   1\n"
        b" CURRENT STRUCTURE\n"
        b" 1 1 0.0 0.0 0.0\n"
        b" 2 1 0.0 0.0 0.80\n"
        b" NET REACTION COORDINATE UP TO THIS POINT = 0.20\n"
        b" Calculation of FORWARD path complete.\n"
        b" Normal termination of Gaussian\n"
    )

    def fake_uphill(command, cwd, stdin, stdout, stderr):
        stdout.write(uphill_log)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(gaussian_run.subprocess, "run", fake_uphill)
    args = Namespace(
        charge=0, multiplicity=1, threads=1, memory_mb=128,
        method="HF", basis="STO-3G", solvent=None,
        irc_maxpoints=2, endpoint_policy="endpoint_relaxation", irc_algorithm="lqa",
    )
    endpoint, info = gaussian_run._try_irc_endpoint(
        tmp_path / "irc_uphill", geometry, "irc-forward", args, "gaussian", ["H", "H"]
    )
    assert endpoint is None
    assert info["energy_descended"] is False

    # Descending path that hits MaxPoints=2: accepted under endpoint_relaxation, rejected under strict/path_complete.
    downhill_log = uphill_log.replace(b"-1.050000", b"-1.150000")

    def fake_downhill(command, cwd, stdin, stdout, stderr):
        stdout.write(downhill_log)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(gaussian_run.subprocess, "run", fake_downhill)
    ep_relax, info_relax = gaussian_run._try_irc_endpoint(
        tmp_path / "irc_relax", geometry, "irc-forward", args, "gaussian", ["H", "H"]
    )
    assert ep_relax is not None
    assert info_relax["energy_descended"] is True
    assert info_relax["max_points_reached"] is True

    args_strict = Namespace(**{**vars(args), "endpoint_policy": "path_complete"})
    ep_strict, info_strict = gaussian_run._try_irc_endpoint(
        tmp_path / "irc_strict", geometry, "irc-forward", args_strict, "gaussian", ["H", "H"]
    )
    assert ep_strict is None
    assert info_strict["max_points_reached"] is True
