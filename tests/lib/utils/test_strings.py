"""
Unit tests for afc_lib's afc_lib/utils/strings.py

Covers:
  - natural_sort_key()
  - check_and_return()
"""

from __future__ import annotations

from afc_lib.utils.strings import natural_sort_key, check_and_return


# ── natural_sort_key ────────────────────────────────────────────────────────

class TestNaturalSortKey:
    def test_sorts_t_macros_numerically_not_lexicographically(self):
        items = ["T10", "T2", "T1", "T0"]
        assert sorted(items, key=natural_sort_key) == ["T0", "T1", "T2", "T10"]

    def test_digit_chunk_compares_as_int(self):
        """Covers the digit branch of the inline conditional: "T10" and "T2"
        share the same non-digit prefix, so only the int comparison of the
        digit chunk decides the order."""
        assert natural_sort_key("T2") < natural_sort_key("T10")

    def test_non_digit_chunk_compares_as_lowercased_string(self):
        """Covers the non-digit branch: differing prefixes are compared as
        lowercased strings before any digit chunk is reached."""
        assert natural_sort_key("ALPHA") < natural_sort_key("beta")

    def test_placeholder_sorts_with_string_entries(self):
        items = ["T1", "NONE", "T0"]
        assert sorted(items, key=natural_sort_key) == ["NONE", "T0", "T1"]


# ── check_and_return ──────────────────────────────────────────────────────────

class TestCheckAndReturn:
    def test_key_present_returns_value(self):
        data = {"color": "red", "weight": 250}
        assert check_and_return("color", data) == "red"

    def test_key_present_numeric_string(self):
        data = {"weight": "250"}
        assert check_and_return("weight", data) == "250"

    def test_key_missing_returns_zero_string(self):
        data = {"color": "blue"}
        assert check_and_return("weight", data) == "0"

    def test_empty_dict_returns_zero_string(self):
        assert check_and_return("anything", {}) == "0"

    def test_key_with_none_value(self):
        data = {"key": None}
        assert check_and_return("key", data) is None

    def test_key_with_zero_value(self):
        data = {"key": 0}
        assert check_and_return("key", data) == 0
