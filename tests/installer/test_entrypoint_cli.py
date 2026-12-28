import io
from pathlib import Path
from typing import List, Tuple

import pytest

from installer import cli
from installer.cli import (
    LONG_FLAGS,
    NO_VALUE,
    SCOPE_ADDITIONAL,
    SCOPE_ANY,
    SCOPE_FIRST,
    TOGGLE_FLAGS,
    CliArgs,
    Flag,
    build_context,
    flag_names,
    flag_values,
    help_text,
    parse_args,
    requested_branch,
)
from installer.platform_core.errors import InstallerExit
from installer.platform_core.toggles import TOGGLES
from installer.unit_registry.registry import UNIT_TYPES

VAR_NAMES = {
    "moonraker_address": "moonraker_address", "klipper_dir": "klipper_dir",
    "moonraker_config_file": "moonraker_config_file", "moonraker_port": "moonraker_port",
    "klipper_service": "klipper_service", "branch": "branch",
    "printer_config_dir": "printer_config_dir", "klipper_venv": "klipper_venv",
}


def parse(argv: List[str], prog: str = "install-afc.sh") -> Tuple[CliArgs, str, str, int]:
    out, err = io.StringIO(), io.StringIO()
    code = 0
    args = CliArgs()
    try:
        args = parse_args(argv, prog, out, err)
    except InstallerExit as exc:
        code = exc.code
    return args, out.getvalue(), err.getvalue(), code






class TestParseArgsErrors:
    @pytest.mark.parametrize(
        "argv,message",
        [
            (["-x"], "illegal option -- x"),
            (["-t", "-q", "-t"], "illegal option -- q"),
            (["-tz"], "illegal option -- z"),
            (["-a"], "option requires an argument -- a"),
            (["-t", "-y"], "option requires an argument -- y"),
            (["-b", "--upload-pack=x"], "invalid branch name -- --upload-pack=x"),
        ],
    )
    def test_exit_one_with_the_getopts_message(self, argv: List[str], message: str) -> None:
        _, out, err, code = parse(argv)
        assert (code, out) == (1, "")
        assert err == f"install-afc.sh: {message}\n"

    def test_help_stops_at_once_even_before_a_bad_flag(self) -> None:
        _, out, err, code = parse(["-t", "-h", "-x"])
        assert (code, err) == (0, "")
        assert out == help_text("install-afc.sh")

    def test_an_earlier_bad_flag_wins_over_help(self) -> None:
        _, out, _, code = parse(["-x", "-h"])
        assert (code, out) == (1, "")

    @pytest.mark.parametrize(
        "argv,expected",
        [
            (["-a", "http://printer", "-k", "/k", "-m", "/m.conf", "-n", "8080", "-s", "svc"],
             CliArgs(moonraker_address="http://printer", klipper_dir="/k",
                     moonraker_config_file="/m.conf", moonraker_port="8080",
                     klipper_service="svc")),
            (["-ty", "/venv"], CliArgs(klipper_venv="/venv", test_mode=True)),
            (["-u"], CliArgs(force_pip_upgrade=True)),
            (["-a/glued", "-n", "1"], CliArgs(moonraker_address="/glued", moonraker_port="1")),
            (["-a", ""], CliArgs(moonraker_address="")),
            (["-b", "one", "-b", "two"], CliArgs(branch="two")),
            (["-t", "stop", "-b", "ignored"], CliArgs(test_mode=True)),
            (["--", "-t"], CliArgs()),
            (["-"], CliArgs()),
            (["-", "-t"], CliArgs()),
            (["-n", "-t"], CliArgs(moonraker_port="-t")),
            (["-p", "--config", "-y", "/v"],
             CliArgs(printer_config_dir="--config", klipper_venv="/v")),
        ],
    )
    def test_values_clusters_and_where_parsing_stops(
        self, argv: List[str], expected: CliArgs
    ) -> None:
        args, out, err, code = parse(argv)
        assert (args, out, err, code) == (expected, "", "", 0)

    @pytest.mark.parametrize("argv,message", [
        (["--nope", "1"], "illegal option -- nope"),
        (["--unit"], "option requires an argument -- unit"),
        (["--unit", ""], "option requires an argument -- unit"),
        (["--unit", "--additional"], "option requires an argument -- unit"),
        (["--unit", "CFS", "--existing", "x"], "invalid value for --existing -- x"),
        (["--unit", "CFS", "--kick", "yes"], "invalid value for --kick -- yes"),
        (["--unit", "CFS", "--extruder-section", "a b"],
         "invalid value for --extruder-section -- a b"),
        (["--kick", "off"], "--kick requires --unit"),
    ])
    def test_long_flag_errors(self, argv: List[str], message: str) -> None:
        _, _, err, code = parse(argv, prog="p")
        assert (code, err) == (1, f"p: {message}\n")


