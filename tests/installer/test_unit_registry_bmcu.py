"""The BMCU unit type of the installer."""
from __future__ import annotations

from installer.unit_registry.base import BufferTarget
from installer.unit_registry.options import NameOption
from installer.unit_registry.registry import unit_for
from installer.unit_registry.selection import UnitSelection
from installer.unit_registry.units.bmcu import Bmcu
from tests.installer.fakes import PrinterTree
from tests.installer.test_unit_registry_rest import files, install, make_ctx, src, text

BMCU = "BMCU"


def unit() -> Bmcu:
    found = unit_for(BMCU)
    assert isinstance(found, Bmcu)
    return found


class TestRegistration:
    def test_display_name_key_and_prefix(self) -> None:
        assert (unit().display_name, unit().key, unit().additional_name_prefix) == (
            "BMCU", "BMCU", "BMCU"
        )

    def test_default_name(self) -> None:
        assert unit().default_name == "BMCU_1"

    def test_buffer_rules(self) -> None:
        bmcu = unit()
        assert bmcu.additional_buffer_supported is True
        assert bmcu.additional_buffer_default == "None"
        assert bmcu.force_additional_buffer_default is True
        assert bmcu.ramming_supported is False
        assert bmcu.buffer_selectable is True


class TestCopyFiles:
    def test_first_install_copies_the_hardware_and_unit_files(
        self, printer_tree: PrinterTree
    ) -> None:
        sel = UnitSelection(installation_type=BMCU)
        ctx = install(printer_tree, sel, additional=False)
        assert files(ctx) == ["AFC_BMCU_1.cfg", "AFC_Hardware.cfg"]
        assert (ctx.afc_config_dir / "AFC_BMCU_1.cfg").read_bytes() == src(
            printer_tree, "templates/AFC_BMCU_1.cfg"
        )
        assert (ctx.afc_config_dir / "AFC_Hardware.cfg").read_bytes() == src(
            printer_tree, "templates/AFC_Hardware-AFC.cfg"
        )


class TestInstallAdditional:
    def test_renamed_unit_gets_its_name_in_the_file_and_its_content(
        self, printer_tree: PrinterTree
    ) -> None:
        sel = UnitSelection(installation_type=BMCU, unit_name="Bmcu_Left", turtle_renamed=True)
        ctx = install(printer_tree, sel, additional=True)
        assert files(ctx) == ["AFC_Bmcu_Left.cfg"]
        unit_text = text(ctx, "AFC_Bmcu_Left.cfg")
        assert "BMCU_1" not in unit_text
        assert "[AFC_BMCU Bmcu_Left]" in unit_text
        assert "hub: Bmcu_Left_hub" in unit_text
        assert "unit: Bmcu_Left:1" in unit_text
        assert "[AFC_hub Bmcu_Left_hub]" in unit_text

    def test_default_second_unit(self, printer_tree: PrinterTree) -> None:
        sel = UnitSelection(installation_type=BMCU, unit_name="BMCU_2", turtle_renamed=False)
        ctx = install(printer_tree, sel, additional=True)
        assert files(ctx) == ["AFC_BMCU_2.cfg"]
        assert "[AFC_BMCU BMCU_2]" in text(ctx, "AFC_BMCU_2.cfg")


class TestBufferTarget:
    def test_first_unit(self, printer_tree: PrinterTree) -> None:
        ctx = make_ctx(printer_tree)
        target = unit().buffer_target(ctx, UnitSelection(installation_type=BMCU))
        assert target == BufferTarget(
            "BMCU_1", "AFC_BMCU", ctx.afc_config_dir / "AFC_BMCU_1.cfg", "BMCU_1"
        )

    def test_additional_unit(self, printer_tree: PrinterTree) -> None:
        ctx = make_ctx(printer_tree)
        sel = UnitSelection(installation_type=BMCU, unit_name="Foo", is_additional_unit=True)
        target = unit().buffer_target(ctx, sel)
        assert target == BufferTarget("Foo", "AFC_BMCU", ctx.afc_config_dir / "AFC_Foo.cfg", "Foo")


class TestMessage:
    def test_names_the_unit_file_the_firmware_and_the_calibration(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        message = unit().message(ctx, UnitSelection(installation_type=BMCU))
        assert f"{ctx.afc_config_dir}/AFC_BMCU_1.cfg" in message
        assert "serial_port" in message
        assert "BMCU-Klipper's firmware 1.0.4" in message
        assert "AFC_BMCU_CALIBRATE_BUFFER UNIT=BMCU_1" in message
        assert "CALIBRATE_AFC BOWDEN=<lane>" in message
        assert "AFC_BMCU_SET_MERGER_DIST LANE=<lane> DISTANCE=<mm>" in message
        assert "Staged filament stops at the merger, dist_hub from the BMCU." in message
        assert (message.index("AFC_BMCU_CALIBRATE_BUFFER")
                < message.index("CALIBRATE_AFC LANE=<lane>")
                < message.index("CALIBRATE_AFC BOWDEN=<lane>"))
        assert "tool_stn" not in message
        assert "udevadm" not in message

    def test_on_a_u1_adds_tool_stn_and_the_serial_rule(self, printer_tree: PrinterTree) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        message = unit().message(ctx, UnitSelection(installation_type=BMCU))
        assert ("- On the Snapmaker U1, set tool_stn: 50, tool_stn_unload: 120 and "
                "tool_unload_speed: 10 in the [AFC_extruder] the BMCU feeds (e2 in the "
                "template).") in message
        assert "/etc/udev/rules.d/99-afc-bmcu.rules:\n" in message
        assert '  SUBSYSTEM=="tty", KERNEL=="ttyUSB*", GROUP="lava", MODE="0660"\n' in message
        assert ('  SUBSYSTEM=="tty", KERNEL=="ttyCH343USB*", GROUP="lava", MODE="0660"\n'
                in message)
        assert "udevadm control --reload-rules and udevadm trigger" in message
        assert message.index("udevadm") < message.index("AFC_BMCU_CALIBRATE_BUFFER")


class TestAdditionalOptions:
    def test_only_the_name_option(self) -> None:
        options = unit().additional_options()
        assert [option.label for option in options] == ["BMCU Name"]
        assert isinstance(options[0], NameOption)
        assert options[0].additional_prompt is True

    def test_no_install_options(self) -> None:
        assert unit().install_options() == []


class TestOnSelect:
    def test_forces_a_toolhead_sensor_and_no_buffer(self) -> None:
        sel = UnitSelection(installation_type=BMCU, toolhead_sensor="Ramming",
                            buffer_type="TurtleNeck")
        unit().on_select(sel)
        assert sel.toolhead_sensor == "Sensor"
        assert sel.buffer_type == "None"
