"""Unit tests for installer/flag_install.py."""
from __future__ import annotations

import pytest

from installer import flag_install
from installer.actions import RealActions
from installer.platform_core.context import Context
from installer.platform_core.errors import InstallerExit
from installer.ui_menus.navigation import MenuDeps
from installer.ui_menus.state import MenuState
from installer.unit_registry.registry import UNIT_TYPES
from installer.unit_registry.selection import UnitSelection
from tests.installer.fakes import FakeCommandRunner, RecordingConsole, ScriptedPrompter


def unit(key):
    return next(item for item in UNIT_TYPES if item.key == key)


@pytest.fixture
def make(printer_tree):
    """Build a menu state and deps on the throwaway printer with the given flags."""
    def build(flags, answers=()):
        ctx = Context.create(afc_path=printer_tree.afc_path, home=printer_tree.home,
                             test_mode=True)
        ctx.answers = dict(flags)
        console = RecordingConsole()
        prompter = ScriptedPrompter(answers)
        actions = RealActions(console, prompter, FakeCommandRunner())
        return (MenuState(ctx=ctx, selection=UnitSelection()),
                MenuDeps(console, prompter, None, actions))
    return build


def errors(deps):
    return [text for kind, text in deps.console.messages if kind == "ERROR"]


def refused(function, state, deps, *args):
    """Run a function expected to stop the installer and return its error messages."""
    with pytest.raises(InstallerExit) as stopped:
        function(state, deps, *args)
    assert stopped.value.code == 1
    return errors(deps)


def install(make, flags, answers=()):
    state, deps = make(flags, answers)
    with pytest.raises(InstallerExit) as done:
        flag_install.run_flag_install(state, deps)
    assert done.value.code == 0
    return state, deps


CFS_FLAGS = {"unit": "CFS", "sensor-pin": "nozzle_mcu:PA10"}


class TestToolheadValues:
    def test_each_toolhead_value_names_a_toolhead_choice(self):
        assert flag_install._TOOLHEAD == {"sensor": "Sensor", "ramming": "Ramming"}


class TestFail:
    def test_prints_and_exits(self, make):
        _, deps = make({})
        with pytest.raises(InstallerExit) as stopped:
            flag_install._fail(deps, "nope")
        assert stopped.value.code == 1
        assert deps.console.messages == [("ERROR", "nope")]


class TestFindUnit:
    def test_by_key(self, make):
        _, deps = make({})
        assert flag_install._find_unit(deps, "CFS").display_name == "Creality CFS"
        assert deps.console.messages == []

    def test_unknown_key(self, make):
        _, deps = make({})
        with pytest.raises(InstallerExit):
            flag_install._find_unit(deps, "cfs")
        keys = ", ".join(item.key for item in UNIT_TYPES)
        assert errors(deps) == [f"Unknown unit 'cfs'. Choose one of: {keys}"]


class TestUnitFlags:
    def test_every_flag_some_unit_declares(self):
        assert flag_install._unit_flags() == {"board", "motor", "lanes", "tools", "ace-type"}


