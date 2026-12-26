# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""Editable-install AFC's `afc_lib` package into Klipper's venv."""
from __future__ import annotations

import os
from typing import List, Optional

from installer.platform_core.console import Console
from installer.platform_core.context import Context
from installer.platform_core.system import CommandRunner, run_or_exit


def _run_pip(runner: CommandRunner, argv: List[str], escalate: bool) -> None:
    """
    Run a pip command, through `su root -c` when it needs to escalate.

    :param runner: command runner
    :param argv: the pip command
    :param escalate: whether to run it as root via `su` instead of directly
    """
    if escalate:
        run_or_exit(runner, ["su", "root", "-c", " ".join(argv)])
    else:
        run_or_exit(runner, argv)


def uninstall_afc_lib(
    ctx: Context, console: Console, runner: CommandRunner, euid: Optional[int] = None
) -> None:
    """
    Uninstall the `afc_lib` package from the Klipper venv with `pip uninstall -y`.

    `pip uninstall` exits 0 even when the package isn't installed, so this is safe to run
    unconditionally on every uninstall. Escalates with the same `su` logic as
    `install_afc_lib` for the Snapmaker U1, since the package may have been installed that
    way in the first place.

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

    Run unconditionally on every install and every update, not just the first
    install, so a `git pull` that bumps `afc_lib`'s own dependencies is always
    picked up without a separate manual reinstall step. The Snapmaker U1 runs
    Klipper as root but AFC is normally installed as `lava`, whose pip falls back
    to a user-site install that root can't see, so a non-root install there
    escalates with `su` to land the package in the real site-packages instead.
    On Snapmaker this whole step, pip upgrade included, only runs when
    `ctx.force_pip_upgrade` is set by the `-u` flag: the U1's shipped pip is old
    enough that an unconditional `pip install -e` can hang or fail, so it is
    opt-in there instead of running on every install.

    :param ctx: installer context
    :param console: where the progress message goes
    :param runner: command runner
    :param euid: effective user id, defaults to the current process's (Snapmaker only)
    """
    if ctx.is_snapmaker and not ctx.force_pip_upgrade:
        console.print_msg(
            "INFO", "Skipping afc_lib install on Snapmaker; pass -u to install/update it.")
        return
    console.print_msg("INFO", "Installing afc_lib into the Klipper venv...")
    python = ctx.klipper_venv / "python"
    package_dir = ctx.afc_path / "lib"
    user = os.geteuid() if euid is None else euid
    escalate = ctx.is_snapmaker and user != 0
    if ctx.is_snapmaker and ctx.force_pip_upgrade:
        console.print_msg("INFO", "Upgrading pip before installing afc_lib...")
        _run_pip(runner, [str(python), "-m", "pip", "install", "--disable-pip-version-check",
                          "--upgrade", "pip"], escalate)
    _run_pip(runner, [str(python), "-m", "pip", "install", "--disable-pip-version-check",
                      "-e", str(package_dir)], escalate)
