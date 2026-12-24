from pathlib import Path
from typing import List, Sequence

import pytest

from installer.cli import LONG_FLAGS
from installer.platform_core.context import Context
from installer.platform_core.errors import InstallerExit
from installer.unit_registry.base import UnitType
from installer.unit_registry.options import (
    EMU_BOARD_TYPES,
    EMU_EMB_C_LANE_OPTIONS,
    EMU_LANE_OPTIONS,
    ChoiceOption,
    EmuBoardOption,
    EmuLaneOption,
    NameOption,
    NumberOption,
    UnitOption,
)
from installer.unit_registry.registry import UNIT_TYPES, unit_for
from installer.unit_registry.selection import UnitSelection
from installer.unit_registry.units.openams import OpenAms
from installer.unit_registry.units.vivid import Vivid
from tests.installer.fakes import RecordingConsole, ScriptedPrompter


def make_ctx(tmp_path: Path) -> Context:
    return Context.create(afc_path=tmp_path / "afc", home=tmp_path)


def activate(
    option: UnitOption, tmp_path: Path, sel: UnitSelection, answers: Sequence[str] = ()
) -> str:
    return option.activate(
        make_ctx(tmp_path), RecordingConsole(), ScriptedPrompter(answers), sel  # type: ignore
    )


class TestChoiceOption:
    def option(self) -> ChoiceOption:
        return ChoiceOption("Thing", "htlf_board_type", ("a", "b", "c"))

    def test_value_is_the_current_attribute_text(self) -> None:
        sel = UnitSelection(htlf_board_type="b")
        assert self.option().value(sel) == "b"

    def test_it_has_no_flag_unless_given_one(self) -> None:
        assert self.option().flag == ""
        assert ChoiceOption("Thing", "htlf_board_type", ("a",), flag="board").flag == "board"

    def test_choices_for_is_every_choice(self) -> None:
        assert self.option().choices_for(UnitSelection()) == ("a", "b", "c")

    def test_activate_steps_to_the_next_choice_and_reports_it(self, tmp_path: Path) -> None:
        sel = UnitSelection(htlf_board_type="a")
        assert activate(self.option(), tmp_path, sel) == "Thing: b"
        assert sel.htlf_board_type == "b"

    def test_it_wraps_around_after_the_last_choice(self, tmp_path: Path) -> None:
        sel = UnitSelection(htlf_board_type="c")
        assert activate(self.option(), tmp_path, sel) == "Thing: a"
        assert sel.htlf_board_type == "a"

    def test_an_unknown_current_value_restarts_at_the_first_choice(
        self, tmp_path: Path
    ) -> None:
        sel = UnitSelection(htlf_board_type="zzz")
        activate(self.option(), tmp_path, sel)
        assert sel.htlf_board_type == "a"

    def test_a_single_choice_stays_put(self, tmp_path: Path) -> None:
        sel = UnitSelection(claymore_board_type="AFC_Lite")
        option = ChoiceOption("Board", "claymore_board_type", ("AFC_Lite",))
        assert activate(option, tmp_path, sel) == "Board: AFC_Lite"

    def test_cast_converts_the_stored_value_only(self, tmp_path: Path) -> None:
        sel = UnitSelection(emu_num_lanes=8)
        option = ChoiceOption("Lanes", "emu_num_lanes", ("1", "2", "8"), cast=int)
        assert option.value(sel) == "8"
        assert activate(option, tmp_path, sel) == "Lanes: 1"
        assert sel.emu_num_lanes == 1
        assert isinstance(sel.emu_num_lanes, int)


