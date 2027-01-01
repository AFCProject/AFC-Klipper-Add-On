import re
import shutil
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from installer.install_flow.install import InstallOptions, install_afc
from installer.platform_core.context import Context
from installer.ui_menus.install_options_menu import InstallOptionsMenu
from installer.unit_registry.atc import (
    HYDRA_HOTENDS,
    TEMPLATE_DIR,
    _tool_section_name,
    hydra_extruder_names,
    render_atc_config,
    tool_extruder_name,
    tool_led_options,
    tool_sensor_options,
    trim_hydra_config,
)
from installer.unit_registry.options import NumberOption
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
from tests.installer.test_ui_menus_picker import listed
from tests.installer.unit_rows import install_rows

REPO_ROOT = Path(__file__).resolve().parents[2]
HYDRA_TEMPLATE = REPO_ROOT / "templates" / "AFC_Hydra.cfg"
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


class TestToolLedOptions:
    COMMENTED = "#led_name: neopixel <name>\n#status_led_idx: 1"

    @pytest.mark.parametrize("index,led", [(0, "tool_0"), (7, "tool_7")])
    def test_a_hydra_tool_uses_the_led_of_its_port(self, index: int, led: str) -> None:
        assert tool_led_options(index, True) == "led_name: neopixel " + led + "\nstatus_led_idx: 1"

    def test_a_tool_past_the_hydra_outputs_is_commented_out(self) -> None:
        assert tool_led_options(8, True) == self.COMMENTED

    def test_without_a_hydra_it_is_commented_out(self) -> None:
        assert tool_led_options(0, False) == self.COMMENTED


class TestToolSensorOptions:
    def options(self, shared: bool) -> List[str]:
        return [line for line in tool_sensor_options(shared).splitlines() if line[0] != "#"]

    def test_a_new_tool_has_a_virtual_sensor_and_no_auto_load(self) -> None:
        assert self.options(False) == [
            "pin_tool_start: virtual", "standalone_auto_load_unload: False"]

    def test_a_shared_section_sets_nothing_that_would_replace_its_own_values(self) -> None:
        assert self.options(True) == []


class TestToolSectionName:
    @pytest.mark.parametrize("sections,expected", [
        ({}, "extruder1"),
        ({"extruder1": "Left"}, "Left"),
        ({"extruder": "extruder1"}, "atc_extruder1"),
        ({"extruder": "extruder1", "extruder2": "atc_extruder1"}, "atc_atc_extruder1"),
    ])
    def test_it_reuses_the_tools_own_section_or_picks_a_free_name(
        self, sections: Dict[str, str], expected: str
    ) -> None:
        assert _tool_section_name("extruder1", sections) == expected


