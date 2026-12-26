"""IRC execution diagnostics survive parser failures."""

from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

from tests.unit.chemical_paths import configure

configure()

import run as gaussian_run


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
