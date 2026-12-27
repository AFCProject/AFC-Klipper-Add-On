import shlex
import subprocess

import pytest

from installer.platform_core.afc_lib_install import (
    _afc_lib_present,
    _check_pip_version,
    _pip_version,
    install_afc_lib,
    uninstall_afc_lib,
)
from installer.platform_core.context import Context
from installer.platform_core.errors import InstallerExit
from tests.installer.fakes import FakeCommandRunner, PrinterTree, RecordingConsole


def make_ctx(tree: PrinterTree, **overrides: object) -> Context:
    return Context.create(tree.afc_path, home=tree.home, **overrides)  # type: ignore[arg-type]


class TestAfcLibPresent:
    def test_true_when_the_import_exits_zero(self) -> None:
        runner = FakeCommandRunner()
        assert _afc_lib_present(runner, "/venv/python") is True
        assert runner.calls == [["/venv/python", "-c", "import afc_lib"]]

    def test_false_when_the_import_exits_nonzero(self) -> None:
        probe = ("/venv/python", "-c", "import afc_lib")
        failing = subprocess.CompletedProcess([], 1, stdout="", stderr="")
        runner = FakeCommandRunner(results={probe: failing})
        assert _afc_lib_present(runner, "/venv/python") is False


def pip_version_probe(python: str) -> tuple:
    return (python, "-c", "import pip; print(pip.__version__)")


class TestPipVersion:
    def test_returns_parsed_version_tuple(self) -> None:
        probe = pip_version_probe("/venv/python")
        result = subprocess.CompletedProcess([], 0, stdout="23.1.2\n", stderr="")
        runner = FakeCommandRunner(results={probe: result})
        assert _pip_version(runner, "/venv/python") == (23, 1, 2)

    def test_returns_none_when_query_exits_nonzero(self) -> None:
        probe = pip_version_probe("/venv/python")
        failing = subprocess.CompletedProcess([], 1, stdout="", stderr="")
        runner = FakeCommandRunner(results={probe: failing})
        assert _pip_version(runner, "/venv/python") is None

    def test_returns_none_when_output_is_not_a_version(self) -> None:
        probe = pip_version_probe("/venv/python")
        result = subprocess.CompletedProcess([], 0, stdout="not-a-version\n", stderr="")
        runner = FakeCommandRunner(results={probe: result})
        assert _pip_version(runner, "/venv/python") is None