class TestEmuLaneOptionActivate:
    @pytest.mark.parametrize("board,current,expected", [
        ("EBB", 8, 1), ("SLB", 5, 6), ("EMB_C", 2, 3), ("EMB_C", 3, 4),
        ("EMB_C", 4, 5), ("EMB_C", 5, 2), ("EMB_C", 1, 2), ("EMB_C", 8, 2),
    ])
    def test_cycles_only_supported_counts(
        self, tmp_path: Path, board: str, current: int, expected: int
    ) -> None:
        option = EmuLaneOption("EMU Lane Count", "emu_num_lanes", EMU_LANE_OPTIONS, cast=int)
        sel = UnitSelection(emu_board_type=board, emu_num_lanes=current)
        assert activate(option, tmp_path, sel) == f"EMU Lane Count: {expected}"
        assert sel.emu_num_lanes == expected
        assert isinstance(sel.emu_num_lanes, int)
        choices = {"EBB": EMU_LANE_OPTIONS, "SLB": EMU_LANE_OPTIONS,
                   "EMB_C": EMU_EMB_C_LANE_OPTIONS}
        assert option.choices == choices[board]

    def test_reusing_the_option_after_a_board_change_restores_all_counts(
        self, tmp_path: Path
    ) -> None:
        option = EmuLaneOption("EMU Lane Count", "emu_num_lanes", EMU_LANE_OPTIONS, cast=int)
        sel = UnitSelection(emu_board_type="EMB_C", emu_num_lanes=5)
        assert activate(option, tmp_path, sel) == "EMU Lane Count: 2"
        assert sel.emu_num_lanes == 2
        assert option.choices == EMU_EMB_C_LANE_OPTIONS
        sel.emu_board_type = "SLB"
        sel.emu_num_lanes = 5
        assert activate(option, tmp_path, sel) == "EMU Lane Count: 6"
        assert sel.emu_num_lanes == 6
        assert option.choices == EMU_LANE_OPTIONS


class TestEmuLaneOptionChoicesFor:
    @pytest.mark.parametrize("board,expected", [
        ("EBB", ("1", "2", "3", "4", "5", "6", "7", "8")),
        ("SLB", ("1", "2", "3", "4", "5", "6", "7", "8")),
        ("EMB_C", ("2", "3", "4", "5")),
    ])
    def test_counts_the_board_supports(self, board: str, expected: tuple) -> None:  # type: ignore
        option = EmuLaneOption("EMU Lane Count", "emu_num_lanes", EMU_LANE_OPTIONS, cast=int)
        assert option.choices_for(UnitSelection(emu_board_type=board)) == expected

    def test_the_option_keeps_its_own_choices(self) -> None:
        option = EmuLaneOption("EMU Lane Count", "emu_num_lanes", EMU_LANE_OPTIONS, cast=int)
        option.choices_for(UnitSelection(emu_board_type="EMB_C"))
        assert option.choices == EMU_LANE_OPTIONS


class TestEmuBoardOptionActivate:
    @pytest.mark.parametrize("additional", [False, True])
    @pytest.mark.parametrize("current,lanes,board,expected_lanes,buffer,additional_buffer", [
        ("EBB", 8, "SLB", 8, "TurtleNeck", "None"),
        ("SLB", 1, "EMB_C", 2, "Unknown", "None"),
        ("SLB", 2, "EMB_C", 2, "TurtleNeck", "TurtleNeck"),
        ("SLB", 3, "EMB_C", 3, "FPS_PSF", "FPS_PSF"),
        ("SLB", 4, "EMB_C", 4, "None", "None"),
        ("SLB", 5, "EMB_C", 5, "TurtleNeckV2", "TurtleNeckV2"),
        ("SLB", 8, "EMB_C", 5, "TurtleNeck", "None"),
        ("EMB_C", 4, "EBB", 4, "TurtleNeck", "None"),
    ])
    def test_limits_emb_c_lanes_without_changing_buffer_choices(
        self, tmp_path: Path, additional: bool, current: str, lanes: int, board: str,
        expected_lanes: int, buffer: str, additional_buffer: str,
    ) -> None:
        option = EmuBoardOption("EMU Board Type", "emu_board_type", EMU_BOARD_TYPES)
        sel = UnitSelection(emu_board_type=current, emu_num_lanes=lanes,
                            is_additional_unit=additional, buffer_type=buffer,
                            additional_buffer_type=additional_buffer)
        assert activate(option, tmp_path, sel) == f"EMU Board Type: {board}"
        assert sel.emu_board_type == board
        assert sel.emu_num_lanes == expected_lanes
        assert sel.buffer_type == buffer
        assert sel.additional_buffer_type == additional_buffer
        assert sel.is_additional_unit is additional


