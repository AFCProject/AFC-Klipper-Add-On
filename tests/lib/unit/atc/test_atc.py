# Unit tests for afc_lib/unit/atc/atc.py

from __future__ import annotations

from configparser import Error as ConfigError
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from afc_lib.unit.atc.atc import AfcAtc
from extras.AFC_extruder import AFCExtruder
from extras.AFC_Toolchanger import AfcToolchanger
from afc_lib.sensors import VirtualFilamentSensor
from afc_lib.toolchanger import AFCDockPathCalibration, DETECT_PRESENT
from tests.test_AFC_Toolchanger import (_build_gcmd, _make_config_for_init,
                                        _make_native_tool)

PIN = "^nhk:gpio10"


def _make_atc(values=None, motor=None, buttons=None, sensor=None):
    """Build a real AfcAtc through its own __init__. `motor` is registered as the klipper
    extruder named by `extruder_motor`, a stepper mock is used when it is not given. `buttons`
    is the object klipper hands out for `buttons`. `sensor` replaces the class that makes the
    filament sensor, a mock is used when it is not given."""
    config = _make_config_for_init(values=values)
    config.get_printer()._objects["buttons"] = buttons if buttons is not None else MagicMock()
    if sensor is None:
        sensor = MagicMock()
    with patch("afc_lib.unit.atc.atc.VirtualFilamentSensor", sensor):
        unit = AfcAtc(config)
    if motor is None:
        motor = SimpleNamespace(extruder_stepper=MagicMock())
    unit.printer._objects[unit.motor_extruder_name] = motor
    return unit


def _with_stepper(unit):
    stepper = MagicMock()
    unit.motor_stepper = stepper
    return stepper


class TestAfcAtcInit:
    def test_is_a_toolchanger_unit(self):
        unit = AfcAtc(_make_config_for_init())
        assert isinstance(unit, AfcToolchanger)

    def test_the_dock_path_calibration_belongs_to_the_unit(self):
        unit = AfcAtc(_make_config_for_init())
        assert isinstance(unit.dock_path, AFCDockPathCalibration)
        assert unit.dock_path.unit is unit
        assert unit.dock_path.session is None

    def test_motor_extruder_defaults_to_extruder(self):
        unit = AfcAtc(_make_config_for_init())
        assert unit.motor_extruder_name == "extruder"

    def test_motor_extruder_uses_config_value(self):
        unit = AfcAtc(_make_config_for_init(values={"extruder_motor": "extruder2"}))
        assert unit.motor_extruder_name == "extruder2"

    def test_motor_stepper_is_not_set_before_ready(self):
        unit = AfcAtc(_make_config_for_init())
        assert not hasattr(unit, "motor_stepper")

    def test_a_tool_starts_out_as_mounted(self):
        unit = AfcAtc(_make_config_for_init())
        assert unit.tool_mounted is True

    def test_detection_pin_defaults_to_none_and_registers_no_button(self):
        buttons = MagicMock()
        unit = _make_atc(buttons=buttons)
        assert unit.detection_pin is None
        buttons.register_buttons.assert_not_called()

    def test_detection_pin_is_registered_with_the_unit_callback(self):
        buttons = MagicMock()
        unit = _make_atc(values={"detection_pin": PIN}, buttons=buttons)
        assert unit.detection_pin == PIN
        buttons.register_buttons.assert_called_once_with([PIN], unit._handle_detect)

    def test_no_detection_pin_adds_no_filament_sensor(self):
        sensor = MagicMock()
        unit = _make_atc(sensor=sensor)
        assert unit.detect_sensor is None
        sensor.assert_not_called()

    def test_the_detection_pin_is_mirrored_by_a_virtual_filament_sensor(self):
        sensor = MagicMock()
        unit = _make_atc(values={"detection_pin": PIN}, sensor=sensor)
        sensor.assert_called_once_with(unit.printer, "my_tc_tool_detect", unit.logger,
                                       show_in_gui=False)
        assert unit.detect_sensor is sensor.return_value

    def test_the_sensor_starts_out_detected_like_the_unit_starts_out_mounted(self):
        unit = _make_atc(values={"detection_pin": PIN})
        assert unit.tool_mounted is True
        assert unit.detect_sensor.runout_helper.filament_present is True

    def test_the_sensor_is_hidden_from_the_gui_like_the_afc_default(self):
        unit = _make_atc(values={"detection_pin": PIN})
        assert unit.enable_sensors_in_gui is False

    def test_the_afc_default_decides_whether_the_sensor_is_shown(self):
        config = _make_config_for_init(values={"detection_pin": PIN})
        config.get_printer()._objects["buttons"] = MagicMock()
        config.get_printer()._afc.enable_sensors_in_gui = True
        sensor = MagicMock()
        with patch("afc_lib.unit.atc.atc.VirtualFilamentSensor", sensor):
            unit = AfcAtc(config)
        assert unit.enable_sensors_in_gui is True
        assert sensor.call_args.kwargs["show_in_gui"] is True

    def test_enable_sensors_in_gui_on_the_unit_overrides_the_afc_default(self):
        sensor = MagicMock()
        unit = _make_atc(values={"detection_pin": PIN, "enable_sensors_in_gui": True},
                         sensor=sensor)
        assert unit.enable_sensors_in_gui is True
        assert sensor.call_args.kwargs["show_in_gui"] is True

    def test_enable_sensors_in_gui_is_read_even_without_a_detection_pin(self):
        unit = _make_atc(values={"enable_sensors_in_gui": True})
        assert unit.enable_sensors_in_gui is True
        assert unit.detect_sensor is None