class TestApplyUnitFlags:
    def test_sets_attributes(self, make):
        state, deps = make({"board": "SLB", "lanes": "3"})
        flag_install._apply_unit_flags(state, deps, unit("EMU"))
        assert (state.selection.emu_board_type, state.selection.emu_num_lanes) == ("SLB", 3)

    @pytest.mark.parametrize("key,flags,attrs", [
        ("HTLF", {"board": "MMB_1.0"}, {"htlf_board_type": "MMB_1.0"}),
        ("NightOwl", {"board": "OWLFC_Mini"}, {"nightowl_board_type": "OWLFC_Mini"}),
        ("Claymore", {"board": "AFC_Lite"}, {"claymore_board_type": "AFC_Lite"}),
        ("QuattroBox", {"board": "MMB_1.1", "motor": "NEMA_17"},
         {"qb_board_type": "MMB_1.1", "qb_motor_type": "NEMA_17"}),
        ("ACE", {"ace-type": "V2_Pro"}, {"ace_unit_type": "V2_Pro"}),
        ("ATC", {"board": "None", "tools": "6"}, {"atc_board_type": "None", "atc_tools": 6}),
    ])
    def test_sets_what_the_unit_declares(self, make, key, flags, attrs):
        state, deps = make(flags)
        flag_install._apply_unit_flags(state, deps, unit(key))
        for attr, value in attrs.items():
            assert getattr(state.selection, attr) == value

    @pytest.mark.parametrize("tools", ["0", "100", "two", ""])
    def test_a_tool_count_out_of_range(self, make, tools):
        state, deps = make({"tools": tools})
        assert refused(flag_install._apply_unit_flags, state, deps, unit("ATC")) == [
            "--tools for ATC must be a whole number from 1 to 99"]
        assert state.selection.atc_tools == 1

    def test_no_flags_keeps_defaults(self, make):
        state, deps = make({})
        flag_install._apply_unit_flags(state, deps, unit("QuattroBox"))
        assert state.selection == UnitSelection()

    def test_flags_that_no_unit_declares_are_left_alone(self, make):
        state, deps = make({"unit": "HTLF", "name": "x", "buffer": "None"})
        flag_install._apply_unit_flags(state, deps, unit("HTLF"))
        assert state.selection == UnitSelection()
        assert deps.console.messages == []

    def test_flag_for_another_unit(self, make):
        state, deps = make({"motor": "NEMA_17"})
        assert refused(flag_install._apply_unit_flags, state, deps, unit("HTLF")) == [
            "--motor does not apply to HTLF."]

    def test_value_not_offered(self, make):
        state, deps = make({"board": "ERB"})
        assert refused(flag_install._apply_unit_flags, state, deps, unit("QuattroBox")) == [
            "--board for QuattroBox must be one of: MMB_1.0, MMB_1.1, MMB_2.0"]
        assert state.selection == UnitSelection()

    @pytest.mark.parametrize("flags", [{"board": "EMB_C", "lanes": "8"},
                                       {"lanes": "8", "board": "EMB_C"},
                                       {"lanes": "1", "board": "EMB_C"}])
    def test_emb_c_lane_limit(self, make, flags):
        state, deps = make(flags)
        assert refused(flag_install._apply_unit_flags, state, deps, unit("EMU")) == [
            "--lanes for EMU must be one of: 2, 3, 4, 5"]

    @pytest.mark.parametrize("flags", [{"board": "EMB_C"}, {"board": "EMB_C", "lanes": "2"},
                                       {"lanes": "3", "board": "EMB_C"},
                                       {"board": "EBB", "lanes": "8"}])
    def test_allowed_lanes(self, make, flags):
        state, deps = make(flags)
        flag_install._apply_unit_flags(state, deps, unit("EMU"))
        assert state.selection.emu_board_type == flags["board"]
        assert state.selection.emu_num_lanes == int(flags.get("lanes", 5))


class TestApplyExtruder:
    def test_absent(self, make):
        state, deps = make({})
        flag_install._apply_extruder(state, deps)
        assert state.selection.extruder == "extruder"

    def test_known(self, make, printer_tree):
        printer_tree.printer_cfg.write_text("[extruder]\n[extruder1]\n")
        state, deps = make({"extruder": "extruder1"})
        flag_install._apply_extruder(state, deps)
        assert state.selection.extruder == "extruder1"

    def test_unknown(self, make, printer_tree):
        printer_tree.printer_cfg.write_text("[extruder]\n")
        state, deps = make({"extruder": "left"})
        assert refused(flag_install._apply_extruder, state, deps) == [
            "--extruder must be one of: extruder"]


class TestApplyName:
    def test_absent(self, make):
        state, deps = make({})
        flag_install._apply_name(state, deps)
        assert (state.selection.unit_name, state.selection.turtle_renamed) == ("Turtle_1", False)

    def test_valid(self, make):
        state, deps = make({"name": "Box_2"})
        flag_install._apply_name(state, deps)
        assert (state.selection.unit_name, state.selection.turtle_renamed) == ("Box_2", True)

    def test_invalid(self, make):
        state, deps = make({"name": "a b"})
        assert refused(flag_install._apply_name, state, deps) == [
            "'a b' is not a valid unit name: use up to 24 of a-z, A-Z, 0-9, - and _"]


class TestCheckBuffer:
    def test_offered(self, make):
        _, deps = make({})
        flag_install._check_buffer(deps, unit("ACE"), "Internal")
        assert deps.console.messages == []

    def test_not_offered(self, make):
        _, deps = make({})
        with pytest.raises(InstallerExit):
            flag_install._check_buffer(deps, unit("OpenAMS"), "TurtleNeck")
        assert errors(deps) == ["--buffer for OpenAMS must be one of: None, Compensator, FPS_PSF"]


