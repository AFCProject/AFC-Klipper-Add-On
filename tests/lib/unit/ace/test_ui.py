"""Unit tests for lib/src/afc_lib/unit/ace/ui.py."""

from __future__ import annotations

from afc_lib.unit.ace.ui import _ams_box_logo, _ams_box_logo_error, _derive_buffer_state
from afc_lib.unit.ace.v2 import Cmd, pb_uint32, v2_response_to_v1


class TestAmsBoxLogo:
    def test_short_title_uses_min_bay_width(self):
        logo = _ams_box_logo("ACE", 4, "myace")

        assert logo == ("<span class=success--text>"
                        "R  +---------------+\n"
                        "E  |      ACE      |\n"
                        "A  +---+---+---+---+\n"
                        "D  | O | O | O | O |\n"
                        "Y  +---+---+---+---+"
                        "</span>\n   myace\n")

    def test_long_title_grows_bay_width(self):
        logo = _ams_box_logo("SUPERLONGTITLE", 1, "u")

        assert logo == ("<span class=success--text>"
                        "R  +--------------+\n"
                        "E  |SUPERLONGTITLE|\n"
                        "A  +--------------+\n"
                        "D  |      O       |\n"
                        "Y  +--------------+"
                        "</span>\n   u\n")

    def test_zero_slots_defaults_to_one(self):
        logo = _ams_box_logo("X", 0, "u")

        assert logo == ("<span class=success--text>"
                        "R  +---+\n"
                        "E  | X |\n"
                        "A  +---+\n"
                        "D  | O |\n"
                        "Y  +---+"
                        "</span>\n   u\n")


class TestAmsBoxLogoError:
    def test_error_banner_and_min_width(self):
        logo = _ams_box_logo_error("ACE", 4, "myace")

        assert logo == ("<span class=error--text>"
                        "E  +---------------+\n"
                        "R  |      ACE      |\n"
                        "R  +---------------+\n"
                        "O  |    X ERROR    |\n"
                        "R  +---------------+"
                        "</span>\n   myace\n")

    def test_error_width_floors_at_error_banner(self):
        logo = _ams_box_logo_error("A", 1, "u")

        assert logo == ("<span class=error--text>"
                        "E  +-------+\n"
                        "R  |   A   |\n"
                        "R  +-------+\n"
                        "O  |X ERROR|\n"
                        "R  +-------+"
                        "</span>\n   u\n")


class TestDeriveBufferState:
    def test_state_advancing_on_buf_back(self):
        state = _derive_buffer_state(
            {"insert": True, "empty": False, "buf_rst": False, "buf_back": True})

        assert state == "advancing"

    def test_state_rest_on_buf_rst(self):
        state = _derive_buffer_state(
            {"insert": True, "empty": False, "buf_rst": True, "buf_back": False})

        assert state == "rest"

    def test_state_neutral_when_extended(self):
        state = _derive_buffer_state(
            {"insert": True, "empty": False, "buf_rst": False, "buf_back": False})

        assert state == "neutral"

    def test_state_buf_back_wins_over_rst(self):
        assert _derive_buffer_state({"buf_rst": True, "buf_back": True}) == "advancing"

    def test_state_empty_without_data(self):
        assert _derive_buffer_state(None) == ""
        assert _derive_buffer_state({}) == ""

    def test_state_decode_roundtrip(self):
        # Bit 3 is slot 0's buf_back in the GET_SENSOR_STATE mask.
        decoded = v2_response_to_v1(Cmd.GET_SENSOR_STATE, 1, pb_uint32(1, 1 << 3))
        slot_sensors = decoded["result"]["slot_sensors"]

        assert _derive_buffer_state(slot_sensors[0]) == "advancing"
        assert _derive_buffer_state(slot_sensors[1]) == "neutral"
