"""Gaussian backend failures retain actionable stage and Link diagnostics."""

from tests.unit.chemical_paths import configure

configure()

from gaussian_io import classify_gaussian_failure, failure_diagnostics


def test_redcar_failure_is_classified_as_gaussian_backend_error():
    failure = classify_gaussian_failure(
        "RedCar/ORedCr failed for GTrans.\n"
        "Error termination via Lnk1e in /opt/g16/l101.exe\n"
        "Error: segmentation violation\n",
        1,
    )

    assert failure == {
        "code": "gaussian_link101_coordinate_transform",
        "stage": "backend_execution",
        "retryable": False,
        "detail": "Gaussian Link 101 failed during redundant-coordinate transformation (RedCar/ORedCr) and reported a segmentation violation",
    }


def test_other_link_failure_keeps_link_number():
    failure = classify_gaussian_failure("Error termination via Lnk9999e\n", 1)

    assert failure["code"] == "gaussian_link9999_error"
    assert failure["stage"] == "backend_execution"


def test_real_g16_lnk1e_extracts_actual_failing_executable_link():
    failure = classify_gaussian_failure(
        "Error termination via Lnk1e in /opt/gaussian/g16/l202.exe at Fri Dec 25 04:00:00 2026.\n",
        1,
    )

    assert failure["code"] == "gaussian_link202_error"
    assert failure["detail"] == "Gaussian terminated in Link 202"
    assert failure["stage"] == "backend_execution"


def test_irc_corrector_and_checkpoint_and_qperr_failures_are_classified():
    irc_fail = classify_gaussian_failure(
        "Recorrection delta-x convergence threshold: 0.010000\n"
        "Delta-x Convergence NOT Met\n"
        "Maximum number of corrector steps exceded.\n"
        "Error termination via Lnk1e in /opt/g16/l123.exe\n",
        1,
    )
    assert irc_fail["code"] == "gaussian_link123_irc_corrector_limit"

    chk_fail = classify_gaussian_failure(
        'Old file "inputs/artifacts/art_52/payload.chk" could not be opened.\n'
        "Error termination via Lnk1e in /opt/g16/l1.exe\n",
        1,
    )
    assert chk_fail["code"] == "gaussian_checkpoint_or_fileio_error"

    qperr = classify_gaussian_failure(
        "QPErr --- A syntax error was detected in the input line.\n"
        "Error termination via Lnk1e in /opt/g16/l1.exe\n",
        1,
    )
    assert qperr["code"] == "gaussian_route_syntax_error"

    hess_missing = classify_gaussian_failure(
        "You must use ReadCartesianFC, FCCards, or CalcFC with IRC.\n"
        "Error termination via Lnk1e in /opt/g16/l123.exe\n",
        1,
    )
    assert hess_missing["code"] == "gaussian_irc_hessian_missing"


def test_generic_nonzero_exit_is_not_called_an_environment_failure():
    failure = classify_gaussian_failure("Gaussian output ended unexpectedly\n", 1)

    assert failure["code"] == "gaussian_backend_exit"
    assert failure["stage"] == "backend_execution"


def test_failure_classification_uses_the_final_link1_section():
    output = (
        "RedCar/ORedCr failed for GTrans.\n"
        "Error termination via Lnk1e in /opt/g16/l101.exe\n"
        "--Link1--\n"
        "SCF Done: E(RB3LYP) = -100.0 A.U.\n"
        "Normal termination of Gaussian\n"
    )

    assert classify_gaussian_failure(output, 0) is None


def test_curvature_mismatch_precedes_secondary_link_signal():
    failure = classify_gaussian_failure(
        "Wrong number of Negative eigenvalues: Desired=  1 Actual=  0\n"
        "Error termination via Lnk1e in /opt/g16/l9999.exe\nError: segmentation violation\n", 1)
    assert failure["code"] == "gaussian_wrong_negative_eigenvalues"
    assert failure["retryable"] is False
    assert "found 0" in failure["detail"]


def test_curvature_mismatch_is_primary_regardless_of_diagnostic_order():
    curvature = "Wrong number of Negative eigenvalues: Desired= 1 Actual= 0"
    for other in ["FileIO operation on non-existent file", "FormBX had a problem",
                  "galloc: could not allocate memory", "RedCar/ORedCr failed for GTrans"]:
        for lines in ([other, curvature], [curvature, other]):
            failure = classify_gaussian_failure("\n".join(lines), 1)
            parsed = failure_diagnostics(lines, start_line=10)
            assert failure["code"] == "gaussian_wrong_negative_eigenvalues"
            assert parsed["primary_failure"]["kind"] == "wrong_negative_eigenvalues"
            assert parsed["primary_failure"]["line"] == 10 + lines.index(curvature)
            assert [row["text"] for row in parsed["diagnostics"]] == lines