class TestApplySensorAndBuffer:
    def run(self, make, key, flags):
        state, deps = make(flags)
        unit(key).on_select(state.selection)
        flag_install._apply_sensor_and_buffer(state, deps, unit(key))
        return state.selection, deps

    def test_sensor(self, make):
        sel, deps = self.run(make, "HTLF", {"toolhead": "sensor", "sensor-pin": "PA10"})
        assert (sel.toolhead_sensor, sel.buffer_type) == ("Sensor", "None")
        assert sel.toolhead_sensor_pin == "Unknown"
        assert deps.prompter.prompts == []

    def test_ramming_with_buffer(self, make):
        sel, deps = self.run(make, "HTLF", {"toolhead": "ramming", "buffer": "FPS_PSF"})
        assert sel.buffer_type == "FPS_PSF"
        assert deps.prompter.prompts == []

    def test_no_flags_keeps_the_unit_defaults(self, make):
        sel, deps = self.run(make, "HTLF", {})
        assert (sel.toolhead_sensor, sel.buffer_type) == ("Ramming", "Unknown")
        assert deps.prompter.prompts == []

    def test_back_to_ramming(self, make):
        state, deps = make({"toolhead": "ramming", "buffer": "TurtleNeck"})
        state.selection.toolhead_sensor = "Sensor"
        flag_install._apply_sensor_and_buffer(state, deps, unit("HTLF"))
        assert state.selection.toolhead_sensor == "Ramming"

    @pytest.mark.parametrize("key,flags,message", [
        ("CFS", {"toolhead": "ramming"}, "CFS always uses a toolhead sensor."),
        ("CFS", {"buffer": "TurtleNeck"}, "CFS has no buffer choice."),
        ("HTLF", {"buffer": "None"}, "Ramming requires a buffer."),
        ("HTLF", {"buffer": "TurtleNeck", "sensor-pin": "PA10"},
         "--sensor-pin needs --toolhead sensor."),
    ])
    def test_refusals(self, make, key, flags, message):
        state, deps = make(flags)
        unit(key).on_select(state.selection)
        assert refused(flag_install._apply_sensor_and_buffer, state, deps, unit(key)) == [message]

    def test_sensor_may_have_no_buffer(self, make):
        sel, _ = self.run(make, "HTLF",
                          {"toolhead": "sensor", "buffer": "None", "sensor-pin": "PA10"})
        assert sel.buffer_type == "None"


class TestAskSensorAndBuffer:
    BUFFER_PROMPT = ("Ramming requires a buffer type (TurtleNeck, TurtleNeckV2, "
                     "TurtleNeck2Remastered, Compensator, FPS_PSF): ")

    def run(self, make, key, flags, answers=()):
        state, deps = make(flags, answers)
        unit(key).on_select(state.selection)
        flag_install._apply_sensor_and_buffer(state, deps, unit(key))
        flag_install._ask_sensor_and_buffer(state, deps, unit(key))
        return state.selection, deps

    def test_given_pin_is_not_asked_for(self, make):
        sel, deps = self.run(make, "HTLF", {"toolhead": "sensor", "sensor-pin": "PA10"})
        assert (sel.toolhead_sensor_pin, sel.buffer_type) == ("PA10", "None")
        assert deps.prompter.prompts == []

    def test_asks_for_the_pin(self, make):
        sel, deps = self.run(make, "CFS", {}, ["PA10"])
        assert sel.toolhead_sensor_pin == "PA10"
        assert deps.prompter.prompts == [flag_install._PIN_PROMPT]

    def test_asks_for_the_pin_until_given(self, make):
        sel, deps = self.run(make, "CFS", {}, ["  ", " PA10 "])
        assert sel.toolhead_sensor_pin == "PA10"
        assert deps.prompter.prompts == [flag_install._PIN_PROMPT] * 2

    def test_pin_end_of_input(self, make):
        with pytest.raises(InstallerExit) as stopped:
            self.run(make, "CFS", {})
        assert stopped.value.code == 1

    def test_ramming_asks_for_the_buffer_until_valid(self, make):
        sel, deps = self.run(make, "HTLF", {}, ["None", "bad", " TurtleNeck "])
        assert (sel.toolhead_sensor, sel.buffer_type) == ("Ramming", "TurtleNeck")
        assert deps.prompter.prompts == [self.BUFFER_PROMPT] * 3

    def test_buffer_end_of_input(self, make):
        with pytest.raises(InstallerExit) as stopped:
            self.run(make, "HTLF", {})
        assert stopped.value.code == 1

    def test_ramming_with_a_buffer_does_not_ask(self, make):
        sel, deps = self.run(make, "HTLF", {"toolhead": "ramming", "buffer": "FPS_PSF"})
        assert sel.buffer_type == "FPS_PSF"
        assert deps.prompter.prompts == []

    def test_a_unit_without_a_buffer_choice_does_not_ask(self, make):
        state, deps = make({})
        sel = state.selection
        sel.toolhead_sensor, sel.buffer_type = "Ramming", "Unknown"
        flag_install._ask_sensor_and_buffer(state, deps, unit("OpenAMS"))
        assert sel.buffer_type == "Unknown"
        assert deps.prompter.prompts == []

    def test_a_toolhead_sensor_does_not_ask_for_a_buffer(self, make):
        state, deps = make({"sensor-pin": "PA10"})
        sel = state.selection
        sel.toolhead_sensor, sel.buffer_type = "Sensor", "None"
        flag_install._ask_sensor_and_buffer(state, deps, unit("HTLF"))
        assert (sel.buffer_type, sel.toolhead_sensor_pin) == ("None", "PA10")
        assert deps.prompter.prompts == []