class TestNumberOptionValue:
    def test_it_is_the_current_number_as_text(self) -> None:
        option = NumberOption("Count", "atc_tools", 2, 12)
        assert option.value(UnitSelection(atc_tools=7)) == "7"


class TestNumberOptionAllows:
    @pytest.mark.parametrize("answer,expected", [
        ("", False), ("2", True), ("12", True), ("03", True),
        ("1", False), ("13", False), ("-3", False), ("3.5", False), ("abc", False),
        ("\u0663", False),
    ])
    def test_only_a_whole_number_in_range(self, answer: str, expected: bool) -> None:
        option = NumberOption("Count", "atc_tools", 2, 12)
        assert option.allows(UnitSelection(), answer) is expected


class TestNumberOptionStore:
    @pytest.mark.parametrize("answer,expected", [("12", 12), ("13", 4), ("abc", 4), ("", 4)])
    def test_only_an_allowed_number_is_stored(self, answer: str, expected: int) -> None:
        sel = UnitSelection(atc_tools=4)
        NumberOption("Count", "atc_tools", 2, 12).store(sel, answer)
        assert sel.atc_tools == expected
        assert isinstance(sel.atc_tools, int)


class TestNumberOptionAllowedText:
    def test_it_names_the_range(self) -> None:
        option = NumberOption("Count", "atc_tools", 2, 12)
        assert option.allowed_text(UnitSelection()) == "a whole number from 2 to 12"


class TestNumberOptionFlag:
    def test_it_has_no_flag_unless_given_one(self) -> None:
        assert NumberOption("Count", "atc_tools", 2, 12).flag == ""
        assert NumberOption("Count", "atc_tools", 2, 12, flag="tools").flag == "tools"


class TestChoiceOptionStore:
    @pytest.mark.parametrize("answer,expected", [("2", 2), ("9", 5)])
    def test_only_one_of_the_choices_is_stored(self, answer: str, expected: int) -> None:
        sel = UnitSelection(emu_num_lanes=5)
        ChoiceOption("Lanes", "emu_num_lanes", ("1", "2"), cast=int).store(sel, answer)
        assert sel.emu_num_lanes == expected
        assert isinstance(sel.emu_num_lanes, int)


class TestChoiceOptionAllows:
    @pytest.mark.parametrize("board,expected", [("EBB", True), ("EMB_C", False)])
    def test_it_follows_the_choices_already_made(self, board: str, expected: bool) -> None:
        option = EmuLaneOption("Lanes", "emu_num_lanes", EMU_LANE_OPTIONS, cast=int)
        assert option.allows(UnitSelection(emu_board_type=board), "8") is expected


class TestChoiceOptionAllowedText:
    def test_it_lists_the_choices(self) -> None:
        option = ChoiceOption("Thing", "htlf_board_type", ("a", "b"))
        assert option.allowed_text(UnitSelection()) == "one of: a, b"


