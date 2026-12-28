"""
Unit tests for afc_lib's afc_lib/utils/common.py

Covers:
  - ERROR_STR
"""

from __future__ import annotations

from afc_lib.utils import ERROR_STR


class TestErrorStr:
    def test_formats_import_lib_and_trace(self):
        formatted = ERROR_STR.format(import_lib="some_module", trace="Traceback text")
        assert "some_module" in formatted
        assert "Traceback text" in formatted
        assert "install-afc.sh" in formatted
