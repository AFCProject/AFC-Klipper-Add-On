# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Command line parsing and context building."""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, NamedTuple, Optional, TextIO, Tuple

from installer.platform_core.context import Context
from installer.platform_core.errors import InstallerExit

_VALUE_FLAGS: Dict[str, str] = {
    "a": "moonraker_address",
    "k": "klipper_dir",
    "m": "moonraker_config_file",
    "n": "moonraker_port",
    "s": "klipper_service",
    "b": "branch",
    "p": "printer_config_dir",
    "y": "klipper_venv",
}
SCOPE_ANY = "any"
SCOPE_FIRST = "first"
SCOPE_ADDITIONAL = "additional"
NO_VALUE: Tuple[str, ...] = ()
_ON_OFF: Tuple[str, ...] = ("on", "off")
_USAGE_WIDTH = 28


class Flag(NamedTuple):
    """
    One long flag.

    `values` holds the allowed values, `None` for free text or a value checked later, and
    `NO_VALUE` for a flag without a value. `toggle` is the install toggle an on/off flag
    sets. `scope` is the kind of install the flag applies to. `metavar` names the value in
    the help when `values` does not.
    """

    name: str
    values: Optional[Tuple[str, ...]]
    help: str
    toggle: str = ""
    scope: str = SCOPE_ANY
    metavar: str = ""


# The one table of long flags: parsing, the toggle flags, the install scopes and the help
# are all derived from it. include/py_installer.sh drops long flags without reading it, so a
# value here must not start with -. Keep the two in step: a test in
# tests/installer/test_entrypoint_shims.py runs every row through that script.
LONG_FLAGS: Tuple[Flag, ...] = (
    Flag("unit", None,
         "BoxTurtle_4Lane, BoxTurtle_8Lane, NightOwl, HTLF, QuattroBox,\n"
         "Claymore, EMU, ViViD, OpenAMS, ACE, CFS or ATC", metavar="<unit>"),
    Flag("additional", NO_VALUE, "Add another unit to an existing install"),
    Flag("name", None, "Unit name", metavar="<name>"),
    Flag("existing", ("o", "s", "b"), "Overwrite, skip or back up existing files"),
    Flag("extruder", None, "Printer extruder the unit connects to", metavar="<name>"),
    Flag("extruder-section", None, "Name for a new AFC_extruder section", metavar="<name>"),
    Flag("toolhead", ("sensor", "ramming"), "Toolhead sensor or ramming", scope=SCOPE_FIRST),
    Flag("sensor-pin", None, "Toolhead sensor pin", scope=SCOPE_FIRST, metavar="<pin>"),
    Flag("buffer", None, "Buffer type", metavar="<type>"),
    Flag("advance-pin", None, "TurtleNeck advance pin", metavar="<pin>"),
    Flag("trailing-pin", None, "TurtleNeck trailing pin", metavar="<pin>"),
    Flag("adc-pin", None, "FPS/PSF buffer ADC pin", metavar="<pin>"),
    Flag("share-buffer", None, "Existing buffer an additional unit shares",
         scope=SCOPE_ADDITIONAL, metavar="<name>"),
    Flag("board", None, "HTLF, NightOwl, QuattroBox, Claymore, EMU or ATC board",
         metavar="<type>"),
    Flag("motor", None, "QuattroBox motor", metavar="<type>"),
    Flag("lanes", None, "EMU lane count", metavar="<number>"),
    Flag("tools", None, "ATC tool count", metavar="<number>"),
    Flag("ace-type", None, "ACE version", metavar="<V1|V2_Pro>"),
    Flag("box-uid", None, "First CFS box's uid, when adding another box",
         scope=SCOPE_ADDITIONAL, metavar="<uid>"),
    Flag("includes", _ON_OFF, "Add AFC includes", "afc_includes", SCOPE_FIRST),
    Flag("tip-forming", _ON_OFF, "Enable tip-forming", "tip_forming", SCOPE_FIRST),
    Flag("toolhead-cutter", _ON_OFF, "Enable toolhead cutter", "toolhead_cutter", SCOPE_FIRST),
    Flag("hub-cutter", _ON_OFF, "Enable hub cutter", "hub_cutter", SCOPE_FIRST),
    Flag("kick", _ON_OFF, "Enable kick macro", "kick_macro", SCOPE_FIRST),
    Flag("park", _ON_OFF, "Enable park macro", "park_macro", SCOPE_FIRST),
    Flag("poop", _ON_OFF, "Enable poop macro", "poop_macro", SCOPE_FIRST),
    Flag("wipe", _ON_OFF, "Enable wipe macro", "wipe_macro", SCOPE_FIRST),
    Flag("tip-cut-servo", _ON_OFF, "Include the tip cut servo example", "tip_cut_servo",
         SCOPE_FIRST),
)
_FLAGS: Dict[str, Flag] = {flag.name: flag for flag in LONG_FLAGS}
# long flag -> the install toggle it sets
TOGGLE_FLAGS: Dict[str, str] = {flag.name: flag.toggle for flag in LONG_FLAGS if flag.toggle}