class TestNumberOptionActivate:
    PROMPT = "Enter Count (2-12, press enter to keep 4): "

    def run(self, tmp_path: Path, answers: Sequence[str]):  # type: ignore[no-untyped-def]
        sel = UnitSelection(atc_tools=4)
        console, prompter = RecordingConsole(), ScriptedPrompter(answers)
        message = NumberOption("Count", "atc_tools", 2, 12).activate(
            make_ctx(tmp_path), console, prompter, sel  # type: ignore[arg-type]
        )
        return sel, console, prompter, message

    def test_the_typed_number_is_stored(self, tmp_path: Path) -> None:
        sel, console, prompter, message = self.run(tmp_path, [" 10 "])
        assert sel.atc_tools == 10
        assert isinstance(sel.atc_tools, int)
        assert message == "Count: 10"
        assert prompter.prompts == [self.PROMPT]
        assert console.messages == []

    def test_an_empty_answer_keeps_the_current_number(self, tmp_path: Path) -> None:
        sel, console, prompter, message = self.run(tmp_path, [""])
        assert sel.atc_tools == 4
        assert message == "Count: 4"
        assert prompter.prompts == [self.PROMPT]
        assert console.messages == []

    def test_a_rejected_answer_is_explained_and_asked_again(self, tmp_path: Path) -> None:
        sel, console, prompter, message = self.run(tmp_path, ["13", "abc", "5"])
        assert sel.atc_tools == 5
        assert message == "Count: 5"
        assert prompter.prompts == [self.PROMPT] * 3
        assert console.messages == [
            ("WARNING", "Invalid input. Enter a whole number from 2 to 12.")] * 2

    def test_end_of_input_stops_the_installer(self, tmp_path: Path) -> None:
        with pytest.raises(InstallerExit) as stopped:
            self.run(tmp_path, [])
        assert stopped.value.code == 1


class TestNameOption:
    def test_the_first_unit_prompt(self, tmp_path: Path) -> None:
        sel = UnitSelection(installation_type="HTLF")
        console, prompter = RecordingConsole(), ScriptedPrompter(["MyUnit"])
        message = NameOption("HTLF Name").activate(
            make_ctx(tmp_path), console, prompter, sel  # type: ignore[arg-type]
        )
        assert prompter.prompts == ["Enter name for unit (Default: HTLF_1): "]
        assert (sel.unit_name, message) == ("MyUnit", "Naming unit MyUnit")

    def test_an_empty_answer_takes_the_unit_types_default_name(self, tmp_path: Path) -> None:
        sel = UnitSelection(installation_type="HTLF", unit_name="Other")
        NameOption("HTLF Name").activate(
            make_ctx(tmp_path), RecordingConsole(), ScriptedPrompter([""]), sel  # type: ignore
        )
        assert sel.unit_name == "HTLF_1"

    def test_an_unknown_type_falls_back_to_turtle_1(self, tmp_path: Path) -> None:
        sel = UnitSelection(installation_type="Mystery", unit_name="Other")
        prompter = ScriptedPrompter([""])
        NameOption("X Name").activate(
            make_ctx(tmp_path), RecordingConsole(), prompter, sel  # type: ignore[arg-type]
        )
        assert prompter.prompts == ["Enter name for unit (Default: Turtle_1): "]
        assert sel.unit_name == "Turtle_1"

    def test_the_additional_prompt_offers_the_lowest_free_name(self, tmp_path: Path) -> None:
        sel = UnitSelection(installation_type="HTLF")
        prompter = ScriptedPrompter([""])
        NameOption("HTLF Name", additional_prompt=True).activate(
            make_ctx(tmp_path), RecordingConsole(), prompter, sel  # type: ignore[arg-type]
        )
        assert prompter.prompts == ["Enter name for unit (Default: HTLF_1): "]
        assert sel.unit_name == "HTLF_1"

    def test_value_is_the_unit_name(self) -> None:
        assert NameOption("X").value(UnitSelection(unit_name="Abc")) == "Abc"


class TestUnitTypeDefaults:
    def test_a_type_without_options_lists_none(self) -> None:
        class Plain(UnitType):
            display_name = "Plain"
            key = "Plain"
            additional_name_prefix = "Plain"

            def copy_files(self, ctx, console, prompter, sel) -> None:  # type: ignore
                pass

        assert Plain().install_options() == []
        assert Plain().additional_options() == []
        assert Plain().additional_message(None, UnitSelection()) is None  # type: ignore

    @pytest.mark.parametrize("unit", UNIT_TYPES, ids=[u.key for u in UNIT_TYPES])
    def test_buffer_selectable_and_ramming_wording(self, unit) -> None:  # type: ignore
        no_choice = unit.key in ("ViViD", "OpenAMS", "CFS", "ATC")
        assert unit.buffer_selectable is not no_choice
        expected = "an FPS Board" if unit.key == "OpenAMS" else "a TurtleNeck buffer"
        assert unit.ramming_hardware == expected


