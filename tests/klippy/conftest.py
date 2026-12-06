from __future__ import annotations

# pytest plugin that collects *.test files as Klipper integration tests.
# Adapted from KalicoCrew/kalico/test/klippy/conftest.py.
#
# Each .test file describes:
#   DICTIONARY <fname>   - MCU dict file (looked up in DICTDIR / test/dict/)
#   CONFIG    <fname>    - Klipper config file (relative to the .test file)
#   SHOULD_FAIL <text>   - assert klippy exits nonzero and <text> appears in
#                          its output/log; an unexpected exit 0, or a nonzero
#                          exit whose output is missing <text>, fails the test
#   <anything else>      - treated as a GCode line to execute
#
# Usage:
#   KLIPPER_PATH=/path/to/klipper pytest tests/klippy/
#   DICTDIR=/path/to/dicts pytest tests/klippy/
#
# Debugging options:
#   pytest tests/klippy/ --klippy-keep      Keep temp files after test completion

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from typing import Optional

import pytest

ROOT = pathlib.Path(__file__).parent.parent.parent
KLIPPER_PATH = pathlib.Path(
    os.environ.get("KLIPPER_PATH", str(ROOT / "klipper"))
)
DICT_DIR = pathlib.Path(
    os.environ.get("DICTDIR", str(ROOT / "tests" / "dict"))
)
LOG_DIR = ROOT / "tests" / "logs"


def pytest_addoption(parser):
    parser.addoption(
        "--klippy-keep", action="store_true", default=False,
        help="Keep temporary files (logs, gcode) after test completion",
    )


def pytest_collect_file(parent, file_path):
    if file_path.suffix == ".test":
        if not KLIPPER_PATH.exists():
            return None  # Klipper not available; skip integration tests
        return KlippyTest.from_parent(parent, path=file_path)


class KlippyTest(pytest.File):
    def _resolve(self, fname, root=None):
        base = root if root else self.path.parent
        return base.joinpath(fname).resolve()

    def collect(self):
        should_fail_text: str | None = None
        gcode: list[str] = []
        config_file = None
        dictionaries: list[str] = []
        expect_log: list[str] = []

        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.strip().split()
                if not parts or line.strip().startswith("#"):
                    continue

                if parts[0] == "SHOULD_FAIL":
                    should_fail_text = line.strip()[len("SHOULD_FAIL"):].strip()

                elif parts[0] == "DICTIONARY":
                    dictionaries = [str(self._resolve(parts[1], root=DICT_DIR))]
                    # Optional extra MCUs: mcu_name=dict_file
                    for extra in parts[2:]:
                        mcu, fname = extra.split("=", maxsplit=1)
                        dictionaries.append(
                            f"{mcu}={self._resolve(fname, root=DICT_DIR)}"
                        )

                elif parts[0] == "CONFIG":
                    config_file = self._resolve(parts[1])

                elif parts[0] == "EXPECT_LOG":
                    # Asserts a substring appears in AFC.log (or klippy.log as a fallback)
                    # after the run, for a handler whose only observable effect is a prompt
                    # it logs, with no get_status() an ASSERT could check instead.
                    expect_log.append(line.strip()[len("EXPECT_LOG"):].strip())

                else:
                    gcode.append(line.strip())

        keepfiles = self.config.getoption("--klippy-keep")

        yield KlippyTestItem.from_parent(
            self,
            name=str(config_file),
            gcode=gcode,
            config_file=config_file,
            dictionaries=dictionaries,
            should_fail_text=should_fail_text,
            klipper_path=KLIPPER_PATH,
            keepfiles=keepfiles,
            expect_log=expect_log,
        )


def check_should_fail(returncode: int, log_text: str, should_fail_text: str) -> Optional[str]:
    """
    Validate a SHOULD_FAIL test's result against klippy's exit code and logged output.

    :param returncode: klippy's exit code
    :param log_text: combined stdout/klippy.log/AFC.log text to search
    :param should_fail_text: diagnostic substring required in `log_text`, or "" to skip
                             that check and only require a nonzero exit
    :return Optional[str]: None when the expected failure matches, else an error message
    """
    if returncode == 0:
        return "Expected klippy startup to fail, but it exited 0"
    if should_fail_text and should_fail_text not in log_text:
        return f"SHOULD_FAIL text {should_fail_text!r} not found in stdout/klippy.log/AFC.log"
    return None