class TestAfcAtcDetectSensorWithTheRealClass:
    """The mirror runs on AFC's real VirtualFilamentSensor, not only on a mock."""

    def test_the_sensor_follows_the_pin(self):
        unit = _make_atc(values={"detection_pin": PIN}, sensor=VirtualFilamentSensor)
        status = unit.detect_sensor.get_status
        unit.logger.messages.clear()
        assert status(None)["filament_detected"] is True
        unit._handle_detect(1.0, True)
        assert status(None)["filament_detected"] is False
        unit._handle_detect(2.0, False)
        assert status(None)["filament_detected"] is True
        assert unit.logger.messages == [("info", "my_tc tool removed"),
                                        ("info", "my_tc tool mounted")]

    def test_it_never_pauses_a_print(self):
        unit = _make_atc(values={"detection_pin": PIN}, sensor=VirtualFilamentSensor)
        helper = unit.detect_sensor.runout_helper
        assert helper.sensor_enabled is False
        assert helper.runout_callback is None


class TestAfcAtcHandleDetect:
    def test_a_report_without_a_sensor_still_updates_the_tool_state(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit.detect_sensor = None
        unit._handle_detect(1.0, True)
        assert unit.tool_mounted is False

    def test_the_sensor_is_told_about_the_change(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit._handle_detect(7.5, True)
        unit.detect_sensor.runout_helper.note_filament_present.assert_called_once_with(7.5,
                                                                                       False)

    def test_a_triggered_pin_means_no_tool_is_mounted(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit._handle_detect(1.0, True)
        assert unit.tool_mounted is False

    def test_a_removed_tool_is_logged(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit.logger.messages.clear()
        unit._handle_detect(1.0, True)
        assert unit.logger.messages == [("info", "my_tc tool removed")]

    def test_a_mounted_tool_is_logged(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit.tool_mounted = False
        unit.logger.messages.clear()
        unit._handle_detect(1.0, False)
        assert unit.logger.messages == [("info", "my_tc tool mounted")]

    def test_every_change_is_logged_once(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit.logger.messages.clear()
        unit._handle_detect(1.0, True)
        unit._handle_detect(2.0, False)
        unit._handle_detect(3.0, True)
        assert unit.logger.messages == [("info", "my_tc tool removed"),
                                        ("info", "my_tc tool mounted"),
                                        ("info", "my_tc tool removed")]

    def test_an_untriggered_pin_means_a_tool_is_mounted(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit.tool_mounted = False
        unit._handle_detect(1.0, False)
        assert unit.tool_mounted is True

    def test_the_change_is_passed_on_to_the_base_class(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit.note_detect_change = MagicMock()
        unit._handle_detect(5.5, True)
        unit.note_detect_change.assert_called_once_with(5.5)

    def test_a_triggered_pin_tells_the_sensor_no_filament_is_detected(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit._handle_detect(3.5, True)
        unit.detect_sensor.runout_helper.note_filament_present.assert_called_once_with(3.5, False)

    def test_an_untriggered_pin_tells_the_sensor_filament_is_detected(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit._handle_detect(4.5, False)
        unit.detect_sensor.runout_helper.note_filament_present.assert_called_once_with(4.5, True)


class TestAfcAtcHandleDetectActiveTool:
    def _setup(self):
        unit = _make_atc(values={"detection_pin": PIN})
        _with_stepper(unit)
        exts = [_make_native_tool(unit, f"e{i}", "extruder" if i == 0 else f"extruder{i}", i)
                for i in range(2)]
        for ext in exts:
            ext.fan_name = None
        unit.restore_mounted_tool("e1")
        unit.logger.messages.clear()
        unit.afc.save_vars.reset_mock()
        return unit, exts

    def test_a_report_of_no_tool_clears_the_active_tool_and_saves(self):
        unit, exts = self._setup()
        unit._handle_detect(105.0, True)
        assert unit.active_tool is None
        assert unit.transform.tool is None
        unit.afc.save_vars.assert_called_once_with()
        assert unit.logger.messages == [("info", "my_tc tool removed")]

    def test_a_report_of_a_mounted_tool_keeps_it_without_saving(self):
        unit, exts = self._setup()
        unit._handle_detect(105.0, False)
        assert unit.active_tool is exts[1]
        unit.afc.save_vars.assert_not_called()
        assert unit.logger.messages == [("info", "my_tc tool mounted")]

    def test_a_report_of_no_tool_with_nothing_active_does_not_save(self):
        unit, exts = self._setup()
        unit._set_active_tool(None)
        unit.afc.save_vars.reset_mock()
        unit._handle_detect(105.0, True)
        assert unit.active_tool is None
        unit.afc.save_vars.assert_not_called()

    def test_any_report_marks_the_pin_as_reported(self):
        unit = _make_atc(values={"detection_pin": PIN})
        assert unit.pin_reported is False
        unit._handle_detect(1.0, False)
        assert unit.pin_reported is True


class TestAfcAtcHandleReady:
    def test_stepper_of_the_motor_extruder_is_stored(self):
        stepper = MagicMock()
        unit = _make_atc(motor=SimpleNamespace(extruder_stepper=stepper))
        unit.handle_ready()
        assert unit.motor_stepper is stepper

    def test_pressure_advance_is_wrapped_on_ready(self):
        unit = _make_atc()
        unit.afc.gcode.mux_commands = {"SET_PRESSURE_ADVANCE": ("EXTRUDER", {None: MagicMock()})}
        unit.handle_ready()
        assert unit.pressure_advance_stepper is unit.motor_stepper
        unit.afc.function._rename.assert_called_once_with(
            "SET_PRESSURE_ADVANCE", "_AFC_RENAMED_SET_PRESSURE_ADVANCE_",
            unit.cmd_SET_PRESSURE_ADVANCE, unit.cmd_SET_PRESSURE_ADVANCE_help)

    def test_custom_motor_extruder_is_the_one_looked_up(self):
        stepper = MagicMock()
        unit = _make_atc(values={"extruder_motor": "extruder1"},
                         motor=SimpleNamespace(extruder_stepper=stepper))
        unit.printer._objects["extruder"] = SimpleNamespace(extruder_stepper=MagicMock())
        unit.handle_ready()
        assert unit.motor_stepper is stepper

    def test_missing_motor_extruder_raises(self):
        unit = AfcAtc(_make_config_for_init(values={"extruder_motor": "extruder9"}))
        with pytest.raises(ConfigError) as exc:
            unit.handle_ready()
        assert str(exc.value) == ("[AFC_Toolchanger my_tc] extruder_motor 'extruder9' "
                                  "is not a configured extruder.")
        assert not hasattr(unit, "motor_stepper")
        unit.gcode_move.set_move_transform.assert_not_called()

    def test_motor_extruder_without_stepper_raises(self):
        unit = _make_atc(motor=SimpleNamespace(extruder_stepper=None))
        with pytest.raises(ConfigError) as exc:
            unit.handle_ready()
        assert str(exc.value) == ("[AFC_Toolchanger my_tc] extruder_motor 'extruder' has no "
                                  "stepper. Set step_pin, dir_pin and rotation_distance in "
                                  "that extruder section.")
        assert not hasattr(unit, "motor_stepper")
        unit.gcode_move.set_move_transform.assert_not_called()

    def test_a_tool_with_its_own_detection_pin_raises(self):
        unit = _make_atc(values={"detection_pin": PIN})
        ext = _make_native_tool(unit, "e1", "extruder1", 1, detect_state=DETECT_PRESENT)
        ext.name = "extruder1"
        with pytest.raises(ConfigError) as exc:
            unit.handle_ready()
        assert str(exc.value) == (
            "[AFC_extruder extruder1] has its own detection_pin. With backend: atc the "
            "detection_pin belongs in [AFC_Toolchanger my_tc], one for all tools.")
        assert not hasattr(unit, "motor_stepper")
        assert unit.active_tool is None

    def test_tools_without_a_pin_of_their_own_are_accepted(self):
        unit = _make_atc(values={"detection_pin": PIN})
        _make_native_tool(unit, "e0", "extruder", 0)
        _make_native_tool(unit, "e1", "extruder1", 1)
        unit.handle_ready()
        assert unit.motor_stepper is not None

    def test_detection_is_on_after_ready_when_the_unit_has_a_pin(self):
        unit = _make_atc(values={"detection_pin": PIN})
        _make_native_tool(unit, "e0", "extruder", 0)
        unit.handle_ready()
        assert unit.has_detection is True

    def test_detection_is_off_after_ready_without_a_pin(self):
        unit = _make_atc()
        _make_native_tool(unit, "e0", "extruder", 0)
        unit.handle_ready()
        assert unit.has_detection is False
        assert unit.active_tool is None

    def test_a_tool_mounted_at_startup_is_adopted_without_any_pin_report(self):
        stepper = MagicMock()
        unit = _make_atc(values={"detection_pin": PIN},
                         motor=SimpleNamespace(extruder_stepper=stepper))
        ext = _make_native_tool(unit, "e1", "extruder1", 1)
        ext.fan_name = None
        unit.handle_ready()
        # No callback fired, an untriggered pin is not a change, yet the tool is known
        assert unit.active_tool is ext
        assert unit.detected_tool is ext
        stepper.sync_to_extruder.assert_called_once_with("extruder1")
        unit.gcode_move.set_move_transform.assert_called_once_with(unit.transform, force=True)

    def test_with_several_tools_a_mounted_startup_tool_is_not_guessed(self):
        stepper = MagicMock()
        unit = _make_atc(values={"detection_pin": PIN},
                         motor=SimpleNamespace(extruder_stepper=stepper))
        _make_native_tool(unit, "e0", "extruder", 0)
        _make_native_tool(unit, "e1", "extruder1", 1)
        unit.handle_ready()
        assert unit.active_tool is None
        assert unit.detected_tool is None
        stepper.sync_to_extruder.assert_not_called()


class TestAfcAtcUpdateDetectedTool:
    def _setup(self, pin=PIN, tools=1):
        unit = _make_atc(values={"detection_pin": pin} if pin else None)
        exts = [_make_native_tool(unit, f"e{i}", "extruder" if i == 0 else f"extruder{i}", i)
                for i in range(tools)]
        return unit, exts

    def test_no_pin_detects_nothing_even_with_a_mounted_default(self):
        unit, _ = self._setup(pin=None)
        unit.tool_mounted = True
        unit._update_detected_tool()
        assert unit.detected_tool is None

    def test_a_pin_that_sees_no_tool_detects_nothing(self):
        unit, exts = self._setup()
        unit.active_tool = exts[0]
        unit.tool_mounted = False
        unit._update_detected_tool()
        assert unit.detected_tool is None

    def test_the_active_tool_is_the_detected_one_when_a_tool_is_mounted(self):
        unit, exts = self._setup(tools=3)
        unit.active_tool = exts[2]
        unit._update_detected_tool()
        assert unit.detected_tool is exts[2]

    def test_the_only_tool_is_detected_when_none_is_active(self):
        unit, exts = self._setup(tools=1)
        unit._update_detected_tool()
        assert unit.detected_tool is exts[0]

    def test_several_tools_and_none_active_detects_nothing(self):
        unit, _ = self._setup(tools=2)
        unit._update_detected_tool()
        assert unit.detected_tool is None

    def test_a_stale_detection_is_cleared(self):
        unit, exts = self._setup()
        unit.detected_tool = exts[0]
        unit.tool_mounted = False
        unit._update_detected_tool()
        assert unit.detected_tool is None


class TestAfcAtcSeesTool:
    @pytest.mark.parametrize("mounted", [True, False])
    def test_the_unit_pin_answers_for_every_tool(self, mounted):
        unit = _make_atc(values={"detection_pin": PIN})
        unit.tool_mounted = mounted
        assert unit._sees_tool(MagicMock(detect_state=DETECT_PRESENT)) is mounted
        assert unit._sees_tool(MagicMock(detect_state="absent")) is mounted


class TestAfcAtcCheckDetected:
    def _setup(self):
        return _make_atc(values={"detection_pin": PIN})

    def test_a_tool_expected_and_mounted_does_not_raise(self):
        unit = self._setup()
        unit.tool_mounted = True
        unit._check_detected(_make_native_tool(unit))

    def test_no_tool_expected_and_none_mounted_does_not_raise(self):
        unit = self._setup()
        unit.tool_mounted = False
        unit._check_detected(None)

    def test_a_tool_expected_but_none_mounted_raises(self):
        unit = self._setup()
        unit.tool_mounted = False
        expected = _make_native_tool(unit, "e1", "extruder1", 1)
        with pytest.raises(Exception) as exc:
            unit._check_detected(expected)
        assert str(exc.value) == ("Expected tool e1 mounted but the detection pin sees "
                                  "no tool mounted")

    def test_no_tool_expected_but_one_mounted_raises(self):
        unit = self._setup()
        unit.tool_mounted = True
        with pytest.raises(Exception) as exc:
            unit._check_detected(None)
        assert str(exc.value) == ("Expected no tool mounted but the detection pin sees "
                                  "a tool mounted")

    def test_which_tool_is_mounted_is_not_checked(self):
        unit = self._setup()
        unit.tool_mounted = True
        unit.active_tool = _make_native_tool(unit, "e0", "extruder", 0)
        unit._check_detected(_make_native_tool(unit, "e1", "extruder1", 1))


class TestAfcAtcVerifyDetected:
    """`_verify_detected` itself is inherited unchanged from `AfcToolchanger`, see
    test_AFC_Toolchanger.py's TestVerifyDetected for its wait/pause/logging/flag coverage.
    These tests only cover that it is wired to this unit's own `_check_detected` override."""
    def _setup(self):
        unit = _make_atc(values={"detection_pin": PIN})
        unit.reactor.pause = MagicMock()
        return unit

    def test_waits_for_moves_and_the_pin_before_checking(self):
        unit = self._setup()
        ext = _make_native_tool(unit)
        unit.tool_mounted = True
        order = []
        unit.afc.toolhead.wait_moves.side_effect = lambda: order.append("wait_moves")
        unit.reactor.pause.side_effect = lambda until: order.append(("pause", until))
        unit._verify_detected(ext)
        assert order == ["wait_moves", ("pause", 100.2)]

    def test_marks_toolhead_detect_ran(self):
        unit = self._setup()
        unit.tool_mounted = True
        unit.toolhead_detect_ran = False
        unit._verify_detected(_make_native_tool(unit))
        assert unit.toolhead_detect_ran is True

    def test_mismatch_from_the_pin_check_propagates(self):
        unit = self._setup()
        unit.tool_mounted = False
        expected = _make_native_tool(unit, "e1", "extruder1", 1)
        with pytest.raises(Exception) as exc:
            unit._verify_detected(expected)
        assert str(exc.value) == ("Expected tool e1 mounted but the detection pin sees "
                                  "no tool mounted")


class TestAfcAtcSetActiveTool:
    def _setup(self, tools=1):
        unit = _make_atc(values={"detection_pin": PIN})
        stepper = _with_stepper(unit)
        exts = [_make_native_tool(unit, f"e{i}", "extruder" if i == 0 else f"extruder{i}", i)
                for i in range(tools)]
        return unit, stepper, exts

    def test_tool_becomes_active_and_motor_follows_its_extruder(self):
        unit, stepper, exts = self._setup(tools=2)
        unit._set_active_tool(exts[1])
        assert unit.active_tool is exts[1]
        stepper.sync_to_extruder.assert_called_once_with("extruder1")

    def test_motor_follows_each_new_tool(self):
        unit, stepper, exts = self._setup(tools=2)
        unit._set_active_tool(exts[0])
        unit._set_active_tool(exts[1])
        assert [c.args for c in stepper.sync_to_extruder.call_args_list] == [
            ("extruder",), ("extruder1",)]
        assert unit.active_tool is exts[1]

    def test_no_tool_clears_active_tool_and_leaves_the_motor_alone(self):
        unit, stepper, exts = self._setup(tools=2)
        unit.active_tool = exts[1]
        unit._set_active_tool(None)
        assert unit.active_tool is None
        stepper.sync_to_extruder.assert_not_called()

    def test_the_detected_tool_follows_the_active_one(self):
        unit, _, exts = self._setup(tools=3)
        unit._set_active_tool(exts[2])
        assert unit.detected_tool is exts[2]
        unit._set_active_tool(exts[0])
        assert unit.detected_tool is exts[0]

    def test_the_detected_tool_is_cleared_with_the_active_one(self):
        unit, _, exts = self._setup(tools=2)
        unit._set_active_tool(exts[0])
        unit._set_active_tool(None)
        assert unit.detected_tool is None


class TestAfcAtcPersistActiveTool:
    def test_the_active_tool_is_saved_to_the_vars_file(self):
        assert AfcAtc.persist_active_tool is True

    def test_the_base_toolchanger_does_not_save_the_active_tool(self):
        assert getattr(AfcToolchanger, "persist_active_tool", False) is False

    def test_registers_the_set_active_tool_command(self):
        unit = _make_atc()
        names = [c.args[1] for c in unit.functions.register_commands.call_args_list]
        assert "AFC_SET_ACTIVE_TOOL" in names


class TestAfcAtcRestoreMountedTool:
    def _setup(self, tools=2, pin=PIN):
        unit = _make_atc(values={"detection_pin": pin} if pin else None)
        stepper = _with_stepper(unit)
        exts = [_make_native_tool(unit, f"e{i}", "extruder" if i == 0 else f"extruder{i}", i)
                for i in range(tools)]
        for ext in exts:
            ext.fan_name = None
        return unit, stepper, exts

    def test_nothing_saved_restores_nothing(self):
        unit, stepper, _ = self._setup()
        unit.restore_mounted_tool(None)
        assert unit.active_tool is None
        stepper.sync_to_extruder.assert_not_called()
        assert unit.logger.messages == []

    def test_a_unit_without_a_pin_restores_nothing(self):
        unit, stepper, _ = self._setup(pin=None)
        unit.restore_mounted_tool("e1")
        assert unit.active_tool is None
        stepper.sync_to_extruder.assert_not_called()
        assert unit.logger.messages == []

    def test_an_already_active_tool_is_left_alone(self):
        unit, stepper, exts = self._setup()
        unit.active_tool = exts[0]
        unit.restore_mounted_tool("e1")
        assert unit.active_tool is exts[0]
        stepper.sync_to_extruder.assert_not_called()
        assert unit.logger.messages == []

    def test_a_pin_that_sees_no_tool_forgets_the_saved_tool(self):
        unit, stepper, _ = self._setup()
        unit.tool_mounted = False
        unit.restore_mounted_tool("e1")
        assert unit.active_tool is None
        assert unit.transform.tool is None
        stepper.sync_to_extruder.assert_not_called()
        assert unit.logger.messages == [
            ("info", "my_tc sees no tool mounted, forgetting saved tool e1")]

    def test_an_unknown_saved_tool_is_not_restored(self):
        unit, stepper, _ = self._setup()
        unit.restore_mounted_tool("gone")
        assert unit.active_tool is None
        stepper.sync_to_extruder.assert_not_called()
        assert unit.logger.messages == [
            ("warning", "my_tc saved tool gone is not a tool of this unit, it is not restored")]

    def test_a_tool_of_another_unit_is_not_restored(self):
        unit, stepper, exts = self._setup()
        exts[1].tc_unit_obj = MagicMock()
        unit.restore_mounted_tool("e1")
        assert unit.active_tool is None
        stepper.sync_to_extruder.assert_not_called()
        assert unit.logger.messages == [
            ("warning", "my_tc saved tool e1 is not a tool of this unit, it is not restored")]

    def test_waits_for_the_pin_report_when_none_arrived_yet(self):
        unit, _, _ = self._setup()
        unit.reactor.pause = MagicMock()
        unit.restore_mounted_tool("e1")
        unit.reactor.pause.assert_called_once_with(101.5)

    def test_does_not_wait_once_the_pin_has_reported(self):
        unit, _, _ = self._setup()
        unit.pin_reported = True
        unit.reactor.pause = MagicMock()
        unit.restore_mounted_tool("e1")
        unit.reactor.pause.assert_not_called()

    def test_does_not_wait_when_nothing_is_saved(self):
        unit, _, _ = self._setup()
        unit.reactor.pause = MagicMock()
        unit.restore_mounted_tool(None)
        unit.reactor.pause.assert_not_called()

    def test_a_report_during_the_wait_forgets_the_saved_tool(self):
        unit, _, _ = self._setup()
        unit.reactor.pause = MagicMock(side_effect=lambda t: unit._handle_detect(1.0, True))
        unit.logger.messages.clear()
        unit.restore_mounted_tool("e1")
        assert unit.active_tool is None
        assert unit.logger.messages == [
            ("info", "my_tc tool removed"),
            ("info", "my_tc sees no tool mounted, forgetting saved tool e1")]

    def test_a_mounted_saved_tool_becomes_active(self):
        unit, stepper, exts = self._setup()
        unit.restore_mounted_tool("e1")
        assert unit.active_tool is exts[1]
        assert unit.transform.tool is exts[1]
        assert unit.detected_tool is exts[1]
        stepper.sync_to_extruder.assert_called_once_with("extruder1")
        assert unit.logger.messages == [("info", "my_tc restored saved tool e1 as mounted")]

    def test_the_tool_is_found_by_its_toolhead_extruder_name(self):
        unit, _, exts = self._setup()
        unit.restore_mounted_tool("extruder1")
        assert unit.active_tool is exts[1]


class TestAfcAtcCmdAFCSetActiveTool:
    def _setup(self, tools=2, mounted=True):
        unit = _make_atc(values={"detection_pin": PIN})
        stepper = _with_stepper(unit)
        exts = [_make_native_tool(unit, f"e{i}", "extruder" if i == 0 else f"extruder{i}", i)
                for i in range(tools)]
        for ext in exts:
            ext.fan_name = None
        unit.has_detection = True
        unit.tool_mounted = mounted
        unit.afc.run_script = MagicMock()
        unit.function.in_print.return_value = False
        unit.function.is_paused.return_value = False
        return unit, stepper, exts

    def test_a_running_print_refuses(self):
        unit, _, exts = self._setup()
        unit.function.in_print.return_value = True
        gcmd = _build_gcmd({"EXTRUDER": "e1"})
        with pytest.raises(Exception):
            unit.cmd_AFC_SET_ACTIVE_TOOL(gcmd)
        gcmd.error.assert_called_once_with("Pause the print before setting the active tool")
        assert unit.active_tool is None

    def test_a_paused_print_allows_setting_the_tool(self):
        unit, _, exts = self._setup()
        unit.function.in_print.return_value = True
        unit.function.is_paused.return_value = True
        unit.cmd_AFC_SET_ACTIVE_TOOL(_build_gcmd({"EXTRUDER": "e1"}))
        assert unit.active_tool is exts[1]

    def test_a_paused_printer_outside_a_print_allows_setting_the_tool(self):
        unit, _, exts = self._setup()
        unit.function.is_paused.return_value = True
        unit.cmd_AFC_SET_ACTIVE_TOOL(_build_gcmd({"EXTRUDER": "e1"}))
        assert unit.active_tool is exts[1]

    def test_a_tool_change_in_progress_refuses(self):
        unit, _, exts = self._setup()
        unit.swapping = True
        gcmd = _build_gcmd({"EXTRUDER": "e1"})
        with pytest.raises(Exception):
            unit.cmd_AFC_SET_ACTIVE_TOOL(gcmd)
        gcmd.error.assert_called_once_with("Can't set the active tool during a tool change")
        assert unit.active_tool is None

    def test_an_unknown_tool_refuses(self):
        unit, _, _ = self._setup()
        gcmd = _build_gcmd({"EXTRUDER": "e9"})
        with pytest.raises(Exception):
            unit.cmd_AFC_SET_ACTIVE_TOOL(gcmd)
        gcmd.error.assert_called_once_with("Key:e9 invalid for EXTRUDER")
        assert unit.active_tool is None

    def test_a_missing_extruder_refuses(self):
        unit, _, _ = self._setup()
        gcmd = _build_gcmd()
        with pytest.raises(Exception):
            unit.cmd_AFC_SET_ACTIVE_TOOL(gcmd)
        gcmd.error.assert_called_once_with("Key: invalid for EXTRUDER")

    def test_a_tool_of_another_unit_refuses(self):
        unit, _, exts = self._setup()
        exts[1].tc_unit_obj = MagicMock()
        gcmd = _build_gcmd({"EXTRUDER": "e1"})
        with pytest.raises(Exception):
            unit.cmd_AFC_SET_ACTIVE_TOOL(gcmd)
        gcmd.error.assert_called_once_with("Key:e1 invalid for EXTRUDER")
        assert unit.active_tool is None

    def test_a_pin_that_sees_no_tool_refuses(self):
        unit, _, _ = self._setup(mounted=False)
        gcmd = _build_gcmd({"EXTRUDER": "e1"})
        with pytest.raises(Exception):
            unit.cmd_AFC_SET_ACTIVE_TOOL(gcmd)
        gcmd.error.assert_called_once_with(
            "e1 is not mounted, the detection pin does not see it")
        assert unit.active_tool is None
        unit.afc.save_vars.assert_not_called()

    def test_a_tool_can_be_set_without_detection(self):
        unit, _, exts = self._setup(mounted=False)
        unit.has_detection = False
        unit.cmd_AFC_SET_ACTIVE_TOOL(_build_gcmd({"EXTRUDER": "e1"}))
        assert unit.active_tool is exts[1]
        assert unit.logger.messages == [("info", "my_tc tool e1 set as mounted")]

    def test_a_mounted_tool_becomes_active_and_is_activated_and_saved(self):
        unit, stepper, exts = self._setup()
        gcmd = _build_gcmd({"EXTRUDER": "e1"})
        unit.cmd_AFC_SET_ACTIVE_TOOL(gcmd)
        assert unit.active_tool is exts[1]
        assert unit.transform.tool is exts[1]
        stepper.sync_to_extruder.assert_called_once_with("extruder1")
        unit.afc.run_script.assert_called_once_with("ACTIVATE_EXTRUDER EXTRUDER=extruder1",
                                                    gcmd=gcmd)
        unit.afc.function.handle_activate_extruder.assert_called_once_with(0, gcmd=gcmd)
        unit.afc.save_vars.assert_called_once_with()
        assert unit.logger.messages == [("info", "my_tc tool e1 set as mounted")]

    def test_a_wrong_active_tool_is_replaced(self):
        unit, _, exts = self._setup()
        unit.active_tool = exts[0]
        unit.cmd_AFC_SET_ACTIVE_TOOL(_build_gcmd({"EXTRUDER": "e1"}))
        assert unit.active_tool is exts[1]
        assert unit.logger.messages == [("info", "my_tc tool e1 set as mounted")]

    def test_none_clears_the_active_tool_without_moving_the_motor(self):
        unit, stepper, exts = self._setup(mounted=False)
        unit.active_tool = exts[1]
        unit.transform.tool = exts[1]
        gcmd = _build_gcmd({"EXTRUDER": "None"})
        unit.cmd_AFC_SET_ACTIVE_TOOL(gcmd)
        assert unit.active_tool is None
        assert unit.transform.tool is None
        unit.gcode_move.reset_last_position.assert_called_once_with()
        stepper.sync_to_extruder.assert_not_called()
        unit.afc.run_script.assert_not_called()
        unit.afc.save_vars.assert_called_once_with()
        unit.afc.function.handle_activate_extruder.assert_called_once_with(0, gcmd=gcmd)
        assert unit.logger.messages == [("info", "my_tc no tool is mounted")]

    def test_none_is_refused_while_the_pin_sees_a_tool(self):
        unit, _, exts = self._setup(mounted=True)
        unit.active_tool = exts[0]
        gcmd = _build_gcmd({"EXTRUDER": "none"})
        with pytest.raises(Exception, match="A tool is mounted, the detection pin of my_tc"):
            unit.cmd_AFC_SET_ACTIVE_TOOL(gcmd)
        assert unit.active_tool is exts[0]
        unit.afc.save_vars.assert_not_called()
        assert unit.logger.messages == []

    def test_none_is_accepted_without_detection_even_if_the_default_says_mounted(self):
        unit, _, exts = self._setup(mounted=True)
        unit.has_detection = False
        unit.active_tool = exts[0]
        unit.cmd_AFC_SET_ACTIVE_TOOL(_build_gcmd({"EXTRUDER": "none"}))
        assert unit.active_tool is None
        assert unit.logger.messages == [("info", "my_tc no tool is mounted")]


class TestAfcAtcInheritedChecks:
    def test_the_backend_name_is_atc(self):
        assert AfcAtc.backend_name == "atc"

    def test_the_extruder_is_activated_after_the_pickup(self):
        assert AfcAtc.activate_after_pickup is True
        assert "activate_after_pickup" not in vars(AfcAtc)
        assert AfcAtc(_make_config_for_init()).activate_after_pickup is True

    def test_the_config_can_activate_the_extruder_before_the_pickup(self):
        unit = AfcAtc(_make_config_for_init(values={"activate_after_pickup": False}))
        assert unit.activate_after_pickup is False
        assert AfcAtc.activate_after_pickup is True

    def test_klipper_toolchanger_loaded_together_with_atc_raises(self):
        unit = _make_atc()
        unit.printer._objects["toolchanger"] = MagicMock()
        with pytest.raises(ConfigError) as exc:
            unit.handle_connect()
        assert str(exc.value) == (
            "[toolchanger] from klipper-toolchanger is loaded together with "
            "[AFC_Toolchanger my_tc] with backend: atc. This backend changes tools itself, "
            "remove the klipper-toolchanger sections or set backend: ktc to keep using "
            "klipper-toolchanger.")

    def test_a_tool_with_a_klipper_toolchanger_tool_raises(self):
        unit = _make_atc(values={"detection_pin": PIN})
        ext = _make_native_tool(unit, "e1", "extruder1", 1)
        ext.name = "extruder1"
        ext.tool = "tool T1"
        with pytest.raises(ConfigError) as exc:
            unit.handle_ready()
        assert str(exc.value) == (
            "[AFC_extruder extruder1] has a klipper-toolchanger 'tool' but "
            "[AFC_Toolchanger my_tc] does not use klipper-toolchanger. Remove the option, or "
            "set backend: ktc to keep using klipper-toolchanger.")


class TestAfcAtcNativeSwap:
    def _setup(self, tool_mounted=True, active=False, pin=PIN):
        values = {"detection_pin": pin} if pin else None
        unit = _make_atc(values=values)
        _with_stepper(unit)
        ext = _make_native_tool(unit, "e0", "extruder", 0)
        ext.fan_name = None
        lane = MagicMock()
        lane.extruder_obj = ext
        unit.tool_mounted = tool_mounted
        unit.function.in_print.return_value = False
        if active:
            unit.active_tool = ext
        unit.afc.gcode.run_script_from_command.reset_mock()
        # Real numbers for the position restore that a successful pickup runs
        unit.afc.z_hop = 0.0
        unit.afc.toolhead.get_status.return_value = {"axis_minimum": [-5.0, -5.0, -2.0, 0.0],
                                                     "axis_maximum": [350.0, 350.0, 300.0, 0.0]}
        unit.gcode_move.get_status.return_value = {"gcode_position": [0.0, 0.0, 0.0, 0.0],
                                                   "position": [0.0, 0.0, 0.0, 0.0],
                                                   "homing_origin": [0.0, 0.0, 0.0, 0.0]}
        unit.restore_gcode = MagicMock()
        return unit, ext, lane

    def test_pickup_with_an_unknown_tool_mounted_is_refused(self):
        unit, ext, lane = self._setup()
        gcmd = _build_gcmd()
        assert unit._native_swap(lane, gcmd, "XYZ") is False
        unit.afc.error.AFC_error.assert_called_once_with(
            "my_tc: a tool is mounted but AFC does not know which one. "
            "Dock it by hand before changing tools.", pause=False, gcmd=gcmd)
        assert unit.afc.gcode.run_script_from_command.call_count == 0
        assert unit.active_tool is None

    def test_the_refusal_pauses_a_print(self):
        unit, ext, lane = self._setup()
        unit.function.in_print.return_value = True
        unit._native_swap(lane, _build_gcmd(), "XYZ")
        assert unit.afc.error.AFC_error.call_args.kwargs["pause"] is True

    def test_pickup_goes_ahead_when_no_tool_is_mounted(self):
        unit, ext, lane = self._setup(tool_mounted=False)
        assert unit._native_swap(lane, _build_gcmd(), "XYZ") is True
        unit.afc.error.AFC_error.assert_not_called()
        assert unit.active_tool is ext

    def test_pickup_goes_ahead_when_AFC_knows_the_active_tool(self):
        unit, ext, lane = self._setup(active=True)
        other = _make_native_tool(unit, "e1", "extruder1", 1)
        other.fan_name = None
        lane.extruder_obj = other
        assert unit._native_swap(lane, _build_gcmd(), "XYZ") is True
        unit.afc.error.AFC_error.assert_not_called()
        assert unit.active_tool is other

    def test_pickup_goes_ahead_without_a_detection_pin(self):
        unit, ext, lane = self._setup(pin=None)
        assert unit.tool_mounted is True
        assert unit._native_swap(lane, _build_gcmd(), "XYZ") is True
        unit.afc.error.AFC_error.assert_not_called()
        assert unit.active_tool is ext

    def test_unselect_is_never_refused(self):
        unit, ext, lane = self._setup()
        assert unit._native_swap(None, _build_gcmd(), "XYZ") is True
        unit.afc.error.AFC_error.assert_not_called()


class TestAfcAtcMissedPickup:
    """A pickup the detection pin does not confirm must leave the previous tool docked."""

    def test_no_tool_counts_as_mounted(self):
        unit = _make_atc(values={"detection_pin": PIN})
        _with_stepper(unit)
        unit.has_detection = True
        unit.function.in_print.return_value = True
        unit.afc.toolhead.get_status.return_value = {"axis_minimum": [-5.0, -5.0, -2.0, 0.0],
                                                     "axis_maximum": [350.0, 350.0, 300.0, 0.0]}
        unit.gcode_move.get_status.return_value = {"gcode_position": [0.0, 0.0, 0.0, 0.0],
                                                   "position": [0.0, 0.0, 0.0, 0.0],
                                                   "homing_origin": [0.0, 0.0, 0.0, 0.0]}
        old = _make_native_tool(unit, "extruder", "extruder", 0)
        new = _make_native_tool(unit, "extruder3", "extruder3", 3)
        for tool in (old, new):
            tool.tool_obj = tool.park_detector_obj = None
            tool._is_active_tool = AFCExtruder._is_active_tool.__get__(tool)
        unit._set_active_tool(old)
        assert AFCExtruder.on_shuttle(old) is True
        lane = MagicMock()
        lane.extruder_obj = new

        def _dock(context):
            unit._handle_detect(1.0, True)
            return "dropoff"

        old.dropoff_gcode.render.side_effect = _dock
        gcmd = _build_gcmd()

        assert unit._native_swap(lane, gcmd, "XYZ") is False

        unit.afc.error.AFC_error.assert_called_once_with(
            f"Tool change failed on {unit.name}: Expected tool extruder3 mounted but the "
            "detection pin sees no tool mounted", pause=True, gcmd=gcmd)
        assert unit.active_tool is None
        assert AFCExtruder.on_shuttle(old) is False
        assert AFCExtruder.on_shuttle(new) is False
