import re
from pathlib import Path

import pytest

from installer.install_flow.install import InstallOptions, install_afc
from installer.platform_core.context import Context
from installer.ui_menus.install_options_menu import InstallOptionsMenu
from installer.unit_registry.atc import (
    TEMPLATE_DIR,
    tool_extruder_name,
    render_atc_config,
)
from installer.unit_registry.options import ATC_TOOL_OPTIONS
from installer.unit_registry.registry import UNIT_TYPES, unit_for
from installer.unit_registry.selection import UnitSelection
from installer.unit_registry.units.atc import Atc
from tests.installer.fakes import (
    FakeCommandRunner,
    PrinterTree,
    RecordingConsole,
    ScriptedPrompter,
)
from tests.installer.sandbox import Scenario, sandbox
from tests.installer.test_ui_menus_basic import fake_deps, row_texts
from tests.installer.test_ui_menus_picker import build as build_picker
from tests.installer.unit_rows import install_rows

REPO_ROOT = Path(__file__).resolve().parents[2]
ATC = "ATC"
OVERWRITE_PROMPT = "  (o)verwrite / (s)kip / (b)ackup and copy? [o/s/b]: "
DOCK_LINE = (
    "\n- Set the detection_pin, the dock positions (params_park_x/y/z) and the dock "
    "params (params_safe_y, params_fast_speed, params_path_speed, params_dropoff_path "
    "and params_pickup_path) in {cfg}/AFC_Hardware.cfg\n"
)


def make_ctx(tree: PrinterTree) -> Context:
    return Context.create(tree.afc_path, home=tree.home)


def missing_line(names: str) -> str:
    return (
        f"\n- Add a klipper section to your printer config for: {names}. "
        "[extruder] keeps the shared motor, so the others need a heater and sensor "
        "but no step_pin, dir_pin or rotation_distance.\n  "
    )


def write_printer_cfg(ctx: Context, *sections: str) -> None:
    ctx.printer_config_dir.mkdir(parents=True, exist_ok=True)
    (ctx.printer_config_dir / "printer.cfg").write_text("".join(f"[{s}]\n" for s in sections))


def tool_unit() -> Atc:
    unit = unit_for(ATC)
    assert isinstance(unit, Atc)
    return unit


class TestToolExtruderName:
    def test_the_first_tool_uses_the_plain_extruder(self) -> None:
        assert tool_extruder_name(0) == "extruder"

    @pytest.mark.parametrize("index", [1, 2, 7])
    def test_later_tools_are_numbered(self, index: int) -> None:
        assert tool_extruder_name(index) == "extruder" + str(index)


class TestTemplates:
    def test_the_three_template_files_ship(self) -> None:
        assert sorted(p.name for p in TEMPLATE_DIR.iterdir()) == [
            "header.tmpl", "tool.tmpl", "unit.tmpl"]

    def test_only_the_known_placeholders_are_used_and_nothing_else_has_a_dollar(self) -> None:
        for path in TEMPLATE_DIR.iterdir():
            text = path.read_text()
            assert set(re.findall(r"\$(\w+)", text)) <= {"unit_name", "extruder_name"}
            assert "$" not in re.sub(r"\$\w+", "", text), path.name


class TestRenderAtcConfig:
    def test_one_tool_is_the_shipped_template(self) -> None:
        shipped = (REPO_ROOT / "templates" / "AFC_Hardware_ATC.cfg").read_text()
        assert render_atc_config("Tools", 1) == shipped

    def test_it_has_one_toolchanger_and_one_extruder_per_tool(self) -> None:
        text = render_atc_config("Rack", 3)
        sections = re.findall(r"^\[([^\]]+)\]", text, re.M)
        assert sections == [
            "force_move",
            "AFC_Toolchanger Rack",
            "AFC_extruder extruder",
            "AFC_extruder extruder1",
            "AFC_extruder extruder2",
        ]

    def test_the_backend_and_unit_name_are_filled_in(self) -> None:
        text = render_atc_config("Rack", 2)
        assert "[AFC_Toolchanger Rack]\nbackend: atc\n" in text
        assert text.count("toolchanger_unit: Rack\n") == 2
        assert "Tools" not in text.replace("Toolchanger", "")

    def test_nothing_is_left_unrendered(self) -> None:
        assert "$" not in render_atc_config("Tools", 4)

    def test_the_tool_count_is_not_capped_by_the_templates(self) -> None:
        text = render_atc_config("Tools", 8)
        assert text.count("[AFC_extruder ") == 8


