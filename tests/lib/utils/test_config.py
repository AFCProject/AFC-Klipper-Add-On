"""
Unit tests for afc_lib's afc_lib/utils/config.py

Covers:
  - section_in_config()
  - get_led_color()
"""

from __future__ import annotations

import pytest

from afc_lib.utils.config import get_led_color, section_in_config
from configfile import error as ConfigError
from tests.conftest import MockConfig


# ── section_in_config ─────────────────────────────────────────────────────────
class TestSectionInConfig:
    def _make_config(self, *sections):
        """Return a MockConfig whose fileconfig contains the given sections."""
        from tests.conftest import MockConfig, _make_fileconfig
        cfg = MockConfig()
        cfg.fileconfig = _make_fileconfig(*sections)
        return cfg

    def test_exact_section_found(self):
        cfg = self._make_config("AFC_hub my_hub")
        assert section_in_config(cfg, "AFC_hub my_hub") is True

    def test_partial_section_name_found(self):
        cfg = self._make_config("AFC_hub my_hub")
        assert section_in_config(cfg, "my_hub") is True

    def test_section_not_found(self):
        cfg = self._make_config("AFC_hub my_hub")
        assert section_in_config(cfg, "missing_section") is False

    def test_empty_fileconfig_returns_false(self):
        cfg = self._make_config()
        assert section_in_config(cfg, "anything") is False

    def test_multiple_sections_correct_one_found(self):
        cfg = self._make_config("AFC_hub hub1", "AFC_hub hub2", "AFC_lane lane1")
        assert section_in_config(cfg, "hub2") is True
        assert section_in_config(cfg, "lane1") is True
        assert section_in_config(cfg, "lane2") is False


# get_led_color

def _led_config(**values):
    config = MockConfig(name="AFC_stepper lane1", values=values)
    config.error = ConfigError
    return config


class TestGetLedColor:
    @pytest.mark.parametrize("value", ["1,0,0", "0,0.8,0,0", "1,1,.5,0", " 0.4 , 0.4,0 ,0"])
    def test_valid_color_returned_unchanged(self, value):
        config = _led_config(led_ready=value)
        assert get_led_color(config, "led_ready") == value

    def test_default_used_and_validated_when_option_missing(self):
        config = _led_config()
        assert get_led_color(config, "led_ready", "0,1,0,0") == "0,1,0,0"

    def test_none_returned_when_no_value_and_default_none(self):
        config = _led_config()
        assert get_led_color(config, "led_ready", None) is None

    def test_boundaries_zero_and_one_accepted(self):
        config = _led_config(led_ready="0,1,0,1")
        assert get_led_color(config, "led_ready") == "0,1,0,1"

    @pytest.mark.parametrize("value", ["0.1.0,0,0", "1;0,0", "a,b,c", "1,0,", ""])
    def test_non_numeric_channel_raises(self, value):
        config = _led_config(led_ready=value)
        with pytest.raises(ConfigError) as exc:
            get_led_color(config, "led_ready")
        expected = (f"[AFC_stepper lane1] option 'led_ready' has invalid LED color "
                    f"'{value}', expected 3 or 4 comma separated numbers from 0 to 1 "
                    f"(R,G,B[,W])")
        assert str(exc.value) == expected

    @pytest.mark.parametrize("value", ["1,0", "1", "1,0,0,0,0"])
    def test_wrong_channel_count_raises(self, value):
        config = _led_config(led_ready=value)
        with pytest.raises(ConfigError) as exc:
            get_led_color(config, "led_ready")
        assert "invalid LED color" in str(exc.value)
        assert f"'{value}'" in str(exc.value)

    @pytest.mark.parametrize("value", ["1.1,0,0", "0,-0.1,0", "0,0,2,0", "0,0,0,1.01"])
    def test_out_of_range_channel_raises(self, value):
        config = _led_config(led_ready=value)
        with pytest.raises(ConfigError) as exc:
            get_led_color(config, "led_ready")
        assert f"'{value}'" in str(exc.value)

    def test_invalid_default_raises(self):
        config = _led_config()
        with pytest.raises(ConfigError):
            get_led_color(config, "led_ready", "1,0")