class PlainUnit(UnitType):
    display_name = "Plain"
    key = "Plain"
    additional_name_prefix = "Plain"

    def copy_files(self, ctx, console, prompter, sel) -> None:  # type: ignore
        pass

    def install_options(self) -> List[UnitOption]:
        return [
            NameOption("Plain Name"),
            ChoiceOption("Plain Size", "htlf_board_type", ("a", "b")),
            ChoiceOption("Plain Board", "claymore_board_type", ("c",), flag="board"),
        ]


FLAG_ATTRS = {
    "BoxTurtle_4Lane": {}, "BoxTurtle_8Lane": {}, "OpenAMS": {}, "ViViD": {}, "CFS": {},
    "ATC": {"tools": "atc_tools", "board": "atc_board_type"},
    "NightOwl": {"board": "nightowl_board_type"},
    "HTLF": {"board": "htlf_board_type"},
    "Claymore": {"board": "claymore_board_type"},
    "QuattroBox": {"board": "qb_board_type", "motor": "qb_motor_type"},
    "EMU": {"board": "emu_board_type", "lanes": "emu_num_lanes"},
    "ACE": {"ace-type": "ace_unit_type"},
}


class TestUnitTypeFlagOptions:
    @pytest.mark.parametrize("key", FLAG_ATTRS)
    def test_each_unit_declares_its_flags(self, key: str) -> None:
        unit = next(item for item in UNIT_TYPES if item.key == key)
        flags = {flag: option.attr for flag, option in unit.flag_options().items()}
        assert flags == FLAG_ATTRS[key]

    def test_only_choices_that_name_a_flag_count(self) -> None:
        options = PlainUnit().flag_options()
        assert list(options) == ["board"]
        assert options["board"].attr == "claymore_board_type"

    def test_every_unit_is_covered_above(self) -> None:
        assert set(FLAG_ATTRS) == {unit.key for unit in UNIT_TYPES}

    def test_every_declared_flag_is_in_the_flag_table(self) -> None:
        table = {flag.name: flag for flag in LONG_FLAGS}
        for unit in UNIT_TYPES:
            for name in unit.flag_options():
                assert name in table, (unit.key, name)
                assert table[name].values is None, (unit.key, name)


class TestUnitTypeAdditionalRefusal:
    def test_a_unit_adds_another_by_default(self, tmp_path: Path) -> None:
        assert PlainUnit().additional_refusal(make_ctx(tmp_path)) is None


class TestQuattroBoxCycling:
    def test_it_steps_from_its_current_value_unlike_the_old_counter(
        self, tmp_path: Path
    ) -> None:
        """The old menu counted from 0 whatever the value was (E gave MMB_1.1, F did nothing)."""
        unit = unit_for("QuattroBox")
        assert unit is not None
        board, motor = unit.install_options()
        sel = UnitSelection()
        assert (sel.qb_board_type, sel.qb_motor_type) == ("MMB_2.0", "NEMA_14")
        assert activate(board, tmp_path, sel) == "QuattroBox Board Type: MMB_1.0"
        assert activate(motor, tmp_path, sel) == "QuattroBox Motor Type: NEMA_17"


class TestDefaultName:
    @pytest.mark.parametrize(
        "key,expected",
        [
            ("BoxTurtle_4Lane", "Turtle_1"), ("BoxTurtle_8Lane", "Turtle_1"),
            ("NightOwl", "NightOwl_1"), ("HTLF", "HTLF_1"), ("Claymore", "Claymore_1"),
            ("QuattroBox", "QuattroBox_1"), ("OpenAMS", "AMS_1"), ("ViViD", "Vivid_1"),
            ("EMU", "EMU_1"),
        ],
    )
    def test_each_type_starts_with_its_own_first_name(self, key: str, expected: str) -> None:
        unit = [u for u in UNIT_TYPES if u.key == key][0]
        assert unit.default_name == expected