class KlippyTestItem(pytest.Item):
    def __init__(
        self,
        *,
        config_file,
        dictionaries,
        gcode,
        should_fail_text=None,
        klipper_path,
        keepfiles=False,
        expect_log=(),
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.config_file = config_file
        self.dictionaries = dictionaries
        self.gcode = gcode
        self.klipper_path = klipper_path
        self.keepfiles = keepfiles
        self.expect_log = list(expect_log)
        self.should_fail_text = should_fail_text

    def setup(self):
        # Build a descriptive directory name from the firmware, .test file, and config.
        firmware = self.klipper_path.name                     # e.g. "klipper" or "kalico"
        test_file = pathlib.Path(self.parent.path).stem       # e.g. "afc_buffer_commands"
        config_name = pathlib.Path(self.config_file).stem     # e.g. "afc_with_buffer"
        prefix = f"{firmware}_{test_file}_{config_name}_"

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir=LOG_DIR))
        # AFC_logger writes to AFC.log in the same directory as klippy.log.
        self.afc_log_path = self.tmp_dir / "AFC.log"

    def teardown(self):
        if self.keepfiles:
            sys.stderr.write(f"  Keeping temp files in: {self.tmp_dir}\n")
            return
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def runtest(self):
        gcode_file = self.tmp_dir / "_test_.gcode"
        output_file = self.tmp_dir / "_test_.output"
        log_file = self.tmp_dir / "klippy.log"

        gcode_file.write_text("\n".join(self.gcode) + "\n")

        # Run klippy via the launcher so that QueueListener's bg_thread is
        # daemonised, allowing klippy to exit cleanly when -l is passed.
        launcher = pathlib.Path(__file__).parent / "klippy_launcher.py"
        klippy_script = self.klipper_path / "klippy" / "klippy.py"
        args = [sys.executable, str(launcher), str(klippy_script), str(self.config_file)]
        args += ["-i", str(gcode_file)]
        args += ["-o", str(output_file)]
        args += ["-l", str(log_file)]  # enables AFC.log in the same directory
        args += ["-v"]
        for df in self.dictionaries:
            args += ["-d", df]

        # Add Klipper root to PYTHONPATH so "python -m klippy" resolves.
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        klipper_str = str(self.klipper_path)
        env["PYTHONPATH"] = (
            f"{klipper_str}{os.pathsep}{existing_pp}"
            if existing_pp
            else klipper_str
        )

        result = subprocess.run(
            args,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
        )

        if self.should_fail_text is not None:
            log_text = result.stdout
            if log_file.exists():
                log_text += log_file.read_text(errors="replace")
            if self.afc_log_path.exists():
                log_text += self.afc_log_path.read_text(errors="replace")
            error_str = check_should_fail(result.returncode, log_text, self.should_fail_text)
            if error_str:
                raise KlippyTestError(result.returncode, args, result.stdout + "\n" + error_str)
        elif result.returncode != 0:
            raise KlippyTestError(result.returncode, args, result.stdout)

        if self.expect_log:
            log_text = ""
            if self.afc_log_path.exists():
                log_text += self.afc_log_path.read_text(errors="replace")
            if log_file.exists():
                log_text += log_file.read_text(errors="replace")
            missing = [substring for substring in self.expect_log if substring not in log_text]
            if missing:
                error_str = (f"EXPECT_LOG substring(s) not found in AFC.log/klippy.log: "
                             f"{missing!r}")
                raise KlippyTestError(result.returncode, args, result.stdout + "\n" + error_str)

    def repr_failure(self, excinfo, style=None):
        if isinstance(excinfo.value, KlippyTestError):
            err = excinfo.value
            output = err.output or ""
            tail = output[-4000:] if len(output) > 4000 else output
            lines = [
                f"Klippy test failed (exit {err.returncode}): {self.name}",
                f"  Config:       {self.config_file}",
                f"  Dictionaries: {', '.join(self.dictionaries)}",
            ]
            if tail:
                lines += ["", tail]
            # Include klippy.log — with -l, klippy writes its detailed log here
            # rather than to stdout, so stdout is mostly empty on failure.
            klippy_log_path = self.tmp_dir / "klippy.log"
            if klippy_log_path.exists():
                klippy_content = klippy_log_path.read_text(errors="replace")
                if klippy_content:
                    klippy_tail = klippy_content[-4000:] if len(klippy_content) > 4000 else klippy_content
                    lines += [
                        "",
                        "─── klippy.log ────────────────────────────────────────────",
                        klippy_tail,
                    ]
            # Include AFC.log when it was written (requires -l to have been passed).
            if self.afc_log_path.exists():
                afc_content = self.afc_log_path.read_text(errors="replace")
                if afc_content:
                    afc_tail = afc_content[-4000:] if len(afc_content) > 4000 else afc_content
                    lines += [
                        "",
                        "─── AFC.log ───────────────────────────────────────────────",
                        afc_tail,
                    ]
            return "\n".join(lines)
        return super().repr_failure(excinfo=excinfo, style=style)


class KlippyTestError(Exception):
    def __init__(self, returncode, args, output):
        super().__init__(f"klippy exited with {returncode}")
        self.returncode = returncode
        self.args_ = args
        self.output = output
