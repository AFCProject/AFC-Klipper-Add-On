# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Editable-install AFC's `afc_lib` package into Klipper's venv."""
from __future__ import annotations

import os
import shlex
from typing import List, Optional, Tuple

from installer.platform_core.console import Console
from installer.platform_core.context import Context
from installer.platform_core.errors import InstallerExit
from installer.platform_core.system import CommandRunner, run_or_exit

_NOT_INSTALLED_ERROR = (
    "afc_lib is not installed on this Snapmaker U1 and AFC cannot load without it; "
    "rerun install-afc.sh with -u to install it."
)

# afc_lib has only a pyproject.toml, no setup.py, so its editable install relies on the
# PEP 660 build hook pip added in 21.3.
_MIN_PIP_VERSION = (21, 3)


def _run_pip(runner: CommandRunner, argv: List[str], escalate: bool) -> None:
    """
    Run a pip command, through `su root -c` when it needs to escalate.

    :param runner: command runner
    :param argv: the pip command
    :param escalate: whether to run it as root via `su` instead of directly
    """
    if escalate:
        run_or_exit(runner, ["su", "root", "-c", shlex.join(argv)])
    else:
        run_or_exit(runner, argv)


def _afc_lib_present(runner: CommandRunner, python: str) -> bool:
    """
    Whether `afc_lib` is already importable in the venv's interpreter.

    :param runner: command runner
    :param python: path to the venv's `python`
    :return bool: True if `python -c "import afc_lib"` exits zero
    """
    result = runner.run([python, "-c", "import afc_lib"], capture=True)
    return result.returncode == 0


def _pip_version(runner: CommandRunner, python: str) -> Optional[Tuple[int, ...]]:
    """
    Query the venv's pip version.

    :param runner: command runner
    :param python: path to the venv's `python`
    :return tuple[int, ...]: parsed version, or `None` if it couldn't be determined
    """
    result = runner.run([python, "-c", "import pip; print(pip.__version__)"], capture=True)
    if result.returncode != 0:
        return None
    try:
        return tuple(int(part) for part in result.stdout.strip().split("."))
    except ValueError:
        return None


def _check_pip_version(console: Console, runner: CommandRunner, python: str) -> None:
    """
    Stop the installer if the venv's pip is too old for afc_lib's editable install.

    A version that can't be determined is not treated as too old; pip itself will raise
    a clearer error if the install actually fails.

    :param console: where the error message goes
    :param runner: command runner
    :param python: path to the venv's `python`
    """
    version = _pip_version(runner, python)
    if version is None or version >= _MIN_PIP_VERSION:
        return
    version_str = ".".join(str(part) for part in version)
    min_str = ".".join(str(part) for part in _MIN_PIP_VERSION)
    error_str = (
        f"pip {version_str} is too old to install afc_lib; pip {min_str} or newer is "
        f"required. Upgrade it with '{python} -m pip install --upgrade pip'."
    )
    console.print_msg("ERROR", error_str)
    raise InstallerExit(1)


def uninstall_afc_lib(
    ctx: Context, console: Console, runner: CommandRunner, euid: Optional[int] = None
) -> None:
    """
    Uninstall the `afc_lib` package from the Klipper venv with `pip uninstall -y`.

    `pip uninstall` exits 0 even when the package isn't installed, so this always runs.
    Escalates with the same `su` logic as `install_afc_lib`, since that's how it may
    have been installed in the first place.

    :param ctx: installer context
    :param console: where the progress message goes
    :param runner: command runner
    :param euid: effective user id, defaults to the current process's (Snapmaker only)
    """
    console.print_msg("INFO", "Removing afc_lib from the Klipper venv...")
    python = ctx.klipper_venv / "python"
    user = os.geteuid() if euid is None else euid
    escalate = ctx.is_snapmaker and user != 0
    _run_pip(runner, [str(python), "-m", "pip", "uninstall", "--disable-pip-version-check",
                      "-y", "afc_lib"], escalate)


def install_afc_lib(
    ctx: Context, console: Console, runner: CommandRunner, euid: Optional[int] = None
) -> None:
    """
    Editable-install `afc_lib` into Klipper's venv with `pip install -e`.

    Runs on every install and update so a `git pull` always picks up `afc_lib`'s own
    dependency changes. The Snapmaker U1 runs Klipper as root but AFC installs as
    `lava`, so a non-root install escalates with `su` to reach the real site-packages.
    The U1's shipped pip is old enough that this step is opt-in there via `-u`; without
    it, an already-installed `afc_lib` is left alone, but a never-installed one stops
    with an error instead of a silent skip, since AFC can't load without it. Stops with
    an error if pip itself is still too old for an editable install once reached.

    :param ctx: installer context
    :param console: where the progress message goes
    :param runner: command runner
    :param euid: effective user id, defaults to the current process's (Snapmaker only)
    """
    python = ctx.klipper_venv / "python"
    if ctx.is_snapmaker and not ctx.force_pip_upgrade:
        if _afc_lib_present(runner, str(python)):
            console.print_msg(
                "INFO", "Skipping afc_lib install on Snapmaker; pass -u to install/update it.")
            return
        console.print_msg("ERROR", _NOT_INSTALLED_ERROR)
        raise InstallerExit(1)
    console.print_msg("INFO", "Installing afc_lib into the Klipper venv...")
    package_dir = ctx.afc_path / "lib"
    user = os.geteuid() if euid is None else euid
    escalate = ctx.is_snapmaker and user != 0
    if ctx.is_snapmaker and ctx.force_pip_upgrade:
        console.print_msg("INFO", "Upgrading pip before installing afc_lib...")
        _run_pip(runner, [str(python), "-m", "pip", "install", "--disable-pip-version-check",
                          "--upgrade", "pip"], escalate)
    _check_pip_version(console, runner, str(python))
    _run_pip(runner, [str(python), "-m", "pip", "install", "--disable-pip-version-check",
                      "-e", str(package_dir)], escalate)