class TestInstallFirst:
    def test_installs_cfs_without_questions(self, make):
        state, deps = make({**CFS_FLAGS, "kick": "off", "hub-cutter": "on"})
        flag_install._install_first(state, deps, unit("CFS"))
        assert deps.prompter.prompts == []
        assert (state.selection.installation_type, state.selection.unit_name) == (
            "Creality CFS", "CFS_1")
        assert (state.toggles["kick_macro"], state.toggles["hub_cutter"],
                state.toggles["park_macro"]) == (False, True, True)
        assert (state.ctx.afc_config_dir / "AFC_CFS_1.cfg").is_file()
        assert "nozzle_mcu:PA10" in (state.ctx.afc_config_dir / "AFC_Hardware.cfg").read_text()
        assert state.ctx.files_updated_or_installed

    @pytest.mark.parametrize("key,flags,message", [
        ("CFS", {"share-buffer": "x"}, "--share-buffer needs --additional."),
        ("CFS", {"box-uid": "x"}, "--box-uid needs --additional."),
        ("CFS", {"name": "x"}, "--name does not apply to a first install of CFS."),
    ])
    def test_refusals_install_nothing(self, make, key, flags, message):
        state, deps = make(flags)
        assert refused(flag_install._install_first, state, deps, unit(key)) == [message]
        assert not state.ctx.afc_config_dir.exists()

    def test_name_where_the_menu_offers_one(self, make):
        state, deps = make({"name": "Box", "buffer": "TurtleNeck"},
                           ["", ""])
        flag_install._install_first(state, deps, unit("BoxTurtle_4Lane"))
        assert state.selection.unit_name == "Box"


class TestApplyAdditionalBuffer:
    def test_absent(self, make):
        state, deps = make({})
        flag_install._apply_additional_buffer(state, deps, unit("HTLF"))
        assert state.selection.additional_buffer_type == "None"

    def test_own_buffer(self, make):
        state, deps = make({"buffer": "Compensator"})
        flag_install._apply_additional_buffer(state, deps, unit("HTLF"))
        assert state.selection.additional_buffer_type == "Compensator"

    @pytest.mark.parametrize("extra", [{}, {"buffer": "None"}])
    def test_shared_buffer(self, make, extra):
        state, deps = make({"share-buffer": "TN", **extra})
        state.ctx.afc_config_dir.mkdir()
        (state.ctx.afc_config_dir / "AFC_x.cfg").write_text("[AFC_buffer TN]\n")
        state.selection.additional_buffer_type = "TurtleNeck"
        flag_install._apply_additional_buffer(state, deps, unit("HTLF"))
        assert state.selection.additional_buffer_type == "None"

    @pytest.mark.parametrize("key,flags,message", [
        ("ViViD", {"buffer": "None"}, "ViViD has no buffer choice."),
        ("HTLF", {"share-buffer": "TN", "buffer": "TurtleNeck"},
         "--share-buffer cannot be used with a unit's own --buffer."),
        ("HTLF", {"share-buffer": "TN"}, "--share-buffer must be one of: "),
    ])
    def test_refusals(self, make, key, flags, message):
        state, deps = make(flags)
        assert refused(flag_install._apply_additional_buffer, state, deps,
                       unit(key)) == [message]


