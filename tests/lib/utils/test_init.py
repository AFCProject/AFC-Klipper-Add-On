"""
Unit tests for afc_lib.utils's package-level __init__.py.

Covers:
  - __all__
"""

from __future__ import annotations

import afc_lib.utils as afc_lib_utils


class TestUtilsAll:
    def test_every_declared_export_resolves(self):
        missing = [name for name in afc_lib_utils.__all__ if not hasattr(afc_lib_utils, name)]
        assert missing == []

    def test_type_only_alias_is_not_declared_as_a_runtime_export(self):
        assert "AFCGcmd" not in afc_lib_utils.__all__