class TestUnitOptionLists:
    @pytest.mark.parametrize(
        "key,install,additional",
        [
            ("BoxTurtle_4Lane", ["BoxTurtle Name"], ["BoxTurtle Name"]),
            ("BoxTurtle_8Lane", ["BoxTurtle Name"], ["BoxTurtle Name"]),
            ("NightOwl", ["NightOwl Board Type"], ["NightOwl Name", "NightOwl Board Type"]),
            ("HTLF", ["HTLF Name", "HTLF Board Type"], ["HTLF Name", "HTLF Board Type"]),
            ("Claymore", ["Claymore Name", "Claymore Board Type"],
             ["Claymore Name", "Claymore Board Type"]),
            ("QuattroBox", ["QuattroBox Board Type", "QuattroBox Motor Type"],
             ["QuattroBox Name", "QuattroBox Board Type", "QuattroBox Motor Type"]),
            ("OpenAMS", [], ["OpenAMS Name"]),
            ("ViViD", [], ["ViViD Name"]),
            ("EMU", ["EMU Name", "EMU Lane Count", "EMU Board Type"],
             ["EMU Name", "EMU Lane Count", "EMU Board Type"]),
        ],
    )
    def test_labels_in_order(
        self, key: str, install: List[str], additional: List[str]
    ) -> None:
        unit = [u for u in UNIT_TYPES if u.key == key][0]
        assert [o.label for o in unit.install_options()] == install
        assert [o.label for o in unit.additional_options()] == additional

    def test_only_emu_names_its_first_unit_with_the_additional_prompt(self) -> None:
        flags = {
            u.key: [getattr(o, "additional_prompt", None) for o in u.install_options()
                    if o.label.endswith(" Name")]
            for u in UNIT_TYPES
        }
        assert flags["EMU"] == [True]
        assert all(v in ([], [False]) for k, v in flags.items() if k != "EMU")

    def test_every_additional_name_option_uses_the_additional_prompt(self) -> None:
        for unit in (u for u in UNIT_TYPES if u.additional_supported):
            names = [o for o in unit.additional_options() if o.label.endswith(" Name")]
            assert names and all(getattr(o, "additional_prompt") for o in names), unit.key

    def test_the_lane_count_is_stored_as_a_number(self, tmp_path: Path) -> None:
        unit = unit_for("EMU")
        assert unit is not None
        lanes = [o for o in unit.install_options() if o.label == "EMU Lane Count"][0]
        sel = UnitSelection()
        assert lanes.value(sel) == "5"
        activate(lanes, tmp_path, sel)
        assert sel.emu_num_lanes == 6
        assert isinstance(sel.emu_num_lanes, int)


class TestRefreshAdditionalName:
    def test_resets_to_the_lowest_free_default(self, tmp_path: Path) -> None:
        unit = unit_for("HTLF")
        assert unit is not None
        sel = UnitSelection(installation_type="HTLF", unit_name="stale")
        unit.refresh_additional_name(make_ctx(tmp_path), sel)
        assert sel.unit_name == "HTLF_1"

    def test_keeps_a_name_the_user_chose(self, tmp_path: Path) -> None:
        unit = unit_for("HTLF")
        assert unit is not None
        sel = UnitSelection(installation_type="HTLF", unit_name="Mine", turtle_renamed=True)
        unit.refresh_additional_name(make_ctx(tmp_path), sel)
        assert sel.unit_name == "Mine"


