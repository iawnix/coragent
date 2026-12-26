"""Gaussian backend failures retain actionable stage and Link diagnostics."""

from tests.unit.chemical_paths import configure

configure()

from gaussian_io import classify_gaussian_failure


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


def test_generic_nonzero_exit_is_not_called_an_environment_failure():
    failure = classify_gaussian_failure("Gaussian output ended unexpectedly\n", 1)

    assert failure["code"] == "gaussian_backend_exit"
    assert failure["stage"] == "backend_execution"
