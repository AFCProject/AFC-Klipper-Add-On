from pathlib import Path
from typing import Dict, Optional, Set

import pytest

from installer.platform_core.context import Context
from installer.platform_core.errors import InstallerExit
from installer.unit_registry.extruders import (
    _active_config_lines,
    _config_lines,
    _included_files,
    apply_unit_extruder,
    find_afc_extruder_sections,
    find_printer_extruders,
    find_toolchanger,
    resolve_afc_extruder_section,
    section_for_extruder,
    should_apply_unit_extruder,
)
from installer.unit_registry.selection import UnitSelection
from tests.installer.fakes import RecordingConsole, ScriptedPrompter


def _ctx(tmp_path: Path) -> Context:
    ctx = Context.create(afc_path=tmp_path / "afc", home=tmp_path)
    ctx.printer_config_dir.mkdir(parents=True, exist_ok=True)
    return ctx


class TestFindPrinterExtruders:
    def test_missing_printer_cfg_returns_empty_list(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)

        assert find_printer_extruders(ctx) == []

    def test_single_extruder_is_found(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text("[extruder]\nnozzle_diameter: 0.4\n")

        assert find_printer_extruders(ctx) == ["extruder"]

    def test_multiple_extruders_are_found_in_order(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text(
            "[extruder]\nnozzle_diameter: 0.4\n\n[extruder1]\nnozzle_diameter: 0.4\n"
        )

        assert find_printer_extruders(ctx) == ["extruder", "extruder1"]

    def test_a_similarly_named_section_is_not_matched(self, tmp_path: Path) -> None:
        """extruder_stepper and other non-exact names must not be mistaken for a lane."""
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text(
            "[extruder]\nnozzle_diameter: 0.4\n\n[extruder_stepper my_extra]\n"
        )

        assert find_printer_extruders(ctx) == ["extruder"]

    def test_a_commented_out_header_is_not_matched(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text("#[extruder1]\n[extruder]\n")

        assert find_printer_extruders(ctx) == ["extruder"]

    def test_follows_a_plain_include(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text(
            "[include toolhead.cfg]\n[extruder]\n"
        )
        (ctx.printer_config_dir / "toolhead.cfg").write_text("[extruder1]\n")

        assert find_printer_extruders(ctx) == ["extruder1", "extruder"]

    def test_follows_a_glob_include(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text("[include tools/*.cfg]\n")
        tools = ctx.printer_config_dir / "tools"
        tools.mkdir()
        (tools / "a.cfg").write_text("[extruder]\n")
        (tools / "b.cfg").write_text("[extruder1]\n")

        assert find_printer_extruders(ctx) == ["extruder", "extruder1"]

    @pytest.mark.parametrize("pattern", ["toolhead.cfg", "*.cfg"])
    def test_follows_an_absolute_include(self, tmp_path: Path, pattern: str) -> None:
        ctx = _ctx(tmp_path)
        vendor = tmp_path / "vendor"
        vendor.mkdir()
        (vendor / "toolhead.cfg").write_text("[extruder1]\n")
        (ctx.printer_config_dir / "printer.cfg").write_text(
            f"[include {vendor}/{pattern}]\n[extruder]\n"
        )

        assert find_printer_extruders(ctx) == ["extruder1", "extruder"]

    def test_a_circular_include_does_not_hang(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text(
            "[include loop.cfg]\n[extruder]\n"
        )
        (ctx.printer_config_dir / "loop.cfg").write_text("[include printer.cfg]\n[extruder1]\n")

        assert find_printer_extruders(ctx) == ["extruder1", "extruder"]

    def test_the_same_extruder_name_from_two_files_is_not_added_twice(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text(
            "[extruder]\n[include dup.cfg]\n"
        )
        (ctx.printer_config_dir / "dup.cfg").write_text("[extruder]\n")

        assert find_printer_extruders(ctx) == ["extruder"]

    def test_an_included_file_that_does_not_exist_is_skipped(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text(
            "[include missing.cfg]\n[extruder]\n"
        )

        assert find_printer_extruders(ctx) == ["extruder"]

    def test_the_count_override_forces_a_synthetic_list(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text("[extruder]\n")

        assert find_printer_extruders(ctx, {"AFC_EXTRUDER_COUNT": "3"}) == [
            "extruder", "extruder1", "extruder2"
        ]

    def test_a_count_override_of_one_is_just_the_default_extruder(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)

        assert find_printer_extruders(ctx, {"AFC_EXTRUDER_COUNT": "1"}) == ["extruder"]

    @pytest.mark.parametrize(
        "env",
        [{}, {"AFC_EXTRUDER_COUNT": ""}, {"AFC_EXTRUDER_COUNT": "0"},
         {"AFC_EXTRUDER_COUNT": "-1"}, {"AFC_EXTRUDER_COUNT": "bogus"}],
        ids=["unset", "empty", "zero", "negative", "non_numeric"],
    )
    def test_an_invalid_override_falls_back_to_the_real_scan(
        self, tmp_path: Path, env: Dict[str, str]
    ) -> None:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text("[extruder]\n[extruder1]\n")

        assert find_printer_extruders(ctx, env) == ["extruder", "extruder1"]

    def test_omitting_env_reads_the_real_os_environ(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ctx = _ctx(tmp_path)
        monkeypatch.setenv("AFC_EXTRUDER_COUNT", "2")

        assert find_printer_extruders(ctx) == ["extruder", "extruder1"]


def _write_hardware(ctx: Context, text: str) -> Path:
    ctx.afc_config_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.afc_config_dir / "AFC_Hardware.cfg"
    path.write_text(text)
    return path


def _write_template(ctx: Context, text: str) -> Path:
    templates = ctx.afc_path / "templates"
    templates.mkdir(parents=True, exist_ok=True)
    path = templates / "AFC_Hardware-AFC.cfg"
    path.write_text(text)
    return path


class TestIncludedFiles:
    def _files(self, tmp_path: Path) -> Path:
        """Two files in `tools`, next to the config file the include is in."""
        tools = tmp_path / "tools"
        tools.mkdir()
        (tools / "b.cfg").touch()
        (tools / "a.cfg").touch()
        return tools

    def test_relative_glob_is_sorted(self, tmp_path: Path) -> None:
        tools = self._files(tmp_path)

        assert _included_files(tmp_path / "printer.cfg", "tools/*.cfg") == [
            tools / "a.cfg", tools / "b.cfg"]

    @pytest.mark.parametrize("absolute", [False, True])
    def test_double_star_matches_every_folder_depth(self, tmp_path: Path, absolute: bool) -> None:
        tools = self._files(tmp_path)
        nested = tools / "t1" / "deep"
        nested.mkdir(parents=True)
        (nested / "c.cfg").touch()
        folder = tools if absolute else "tools"

        assert _included_files(tmp_path / "printer.cfg", f"{folder}/**/*.cfg") == [
            tools / "a.cfg", tools / "b.cfg", nested / "c.cfg"]

    def test_absolute_path_ignores_the_folder_of_the_config(self, tmp_path: Path) -> None:
        tools = self._files(tmp_path)

        assert _included_files(Path("/elsewhere/printer.cfg"), f"{tools}/a.cfg") == [
            tools / "a.cfg"]

    def test_no_match_is_empty(self, tmp_path: Path) -> None:
        assert _included_files(tmp_path / "printer.cfg", "missing.cfg") == []


class TestShouldApplyUnitExtruder:
    def ctx(self, tmp_path: Path, printer: str, **answers: str) -> Context:
        ctx = _ctx(tmp_path)
        (ctx.printer_config_dir / "printer.cfg").write_text(printer)
        ctx.answers = dict(answers)
        return ctx

    def test_one_extruder_and_no_flags_leaves_it_alone(self, tmp_path: Path) -> None:
        assert should_apply_unit_extruder(self.ctx(tmp_path, "[extruder]\n")) is False

    def test_no_printer_config_and_no_flags_leaves_it_alone(self, tmp_path: Path) -> None:
        assert should_apply_unit_extruder(_ctx(tmp_path)) is False

    def test_flags_that_name_no_extruder_leave_it_alone(self, tmp_path: Path) -> None:
        ctx = self.ctx(tmp_path, "[extruder]\n", unit="CFS", name="Box", buffer="None")
        assert should_apply_unit_extruder(ctx) is False

    def test_more_than_one_extruder_applies_it(self, tmp_path: Path) -> None:
        assert should_apply_unit_extruder(
            self.ctx(tmp_path, "[extruder]\n[extruder1]\n")) is True

    def test_the_extruder_flag_applies_it_with_one_extruder(self, tmp_path: Path) -> None:
        ctx = self.ctx(tmp_path, "[extruder1]\n", extruder="extruder1")
        assert should_apply_unit_extruder(ctx) is True

    def test_the_extruder_section_flag_applies_it_with_one_extruder(
        self, tmp_path: Path
    ) -> None:
        ctx = self.ctx(tmp_path, "[extruder1]\n", **{"extruder-section": "MyExt"})
        assert should_apply_unit_extruder(ctx) is True


class TestConfigLines:
    def test_included_lines_come_before_their_include_line(self, tmp_path: Path) -> None:
        (tmp_path / "main.cfg").write_text("[a]\n  x: 1\n[include part.cfg]\n[b]\n")
        (tmp_path / "part.cfg").write_text("[c]\n")
        visited: Set[Path] = set()
        assert list(_config_lines(tmp_path / "main.cfg", visited)) == [
            "[a]", "x: 1", "[c]", "[include part.cfg]", "[b]"]
        assert visited == {(tmp_path / name).resolve() for name in ("main.cfg", "part.cfg")}

    def test_a_missing_file_has_no_lines(self, tmp_path: Path) -> None:
        visited: Set[Path] = set()
        assert list(_config_lines(tmp_path / "none.cfg", visited)) == []
        assert visited == set()

    def test_a_visited_file_is_not_read_again(self, tmp_path: Path) -> None:
        (tmp_path / "a.cfg").write_text("[a]\n")
        visited = {(tmp_path / "a.cfg").resolve()}
        assert list(_config_lines(tmp_path / "a.cfg", visited)) == []


class TestActiveConfigLines:
    def test_included_afc_files_are_read_once_at_their_include(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[include mcu/board.cfg]\n[hardware]\n")
        (ctx.afc_config_dir / "mcu").mkdir()
        (ctx.afc_config_dir / "mcu" / "board.cfg").write_text("[board]\n")
        (ctx.afc_config_dir / "mcu" / "unused.cfg").write_text("[unused]\n")
        (ctx.printer_config_dir / "printer.cfg").write_text(
            "[mcu]\n[include AFC/*.cfg]\n[printer]\n")
        assert list(_active_config_lines(ctx)) == [
            "[mcu]", "[board]", "[include mcu/board.cfg]", "[hardware]", "[include AFC/*.cfg]",
            "[printer]"]

    def test_afc_files_printer_cfg_does_not_include_come_last(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[hardware]\n")
        (ctx.printer_config_dir / "printer.cfg").write_text("[printer]\n")
        assert list(_active_config_lines(ctx)) == ["[printer]", "[hardware]"]

    def test_nothing_exists_yet(self, tmp_path: Path) -> None:
        assert list(_active_config_lines(_ctx(tmp_path))) == []


class TestFindToolchanger:
    @pytest.mark.parametrize("text,expected", [
        ("[AFC_Toolchanger Rack]\n", "Rack"),
        ("[printer]\n\n  [AFC_Toolchanger Rack]  # indented\n", "Rack"),
        ("#[AFC_Toolchanger Rack]\n[printer]\n", None),
    ])
    def test_finds_the_header(self, tmp_path: Path, text: str, expected: Optional[str]) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, text)
        assert find_toolchanger(ctx) == expected


class TestFindAfcExtruderSections:
    def test_no_cfg_files_returns_empty_dict(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        ctx.afc_config_dir.mkdir(parents=True)

        assert find_afc_extruder_sections(ctx) == {}

    def test_a_section_with_no_extruder_name_targets_its_own_name(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[force_move]\nenable_force_move: True\n\n"
                            "[AFC_extruder extruder]\npin_tool_start: enter_tool_pin\n")

        assert find_afc_extruder_sections(ctx) == {"extruder": "extruder"}

    def test_an_extruder_name_option_overrides_the_default_target(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(
            ctx, "[AFC_extruder MyExtruder]\npin_tool_start: x\nextruder_name: extruder1\n"
        )

        assert find_afc_extruder_sections(ctx) == {"MyExtruder": "extruder1"}

    @pytest.mark.parametrize("first,second", [
        ("extruder_name: extruder1\n", "toolchanger_unit: Tools_1\n"),
        ("toolchanger_unit: Tools_1\n", "extruder_name: extruder1\n"),
    ])
    def test_a_repeated_section_keeps_the_target_set_in_either_file(
        self, tmp_path: Path, first: str, second: str
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, f"[AFC_extruder e1]\n{first}")
        (ctx.afc_config_dir / "AFC_Tools_1.cfg").write_text(f"[AFC_extruder e1]\n{second}")

        assert find_afc_extruder_sections(ctx) == {"e1": "extruder1"}

    @pytest.mark.parametrize("text,expected", [
        ("[include base.cfg]\n[AFC_extruder feed]\nextruder_name: extruder1\n", "extruder1"),
        ("[AFC_extruder feed]\nextruder_name: extruder1\n[include base.cfg]\n", "extruder"),
    ])
    def test_the_last_value_in_klippers_reading_order_wins(
        self, tmp_path: Path, text: str, expected: str
    ) -> None:
        ctx = _ctx(tmp_path)
        ctx.printer_config_dir.mkdir(parents=True, exist_ok=True)
        (ctx.printer_config_dir / "printer.cfg").write_text(text)
        (ctx.printer_config_dir / "base.cfg").write_text(
            "[AFC_extruder feed]\nextruder_name: extruder\n")

        assert find_afc_extruder_sections(ctx) == {"feed": expected}

    @pytest.mark.parametrize("afc_first,expected", [(True, "extruder1"), (False, "extruder")])
    def test_printer_cfg_only_overrides_an_afc_file_it_included_before(
        self, tmp_path: Path, afc_first: bool, expected: str
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder feed]\nextruder_name: extruder\n")
        parts = ["[include AFC/*.cfg]\n", "[AFC_extruder feed]\nextruder_name: extruder1\n"]
        (ctx.printer_config_dir / "printer.cfg").write_text(
            "".join(parts if afc_first else reversed(parts)))

        assert find_afc_extruder_sections(ctx) == {"feed": expected}

    def test_an_option_after_an_include_is_not_in_the_included_section(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[include mcu/a.cfg]\nextruder_name: extruder1\n")
        (ctx.afc_config_dir / "mcu").mkdir()
        (ctx.afc_config_dir / "mcu" / "a.cfg").write_text("[AFC_extruder feed]\n")

        assert find_afc_extruder_sections(ctx) == {"feed": "feed"}

    def test_a_commented_out_extruder_name_is_not_matched(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder extruder]\n#extruder_name: extruder1\n")

        assert find_afc_extruder_sections(ctx) == {"extruder": "extruder"}

    def test_a_section_adjacent_to_another_header_with_no_blank_line_is_bounded(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(
            ctx,
            "[AFC_extruder extruder]\nextruder_name: extruder\n"
            "[filament_switch_sensor bypass]\nextruder_name: extruder1\n",
        )

        assert find_afc_extruder_sections(ctx) == {"extruder": "extruder"}

    def test_multiple_sections_across_multiple_files_are_all_found(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder extruder]\n")
        ctx.afc_config_dir.mkdir(parents=True, exist_ok=True)
        (ctx.afc_config_dir / "AFC_Turtle_2.cfg").write_text(
            "[AFC_extruder extruder1]\nextruder_name: extruder1\n"
        )

        assert find_afc_extruder_sections(ctx) == {
            "extruder": "extruder", "extruder1": "extruder1",
        }

    def test_a_section_reachable_only_through_printer_cfg_is_also_found(
        self, tmp_path: Path
    ) -> None:
        """A section the user placed in printer.cfg (or a file it includes) outside
        the AFC config directory must still be seen, or the installer can append a
        second section for the same extruder and trigger a duplicate mapping error."""
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder extruder]\n")
        (ctx.printer_config_dir / "printer.cfg").write_text(
            "[include my_toolhead.cfg]\n[extruder]\nnozzle_diameter: 0.4\n"
        )
        (ctx.printer_config_dir / "my_toolhead.cfg").write_text(
            "[AFC_extruder MyExtruder]\nextruder_name: extruder1\n"
        )

        assert find_afc_extruder_sections(ctx) == {
            "extruder": "extruder", "MyExtruder": "extruder1",
        }

    def test_a_missing_printer_cfg_does_not_affect_the_directory_scan(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder extruder]\n")

        assert find_afc_extruder_sections(ctx) == {"extruder": "extruder"}

    def test_follows_an_absolute_include_from_printer_cfg(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        vendor = tmp_path / "vendor"
        vendor.mkdir()
        (vendor / "toolhead.cfg").write_text(
            "[AFC_extruder MyExtruder]\nextruder_name: extruder1\n"
        )
        (ctx.printer_config_dir / "printer.cfg").write_text(
            f"[include {vendor}/toolhead.cfg]\n[extruder]\n"
        )

        assert find_afc_extruder_sections(ctx) == {"MyExtruder": "extruder1"}

    def test_a_circular_include_from_printer_cfg_does_not_hang(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder extruder]\n")
        (ctx.printer_config_dir / "printer.cfg").write_text(
            "[include loop.cfg]\n[AFC_extruder MyExtruder]\nextruder_name: extruder1\n"
        )
        (ctx.printer_config_dir / "loop.cfg").write_text("[include printer.cfg]\n")

        assert find_afc_extruder_sections(ctx) == {
            "extruder": "extruder", "MyExtruder": "extruder1",
        }


class TestSectionForExtruder:
    def test_a_matching_section_is_found(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder MyExtruder]\nextruder_name: extruder1\n")

        assert section_for_extruder(ctx, "extruder1") == "MyExtruder"

    def test_the_right_section_is_picked_among_several(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(
            ctx,
            "[AFC_extruder extruder]\n\n[AFC_extruder Second]\nextruder_name: extruder1\n",
        )

        assert section_for_extruder(ctx, "extruder1") == "Second"

    def test_no_matching_section_returns_none(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder extruder]\n")

        assert section_for_extruder(ctx, "extruder1") is None


class TestResolveAfcExtruderSection:
    def test_an_existing_section_is_returned_without_asking(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder extruder]\n")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder")

        assert name == "extruder"
        assert console.messages == []
        assert prompter.prompts == []

    def test_an_existing_renamed_section_is_found_via_extruder_name(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder MyExtruder]\nextruder_name: extruder1\n")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert name == "MyExtruder"
        assert console.messages == []

    def test_no_match_with_a_blank_answer_creates_a_section_named_after_the_extruder(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(
            ctx, "[AFC_extruder extruder]\npin_tool_start: enter_tool_pin\ntool_stn: 72\n"
        )
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert name == "extruder1"
        assert console.messages == [
            ("INFO", "\nPrinter extruder 'extruder1' has no AFC_extruder section yet. A new "
                    "AFC_extruder\nconfig will be added to AFC_Hardware.cfg file with name "
                    "specified below.")
        ]
        assert prompter.prompts == [
            "Enter a name for the new AFC_extruder section or leave as default "
            "(default: extruder1): "
        ]
        text = hardware.read_text()
        assert "[AFC_extruder extruder1]" in text
        assert "pin_tool_start: enter_tool_pin" in text.split("[AFC_extruder extruder1]")[1]
        assert "extruder_name: extruder1" in text

    def test_no_match_with_a_custom_name_uses_that_name(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        console, prompter = RecordingConsole(), ScriptedPrompter(["MyNewExtruder"])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert name == "MyNewExtruder"
        text = hardware.read_text()
        assert "[AFC_extruder MyNewExtruder]" in text
        assert "extruder_name: extruder1" in text

    def test_a_colliding_name_is_rejected_and_reprompts(self, tmp_path: Path) -> None:
        """Klipper merges a second section with the same name into the first rather
        than rejecting it, so a colliding name must never reach _append_afc_extruder_block."""
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        console, prompter = RecordingConsole(), ScriptedPrompter(["extruder", "extruder2"])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert name == "extruder2"
        prompt = (
            "Enter a name for the new AFC_extruder section or leave as default "
            "(default: extruder1): "
        )
        assert prompter.prompts == [prompt, prompt]
        assert console.messages[-1] == (
            "WARNING",
            "'extruder' is already an AFC_extruder section name; please choose another.",
        )
        text = hardware.read_text()
        assert text.count("[AFC_extruder extruder]") == 1
        assert "[AFC_extruder extruder2]" in text

    def test_a_blank_answer_colliding_with_the_default_name_also_reprompts(
        self, tmp_path: Path
    ) -> None:
        """The blank-answer fallback to the extruder's own name is itself subject to
        the same collision check, not just a typed answer."""
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(
            ctx, "[AFC_extruder extruder1]\nextruder_name: extruder2\n"
        )
        console, prompter = RecordingConsole(), ScriptedPrompter(["", "NewExtruder"])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert name == "NewExtruder"
        assert console.messages[-1] == (
            "WARNING",
            "'extruder1' is already an AFC_extruder section name; please choose another.",
        )
        new_section = hardware.read_text().split("[AFC_extruder NewExtruder]")[1]
        assert "extruder_name: extruder1" in new_section

    def test_end_of_input_after_a_rejected_name_raises(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        before = hardware.read_text()
        console, prompter = RecordingConsole(), ScriptedPrompter(["extruder"])

        with pytest.raises(InstallerExit) as exc:
            resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert exc.value.code == 1
        assert hardware.read_text() == before

    def test_a_name_with_spaces_is_rejected_and_reprompts(self, tmp_path: Path) -> None:
        """Spaces are not valid in a Klipper config section name, so a name with an
        internal space must never reach _append_afc_extruder_block."""
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        console, prompter = RecordingConsole(), ScriptedPrompter(["My Extruder", "MyExtruder"])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert name == "MyExtruder"
        assert console.messages[-1] == (
            "WARNING",
            "'My Extruder' contains spaces, which are not valid in a config section "
            "name; please choose another.",
        )
        text = hardware.read_text()
        assert "[AFC_extruder My Extruder]" not in text
        assert "[AFC_extruder MyExtruder]" in text

    def test_leading_and_trailing_spaces_are_trimmed_not_rejected(
        self, tmp_path: Path
    ) -> None:
        """Only an internal space is invalid; surrounding whitespace around an
        otherwise valid name is just trimmed, same as every other prompt answer."""
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        console, prompter = RecordingConsole(), ScriptedPrompter(["  MyExtruder  "])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert name == "MyExtruder"
        assert not [m for m in console.messages if "spaces" in m[1]]
        assert "[AFC_extruder MyExtruder]" in hardware.read_text()

    def test_end_of_input_after_a_name_with_spaces_raises(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        before = hardware.read_text()
        console, prompter = RecordingConsole(), ScriptedPrompter(["My Extruder"])

        with pytest.raises(InstallerExit) as exc:
            resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert exc.value.code == 1
        assert hardware.read_text() == before

    def test_end_of_input_raises_installer_exit_and_writes_nothing(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        before = hardware.read_text()
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        with pytest.raises(InstallerExit) as exc:
            resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert exc.value.code == 1
        assert hardware.read_text() == before

    def test_no_template_file_falls_back_to_a_built_in_default_body(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        ctx.afc_config_dir.mkdir(parents=True)
        hardware = ctx.afc_config_dir / "AFC_Hardware.cfg"
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder")

        assert name == "extruder"
        text = hardware.read_text()
        assert "[AFC_extruder extruder]" in text
        assert "pin_tool_start: enter_tool_pin" in text
        assert "extruder_name: extruder" in text

    def test_a_template_with_no_afc_extruder_section_falls_back_to_the_default_body(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[force_move]\nenable_force_move: True\n")
        _write_template(ctx, "[force_move]\nenable_force_move: True\n")
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder")

        assert name == "extruder"
        text = hardware.read_text()
        assert "[force_move]" in text
        assert "[AFC_extruder extruder]" in text
        assert "pin_tool_start: enter_tool_pin" in text

    def test_the_body_is_cloned_from_the_template_not_the_live_hardware_file(
        self, tmp_path: Path
    ) -> None:
        """AFCProject-requested behavior: a new section's body always comes from
        templates/AFC_Hardware-AFC.cfg, never from whatever is already in the live
        AFC_Hardware.cfg (which, for example, could be a Snapmaker U1 style block)."""
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(
            ctx,
            "[AFC_extruder e0]\n"
            "u1_filament_sensor_name: e0_filament\n"
            "toolchanger_unit: Tools\n"
            "custom_tool_swap : PICK_EXTRUDER\n"
            "extruder_name: extruder\n",
        )
        _write_template(
            ctx, "[AFC_extruder extruder]\npin_tool_start: enter_tool_pin\ntool_stn: 72\n"
        )
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert name == "extruder1"
        new_section = hardware.read_text().split("[AFC_extruder extruder1]")[1]
        assert "pin_tool_start: enter_tool_pin" in new_section
        assert "tool_stn: 72" in new_section
        assert "u1_filament_sensor_name" not in new_section
        assert "toolchanger_unit" not in new_section
        assert "custom_tool_swap" not in new_section

    def test_cloning_the_templates_own_extruder_name_drops_it(self, tmp_path: Path) -> None:
        """The real template has no extruder_name: line today, but if the cloned
        section ever had one it must still be dropped, so only the fresh value for
        the extruder being created for is ever kept."""
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        _write_template(
            ctx, "[AFC_extruder extruder]\npin_tool_start: x\nextruder_name: extruder\n"
        )
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert name == "extruder1"
        new_section = hardware.read_text().split("[AFC_extruder extruder1]")[1]
        assert "pin_tool_start: x" in new_section
        assert new_section.count("extruder_name:") == 1
        assert "extruder_name: extruder1" in new_section

    def test_a_section_glued_to_a_following_header_with_no_blank_line_is_cloned_without_it(
        self, tmp_path: Path
    ) -> None:
        """Covers the body-boundary check's other operand (a following header, not a
        blank line) independently of the blank-line case already exercised above."""
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        _write_template(
            ctx,
            "[AFC_extruder extruder]\npin_tool_start: x\n"
            "[AFC_extruder other]\npin_tool_start: y\n",
        )
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        name = resolve_afc_extruder_section(ctx, console, prompter, "extruder1")

        assert name == "extruder1"
        new_section = hardware.read_text().split("[AFC_extruder extruder1]")[1]
        assert "pin_tool_start: x" in new_section
        assert "pin_tool_start: y" not in new_section

    def test_a_given_section_name_is_used_without_asking(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        ctx.answers = {"extruder-section": "left"}
        prompter = ScriptedPrompter([])
        name = resolve_afc_extruder_section(ctx, RecordingConsole(), prompter, "extruder1")
        assert name == "left"
        assert "[AFC_extruder left]" in hardware.read_text()
        assert prompter.prompts == []

    def test_a_given_name_already_taken_is_asked_for(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder extruder]\n")
        ctx.answers = {"extruder-section": "extruder"}
        prompter = ScriptedPrompter(["right"])
        name = resolve_afc_extruder_section(ctx, RecordingConsole(), prompter, "extruder1")
        assert name == "right"
        assert len(prompter.prompts) == 1


class TestApplyUnitExtruderFillsPinToolStart:
    """pin_tool_start: on a newly created AFC_extruder section must match the unit's
    own sensor/ramming choice, the same values install_afc gives the first unit's
    default section, instead of staying on the cloned template's placeholder."""

    def _new_section(self, hardware: Path, name: str) -> str:
        return hardware.read_text().split(f"[AFC_extruder {name}]")[1]

    def test_a_sensor_choice_uses_its_own_pin(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        unit_file.write_text("[AFC_BoxTurtle Turtle_1]\nextruder: extruder\n")
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1", toolhead_sensor="Sensor",
                            toolhead_sensor_pin="nhk:gpio13")
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert "pin_tool_start: nhk:gpio13" in self._new_section(hardware, "extruder1")

    def test_ramming_on_a_regular_unit_uses_the_buffer_pin(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        unit_file.write_text("[AFC_BoxTurtle Turtle_1]\nextruder: extruder\n")
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1", toolhead_sensor="Ramming")
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        apply_unit_extruder(ctx, console, prompter, sel)

        new_section = self._new_section(hardware, "extruder1")
        assert "pin_tool_start: buffer" in new_section
        assert "pin_tool_start: AMS_extruder" not in new_section

    def test_ramming_on_openams_uses_the_ams_extruder_pin(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        unit_file = ctx.afc_config_dir / "AFC_AMS_1.cfg"
        unit_file.write_text("[AFC_OpenAMS AMS_1]\nextruder: extruder\n")
        sel = UnitSelection(installation_type="OpenAMS", extruder="extruder1",
                            toolhead_sensor="Ramming")
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        apply_unit_extruder(ctx, console, prompter, sel)

        new_section = self._new_section(hardware, "extruder1")
        assert "pin_tool_start: AMS_extruder" in new_section
        assert "pin_tool_start: buffer" not in new_section

    def test_neither_sensor_nor_ramming_leaves_the_templates_placeholder(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(ctx, "[AFC_extruder extruder]\n")
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        unit_file.write_text("[AFC_BoxTurtle Turtle_1]\nextruder: extruder\n")
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1", toolhead_sensor="Other")
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert "pin_tool_start: enter_tool_pin" in self._new_section(hardware, "extruder1")

    def test_an_existing_section_keeps_its_own_pin_untouched(self, tmp_path: Path) -> None:
        """Pin filling only ever applies to a newly created section; a section that
        already targets the selected extruder is returned as-is, whatever the
        unit's own sensor/ramming choice implies."""
        ctx = _ctx(tmp_path)
        hardware = _write_hardware(
            ctx,
            "[AFC_extruder MyExtruder]\npin_tool_start: some_other_pin\n"
            "extruder_name: extruder1\n",
        )
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        unit_file.write_text("[AFC_BoxTurtle Turtle_1]\nextruder: extruder\n")
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1", toolhead_sensor="Sensor",
                            toolhead_sensor_pin="nhk:gpio13")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert "pin_tool_start: some_other_pin" in hardware.read_text()
        assert "pin_tool_start: nhk:gpio13" not in hardware.read_text()


class TestApplyUnitExtruder:
    def test_sets_the_extruder_option_to_the_matching_section_name(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder MyExtruder]\nextruder_name: extruder1\n")
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        unit_file.write_text("[AFC_BoxTurtle Turtle_1]\nextruder: extruder\nhub: Turtle_1\n")
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert unit_file.read_text() == (
            "[AFC_BoxTurtle Turtle_1]\nextruder: MyExtruder \nhub: Turtle_1\n"
        )
        assert console.messages == []

    def test_no_matching_section_creates_one_and_uses_its_name(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder extruder]\n")
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        unit_file.write_text("[AFC_BoxTurtle Turtle_1]\nextruder: extruder\nhub: Turtle_1\n")
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1")
        console, prompter = RecordingConsole(), ScriptedPrompter([""])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert "extruder: extruder1" in unit_file.read_text()

    def test_a_trailing_comment_keeps_its_original_column_for_a_shorter_value(
        self, tmp_path: Path
    ) -> None:
        """Regression coverage for a user-reported nit: writing a short section name
        (e.g. "e1") must not collapse the comment down to a single space when the
        original line had it aligned further out, matching the shipped templates."""
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder e1]\nextruder_name: extruder1\n")
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        original_line = (
            "extruder: extruder          # the [AFC_extruder] fed; a lane can override\n"
        )
        unit_file.write_text(f"[AFC_BoxTurtle Turtle_1]\n{original_line}hub: Turtle_1\n")
        comment_col = original_line.index("#")
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        apply_unit_extruder(ctx, console, prompter, sel)

        lines = unit_file.read_text().splitlines()
        new_line = lines[1]
        assert new_line.startswith("extruder: e1")
        assert new_line.index("#") == comment_col
        assert new_line[len("extruder: e1"):comment_col] == (
            " " * (comment_col - len("extruder: e1"))
        )
        assert new_line[comment_col:] == original_line[comment_col:].rstrip("\n")

    def test_a_trailing_comment_falls_back_to_one_space_for_a_longer_value(
        self, tmp_path: Path
    ) -> None:
        long_name = "ThisIsAVeryLongAfcExtruderSectionName"
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, f"[AFC_extruder {long_name}]\nextruder_name: extruder1\n")
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        unit_file.write_text(
            "[AFC_BoxTurtle Turtle_1]\n"
            "extruder: extruder          # the [AFC_extruder] fed; a lane can override\n"
            "hub: Turtle_1\n"
        )
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert unit_file.read_text() == (
            "[AFC_BoxTurtle Turtle_1]\n"
            f"extruder: {long_name} # the [AFC_extruder] fed; a lane can override\n"
            "hub: Turtle_1\n"
        )

    def test_a_line_with_no_comment_gets_a_single_trailing_space(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder MyExtruder]\nextruder_name: extruder1\n")
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        unit_file.write_text("[AFC_BoxTurtle Turtle_1]\nextruder: extruder\nhub: Turtle_1\n")
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert unit_file.read_text() == (
            "[AFC_BoxTurtle Turtle_1]\nextruder: MyExtruder \nhub: Turtle_1\n"
        )

    def test_a_non_matching_line_such_as_extruder_name_is_left_alone(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder MyExtruder]\nextruder_name: extruder1\n")
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        unit_file.write_text(
            "[AFC_BoxTurtle Turtle_1]\n#extruder: extruder\nextruder_name: extruder\n"
        )
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert unit_file.read_text() == (
            "[AFC_BoxTurtle Turtle_1]\n#extruder: extruder\nextruder_name: extruder\n"
        )

    def test_every_matching_line_in_a_multi_lane_file_is_rewritten(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        _write_hardware(ctx, "[AFC_extruder MyExtruder]\nextruder_name: extruder1\n")
        unit_file = ctx.afc_config_dir / "AFC_Turtle_1.cfg"
        unit_file.write_text(
            "[AFC_stepper lane1]\nextruder: extruder\n\n"
            "[AFC_stepper lane2]\nextruder: extruder\n"
        )
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert unit_file.read_text() == (
            "[AFC_stepper lane1]\nextruder: MyExtruder \n\n"
            "[AFC_stepper lane2]\nextruder: MyExtruder \n"
        )

    def test_a_missing_target_file_is_skipped_quietly_before_any_prompt(
        self, tmp_path: Path
    ) -> None:
        ctx = _ctx(tmp_path)
        ctx.afc_config_dir.mkdir(parents=True)
        sel = UnitSelection(installation_type="BoxTurtle (4-Lane)", unit_name="Turtle_1",
                            extruder="extruder1")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert console.messages == []
        assert prompter.prompts == []
        assert not (ctx.afc_config_dir / "AFC_Turtle_1.cfg").exists()

    def test_an_unknown_installation_type_warns_and_does_nothing(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        sel = UnitSelection(installation_type="Not A Real Type")
        console, prompter = RecordingConsole(), ScriptedPrompter([])

        apply_unit_extruder(ctx, console, prompter, sel)

        assert console.messages == [
            ("WARNING", "No unit target is known for installation type "
                        "'Not A Real Type'; extruder selection was not applied.")
        ]
        assert prompter.prompts == []