class TestTemplates:
    def test_the_three_template_files_ship(self) -> None:
        assert sorted(p.name for p in TEMPLATE_DIR.iterdir()) == [
            "header.tmpl", "tool.tmpl", "unit.tmpl"]

    def test_only_the_known_placeholders_are_used_and_nothing_else_has_a_dollar(self) -> None:
        for path in TEMPLATE_DIR.iterdir():
            text = path.read_text()
            assert set(re.findall(r"\$(\w+)", text)) <= {
                "unit_name", "section_name", "sensor_options", "led_options"}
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

    @pytest.mark.parametrize("hydra", [True, False])
    def test_every_tool_has_a_virtual_sensor_and_no_auto_load(self, hydra: bool) -> None:
        tools = render_atc_config("Tools", 9, hydra).split("\n[AFC_extruder ")[1:]
        assert len(tools) == 9
        for tool in tools:
            options = re.findall(r"^(pin_tool_start|standalone_auto_load_unload): (.+)$", tool,
                                 re.M)
            assert options == [("pin_tool_start", "virtual"),
                               ("standalone_auto_load_unload", "False")]

    def test_a_tool_on_an_existing_section_adds_to_it(self) -> None:
        text = render_atc_config("Rack", 3, existing={"extruder1": "Left", "extruder7": "Other"})
        assert re.findall(r"^\[AFC_extruder (.+)\]", text, re.M) == [
            "extruder", "Left", "extruder2"]
        own, shared, last = text.split("\n[AFC_extruder ")[1:]
        assert "\npin_tool_start: virtual\n" in own
        assert "\npin_tool_start" not in shared
        assert "\ntoolchanger_unit: Rack\n" in shared
        assert "\npin_tool_start: virtual\n" in last

    def test_a_default_name_taken_by_another_tool_gets_its_own_section(self) -> None:
        text = render_atc_config("Rack", 2, existing={"extruder": "extruder1"})
        shared, own = text.split("\n[AFC_extruder ")[1:]
        assert shared.startswith("extruder1]\n")
        assert "\nextruder_name:" not in shared
        assert own.startswith("atc_extruder1]\ntoolchanger_unit: Rack\nextruder_name: extruder1\n")
        assert "\npin_tool_start: virtual\n" in own

    def test_nothing_is_left_unrendered(self) -> None:
        assert "$" not in render_atc_config("Tools", 4)

    def test_the_tool_count_is_not_capped_by_the_templates(self) -> None:
        text = render_atc_config("Tools", 8)
        assert text.count("[AFC_extruder ") == 8

    def test_a_hydra_tool_has_an_led_that_the_board_file_defines(self) -> None:
        text = render_atc_config("Tools", 9, hydra=True)
        leds = re.findall(r"^led_name: (.+)\nstatus_led_idx: 1$", text, re.M)
        assert leds == [name for name in hydra_sections(HYDRA_TEMPLATE.read_text())
                        if name.startswith("neopixel")]
        assert text.count("#led_name: ") == 1

    def test_no_led_is_set_without_a_hydra(self) -> None:
        text = render_atc_config("Tools", 2)
        assert not re.search(r"^(led_name|status_led_idx)", text, re.M)
        assert text.count("#led_name: ") == 2


class TestHydraExtruderNames:
    @pytest.mark.parametrize("tools,expected", [
        (1, ["extruder"]),
        (3, ["extruder", "extruder1", "extruder2"]),
        (8, ["extruder"] + ["extruder" + str(n) for n in range(1, 8)]),
        (9, ["extruder"] + ["extruder" + str(n) for n in range(1, 8)]),
    ])
    def test_one_per_tool_up_to_the_outputs_of_the_board(
        self, tools: int, expected: List[str]
    ) -> None:
        assert hydra_extruder_names(tools) == expected


def hydra_sections(text: str) -> List[str]:
    return re.findall(r"^\[((?:extruder|heater_fan|neopixel)[^\]]*)\]", text, re.M)


class TestTrimHydraConfig:
    def trimmed(self, tmp_path: Path, tools: int) -> str:
        board = tmp_path / "AFC_Hydra.cfg"
        shutil.copy(HYDRA_TEMPLATE, board)
        trim_hydra_config(board, tools)
        return board.read_text()

    def test_only_the_hotends_with_a_tool_are_left(self, tmp_path: Path) -> None:
        text = self.trimmed(tmp_path, 2)
        assert hydra_sections(text) == [
            "extruder", "extruder1", "heater_fan he0_fan", "heater_fan he1_fan",
            "neopixel tool_0", "neopixel tool_1"]
        assert "\nheater: extruder, extruder1\n" in text

    def test_the_rest_of_the_file_is_kept(self, tmp_path: Path) -> None:
        text = self.trimmed(tmp_path, 1)
        for kept in ("[include mcu/Hydra.cfg]", "[mcu Hydra]", "[temperature_sensor Hydra]",
                     "[controller_fan hydra_fan]", "######### Fans ", "######### Sensors ",
                     "######### LEDs "):
            assert kept in text, kept

    @pytest.mark.parametrize("tools", [1, 2, 7])
    def test_a_removed_fan_takes_its_comments_along(self, tmp_path: Path, tools: int) -> None:
        text = self.trimmed(tmp_path, tools)
        assert re.findall(r"^# tachometer_pin: Hydra:(\w+)$", text, re.M) == [
            *[f"TAC{number}" for number in range(tools)], "TAC8"]
        assert text.count("3 pin TACH enabled hotend fan") == tools
        assert text.count("3 pin TACH enabled controller fan") == 1
        assert "\n\n\n" not in text
        assert not text.endswith("\n\n")

    @pytest.mark.parametrize("tools", [8, 12])
    def test_a_full_board_is_the_shipped_template(self, tmp_path: Path, tools: int) -> None:
        assert HYDRA_HOTENDS == 8
        assert self.trimmed(tmp_path, tools) == HYDRA_TEMPLATE.read_text()