class TestAtcDefaultName:
    def test_it_is_tools(self) -> None:
        assert tool_unit().default_name == "Tools"


class TestAtcCopyFiles:
    def run(self, tree: PrinterTree, name: str, tools: int):  # type: ignore[no-untyped-def]
        ctx = make_ctx(tree)
        ctx.afc_config_dir.mkdir(parents=True, exist_ok=True)
        sel = UnitSelection(installation_type=ATC, unit_name=name, atc_tools=tools)
        console, prompter = RecordingConsole(), ScriptedPrompter([])
        tool_unit().copy_files(ctx, console, prompter, sel)
        return ctx, sel, console, prompter

    def test_the_generic_default_name_becomes_tools(self, printer_tree: PrinterTree) -> None:
        ctx, sel, console, _ = self.run(printer_tree, "Turtle_1", 2)
        assert sel.unit_name == "Tools"
        assert (ctx.afc_config_dir / "AFC_Hardware.cfg").read_text() == (
            render_atc_config("Tools", 2))
        assert console.messages == []

    def test_a_chosen_name_is_kept(self, printer_tree: PrinterTree) -> None:
        ctx, sel, _, _ = self.run(printer_tree, "Rack", 3)
        assert sel.unit_name == "Rack"
        text = (ctx.afc_config_dir / "AFC_Hardware.cfg").read_text()
        assert text == render_atc_config("Rack", 3)

    def test_an_existing_file_is_kept_when_the_user_skips(self, printer_tree: PrinterTree) -> None:
        ctx = make_ctx(printer_tree)
        ctx.afc_config_dir.mkdir(parents=True, exist_ok=True)
        hardware = ctx.afc_config_dir / "AFC_Hardware.cfg"
        hardware.write_text("mine\n")
        sel = UnitSelection(installation_type=ATC, unit_name="Tools")
        console, prompter = RecordingConsole(), ScriptedPrompter(["s"])
        tool_unit().copy_files(ctx, console, prompter, sel)
        assert hardware.read_text() == "mine\n"
        assert prompter.prompts == [OVERWRITE_PROMPT]
        assert console.messages == [
            ("WARNING", f"Destination already exists: {hardware}"),
            ("INFO", f"Skipped: {hardware}"),
        ]

    def test_an_existing_file_is_replaced_when_the_user_overwrites(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.afc_config_dir.mkdir(parents=True, exist_ok=True)
        hardware = ctx.afc_config_dir / "AFC_Hardware.cfg"
        hardware.write_text("mine\n")
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_tools=2)
        console, prompter = RecordingConsole(), ScriptedPrompter(["o"])
        tool_unit().copy_files(ctx, console, prompter, sel)
        assert hardware.read_text() == render_atc_config("Tools", 2)
        assert console.messages == [
            ("WARNING", f"Destination already exists: {hardware}"),
            ("INFO", f"Overwritten: {hardware}"),
        ]


class TestAtcMessage:
    def test_every_tool_is_listed_when_the_printer_has_no_extruder_section(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx)
        sel = UnitSelection(installation_type=ATC, atc_tools=2)
        expected = DOCK_LINE.format(cfg=ctx.afc_config_dir) + missing_line("extruder, extruder1")
        assert tool_unit().message(ctx, sel) == expected

    def test_only_the_missing_tools_are_listed(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx, "extruder")
        sel = UnitSelection(installation_type=ATC, atc_tools=3)
        expected = (DOCK_LINE.format(cfg=ctx.afc_config_dir)
                    + missing_line("extruder1, extruder2"))
        assert tool_unit().message(ctx, sel) == expected

    def test_nothing_is_listed_when_every_extruder_exists(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx, "extruder", "extruder1")
        sel = UnitSelection(installation_type=ATC, atc_tools=2)
        assert tool_unit().message(ctx, sel) == DOCK_LINE.format(cfg=ctx.afc_config_dir)

    def test_extra_printer_extruders_are_not_a_problem(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx, "extruder", "extruder1", "extruder2")
        sel = UnitSelection(installation_type=ATC, atc_tools=1)
        assert tool_unit().message(ctx, sel) == DOCK_LINE.format(cfg=ctx.afc_config_dir)