def flag_values(name: str) -> Tuple[str, ...]:
    """
    The values a long flag allows.

    :param name: the flag without its dashes
    :return Tuple[str, ...]: the values, empty for free text or a flag without a value
    """
    return _FLAGS[name].values or ()


def flag_names(scope: str) -> Tuple[str, ...]:
    """
    The long flags that only apply to one kind of install.

    :param scope: `SCOPE_FIRST` or `SCOPE_ADDITIONAL`
    :return Tuple[str, ...]: the flag names, in table order
    """
    return tuple(flag.name for flag in LONG_FLAGS if flag.scope == scope)


def _usage(flag: Flag) -> str:
    """
    The flag with its value as the help shows it.

    :param flag: the long flag
    :return str: for example `--existing <o|s|b>`
    """
    if flag.metavar:
        return f"--{flag.name} {flag.metavar}"
    if flag.values:
        return f"--{flag.name} <{'|'.join(flag.values)}>"
    return f"--{flag.name}"


def _flag_help_lines() -> Tuple[str, ...]:
    """
    The help lines of the long flags, a line break in a help text continues under it.

    :return Tuple[str, ...]: one line per flag, or more for a long help text
    """
    lines: List[str] = []
    for flag in LONG_FLAGS:
        first, *rest = flag.help.split("\n")
        lines.append(f"  {_usage(flag):<{_USAGE_WIDTH}}{first}")
        lines.extend(" " * (_USAGE_WIDTH + 2) + line for line in rest)
    return tuple(lines)


_HELP_LINES = (
    "Usage: install-afc.sh [options]",
    "",
    "Options:",
    "  -a <moonraker address>      Specify the address of the Moonraker server "
    "(default: http://localhost)",
    "  -k <path>                   Specify the path to the Klipper directory",
    "  -m <moonraker config path>  Specify the path to the Moonraker config file "
    "(default: ~/printer_data/config/moonraker.conf)",
    "  -n <moonraker port>         Specify the port of the Moonraker server (default: 7125)",
    "  -s <klipper service name>   Specify the name of the Klipper service (default: klipper)",
    "  -p <printer config dir>     Specify the path to the printer config directory "
    "(default: ~/printer_data/config)",
    "  -b <branch>                 Specify the branch to use (default: main)",
    "  -y <klipper venv dir>       Specify the klipper python venv dir "
    "(default: ~/klippy-env/bin)",
    "  -t                          Run in test mode. This is for development only and should "
    "not be run by regular users. This",
    "                              removes any checks for python and does not attempt to clone "
    "or update the repository. There",
    "                              is NO support provided when this is used.",
    "  -u                          Snapmaker U1 only: install/update afc_lib, upgrading pip "
    "first. Without this,",
    "                              afc_lib is skipped on the U1 since its shipped pip is too "
    "old to build it",
    "                              reliably on every install.",
    "  -h                          Display this help message",
    "",
    "Install a unit without the menu (install-afc.sh only):",
    *_flag_help_lines(),
    "",
    "Example:",
    " {prog} [-a <moonraker address>] [-k <klipper_path>] [-s <klipper_service_name>] "
    "[-m <moonraker_config_path>] [-n <moonraker_port>] [-p <printer_config_dir>] "
    "[-p <printer_config_dir>] [-b <branch>] [-y <klipper venv dir>] [-h] ",
)


@dataclass
class CliArgs:
    """The parsed flags. A value of None means the flag was not given."""

    moonraker_address: Optional[str] = None
    klipper_dir: Optional[str] = None
    moonraker_config_file: Optional[str] = None
    moonraker_port: Optional[str] = None
    klipper_service: Optional[str] = None
    branch: Optional[str] = None
    printer_config_dir: Optional[str] = None
    klipper_venv: Optional[str] = None
    test_mode: bool = False
    force_pip_upgrade: bool = False
    options: Dict[str, str] = field(default_factory=dict)    # long flags by name


def help_text(prog: str) -> str:
    """
    The `-h` text. Only the example line shows the program name.

    :param prog: how the script was invoked (`$0`)
    :return str: help text ending with a newline
    """
    return "\n".join(line.replace("{prog}", prog) for line in _HELP_LINES) + "\n"


