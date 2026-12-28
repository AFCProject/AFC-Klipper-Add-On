"""
Unit tests for afc_lib's afc_lib/toolchanger/restore.py

Covers:
  - parse_restore_axes()
"""

from __future__ import annotations

import pytest

from afc_lib.toolchanger.restore import parse_restore_axes


class TestParseRestoreAxes:
    def test_any_case_and_order_without_repeats(self):
        assert parse_restore_axes("zxZ") == "XZ"

    def test_empty_stays_empty(self):
        assert parse_restore_axes("") == ""

    def test_invalid_axis_raises_naming_it(self):
        with pytest.raises(ValueError) as exc_info:
            parse_restore_axes("xea")
        assert str(exc_info.value) == "'XEA' is invalid, use any of XYZ and not AE"