class TestAtcInstallOptions:
    def test_the_rows_are_the_name_and_the_tool_count(self) -> None:
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_tools=3)
        assert install_rows(tool_unit(), sel) == [
            "Toolchanger Name : Tools", "Tool Count : 3"]

    def test_the_count_steps_through_one_to_eight_as_a_number(
        self, printer_tree: PrinterTree
    ) -> None:
        count = tool_unit().install_options()[1]
        sel = UnitSelection(installation_type=ATC, atc_tools=1)
        seen = []
        for _ in range(8):
            count.activate(make_ctx(printer_tree), RecordingConsole(), ScriptedPrompter([]), sel)
            seen.append(sel.atc_tools)
        assert seen == [2, 3, 4, 5, 6, 7, 8, 1]
        assert all(isinstance(n, int) for n in seen)

    def test_the_choices_are_one_to_eight(self) -> None:
        assert ATC_TOOL_OPTIONS == tuple(str(n) for n in range(1, 9))

    def test_it_has_no_additional_unit_options(self) -> None:
        assert tool_unit().additional_options() == []


class TestAtcRegistration:
    def test_it_is_the_last_type_so_no_menu_number_moves(self) -> None:
        assert UNIT_TYPES[-1] is tool_unit()

    def test_it_skips_the_steps_that_assume_one_toolhead_extruder(self) -> None:
        unit = tool_unit()
        assert unit.toolhead_setup is False
        assert unit.ramming_supported is False
        assert unit.buffer_selectable is False

    def test_it_cannot_be_added_as_an_additional_unit(self) -> None:
        assert tool_unit().additional_supported is False

    def test_every_other_type_keeps_the_toolhead_setup_and_additional_support(self) -> None:
        others = [u for u in UNIT_TYPES if u is not tool_unit()]
        assert all(u.toolhead_setup and u.additional_supported for u in others)


class TestInstallAfcAtc:
    def run(self, tmp_path: Path, sel: UnitSelection):  # type: ignore[no-untyped-def]
        home = sandbox(tmp_path, Scenario())
        ctx = Context.create(REPO_ROOT, home=home)
        console = RecordingConsole()
        message = install_afc(
            ctx, console, ScriptedPrompter([]), FakeCommandRunner(), InstallOptions(selection=sel)
        )
        return ctx, console, message

    def test_the_hardware_file_is_exactly_the_generated_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AFC_EXTRUDER_COUNT", "2")
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_tools=3,
                            extruder="extruder1", toolhead_sensor="Ramming", buffer_type="Unknown")
        ctx, console, _ = self.run(tmp_path, sel)
        text = (ctx.afc_config_dir / "AFC_Hardware.cfg").read_text()
        # The tip cut servo example is not in this file, so only the generated text is left, and
        # neither the ramming pin, the extruder mapping nor a buffer was applied to it.
        assert text == render_atc_config("Tools", 3)
        assert "pin_tool_start" not in text
        assert "extruder_name" not in text
        assert console.messages == []

    def test_no_unit_or_buffer_file_is_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AFC_EXTRUDER_COUNT", "2")
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_tools=2)
        ctx, _, _ = self.run(tmp_path, sel)
        names = sorted(p.name for p in ctx.afc_config_dir.glob("*.cfg"))
        base_files = {"AFC_Hardware.cfg", "AFC_Macro_Vars.cfg"}
        assert not [n for n in names if n.startswith("AFC_") and n not in base_files]
        assert not (ctx.afc_config_dir / "mcu").exists() or not list(
            (ctx.afc_config_dir / "mcu").glob("*Tools*"))

    def test_the_install_message_lists_what_is_left_to_configure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AFC_EXTRUDER_COUNT", "2")
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_tools=3)
        ctx, _, message = self.run(tmp_path, sel)
        expected = DOCK_LINE.format(cfg=ctx.afc_config_dir) + missing_line("extruder2")
        assert expected in message

    def test_the_sensor_pin_choice_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", toolhead_sensor="Sensor",
                            toolhead_sensor_pin="PA1")
        ctx, _, _ = self.run(tmp_path, sel)
        assert "PA1" not in (ctx.afc_config_dir / "AFC_Hardware.cfg").read_text()


