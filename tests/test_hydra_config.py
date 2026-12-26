"""
Tests for the Hydra board files, config/mcu/Hydra.cfg and templates/AFC_Hydra.cfg.
"""
import configparser
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MCU_FILE = REPO_ROOT / "config" / "mcu" / "Hydra.cfg"
TEMPLATE = REPO_ROOT / "templates" / "AFC_Hydra.cfg"
EXTRUDERS = ["extruder", "extruder1", "extruder2", "extruder3",
             "extruder4", "extruder5", "extruder6", "extruder7"]


def read(path: Path) -> configparser.RawConfigParser:
    parser = configparser.RawConfigParser(strict=True, inline_comment_prefixes=("#", ";"))
    parser.read_string(path.read_text())
    return parser


def aliases() -> list:
    text = read(MCU_FILE)["board_pins Hydra"]["aliases"]
    return [tuple(part.strip() for part in pair.split("="))
            for pair in text.split(",") if pair.strip()]


class TestHydraMcu:
    def test_the_aliases_belong_to_the_hydra_mcu(self):
        assert read(MCU_FILE)["board_pins Hydra"]["mcu"] == "Hydra"

    def test_every_port_has_an_alias(self):
        per_hotend = ("HE", "TH", "ES", "FAN", "TAC", "RGB")
        expected = {f"{port}{n}" for port in per_hotend for n in range(8)} | {"FAN8", "TAC8"}
        assert {name for name, _ in aliases()} == expected

    def test_the_thermistors_are_on_consecutive_pins(self):
        pins = dict(aliases())
        assert [pins[f"TH{n}"] for n in range(8)] == [
            "PA0", "PA1", "PA2", "PA3", "PA4", "PA5", "PA6", "PA7"]

    def test_no_alias_or_pin_is_used_twice(self):
        names, pins = zip(*aliases())
        assert len(set(names)) == len(names)
        assert len(set(pins)) == len(pins)


class TestHydraTemplate:
    def test_it_includes_the_mcu_file_and_defines_its_mcu(self):
        sections = read(TEMPLATE).sections()
        assert f"include mcu/{MCU_FILE.name}" in sections
        assert "mcu Hydra" in sections

    def test_every_pin_is_a_known_alias(self):
        used = set(re.findall(r"Hydra:(\w+)", TEMPLATE.read_text()))
        assert used
        assert used <= {name for name, _ in aliases()}

    @pytest.mark.parametrize("number,extruder", list(enumerate(EXTRUDERS)))
    def test_a_hotend_uses_the_ports_of_one_number(self, number, extruder):
        config = read(TEMPLATE)
        assert config[extruder]["heater_pin"] == f"Hydra:HE{number}"
        assert config[extruder]["sensor_pin"] == f"Hydra:TH{number}"
        fan = config[f"heater_fan he{number}_fan"]
        assert fan["heater"] == extruder
        assert fan["pin"] == f"Hydra:FAN{number}"
        assert config[f"neopixel tool_{number}"]["pin"] == f"Hydra:RGB{number}"

    @pytest.mark.parametrize("header,alias", [
        *[(f"[heater_fan he{n}_fan]", f"TAC{n}") for n in range(8)],
        ("[controller_fan hydra_fan]", "TAC8"),
    ])
    def test_the_tachometer_of_a_fan_is_commented_out(self, header, alias):
        block = TEMPLATE.read_text().split(f"{header}\n")[1].split("\n\n")[0].splitlines()
        assert [line for line in block if "tachometer" in line] == [
            f"# tachometer_pin: Hydra:{alias}",
            "# tachometer_ppr: 2",
            "# tachometer_poll_interval: 0.0005",
        ]

    def test_no_hotend_has_motor_options(self):
        config = read(TEMPLATE)
        found = [name for name in config.sections() if name.startswith("extruder")]
        assert found == EXTRUDERS
        motor = {"step_pin", "dir_pin", "enable_pin", "rotation_distance"}
        assert not [name for name in found if motor & set(config[name])]

    @pytest.mark.parametrize("extruder", EXTRUDERS)
    def test_a_hotend_allows_long_extrude_only_moves(self, extruder):
        assert read(TEMPLATE)[extruder]["max_extrude_only_distance"] == "500"

    def test_the_board_fan_follows_every_hotend(self):
        heaters = read(TEMPLATE)["controller_fan hydra_fan"]["heater"]
        assert [name.strip() for name in heaters.split(",")] == EXTRUDERS
