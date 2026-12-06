"""
Unit tests for tests/klippy/conftest.py

Covers:
  - check_should_fail()
"""

from __future__ import annotations

from tests.klippy.conftest import check_should_fail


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
