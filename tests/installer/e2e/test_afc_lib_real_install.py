"""The one test that actually runs `pip install -e` against the real `afc_lib` package.

Every other e2e test runs through the harness in ``harness.py``, whose `python -m pip`
calls are stubbed (logged, never actually executed) specifically so the dozens of install
and update scenarios covered there don't each pay for a real pip install, and so a real
`pip install -e` from inside one of those sandboxed runs never lands in whichever
interpreter happens to be running the tests. This file is the one place that actually
exercises the real command, against a throwaway venv built just for it, separate from the
dev venv these tests themselves run under, which has its own ordinary editable install of
`afc_lib` as a normal dev dependency.

`install_afc` and `update_afc` both call the exact same
`installer.platform_core.afc_lib_install.install_afc_lib`, so one real run here covers the
underlying mechanism both flows depend on; the fake-runner tests in
`test_install_flow_install.py`, `test_update_flow_update.py` and
`test_platform_core_afc_lib_install.py` separately cover that each flow actually calls it,
in the right place, with the right arguments.
"""
import subprocess
import venv
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


class TestAfcLibRealInstall:
    def test_editable_install_makes_the_package_importable(self, tmp_path: Path) -> None:
        venv_dir = tmp_path / "venv"
        venv.create(venv_dir, with_pip=True)
        python = venv_dir / "bin" / "python"

        install = subprocess.run(
            [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-e",
             str(REPO_ROOT / "afc_lib")],
            capture_output=True, text=True, timeout=120,
        )
        assert install.returncode == 0, install.stdout + install.stderr

        check = subprocess.run(
            [str(python), "-c", "import afc_klipper_lib; print(afc_klipper_lib.__version__)"],
            capture_output=True, text=True, timeout=30,
        )
        assert check.returncode == 0, check.stdout + check.stderr
        assert check.stdout.strip() == "0.1.0"