class TestInstallAdditional:
    def test_adds_a_cfs_box(self, make):
        install(make, CFS_FLAGS)
        uid = "0123456789abcdef01234567"
        state, deps = make({"unit": "CFS", "additional": "", "name": "CFS_2", "box-uid": uid})
        flag_install._install_additional(state, deps, unit("CFS"))
        assert deps.prompter.prompts == []
        assert (state.ctx.afc_config_dir / "AFC_CFS_2.cfg").is_file()
        assert uid in (state.ctx.afc_config_dir / "AFC_CFS_1.cfg").read_text()

    def test_adds_an_atc(self, make):
        install(make, CFS_FLAGS)
        state, deps = make({"unit": "ATC", "additional": "", "name": "Rack", "tools": "3",
                            "board": "None"})
        flag_install._install_additional(state, deps, unit("ATC"))
        assert deps.prompter.prompts == []
        text = (state.ctx.afc_config_dir / "AFC_Rack.cfg").read_text()
        assert text.count("toolchanger_unit: Rack\n") == 3
        assert state.selection.atc_tools == 3

    def test_adds_an_atc_next_to_a_boxturtle_with_the_default_name(self, make):
        install(make, {"unit": "BoxTurtle_4Lane", "toolhead": "sensor", "sensor-pin": "PA1"})
        state, deps = make({"unit": "ATC", "additional": "", "board": "None"})
        assert (state.ctx.afc_config_dir / "AFC_Turtle_1.cfg").is_file()
        flag_install._install_additional(state, deps, unit("ATC"))
        assert state.selection.unit_name == "Tools_1"
        assert (state.ctx.afc_config_dir / "AFC_Tools_1.cfg").is_file()

    def test_a_second_toolchanger_is_refused(self, make):
        install(make, {"unit": "ATC", "board": "None"})
        state, deps = make({"unit": "ATC", "additional": ""})
        assert refused(flag_install._install_additional, state, deps, unit("ATC")) == [
            "Toolchanger Tools is already installed, only one is supported."]

    def test_an_atc_named_like_the_hydra_file_writes_nothing(self, make):
        install(make, CFS_FLAGS)
        state, deps = make({"unit": "ATC", "additional": "", "name": "Hydra"})
        assert refused(flag_install._install_additional, state, deps, unit("ATC")) == [
            "The name Hydra is used by the Hydra board file, please choose another name."]
        assert not (state.ctx.afc_config_dir / "AFC_Hydra.cfg").exists()

    def test_name_in_use(self, make):
        install(make, CFS_FLAGS)
        state, deps = make({"unit": "CFS", "additional": "", "name": "CFS_1"})
        assert refused(flag_install._install_additional, state, deps, unit("CFS")) == [
            "Unit CFS_1 already exists, please enter a unique unit name."]

    @pytest.mark.parametrize("key,flags,message", [
        ("CFS", {"kick": "off"}, "--kick only applies to a first install."),
        ("HTLF", {"box-uid": "x"}, "--box-uid only applies to CFS."),
    ])
    def test_refusals(self, make, key, flags, message):
        state, deps = make(flags)
        assert refused(flag_install._install_additional, state, deps, unit(key)) == [message]

    def test_needs_an_existing_install(self, make):
        state, deps = make({})
        assert refused(flag_install._install_additional, state, deps, unit("CFS")) == [
            f"No existing unit installation found in {state.ctx.afc_config_dir}."]

    def test_a_full_chain_is_refused(self, make):
        install(make, CFS_FLAGS)
        install(make, {"unit": "CFS", "additional": "", "name": "CFS_2"},
                ["0123456789abcdef01234567"])
        install(make, {"unit": "CFS", "additional": "", "name": "CFS_3"})
        install(make, {"unit": "CFS", "additional": "", "name": "CFS_4"})
        state, deps = make({"unit": "CFS", "additional": "", "name": "CFS_5"})
        assert refused(flag_install._install_additional, state, deps, unit("CFS")) == [
            "A CFS chain takes at most 4 boxes."]
        assert not (state.ctx.afc_config_dir / "AFC_CFS_5.cfg").exists()


class TestRunFlagInstall:
    def test_first_install_shows_the_message_and_exits(self, make):
        state, deps = install(make, CFS_FLAGS)
        assert deps.console.written == [f"{state.message}\n"]

    def test_additional_install(self, make):
        install(make, CFS_FLAGS)
        state, _ = install(make, {"unit": "CFS", "additional": "", "name": "CFS_2"},
                           ["0123456789abcdef01234567"])
        assert (state.ctx.afc_config_dir / "AFC_CFS_2.cfg").is_file()

    def test_existing_files_follow_the_flag(self, make):
        install(make, CFS_FLAGS)
        state, deps = install(make, {**CFS_FLAGS, "existing": "s"})
        assert deps.prompter.prompts == []