class TestParseArgs:
    def test_defaults(self) -> None:
        assert parse([])[0] == CliArgs()

    def test_each_flag_sets_its_own_field(self) -> None:
        args, _, _, _ = parse(
            ["-a", "A", "-k", "K", "-m", "M", "-n", "N", "-s", "S", "-b", "B", "-p", "P",
             "-y", "Y", "-t", "-u"]
        )
        assert args == CliArgs(
            moonraker_address="A", klipper_dir="K", moonraker_config_file="M",
            moonraker_port="N", klipper_service="S", branch="B", printer_config_dir="P",
            klipper_venv="Y", test_mode=True, force_pip_upgrade=True,
        )

    def test_help_writes_to_the_given_stream_and_exits_zero(self) -> None:
        _, out, err, code = parse(["-h"], prog="./x.sh")
        assert (code, err) == (0, "")
        assert out == help_text("./x.sh")

    def test_default_streams_are_stdout_and_stderr(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(InstallerExit):
            parse_args(["-h"], "p")
        with pytest.raises(InstallerExit):
            parse_args(["-x"], "p")
        captured = capsys.readouterr()
        assert captured.out == help_text("p")
        assert captured.err == "p: illegal option -- x\n"

    def test_long_flags_are_stored_by_name(self) -> None:
        args, _, err, code = parse(["--unit", "CFS", "--additional", "--kick", "off", "-t"])
        assert (code, err) == (0, "")
        assert args.options == {"unit": "CFS", "additional": "", "kick": "off"}
        assert args.test_mode is True


class TestLongFlagTable:
    def test_names_are_unique(self) -> None:
        names = [flag.name for flag in LONG_FLAGS]
        assert len(names) == len(set(names))

    def test_only_additional_takes_no_value(self) -> None:
        assert [flag.name for flag in LONG_FLAGS if flag.values == NO_VALUE] == ["additional"]

    def test_a_flag_without_listed_values_names_its_value(self) -> None:
        assert [flag.name for flag in LONG_FLAGS if flag.values is None and not flag.metavar] == []

    def test_scopes_are_known(self) -> None:
        assert {flag.scope for flag in LONG_FLAGS} == {SCOPE_ANY, SCOPE_FIRST, SCOPE_ADDITIONAL}

    @pytest.mark.parametrize("flag", LONG_FLAGS, ids=[flag.name for flag in LONG_FLAGS])
    def test_every_flag_parses_with_a_value_it_allows(self, flag: Flag) -> None:
        value = ["x"] if flag.values is None else list(flag.values[:1])
        argv = ["--unit", "CFS"] if flag.name != "unit" else []
        args, _, err, code = parse([*argv, f"--{flag.name}", *value])
        assert (code, err) == (0, "")
        assert args.options[flag.name] == (value[0] if value else "")

    @pytest.mark.parametrize("flag", [flag for flag in LONG_FLAGS if flag.values],
                             ids=[flag.name for flag in LONG_FLAGS if flag.values])
    def test_a_value_outside_the_list_is_refused(self, flag: Flag) -> None:
        _, _, err, code = parse(["--unit", "CFS", f"--{flag.name}", "zzz"], prog="p")
        assert (code, err) == (1, f"p: invalid value for --{flag.name} -- zzz\n")


class TestFlagNames:
    def test_first_install_flags(self) -> None:
        assert flag_names(SCOPE_FIRST) == (
            "toolhead", "sensor-pin", "includes", "tip-forming", "toolhead-cutter",
            "hub-cutter", "kick", "park", "poop", "wipe", "tip-cut-servo")

    def test_additional_unit_flags(self) -> None:
        assert flag_names(SCOPE_ADDITIONAL) == ("share-buffer", "box-uid")

    def test_flags_for_any_install(self) -> None:
        assert flag_names(SCOPE_ANY) == (
            "unit", "additional", "name", "existing", "extruder", "extruder-section", "buffer",
            "advance-pin", "trailing-pin", "adc-pin", "board", "motor", "lanes", "tools",
            "ace-type")


class TestFlagValues:
    def test_the_listed_values(self) -> None:
        assert flag_values("toolhead") == ("sensor", "ramming")
        assert flag_values("kick") == ("on", "off")

    def test_free_text_lists_none(self) -> None:
        assert flag_values("name") == ()

    def test_a_flag_without_a_value_lists_none(self) -> None:
        assert flag_values("additional") == ()


class TestToggleFlags:
    def test_flag_to_toggle(self) -> None:
        assert TOGGLE_FLAGS == {
            "includes": "afc_includes", "tip-forming": "tip_forming",
            "toolhead-cutter": "toolhead_cutter", "hub-cutter": "hub_cutter",
            "kick": "kick_macro", "park": "park_macro", "poop": "poop_macro",
            "wipe": "wipe_macro", "tip-cut-servo": "tip_cut_servo",
        }

    def test_every_install_toggle_has_a_flag(self) -> None:
        assert sorted(TOGGLE_FLAGS.values()) == sorted(toggle.key for toggle in TOGGLES)

    def test_toggle_flags_take_on_or_off_on_a_first_install(self) -> None:
        for flag in LONG_FLAGS:
            if flag.name in TOGGLE_FLAGS:
                assert (flag.values, flag.scope) == (("on", "off"), SCOPE_FIRST), flag.name


class TestUsage:
    def test_a_named_value(self) -> None:
        assert cli._usage(Flag("pin", None, "h", metavar="<pin>")) == "--pin <pin>"

    def test_the_name_wins_over_the_listed_values(self) -> None:
        assert cli._usage(Flag("pin", ("a", "b"), "h", metavar="<pin>")) == "--pin <pin>"

    def test_the_listed_values(self) -> None:
        assert cli._usage(Flag("pick", ("a", "b"), "h")) == "--pick <a|b>"

    def test_no_value(self) -> None:
        assert cli._usage(Flag("go", NO_VALUE, "h")) == "--go"


class TestFlagHelpLines:
    def test_one_line_per_flag_with_the_help_in_one_column(self) -> None:
        lines = cli._flag_help_lines()
        assert lines[2] == "  --additional                Add another unit to an existing install"
        assert lines[3] == "  --name <name>               Unit name"
        assert lines[4] == "  --existing <o|s|b>          Overwrite, skip or back up existing files"

    def test_a_long_help_continues_in_the_same_column(self) -> None:
        lines = cli._flag_help_lines()
        assert lines[0] == ("  --unit <unit>               BoxTurtle_4Lane, BoxTurtle_8Lane, "
                            "NightOwl, HTLF, QuattroBox,")
        assert lines[1] == " " * 30 + "Claymore, EMU, ViViD, OpenAMS, ACE, CFS or ATC"
        assert len(lines) == len(LONG_FLAGS) + 1

    def test_the_unit_help_names_every_unit(self) -> None:
        text = help_text("p")
        for unit in UNIT_TYPES:
            assert unit.key in text


class TestHelpText:
    def test_has_every_option_and_ends_with_a_newline(self) -> None:
        text = help_text("p")
        for flag in ("-a ", "-k ", "-m ", "-n ", "-s ", "-p ", "-b ", "-y ", "-t ", "-u ", "-h "):
            assert f"\n  {flag}" in text
        assert text.endswith("[-h] \n")

    def test_lists_the_long_flags(self) -> None:
        text = help_text("p")
        for flag in ("--unit ", "--additional ", "--existing ", "--sensor-pin ", "--box-uid "):
            assert f"\n  {flag}" in text


class TestRequestedBranch:
    @pytest.mark.parametrize(
        "argv,expected",
        [
            ([], ""),
            (["-b", "dev"], "dev"),
            (["-t", "-b", "one", "-b", "two"], "two"),
            (["-bdev"], "dev"),
            (["-x", "-b", "dev"], ""),
            (["-b"], ""),
            (["-a", "-b", "dev"], ""),
            (["stop", "-b", "dev"], ""),
            (["-b", "-evil"], ""),
            (["-b", "dev", "-b", "-evil"], "dev"),
        ],
    )
    def test_quiet_scan(self, argv: List[str], expected: str) -> None:
        assert requested_branch(argv) == expected

    def test_nothing_is_printed(self, capsys: pytest.CaptureFixture[str]) -> None:
        requested_branch(["-x", "-h", "-b", "dev"])
        captured = capsys.readouterr()
        assert (captured.out, captured.err) == ("", "")

    def test_found_after_long_flags(self) -> None:
        assert requested_branch(["--unit", "CFS", "--additional", "-b", "dev"]) == "dev"

    @pytest.mark.parametrize("argv", [
        ["-b", "dev", "--nope", "-b", "main"],
        ["-b", "dev", "--unit"],
        ["-b", "dev", "--unit", "--additional", "-b", "main"],
    ])
    def test_stops_at_a_bad_long_flag(self, argv: List[str]) -> None:
        assert requested_branch(argv) == "dev"


class TestBuildContext:
    def test_defaults(self, tmp_path: Path) -> None:
        ctx = build_context(CliArgs(), tmp_path / "afc", tmp_path, [])
        assert ctx.afc_path == tmp_path / "afc"
        assert ctx.printer_config_dir == tmp_path / "printer_data" / "config"
        assert ctx.klipper_dir == tmp_path / "klipper"
        assert ctx.klipper_venv == tmp_path / "klippy-env" / "bin"
        assert ctx.moonraker_config_file == tmp_path / "printer_data" / "config" / "moonraker.conf"
        assert (ctx.klipper_service, ctx.branch) == ("klipper", "main")
        assert (ctx.moonraker_address, ctx.moonraker_port) == ("http://localhost", "7125")
        assert ctx.test_mode is False
        assert ctx.force_pip_upgrade is False
        assert ctx.original_args == []

    def test_every_flag_overrides_its_value(self, tmp_path: Path) -> None:
        args = CliArgs(
            moonraker_address="http://mr", klipper_dir="/k", moonraker_config_file="/m.conf",
            moonraker_port="80", klipper_service="svc", branch="dev", printer_config_dir="/pc",
            klipper_venv="/venv", test_mode=True, force_pip_upgrade=True,
        )
        ctx = build_context(args, tmp_path / "afc", tmp_path, ["-t", "-b", "dev"])
        assert ctx.moonraker_address == "http://mr"
        assert ctx.klipper_dir == Path("/k")
        assert ctx.moonraker_config_file == Path("/m.conf")
        assert ctx.moonraker_port == "80"
        assert ctx.klipper_service == "svc"
        assert ctx.branch == "dev"
        assert ctx.printer_config_dir == Path("/pc")
        assert ctx.klipper_venv == Path("/venv")
        assert ctx.test_mode is True
        assert ctx.force_pip_upgrade is True
        assert ctx.original_args == ["-t", "-b", "dev"]

    def test_the_moonraker_config_follows_the_printer_config_dir(self, tmp_path: Path) -> None:
        ctx = build_context(CliArgs(printer_config_dir="/pc"), tmp_path / "afc", tmp_path, [])
        assert ctx.moonraker_config_file == Path("/pc/moonraker.conf")

    def test_an_explicit_moonraker_config_is_honored_over_the_default(
        self, tmp_path: Path
    ) -> None:
        args = CliArgs(printer_config_dir="/pc", moonraker_config_file="/elsewhere/mr.conf")
        ctx = build_context(args, tmp_path / "afc", tmp_path, [])
        assert ctx.moonraker_config_file == Path("/elsewhere/mr.conf")

    def test_an_empty_moonraker_config_falls_back_to_the_default(self, tmp_path: Path) -> None:
        ctx = build_context(CliArgs(moonraker_config_file=""), tmp_path / "afc", tmp_path, [])
        assert ctx.moonraker_config_file == tmp_path / "printer_data" / "config" / "moonraker.conf"

    def test_empty_path_flags_fall_back_to_the_defaults(self, tmp_path: Path) -> None:
        args = CliArgs(printer_config_dir="", klipper_dir="", klipper_venv="")
        ctx = build_context(args, tmp_path / "afc", tmp_path, [])
        assert ctx.printer_config_dir == tmp_path / "printer_data" / "config"
        assert ctx.klipper_dir == tmp_path / "klipper"
        assert ctx.klipper_venv == tmp_path / "klippy-env" / "bin"

    def test_an_explicitly_empty_text_flag_is_kept(self, tmp_path: Path) -> None:
        ctx = build_context(CliArgs(branch="", klipper_service=""), tmp_path / "afc", tmp_path, [])
        assert (ctx.branch, ctx.klipper_service) == ("", "")

    def test_afc_path_is_the_script_dir_not_under_home(self, tmp_path: Path) -> None:
        ctx = build_context(CliArgs(), Path("/opt/AFC"), tmp_path, [])
        assert ctx.afc_path == Path("/opt/AFC")

    def test_long_flags_become_answers(self, tmp_path: Path) -> None:
        args = CliArgs(options={"unit": "CFS"})
        ctx = build_context(args, tmp_path, tmp_path, [])
        assert ctx.answers == {"unit": "CFS"}
        assert ctx.answers is not args.options