class TestOnSelect:
    def test_most_types_leave_the_selection_alone(self) -> None:
        unit = unit_for("BoxTurtle (4-Lane)")
        assert unit is not None
        sel = UnitSelection(buffer_type="TurtleNeckV2")
        unit.on_select(sel)
        assert sel.buffer_type == "TurtleNeckV2"

    def test_vivid_clears_the_buffer(self) -> None:
        sel = UnitSelection(buffer_type="FPS_PSF")
        Vivid().on_select(sel)
        assert sel.buffer_type == "None"

    @pytest.mark.parametrize("sensor,expected", [("Ramming", "FPS_PSF"), ("Sensor", "None")])
    def test_openams_follows_the_sensor_choice(self, sensor: str, expected: str) -> None:
        sel = UnitSelection(toolhead_sensor=sensor, buffer_type="TurtleNeck")
        OpenAms().on_select(sel)
        assert sel.buffer_type == expected


class TestAfterSensorChange:
    def change(self, itype: str, sensor: str, buffer: str) -> "tuple[str, str]":
        unit = unit_for(itype)
        assert unit is not None
        sel = UnitSelection(installation_type=itype, toolhead_sensor=sensor, buffer_type=buffer)
        message = unit.after_sensor_change(sel)
        return message, sel.buffer_type

    @pytest.mark.parametrize(
        "buffer,expected", [("Unknown", "None"), ("None", "None"), ("TurtleNeckV2", "TurtleNeckV2")]
    )
    def test_default_type_with_a_sensor(self, buffer: str, expected: str) -> None:
        assert self.change("HTLF", "Sensor", buffer) == ("Using toolhead sensor", expected)

    def test_default_type_back_to_ramming_with_no_buffer_asks_for_one(self) -> None:
        assert self.change("HTLF", "Ramming", "None") == (
            "Using ramming with a TurtleNeck buffer. Select a buffer type", "Unknown")

    def test_default_type_back_to_ramming_with_an_unknown_buffer_still_asks(self) -> None:
        message, buffer = self.change("HTLF", "Ramming", "Unknown")
        assert message.endswith(". Select a buffer type")
        assert buffer == "Unknown"

    def test_default_type_back_to_ramming_keeps_a_chosen_buffer(self) -> None:
        assert self.change("HTLF", "Ramming", "FPS_PSF") == (
            "Using ramming with a TurtleNeck buffer", "FPS_PSF")

    def test_vivid_only_clears_an_unknown_buffer_for_a_sensor(self) -> None:
        assert self.change("ViViD", "Sensor", "Unknown") == ("Using toolhead sensor", "None")
        assert self.change("ViViD", "Sensor", "FPS_PSF") == ("Using toolhead sensor", "FPS_PSF")

    def test_vivid_ramming_changes_nothing(self) -> None:
        assert self.change("ViViD", "Ramming", "None") == (
            "Using ramming with a TurtleNeck buffer", "None")

    def test_openams_sets_the_buffer_either_way(self) -> None:
        assert self.change("OpenAMS", "Sensor", "FPS_PSF") == ("Using toolhead sensor", "None")
        assert self.change("OpenAMS", "Ramming", "None") == (
            "Using ramming with an FPS Board", "FPS_PSF")


class TestCycleBuffer:
    @pytest.mark.parametrize(
        "sensor,current,expected",
        [
            ("Ramming", "TurtleNeck", "TurtleNeckV2"),
            ("Ramming", "TurtleNeckV2", "TurtleNeck2Remastered"),
            ("Ramming", "TurtleNeck2Remastered", "Compensator"),
            ("Ramming", "Compensator", "FPS_PSF"),
            ("Ramming", "FPS_PSF", "TurtleNeck"),
            ("Sensor", "FPS_PSF", "None"),
            ("Sensor", "None", "TurtleNeck"),
            ("Ramming", "Unknown", "TurtleNeck"),
        ],
    )
    def test_cycle(self, sensor: str, current: str, expected: str) -> None:
        unit = unit_for("HTLF")
        assert unit is not None
        sel = UnitSelection(toolhead_sensor=sensor, buffer_type=current)
        unit.cycle_buffer(sel)
        assert sel.buffer_type == expected