class TestUnitTypeMenuOfferedUnits:
    def test_the_install_picker_lists_every_type(self, tmp_path: Path) -> None:
        menu, _, _, _, _ = build_picker(tmp_path, "install", [])
        rows = row_texts(menu.view())
        assert rows[: len(UNIT_TYPES)] == [
            f"{n}. {u.display_name}" for n, u in enumerate(UNIT_TYPES, 1)]
        assert rows[len(UNIT_TYPES) - 1] == f"{len(UNIT_TYPES)}. {ATC}"

    def test_the_additional_picker_leaves_out_the_atc(self, tmp_path: Path) -> None:
        menu, _, _, _, _ = build_picker(tmp_path, "additional", [])
        rows = row_texts(menu.view())
        offered = [u for u in UNIT_TYPES if u is not tool_unit()]
        assert rows[: len(offered)] == [f"{n}. {u.display_name}" for n, u in enumerate(offered, 1)]
        assert not [r for r in rows if ATC in r]

    def test_its_number_is_not_a_valid_additional_choice(self, tmp_path: Path) -> None:
        number = str(len(UNIT_TYPES))
        menu, state, _, _, _ = build_picker(tmp_path, "additional", [number])
        assert menu.step() == "unit_type_additional"
        assert state.message == "Invalid selection, please try again."
        assert state.selection.installation_type != ATC

    def test_its_number_picks_it_in_the_install_picker(self, tmp_path: Path) -> None:
        number = str(len(UNIT_TYPES))
        menu, state, _, _, _ = build_picker(tmp_path, "install", [number])
        assert menu.step() == "install_options"
        assert state.selection.installation_type == ATC
        assert state.selection.unit_name == "Tools"


class TestInstallOptionsMenuAtc:
    def build(self, tmp_path: Path, **sel: object) -> InstallOptionsMenu:
        ctx = Context.create(afc_path=tmp_path / "afc", home=tmp_path)
        ctx.printer_config_dir.mkdir(parents=True, exist_ok=True)
        (ctx.printer_config_dir / "printer.cfg").write_text("[extruder]\n[extruder1]\n")
        from installer.ui_menus.state import MenuState

        selection = UnitSelection(installation_type=ATC, unit_name="Tools")
        for attr, value in sel.items():
            setattr(selection, attr, value)
        state = MenuState(ctx=ctx, selection=selection)
        deps, _, _ = fake_deps([])
        return InstallOptionsMenu(state, deps)

    def test_only_the_name_and_count_follow_the_toggles(self, tmp_path: Path) -> None:
        rows = row_texts(self.build(tmp_path, atc_tools=2).view())
        unit_rows = [r for r in rows if r.startswith(("10.", "11.", "12.", "13."))]
        assert unit_rows == ["10. Toolchanger Name : Tools", "11. Tool Count : 2"]

    def test_there_is_no_sensor_buffer_or_extruder_row_even_with_two_printer_extruders(
        self, tmp_path: Path
    ) -> None:
        rows = row_texts(self.build(tmp_path).view())
        for word in ("toolhead sensor", "Buffer", "Extruder unit"):
            assert not [r for r in rows if word in r], word

    def test_a_sensor_selection_does_not_add_a_pin_row(self, tmp_path: Path) -> None:
        rows = row_texts(self.build(tmp_path, toolhead_sensor="Sensor").view())
        assert not [r for r in rows if "Toolhead sensor pin" in r]