def _getopts(argv: List[str]) -> Iterator[Tuple[str, str]]:
    """
    Walk the flags as `getopts` would, yielding `(flag, value)` pairs.

    `value` is empty for `t`, `u`, `h` and a long flag without a value. An unknown flag
    yields `("?", flag)` and a flag missing its value yields `(":", flag)`; the walk stops
    after either.

    :param argv: arguments without the program name
    :return Iterator[Tuple[str, str]]: the flags in order
    """
    index = 0
    while index < len(argv):
        word = argv[index]
        index += 1
        if word == "--" or len(word) < 2 or not word.startswith("-"):
            return
        if word.startswith("--"):
            name = word[2:]
            if name not in _FLAGS:
                yield "?", name
                return
            if _FLAGS[name].values == NO_VALUE:
                yield name, ""
                continue
            if (index >= len(argv)
                or not argv[index]
                or argv[index].startswith("--")):
                yield ":", name
                return
            yield name, argv[index]
            index += 1
            continue
        position = 1
        while position < len(word):
            flag = word[position]
            position += 1
            if flag in ("t", "u", "h"):
                yield flag, ""
            elif flag in _VALUE_FLAGS:
                value = word[position:]
                position = len(word)
                if not value and index >= len(argv):
                    yield ":", flag
                    return
                if not value:
                    value = argv[index]
                    index += 1
                yield flag, value
            else:
                yield "?", flag
                return


def parse_args(
    argv: List[str], prog: str, out: Optional[TextIO] = None, err: Optional[TextIO] = None
) -> CliArgs:
    """
    Parse the flags `-a -k -s -m -n -b -p -y -t -u -h` and the long install flags.

    Flags are handled in order and may be clustered (`-ty /path`). Parsing stops at
    the first non-flag argument or `--`. `-h` prints the help and exits 0 on the spot.
    An unknown flag or a missing value prints getopts' message and exits 1, as does a
    `-b` value starting with `-` (git would read it as an option). A long flag with a
    value it does not allow, or given without `--unit`, also exits 1.

    :param argv: arguments without the program name
    :param prog: program name for messages and the help example
    :param out: stream for the help text, defaults to stdout
    :param err: stream for error messages, defaults to stderr
    :return CliArgs: the parsed flags
    """
    args = CliArgs()
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    for flag, value in _getopts(argv):
        if flag == "h":
            out.write(help_text(prog))
            raise InstallerExit(0)
        if flag == "t":
            args.test_mode = True
        elif flag == "u":
            args.force_pip_upgrade = True
        elif flag == "?":
            err.write(f"{prog}: illegal option -- {value}\n")
            raise InstallerExit(1)
        elif flag == ":":
            err.write(f"{prog}: option requires an argument -- {value}\n")
            raise InstallerExit(1)
        elif flag == "b" and value.startswith("-"):
            err.write(f"{prog}: invalid branch name -- {value}\n")
            raise InstallerExit(1)
        elif flag in _VALUE_FLAGS:
            setattr(args, _VALUE_FLAGS[flag], value)
        else:
            allowed = _FLAGS[flag].values
            if ((allowed
                 and value not in allowed)
                or (flag == "extruder-section"
                    and any(ch.isspace() for ch in value))):
                err.write(f"{prog}: invalid value for --{flag} -- {value}\n")
                raise InstallerExit(1)
            args.options[flag] = value
    if (args.options
        and "unit" not in args.options):
        err.write(f"{prog}: --{next(iter(args.options))} requires --unit\n")
        raise InstallerExit(1)
    return args


def requested_branch(argv: List[str]) -> str:
    """
    The branch asked for with `-b`, scanned quietly so it can be switched to before
    anything else loads.

    Errors and `-h` are ignored here; the real parse reports them.

    :param argv: arguments without the program name
    :return str: the last `-b` value, or an empty string
    """
    branch = ""
    for flag, value in _getopts(argv):
        if flag == "b" and not value.startswith("-"):
            branch = value
    return branch


def build_context(args: CliArgs, script_dir: Path, home: Path, argv: List[str]) -> Context:
    """
    Build the installer context from the flags.

    `afc_path` is the checkout holding the script, never a path under `home`, and the
    Moonraker config defaults to the final printer config directory (issue #853).

    :param args: parsed flags
    :param script_dir: directory of the shim, which is the AFC checkout
    :param home: home directory
    :param argv: the original arguments, kept for the self re-exec
    :return Context: the new context
    """
    defaults = Context.create(afc_path=script_dir, home=home)
    ctx = Context.create(
        afc_path=script_dir,
        home=home,
        printer_config_dir=_path(args.printer_config_dir),
        klipper_dir=_path(args.klipper_dir),
        klipper_venv=_path(args.klipper_venv),
        moonraker_config_file=_path(args.moonraker_config_file),
        klipper_service=_pick(args.klipper_service, defaults.klipper_service),
        moonraker_address=_pick(args.moonraker_address, defaults.moonraker_address),
        moonraker_port=_pick(args.moonraker_port, defaults.moonraker_port),
        branch=_pick(args.branch, defaults.branch),
        test_mode=args.test_mode,
        force_pip_upgrade=args.force_pip_upgrade,
        original_args=list(argv),
    )
    ctx.answers = dict(args.options)
    return ctx


def _path(value: Optional[str]) -> Optional[Path]:
    return Path(value) if value else None


def _pick(value: Optional[str], default: str) -> str:
    return default if value is None else value
