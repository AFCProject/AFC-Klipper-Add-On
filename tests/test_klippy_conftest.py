"""
Unit tests for tests/klippy/conftest.py

Covers:
  - check_should_fail()
  - KlippyTestItem's SHOULD_FAIL handling, end to end through pytest's
    collection/run machinery against a fake klippy.py (no real Klipper needed)
"""

from __future__ import annotations

import pathlib

from tests.klippy.conftest import check_should_fail

CONFTEST_PATH = pathlib.Path(__file__).parent / "klippy" / "conftest.py"
LAUNCHER_PATH = pathlib.Path(__file__).parent / "klippy" / "klippy_launcher.py"

# Stands in for klippy.py: reads FAKE_EXIT_CODE=/FAKE_LOG_TEXT= directives out of
# the generated gcode file (the "gcode" lines of the .test file under test),
# writes the requested text to its log file and stdout, then exits with the
# requested code. Lets SHOULD_FAIL's exit-code/log-text handling be exercised
# without a real Klipper checkout.
FAKE_KLIPPY_PY = '''
import argparse
import pathlib
import sys

parser = argparse.ArgumentParser()
parser.add_argument("config")
parser.add_argument("-i", dest="infile")
parser.add_argument("-o", dest="outfile")
parser.add_argument("-l", dest="logfile")
parser.add_argument("-v", action="store_true")
parser.add_argument("-d", dest="dict", action="append")
args = parser.parse_args()

exit_code = 0
log_text = ""
for line in pathlib.Path(args.infile).read_text().splitlines():
    if line.startswith("FAKE_EXIT_CODE="):
        exit_code = int(line[len("FAKE_EXIT_CODE="):])
    elif line.startswith("FAKE_LOG_TEXT="):
        log_text = line[len("FAKE_LOG_TEXT="):]

if args.logfile:
    pathlib.Path(args.logfile).write_text(log_text)
print(log_text)
sys.exit(exit_code)
'''


def _setup_fake_klipper_project(pytester, monkeypatch, test_file_body: str):
    """
    Build an isolated pytest project that collects `test_file_body` as a
    tests/klippy/*.test file, running against a fake klippy.py instead of a
    real Klipper checkout.

    :param pytester: pytest's `pytester` fixture
    :param monkeypatch: pytest's `monkeypatch` fixture
    :param test_file_body: contents of the .test file to collect
    """
    pytester.path.joinpath("conftest.py").write_text(CONFTEST_PATH.read_text())
    pytester.path.joinpath("klippy_launcher.py").write_text(LAUNCHER_PATH.read_text())
    fake_klippy_dir = pytester.path / "klipper" / "klippy"
    fake_klippy_dir.mkdir(parents=True)
    fake_klippy_dir.joinpath("klippy.py").write_text(FAKE_KLIPPY_PY)
    pytester.path.joinpath("fake.cfg").write_text("")
    pytester.path.joinpath("fake.test").write_text(test_file_body)
    monkeypatch.setenv("KLIPPER_PATH", str(pytester.path / "klipper"))
    monkeypatch.setenv("DICTDIR", str(pytester.path))


class TestCheckShouldFail:
    def test_nonzero_exit_with_no_required_text_passes(self):
        assert check_should_fail(1, "anything", "") is None

    def test_nonzero_exit_with_matching_text_passes(self):
        assert check_should_fail(1, "some error: missing_hub", "missing_hub") is None

    def test_zero_exit_fails_even_with_matching_text(self):
        error_str = check_should_fail(0, "missing_hub", "missing_hub")
        assert error_str == "Expected klippy startup to fail, but it exited 0"

    def test_zero_exit_fails_with_no_required_text(self):
        error_str = check_should_fail(0, "anything", "")
        assert error_str == "Expected klippy startup to fail, but it exited 0"

    def test_nonzero_exit_missing_required_text_fails(self):
        error_str = check_should_fail(1, "an unrelated error", "missing_hub")
        assert error_str == (
            "SHOULD_FAIL text 'missing_hub' not found in stdout/klippy.log/AFC.log"
        )


class TestKlippyTestItemShouldFail:
    """
    Runs tests/klippy/conftest.py's actual pytest collection/runtest machinery
    against a fake klippy.py, confirming SHOULD_FAIL really does raise
    KlippyTestError (surfaced as a pytest failure) for both rejection paths,
    and really does accept both success controls.
    """

    def test_rejects_unexpected_zero_exit(self, pytester, monkeypatch):
        _setup_fake_klipper_project(pytester, monkeypatch, (
            "CONFIG fake.cfg\n"
            "SHOULD_FAIL missing_hub\n"
            "FAKE_EXIT_CODE=0\n"
            "FAKE_LOG_TEXT=missing_hub\n"
        ))
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(failed=1)
        result.stdout.fnmatch_lines(["*Expected klippy startup to fail, but it exited 0*"])

    def test_rejects_nonzero_exit_missing_required_text(self, pytester, monkeypatch):
        _setup_fake_klipper_project(pytester, monkeypatch, (
            "CONFIG fake.cfg\n"
            "SHOULD_FAIL missing_hub\n"
            "FAKE_EXIT_CODE=1\n"
            "FAKE_LOG_TEXT=an unrelated error\n"
        ))
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(failed=1)
        result.stdout.fnmatch_lines(
            ["*SHOULD_FAIL text 'missing_hub' not found*"]
        )

    def test_accepts_nonzero_exit_with_matching_text(self, pytester, monkeypatch):
        _setup_fake_klipper_project(pytester, monkeypatch, (
            "CONFIG fake.cfg\n"
            "SHOULD_FAIL missing_hub\n"
            "FAKE_EXIT_CODE=1\n"
            "FAKE_LOG_TEXT=some error: missing_hub\n"
        ))
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(passed=1)

    def test_accepts_bare_should_fail_with_nonzero_exit(self, pytester, monkeypatch):
        _setup_fake_klipper_project(pytester, monkeypatch, (
            "CONFIG fake.cfg\n"
            "SHOULD_FAIL\n"
            "FAKE_EXIT_CODE=1\n"
            "FAKE_LOG_TEXT=anything at all\n"
        ))
        result = pytester.runpytest_subprocess()
        result.assert_outcomes(passed=1)
