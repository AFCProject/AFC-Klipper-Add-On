import subprocess

import pytest

from installer.platform_core.afc_lib_install import install_afc_lib, uninstall_afc_lib
from installer.platform_core.context import Context
from installer.platform_core.errors import InstallerExit
from tests.installer.fakes import FakeCommandRunner, PrinterTree, RecordingConsole


def make_ctx(tree: PrinterTree, **overrides: object) -> Context:
    return Context.create(tree.afc_path, home=tree.home, **overrides)  # type: ignore[arg-type]


class TestInstallAfcLib:
    def test_runs_pip_install_editable_with_venv_python_and_package_dir(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner)

        python = str(ctx.klipper_venv / "python")
        package_dir = str(ctx.afc_path / "lib")
        assert runner.calls == [
            [python, "-m", "pip", "install", "--disable-pip-version-check", "-e", package_dir]
        ]

    def test_prints_an_info_message_before_running_pip(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner)

        assert console.messages == [("INFO", "Installing afc_lib into the Klipper venv...")]

    def test_a_failing_pip_install_exits_with_the_command_status(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        python = str(ctx.klipper_venv / "python")
        package_dir = str(ctx.afc_path / "lib")
        failing = subprocess.CompletedProcess([], 3, stdout="", stderr="")
        call = (python, "-m", "pip", "install", "--disable-pip-version-check", "-e",
               package_dir)
        runner = FakeCommandRunner(results={call: failing})
        console = RecordingConsole()

        with pytest.raises(InstallerExit) as exc:
            install_afc_lib(ctx, console, runner)

        assert exc.value.code == 3

    def test_escalates_with_su_on_snapmaker_when_not_root(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=1000)

        python = str(ctx.klipper_venv / "python")
        package_dir = str(ctx.afc_path / "lib")
        command = (f"{python} -m pip install --disable-pip-version-check -e {package_dir}")
        assert runner.calls == [["su", "root", "-c", command]]

    def test_does_not_escalate_on_snapmaker_when_already_root(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=0)

        python = str(ctx.klipper_venv / "python")
        package_dir = str(ctx.afc_path / "lib")
        assert runner.calls == [
            [python, "-m", "pip", "install", "--disable-pip-version-check", "-e", package_dir]
        ]

    def test_does_not_escalate_off_snapmaker_even_when_not_root(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=1000)

        python = str(ctx.klipper_venv / "python")
        package_dir = str(ctx.afc_path / "lib")
        assert runner.calls == [
            [python, "-m", "pip", "install", "--disable-pip-version-check", "-e", package_dir]
        ]

    def test_upgrades_pip_first_on_snapmaker_when_forced(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        ctx.force_pip_upgrade = True
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=0)

        python = str(ctx.klipper_venv / "python")
        package_dir = str(ctx.afc_path / "lib")
        assert runner.calls == [
            [python, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "pip"],
            [python, "-m", "pip", "install", "--disable-pip-version-check", "-e", package_dir],
        ]
        assert console.messages == [
            ("INFO", "Installing afc_lib into the Klipper venv..."),
            ("INFO", "Upgrading pip before installing afc_lib..."),
        ]

    def test_upgrades_pip_through_su_when_forced_and_not_root(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        ctx.force_pip_upgrade = True
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=1000)

        python = str(ctx.klipper_venv / "python")
        package_dir = str(ctx.afc_path / "lib")
        upgrade = f"{python} -m pip install --disable-pip-version-check --upgrade pip"
        install = f"{python} -m pip install --disable-pip-version-check -e {package_dir}"
        assert runner.calls == [
            ["su", "root", "-c", upgrade],
            ["su", "root", "-c", install],
        ]

    def test_does_not_upgrade_pip_off_snapmaker_even_when_forced(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.force_pip_upgrade = True
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=0)

        python = str(ctx.klipper_venv / "python")
        package_dir = str(ctx.afc_path / "lib")
        assert runner.calls == [
            [python, "-m", "pip", "install", "--disable-pip-version-check", "-e", package_dir]
        ]

    def test_does_not_upgrade_pip_on_snapmaker_when_not_forced(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=0)

        python = str(ctx.klipper_venv / "python")
        package_dir = str(ctx.afc_path / "lib")
        assert runner.calls == [
            [python, "-m", "pip", "install", "--disable-pip-version-check", "-e", package_dir]
        ]

    def test_a_failing_pip_upgrade_exits_with_the_command_status(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        ctx.force_pip_upgrade = True
        python = str(ctx.klipper_venv / "python")
        failing = subprocess.CompletedProcess([], 5, stdout="", stderr="")
        call = (python, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "pip")
        runner = FakeCommandRunner(results={call: failing})
        console = RecordingConsole()

        with pytest.raises(InstallerExit) as exc:
            install_afc_lib(ctx, console, runner, euid=0)

        assert exc.value.code == 5
        assert runner.calls == [list(call)]


class TestUninstallAfcLib:
    def test_runs_pip_uninstall_with_venv_python(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        runner = FakeCommandRunner()
        console = RecordingConsole()

        uninstall_afc_lib(ctx, console, runner)

        python = str(ctx.klipper_venv / "python")
        assert runner.calls == [
            [python, "-m", "pip", "uninstall", "--disable-pip-version-check", "-y", "afc_lib"]
        ]

    def test_prints_an_info_message_before_running_pip(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        runner = FakeCommandRunner()
        console = RecordingConsole()

        uninstall_afc_lib(ctx, console, runner)

        assert console.messages == [("INFO", "Removing afc_lib from the Klipper venv...")]

    def test_a_failing_pip_uninstall_exits_with_the_command_status(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        python = str(ctx.klipper_venv / "python")
        failing = subprocess.CompletedProcess([], 4, stdout="", stderr="")
        call = (python, "-m", "pip", "uninstall", "--disable-pip-version-check", "-y", "afc_lib")
        runner = FakeCommandRunner(results={call: failing})
        console = RecordingConsole()

        with pytest.raises(InstallerExit) as exc:
            uninstall_afc_lib(ctx, console, runner)

        assert exc.value.code == 4

    def test_escalates_with_su_on_snapmaker_when_not_root(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        runner = FakeCommandRunner()
        console = RecordingConsole()

        uninstall_afc_lib(ctx, console, runner, euid=1000)

        python = str(ctx.klipper_venv / "python")
        command = f"{python} -m pip uninstall --disable-pip-version-check -y afc_lib"
        assert runner.calls == [["su", "root", "-c", command]]

    def test_does_not_escalate_on_snapmaker_when_already_root(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        runner = FakeCommandRunner()
        console = RecordingConsole()

        uninstall_afc_lib(ctx, console, runner, euid=0)

        python = str(ctx.klipper_venv / "python")
        assert runner.calls == [
            [python, "-m", "pip", "uninstall", "--disable-pip-version-check", "-y", "afc_lib"]
        ]

    def test_does_not_escalate_off_snapmaker_even_when_not_root(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        runner = FakeCommandRunner()
        console = RecordingConsole()

        uninstall_afc_lib(ctx, console, runner, euid=1000)

        python = str(ctx.klipper_venv / "python")
        assert runner.calls == [
            [python, "-m", "pip", "uninstall", "--disable-pip-version-check", "-y", "afc_lib"]
        ]