class TestCheckPipVersion:
    def test_does_not_raise_when_pip_is_new_enough(self) -> None:
        probe = pip_version_probe("/venv/python")
        result = subprocess.CompletedProcess([], 0, stdout="21.3\n", stderr="")
        runner = FakeCommandRunner(results={probe: result})
        console = RecordingConsole()
        _check_pip_version(console, runner, "/venv/python")
        assert console.messages == []

    def test_does_not_raise_when_version_cannot_be_determined(self) -> None:
        probe = pip_version_probe("/venv/python")
        failing = subprocess.CompletedProcess([], 1, stdout="", stderr="")
        runner = FakeCommandRunner(results={probe: failing})
        console = RecordingConsole()
        _check_pip_version(console, runner, "/venv/python")
        assert console.messages == []

    def test_raises_and_prints_an_error_when_pip_is_too_old(self) -> None:
        probe = pip_version_probe("/venv/python")
        result = subprocess.CompletedProcess([], 0, stdout="20.0.2\n", stderr="")
        runner = FakeCommandRunner(results={probe: result})
        console = RecordingConsole()

        with pytest.raises(InstallerExit) as exc:
            _check_pip_version(console, runner, "/venv/python")

        assert exc.value.code == 1
        assert console.messages == [
            ("ERROR", "pip 20.0.2 is too old to install afc_lib; pip 21.3 or newer is "
                      "required. Upgrade it with '/venv/python -m pip install "
                      "--upgrade pip'.")
        ]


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
            [python, "-c", "import pip; print(pip.__version__)"],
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

    def test_skips_install_on_snapmaker_without_force_when_already_present(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        python = str(ctx.klipper_venv / "python")
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=0)

        assert runner.calls == [[python, "-c", "import afc_lib"]]

    def test_prints_a_skip_message_on_snapmaker_without_force_when_already_present(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=0)

        assert console.messages == [
            ("INFO", "Skipping afc_lib install on Snapmaker; pass -u to install/update it.")
        ]

    def test_skips_install_on_snapmaker_without_force_even_when_not_root(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        python = str(ctx.klipper_venv / "python")
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=1000)

        assert runner.calls == [[python, "-c", "import afc_lib"]]

    def test_stops_with_an_error_on_snapmaker_without_force_when_never_installed(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        python = str(ctx.klipper_venv / "python")
        probe = (python, "-c", "import afc_lib")
        missing = subprocess.CompletedProcess([], 1, stdout="", stderr="")
        runner = FakeCommandRunner(results={probe: missing})
        console = RecordingConsole()

        with pytest.raises(InstallerExit) as exc:
            install_afc_lib(ctx, console, runner, euid=0)

        assert exc.value.code == 1
        assert runner.calls == [[python, "-c", "import afc_lib"]]

    def test_prints_an_error_on_snapmaker_without_force_when_never_installed(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        ctx.is_snapmaker = True
        python = str(ctx.klipper_venv / "python")
        probe = (python, "-c", "import afc_lib")
        missing = subprocess.CompletedProcess([], 1, stdout="", stderr="")
        runner = FakeCommandRunner(results={probe: missing})
        console = RecordingConsole()

        with pytest.raises(InstallerExit):
            install_afc_lib(ctx, console, runner, euid=0)

        assert console.messages == [
            ("ERROR", "afc_lib is not installed on this Snapmaker U1 and AFC cannot load "
                      "without it; rerun install-afc.sh with -u to install it.")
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
            [python, "-c", "import pip; print(pip.__version__)"],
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
            [python, "-c", "import pip; print(pip.__version__)"],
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
            [python, "-c", "import pip; print(pip.__version__)"],
            ["su", "root", "-c", install],
        ]

    def test_escalated_command_preserves_a_package_dir_with_spaces(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = Context.create(printer_tree.home / "AFC Dev", home=printer_tree.home)
        ctx.is_snapmaker = True
        ctx.force_pip_upgrade = True
        runner = FakeCommandRunner()
        console = RecordingConsole()

        install_afc_lib(ctx, console, runner, euid=1000)

        python = str(ctx.klipper_venv / "python")
        package_dir = str(ctx.afc_path / "lib")
        upgrade = shlex.join(
            [python, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "pip"]
        )
        install = shlex.join(
            [python, "-m", "pip", "install", "--disable-pip-version-check", "-e", package_dir]
        )
        assert runner.calls == [
            ["su", "root", "-c", upgrade],
            [python, "-c", "import pip; print(pip.__version__)"],
            ["su", "root", "-c", install],
        ]
        assert shlex.split(runner.calls[-1][-1])[-1] == package_dir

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
            [python, "-c", "import pip; print(pip.__version__)"],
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

    def test_stops_before_installing_when_pip_is_too_old(
        self, printer_tree: PrinterTree
    ) -> None:
        ctx = make_ctx(printer_tree)
        python = str(ctx.klipper_venv / "python")
        probe = (python, "-c", "import pip; print(pip.__version__)")
        too_old = subprocess.CompletedProcess([], 0, stdout="20.0.2\n", stderr="")
        runner = FakeCommandRunner(results={probe: too_old})
        console = RecordingConsole()

        with pytest.raises(InstallerExit) as exc:
            install_afc_lib(ctx, console, runner)

        assert exc.value.code == 1
        assert runner.calls == [[python, "-c", "import pip; print(pip.__version__)"]]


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