class TestAtcDefaultName:
    def test_it_is_tools(self) -> None:
        assert tool_unit().default_name == "Tools"


class TestAtcCopyFiles:
    def run(self, tree: PrinterTree, name: str, tools: int):  # type: ignore[no-untyped-def]
        ctx = make_ctx(tree)
        ctx.afc_config_dir.mkdir(parents=True, exist_ok=True)
        sel = UnitSelection(installation_type=ATC, unit_name=name, atc_tools=tools,
                            atc_board_type="None")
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
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_board_type="None")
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
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_tools=2,
                            atc_board_type="None")
        console, prompter = RecordingConsole(), ScriptedPrompter(["o"])
        tool_unit().copy_files(ctx, console, prompter, sel)
        assert hardware.read_text() == render_atc_config("Tools", 2)
        assert console.messages == [
            ("WARNING", f"Destination already exists: {hardware}"),
            ("INFO", f"Overwritten: {hardware}"),
        ]


    def test_no_board_file_is_copied_without_a_board(self, printer_tree: PrinterTree) -> None:
        ctx, _, _, _ = self.run(printer_tree, "Tools", 2)
        assert [p.name for p in ctx.afc_config_dir.rglob("*Hydra*")] == []


class TestAtcInstallAdditional:
    HARDWARE = "[AFC_extruder e0]\npin_tool_start: buffer\nextruder_name: extruder\n"

    def run(self, tree: PrinterTree, board: str):  # type: ignore[no-untyped-def]
        ctx = Context.create(REPO_ROOT, home=tree.home)
        (ctx.afc_config_dir / "mcu").mkdir(parents=True, exist_ok=True)
        (ctx.afc_config_dir / "AFC_Hardware.cfg").write_text(self.HARDWARE)
        sel = UnitSelection(installation_type=ATC, unit_name="Tools_1", atc_tools=2,
                            atc_board_type=board, is_additional_unit=True)
        console = RecordingConsole()
        tool_unit().install_additional(ctx, console, ScriptedPrompter([]), sel)
        return ctx, console

    def test_it_writes_its_own_file_and_leaves_the_hardware_file(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx, console = self.run(printer_tree, "None")
        cfg = ctx.afc_config_dir
        assert sorted(p.name for p in cfg.rglob("*.cfg")) == ["AFC_Hardware.cfg", "AFC_Tools_1.cfg"]
        assert (cfg / "AFC_Hardware.cfg").read_text() == self.HARDWARE
        text = (cfg / "AFC_Tools_1.cfg").read_text()
        assert text == render_atc_config("Tools_1", 2, existing={"extruder": "e0"})
        assert re.findall(r"^\[AFC_extruder (.+)\]", text, re.M) == ["e0", "extruder1"]
        assert console.messages == []

    def test_the_hydra_files_are_copied(self, printer_tree: PrinterTree) -> None:
        ctx, console = self.run(printer_tree, "Hydra")
        cfg = ctx.afc_config_dir
        assert (cfg / "mcu" / "Hydra.cfg").is_file()
        assert hydra_sections((cfg / "AFC_Hydra.cfg").read_text())[:2] == ["extruder", "extruder1"]
        assert "\nled_name: neopixel tool_1\n" in (cfg / "AFC_Tools_1.cfg").read_text()
        assert console.messages == []


class TestAtcWriteConfig:
    @pytest.mark.parametrize("board", ["Hydra", "None"])
    def test_it_writes_the_named_file_and_the_board_files_when_selected(
        self, printer_tree: PrinterTree, board: str
    ) -> None:
        ctx = Context.create(REPO_ROOT, home=printer_tree.home)
        (ctx.afc_config_dir / "mcu").mkdir(parents=True, exist_ok=True)
        sel = UnitSelection(installation_type=ATC, unit_name="Rack", atc_board_type=board)
        console = RecordingConsole()
        tool_unit()._write_config(ctx, console, ScriptedPrompter([]), sel, "AFC_x.cfg")
        assert (ctx.afc_config_dir / "AFC_x.cfg").read_text() == (
            render_atc_config("Rack", 1, board == "Hydra"))
        assert (ctx.afc_config_dir / "AFC_Hydra.cfg").exists() is (board == "Hydra")
        assert console.messages == []


class TestAtcAdditionalRefusal:
    def test_lanes_alone_do_not_refuse_it(self, printer_tree: PrinterTree) -> None:
        ctx = make_ctx(printer_tree)
        ctx.afc_config_dir.mkdir(parents=True, exist_ok=True)
        (ctx.afc_config_dir / "AFC_Turtle_1.cfg").write_text(
            "#[AFC_Toolchanger Old]\n[AFC_stepper lane1]\n")
        write_printer_cfg(ctx, "extruder")
        assert tool_unit().additional_refusal(ctx, UnitSelection(unit_name="Tools_1")) is None

    @pytest.mark.parametrize("name", ["AFC/AFC_Hardware.cfg", "printer.cfg"])
    def test_an_existing_toolchanger_refuses_it(
        self, printer_tree: PrinterTree, name: str
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.afc_config_dir.mkdir(parents=True, exist_ok=True)
        (ctx.printer_config_dir / name).write_text("[AFC_Toolchanger Rack]\n")
        assert tool_unit().additional_refusal(ctx, UnitSelection()) == (
            "Toolchanger Rack is already installed, only one is supported.")

    def test_a_toolchanger_in_an_included_file_refuses_it(self, printer_tree: PrinterTree) -> None:
        ctx = make_ctx(printer_tree)
        ctx.printer_config_dir.mkdir(parents=True, exist_ok=True)
        (ctx.printer_config_dir / "printer.cfg").write_text("[include tools/*.cfg]\n")
        (ctx.printer_config_dir / "tools").mkdir()
        (ctx.printer_config_dir / "tools" / "ktc.cfg").write_text("[AFC_Toolchanger KTC]\n")
        assert tool_unit().additional_refusal(ctx, UnitSelection()) == (
            "Toolchanger KTC is already installed, only one is supported.")

    @pytest.mark.parametrize("name,board,expected", [
        ("Hydra", "Hydra",
         "The name Hydra is used by the Hydra board file, please choose another name."),
        ("Hydra", "None", None),
        ("Rack", "Hydra", None),
    ])
    def test_the_name_of_the_board_file_is_refused_only_with_that_board(
        self, printer_tree: PrinterTree, name: str, board: str, expected: Optional[str]
    ) -> None:
        sel = UnitSelection(unit_name=name, atc_board_type=board)
        assert tool_unit().additional_refusal(make_ctx(printer_tree), sel) == expected

    @pytest.mark.parametrize("name", ["Hardware", "auto_vars"])
    def test_a_name_whose_config_file_exists_is_refused(
        self, printer_tree: PrinterTree, name: str
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.afc_config_dir.mkdir(parents=True, exist_ok=True)
        sel = UnitSelection(unit_name=name)
        assert tool_unit().additional_refusal(ctx, sel) is None
        (ctx.afc_config_dir / f"AFC_{name}.cfg").write_text("")
        assert tool_unit().additional_refusal(ctx, sel) == (
            "AFC_" + name + ".cfg already exists, please choose another name.")


class TestAtcCopyHydra:
    def run(self, tree: PrinterTree, answers: List[str]):  # type: ignore[no-untyped-def]
        ctx = Context.create(REPO_ROOT, home=tree.home)
        (ctx.afc_config_dir / "mcu").mkdir(parents=True, exist_ok=True)
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_tools=2,
                            atc_board_type="Hydra")
        console, prompter = RecordingConsole(), ScriptedPrompter(answers)
        return ctx, sel, console, prompter

    def test_both_files_are_copied_for_the_chosen_tools(self, printer_tree: PrinterTree) -> None:
        ctx, sel, console, prompter = self.run(printer_tree, [])
        tool_unit().copy_files(ctx, console, prompter, sel)
        cfg = ctx.afc_config_dir
        assert (cfg / "AFC_Hardware.cfg").read_text() == render_atc_config("Tools", 2, hydra=True)
        assert (cfg / "mcu" / "Hydra.cfg").read_text() == (
            REPO_ROOT / "config" / "mcu" / "Hydra.cfg").read_text()
        assert hydra_sections((cfg / "AFC_Hydra.cfg").read_text()) == [
            "extruder", "extruder1", "heater_fan he0_fan", "heater_fan he1_fan",
            "neopixel tool_0", "neopixel tool_1"]
        assert console.messages == []

    def test_existing_files_are_kept_when_the_user_skips(self, printer_tree: PrinterTree) -> None:
        ctx, sel, console, prompter = self.run(printer_tree, ["s", "s"])
        files = [ctx.afc_config_dir / "mcu" / "Hydra.cfg", ctx.afc_config_dir / "AFC_Hydra.cfg"]
        for path in files:
            path.write_text("mine\n")
        tool_unit()._copy_hydra(ctx, console, prompter, sel)
        assert [path.read_text() for path in files] == ["mine\n", "mine\n"]
        assert prompter.prompts == [OVERWRITE_PROMPT] * 2
        assert console.messages == [
            message for path in files for message in (
                ("WARNING", f"Destination already exists: {path}"), ("INFO", f"Skipped: {path}"))]


class TestAtcMessage:
    HYDRA_LINES = (
        "\n- Set the serial or CAN bus id and the sensor_type of every hotend in "
        "{cfg}/AFC_Hydra.cfg\n"
        "\n- Keep only the motor options of [extruder] in your printer config, the Hydra "
        "file has its heater and sensor. Remove any [extruder1] and up that it also has.\n"
    )

    @pytest.mark.parametrize("tools,missing", [(2, ""), (9, "extruder8")])
    def test_a_hydra_provides_the_extruders_it_has_outputs_for(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch, tools: int, missing: str
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx)
        sel = UnitSelection(installation_type=ATC, atc_tools=tools, atc_board_type="Hydra")
        expected = (DOCK_LINE + self.HYDRA_LINES).format(cfg=ctx.afc_config_dir)
        if missing:
            expected += missing_line(missing)
        assert tool_unit().message(ctx, sel) == expected

    def test_every_tool_is_listed_when_the_printer_has_no_extruder_section(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx)
        sel = UnitSelection(installation_type=ATC, atc_tools=2, atc_board_type="None")
        expected = DOCK_LINE.format(cfg=ctx.afc_config_dir) + missing_line("extruder, extruder1")
        assert tool_unit().message(ctx, sel) == expected

    def test_only_the_missing_tools_are_listed(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx, "extruder")
        sel = UnitSelection(installation_type=ATC, atc_tools=3, atc_board_type="None")
        expected = (DOCK_LINE.format(cfg=ctx.afc_config_dir)
                    + missing_line("extruder1, extruder2"))
        assert tool_unit().message(ctx, sel) == expected

    def test_nothing_is_listed_when_every_extruder_exists(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx, "extruder", "extruder1")
        sel = UnitSelection(installation_type=ATC, atc_tools=2, atc_board_type="None")
        assert tool_unit().message(ctx, sel) == DOCK_LINE.format(cfg=ctx.afc_config_dir)

    def test_extra_printer_extruders_are_not_a_problem(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx, "extruder", "extruder1", "extruder2")
        sel = UnitSelection(installation_type=ATC, atc_tools=1, atc_board_type="None")
        assert tool_unit().message(ctx, sel) == DOCK_LINE.format(cfg=ctx.afc_config_dir)


class TestAtcSetupSteps:
    def test_the_steps_name_the_given_file(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx, "extruder")
        sel = UnitSelection(installation_type=ATC, atc_board_type="None")
        expected = DOCK_LINE.format(cfg=ctx.afc_config_dir).replace("AFC_Hardware", "AFC_Rack")
        assert tool_unit()._setup_steps(ctx, sel, "AFC_Rack.cfg") == expected


class TestAtcAdditionalMessage:
    def test_it_lists_the_steps_and_how_lanes_feed_the_tools(
        self, printer_tree: PrinterTree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("AFC_EXTRUDER_COUNT", raising=False)
        ctx = make_ctx(printer_tree)
        write_printer_cfg(ctx, "extruder")
        sel = UnitSelection(installation_type=ATC, unit_name="Rack", atc_tools=2,
                            atc_board_type="None")
        steps = DOCK_LINE.format(cfg=ctx.afc_config_dir).replace("AFC_Hardware", "AFC_Rack")
        assert tool_unit().additional_message(ctx, sel) == (
            "Rack created successfully.\n" + steps + missing_line("extruder1")
            + "\n- Your lanes still feed the same extruder as before. To feed another tool, set "
            "extruder in the lane or its unit to that tool, and change its pin_tool_start in "
            + str(ctx.afc_config_dir) + "/AFC_Rack.cfg from virtual to a sensor pin or buffer.\n")


class TestAtcInstallOptions:
    def test_the_rows_are_the_name_and_the_tool_count(self) -> None:
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_tools=3)
        assert install_rows(tool_unit(), sel) == [
            "Toolchanger Name : Tools", "Tool Count : 3", "Heater Board : Hydra"]

    def test_the_count_is_typed_in(self, printer_tree: PrinterTree) -> None:
        count = tool_unit().install_options()[1]
        sel = UnitSelection(installation_type=ATC, atc_tools=1)
        console, prompter = RecordingConsole(), ScriptedPrompter(["12"])
        assert count.activate(make_ctx(printer_tree), console, prompter, sel) == "Tool Count: 12"
        assert sel.atc_tools == 12
        assert prompter.prompts == ["Enter Tool Count (1-99, press enter to keep 1): "]
        assert console.messages == []

    def test_the_count_is_limited_to_the_extruders_klipper_loads(self) -> None:
        count = tool_unit().install_options()[1]
        assert isinstance(count, NumberOption)
        assert (count.minimum, count.maximum) == (1, 99)

    def test_the_board_starts_at_hydra_and_can_be_off(self, printer_tree: PrinterTree) -> None:
        board = tool_unit().install_options()[2]
        sel = UnitSelection(installation_type=ATC)
        seen = [sel.atc_board_type]
        for _ in range(2):
            board.activate(make_ctx(printer_tree), RecordingConsole(), ScriptedPrompter([]), sel)
            seen.append(sel.atc_board_type)
        assert seen == ["Hydra", "None", "Hydra"]


class TestAtcAdditionalOptions:
    def test_the_rows_match_the_install_screen_but_the_name_offers_a_free_one(
        self, printer_tree: PrinterTree
    ) -> None:
        sel = UnitSelection(installation_type=ATC, unit_name="Tools_1", atc_tools=3)
        options = tool_unit().additional_options()
        assert [f"{o.label} : {o.value(sel)}" for o in options] == [
            "Toolchanger Name : Tools_1", "Tool Count : 3", "Heater Board : Hydra"]
        prompter = ScriptedPrompter([""])
        options[0].activate(make_ctx(printer_tree), RecordingConsole(), prompter, sel)
        assert prompter.prompts == ["Enter name for unit (Default: Tools_1): "]
        assert sel.unit_name == "Tools_1"
        assert sel.turtle_renamed is True


class TestAtcHardwareOptions:
    def test_both_options_have_their_flag(self) -> None:
        options = tool_unit()._hardware_options()
        assert [(o.label, getattr(o, "flag")) for o in options] == [
            ("Tool Count", "tools"), ("Heater Board", "board")]


class TestAtcRegistration:
    def test_it_is_the_last_type_so_no_menu_number_moves(self) -> None:
        assert UNIT_TYPES[-1] is tool_unit()

    def test_it_skips_the_steps_that_assume_one_toolhead_extruder(self) -> None:
        unit = tool_unit()
        assert unit.toolhead_setup is False
        assert unit.ramming_supported is False
        assert unit.buffer_selectable is False

    def test_every_other_type_keeps_the_toolhead_setup(self) -> None:
        others = [u for u in UNIT_TYPES if u is not tool_unit()]
        assert all(u.toolhead_setup for u in others)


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
        assert text == render_atc_config("Tools", 3, hydra=True)
        assert re.findall(r"^pin_tool_start: (.+)$", text, re.M) == ["virtual"] * 3
        assert "extruder_name" not in text
        assert console.messages == [("INFO", "Installing afc_lib into the Klipper venv...")]

    def test_no_unit_or_buffer_file_is_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AFC_EXTRUDER_COUNT", "2")
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_tools=2,
                            atc_board_type="None")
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
        sel = UnitSelection(installation_type=ATC, unit_name="Tools", atc_tools=3,
                            atc_board_type="None")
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


class TestUnitTypeMenuAtc:
    @pytest.mark.parametrize("mode", ["install", "additional"])
    def test_both_pickers_list_every_type(self, tmp_path: Path, mode: str) -> None:
        menu, _, _, _, _ = build_picker(tmp_path, mode, [])
        entries = listed(menu.view())
        assert entries == [f"{n}. {u.display_name}" for n, u in enumerate(UNIT_TYPES, 1)]
        assert entries[-1] == f"{len(UNIT_TYPES)}. {ATC}"

    def test_its_number_picks_it_in_the_additional_picker(self, tmp_path: Path) -> None:
        number = str(len(UNIT_TYPES))
        menu, state, _, _, _ = build_picker(tmp_path, "additional", [number])
        assert menu.step() == "additional_options"
        assert state.selection.installation_type == ATC
        assert state.selection.is_additional_unit is True
        assert state.selection.additional_buffer_type == "None"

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

    def test_only_the_name_count_and_board_follow_the_toggles(self, tmp_path: Path) -> None:
        rows = row_texts(self.build(tmp_path, atc_tools=2).view())
        unit_rows = [r for r in rows if r.startswith(("10.", "11.", "12.", "13."))]
        assert unit_rows == [
            "10. Toolchanger Name : Tools", "11. Tool Count : 2", "12. Heater Board : Hydra"]

    def test_there_is_no_sensor_buffer_or_extruder_row_even_with_two_printer_extruders(
        self, tmp_path: Path
    ) -> None:
        rows = row_texts(self.build(tmp_path).view())
        for word in ("toolhead sensor", "Buffer", "Extruder unit"):
            assert not [r for r in rows if word in r], word

    def test_a_sensor_selection_does_not_add_a_pin_row(self, tmp_path: Path) -> None:
        rows = row_texts(self.build(tmp_path, toolhead_sensor="Sensor").view())
        assert not [r for r in rows if "Toolhead sensor pin" in r]
