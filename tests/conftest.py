"""
Shared test fixtures and Klipper mock infrastructure for AFC unit tests.

All Klipper-specific modules (configfile, queuelogger, webhooks, gcode) are mocked
here at the module level so that all test files can import AFC extras modules
without a running Klipper instance.
"""

# Opts in to the `pytester` fixture, used by test_klippy_conftest.py to run the
# tests/klippy/ pytest plugin end to end against a fake klippy.py.
pytest_plugins = ["pytester"]

import configparser
import inspect
import logging
import logging.handlers
import os
import pathlib
import queue
import sys
import types
from typing import Callable
from unittest.mock import MagicMock, patch  # noqa: F401

import pytest

# ── Path setup ────────────────────────────────────────────────────────────────
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


# ── Klipper module mocks ──────────────────────────────────────────────────────
# These must be installed before any extras.* imports happen.

def _make_configfile_mock():
    """Mock for Klipper's configfile module (not the PyPI configfile package)."""
    mod = types.ModuleType("configfile")

    # Real Klipper's ConfigWrapper.error IS configparser.Error (klippy/
    # configfile.py: "class ConfigWrapper: error = configparser.Error") --
    # reuse the same class here rather than a separate fake Exception type,
    # so code that raises configparser.Error directly (as extras modules
    # commonly do) and code that raises via configfile.error/config.error(...)
    # are the same, catchable exception type in tests either way.
    KlipperError = configparser.Error

    class ConfigWrapper:
        def __init__(self, printer=None, fileconfig=None, access_tracking=None, section=""):
            self._printer = printer
            self.fileconfig = fileconfig or configparser.RawConfigParser()
            self._section = section

        def get_printer(self):
            return self._printer

        def get_name(self):
            return self._section

        def get(self, option, default=None):
            return default

        def getfloat(self, option, default=0.0, **kwargs):
            return float(default)

        def getboolean(self, option, default=False, **kwargs):
            return bool(default)

        def getint(self, option, default=0, **kwargs):
            return int(default)

        def getlist(self, option, default=None, **kwargs):
            return default or []

        def error(self, msg):
            raise KlipperError(msg)

        def deprecate(self, option):
            pass

    mod.error = KlipperError
    mod.ConfigWrapper = ConfigWrapper
    return mod


def _make_queuelogger_mock():
    """Mock for Klipper's queuelogger module."""
    mod = types.ModuleType("queuelogger")

    class QueueListener:
        def __init__(self, *args, **kwargs):
            self.bg_queue = queue.Queue()

        def stop(self):
            pass

        def setFormatter(self, fmt):
            pass

        def start(self):
            pass

    class QueueHandler(logging.Handler):
        def __init__(self, q):
            super().__init__()
            self.queue = q

        def emit(self, record):
            pass

    mod.QueueListener = QueueListener
    mod.QueueHandler = QueueHandler
    return mod


def _make_webhooks_mock():
    """Mock for Klipper's webhooks module."""
    mod = types.ModuleType("webhooks")

    class GCodeHelper:
        pass

    mod.GCodeHelper = GCodeHelper
    return mod


class CommandError(Exception):
    """Mirrors Klipper's gcode.CommandError -- raised by GCodeCommand.get()
    (real and mocked) and by run_script_from_command failures."""


def _make_gcode_mock():
    """Mock for Klipper's gcode module."""
    mod = types.ModuleType("gcode")
    mod.CommandError = CommandError
    return mod


def _make_led_mock():
    """Mock for extras.led (Klipper's shared LED helper module).

    AFC_led.py uses ``from . import led`` (relative import within the extras
    package), which resolves to ``extras.led``.
    """
    mod = types.ModuleType("extras.led")

    class LEDHelper:
        def __init__(self, config, update_func, chain_count):
            self.led_count = chain_count
            self._color_data = [(0.0, 0.0, 0.0, 0.0)] * chain_count

        def get_status(self, eventtime=None):
            return {"color_data": self._color_data}

        def _set_color(self, index, color):
            pass

        def _check_transmit(self, print_time):
            pass

        def set_color(self, index, color):
            pass

        def check_transmit(self, print_time):
            pass

    mod.LEDHelper = LEDHelper
    return mod


# ── Additional Klipper C-extension mocks ─────────────────────────────────────

def _make_chelper_mock():
    """Mock for Klipper's chelper C extension."""
    mod = types.ModuleType("chelper")

    def get_ffi():
        ffi_main = MagicMock()
        ffi_lib = MagicMock()
        ffi_main.gc = lambda obj, free_fn: obj
        return ffi_main, ffi_lib

    mod.get_ffi = get_ffi
    return mod


def _make_kinematics_mocks():
    """Mock for Klipper's kinematics package."""
    kin_mod = types.ModuleType("kinematics")
    ext_mod = types.ModuleType("kinematics.extruder")

    class FakeExtruderStepper:
        def __init__(self, config):
            self.stepper = MagicMock()

        def sync_to_extruder(self, name):
            pass

    ext_mod.ExtruderStepper = FakeExtruderStepper
    kin_mod.extruder = ext_mod
    return kin_mod, ext_mod


def _make_force_move_mock():
    """Mock for extras.force_move (used by AFC_stepper)."""
    mod = types.ModuleType("extras.force_move")

    def calc_move_time(dist, speed, accel):
        # Returns axis_r, accel_t, cruise_t, cruise_v
        return 1.0, 0.05, 0.1, speed

    mod.calc_move_time = calc_move_time
    return mod

def _make_klippy_ready_mock():
    mod = types.ModuleType("klippy")
    mod.message_ready = "Printer is ready"
    
    class Printer:
        pass
    mod.Printer = Printer
    return mod

def _make_filament_protocol_mock():
    mod = types.ModuleType("filament_protocol")
    mod.FILAMENT_PROTO_MAIN_TYPE_MAPPING = {
        "PLA": 1, "PETG": 2, "ABS": 3, "TPU": 4, "PVA": 5, "ASA": 6, "PA": 9,
        "PA-CF": 10, "PA-GF": 11, "PC": 12, "PETG-CF": 17, "PLA-CF": 20,
        "PEBA": 22, "TPE": 23, "PAHT-CF": 24, "PA6-CF": 25, "PA6-GF": 26,
        "ASA-CF": 27, "Reserved": 0,
    }
    return mod

def _make_print_task_config():
    config = {
        "filament_vendor": ["NONE"] * 4,
        "filament_type": ["NONE"] * 4,
        "filament_sub_type": ["NONE"] * 4,
        "filament_color": [0xFFFFFFFF] * 4,
        "filament_color_rgba": ['FFFFFFFF'] * 4,
        "filament_color_multi": [
            {"nums": 1, "alpha": 0xFF, "mode": 0, "colors": ["FFFFFF"]}
            for _ in range(4)
        ],
    }
    mod = types.ModuleType("print_task_config")
    mod.DEFAULT_PRINT_TASK_CONFIG = config
    mod.print_task_config = config
    mod.config_path = MagicMock()

    return mod


# Install mocks before any extras imports happen
sys.modules.setdefault("configfile", _make_configfile_mock())
sys.modules.setdefault("queuelogger", _make_queuelogger_mock())
sys.modules.setdefault("webhooks", _make_webhooks_mock())
sys.modules.setdefault("gcode", _make_gcode_mock())

# C-extension / Klipper internals mocks
sys.modules.setdefault("chelper", _make_chelper_mock())
_kin_mod, _kin_ext_mod = _make_kinematics_mocks()
sys.modules.setdefault("kinematics", _kin_mod)
sys.modules.setdefault("kinematics.extruder", _kin_ext_mod)
sys.modules.setdefault("extras.force_move", _make_force_move_mock())
sys.modules.setdefault("klippy", _make_klippy_ready_mock())

_led_mock = _make_led_mock()
sys.modules.setdefault("extras.led", _led_mock)

# Attach the led mock as an attribute on the extras package after it's loaded
try:
    import extras  # noqa: E402 (intentionally after sys.modules manipulation)
    if not hasattr(extras, "led"):
        extras.led = _led_mock
except ImportError:
    pass

from extras.AFC import afc as _AFC  # noqa: E402 (after Klipper module mocks)


# ── Reusable helper ───────────────────────────────────────────────────────────

def _make_fileconfig(*sections):
    """Return a RawConfigParser pre-populated with the given sections."""
    raw = configparser.RawConfigParser()
    for section in sections:
        raw.add_section(section)
    return raw


# ── Mock building blocks ──────────────────────────────────────────────────────

class MockReactor:
    NEVER = 9_999_999_999.0
    NOW = 0.0

    def __init__(self, monotonic_value=100.0):
        self._monotonic = monotonic_value

    def monotonic(self):
        return self._monotonic
    
    def pause(self, until):
        pass

    def mutex(self, is_locked=False):
        return MagicMock()

    def register_timer(self, callback, waketime=None):
        return MagicMock()

    def update_timer(self, timer, waketime):
        pass

    def register_callback(self, callback, waketime=None):
        pass

    def register_async_callback(self, callback, waketime=None):
        pass

    def unregister_timer(self, timer):
        pass

    def completion(self):
        return MockCompletion()


class MockCompletion:
    """Lightweight stand-in for Klipper's ReactorCompletion."""

    def __init__(self):
        self.result = None

    def complete(self, value):
        self.result = value

    def wait(self, waketime=None, waketime_result=None):
        return self.result if self.result is not None else waketime_result


class MockGcode:
    def __init__(self):
        self.output_callbacks = []
        self._commands = {}
        # Use MagicMock so tests can assert call counts / args
        self.run_script_from_command = MagicMock()
        self.run_script = MagicMock()
        # test() defaults to True (mutex held), matching the common case
        # these methods are actually called in: from inside an already-
        # dispatched gcode command. Tests simulating a non-reentrant call
        # (a button press or other hardware/reactor callback with no gcode
        # command in flight) should set mutex.test.return_value = False.
        self._mutex = MagicMock()
        self._mutex.test.return_value = True

    def register_command(self, name, func, desc=None):
        self._commands[name] = func

    def register_mux_command(self, cmd, key, value, func, desc=None):
        pass

    def respond_info(self, msg):
        pass

    def respond_raw(self, msg):
        pass

    def get_mutex(self):
        return self._mutex

    def create_gcode_command(self, command, commandline, params):
        return MagicMock()


class MockGCodeCommand:
    """Mock for Klipper's GCodeCommand, mirroring gcode.py's real .get()/
    .get_int()/.get_float() sentinel-default semantics: a parameter with no
    default supplied and no value in params raises .error(...), exactly like
    real Klipper -- so code under test that assumes a parameter is present
    can't silently receive None back in a test the way a bare
    MagicMock()/lambda mock would let it.

    Values are stored as given (not coerced to strings the way a real parsed
    command line would be) so tests can pass native ints/floats/strings for
    convenience; get_int()/get_float() still route through the same parser/
    minval/maxval/above/below validation as real Klipper.
    """

    class sentinel:
        pass

    def __init__(self, params=None, commandline="", command=""):
        self._params: dict = dict(params or {})
        self._commandline = commandline
        self._command = command
        # A trackable Mock (not a bare class attribute like real Klipper's
        # `error = CommandError`) so tests can assert on the exact call
        # (gcmd.error.assert_called_once_with(...)). side_effect is a lambda,
        # not the CommandError class directly -- Mock's side_effect treats an
        # exception class specially and raises it immediately with no args,
        # which would silently drop the message. The lambda instead just
        # returns a real CommandError(msg) for the caller to `raise`, exactly
        # like production's `raise gcmd.error(msg)`.
        self.error = MagicMock(side_effect=lambda *a, **kw: CommandError(*a, **kw))
        self.respond_info = MagicMock()
        self.respond_raw = MagicMock()
        # get()/get_int()/get_float() are trackable Mocks wrapping the real
        # (renamed _get*) implementations below via side_effect, so tests can
        # both assert on the exact call (gcmd.get_int.assert_called_once_with(...))
        # and get real sentinel/parsing/minval/maxval behavior back -- side_effect's
        # return value becomes the mock's return value, and a raised exception
        # propagates the same as calling the real method directly.
        self.get = MagicMock(side_effect=self._get)
        self.get_int = MagicMock(side_effect=self._get_int)
        self.get_float = MagicMock(side_effect=self._get_float)

    def get_command(self):
        return self._command

    def get_commandline(self):
        return self._commandline

    def get_raw_command_parameters(self):
        """Mirrors real Klipper's slicing logic exactly, so the defaults
        (command="", commandline="") naturally return "" without any extra
        setup -- override get_raw_command_parameters on the instance for a
        test that needs a specific raw string."""
        command = self._command
        origline = self._commandline
        param_start = len(command)
        param_end = len(origline)
        if origline[:param_start].upper() != command:
            param_start += origline.upper().find(command)
            end = origline.rfind('*')
            if end >= 0 and origline[end + 1:].isdigit():
                param_end = end
        if origline[param_start:param_start + 1].isspace():
            param_start += 1
        return origline[param_start:param_end]

    def get_command_parameters(self):
        return self._params

    def _get(self, name, default=sentinel, parser: Callable = str, minval=None, maxval=None,
             above=None, below=None):
        value = self._params.get(name)
        if value is None:
            if default is self.sentinel:
                error_str = f"Error on '{self._commandline}': missing {name}"
                raise self.error(error_str)
            return default
        try:
            value = parser(value)
        except Exception:
            error_str = f"Error on '{self._commandline}': unable to parse {value}"
            raise self.error(error_str)
        if minval is not None and value < minval:
            error_str = f"Error on '{self._commandline}': {name} must have minimum of {minval}"
            raise self.error(error_str)
        if maxval is not None and value > maxval:
            error_str = f"Error on '{self._commandline}': {name} must have maximum of {maxval}"
            raise self.error(error_str)
        if above is not None and value <= above:
            error_str = f"Error on '{self._commandline}': {name} must be above {above}"
            raise self.error(error_str)
        if below is not None and value >= below:
            error_str = f"Error on '{self._commandline}': {name} must be below {below}"
            raise self.error(error_str)
        return value

    def _get_int(self, name, default=sentinel, minval=None, maxval=None):
        return self._get(name, default, parser=int, minval=minval, maxval=maxval)

    def _get_float(self, name, default=sentinel, minval=None, maxval=None,
                   above=None, below=None):
        return self._get(name, default, parser=float, minval=minval,
                         maxval=maxval, above=above, below=below)


class MockLogger:
    """Lightweight stand-in for AFC_logger.AFC_logger."""

    def __init__(self):
        self.messages: list = []

    def info(self, msg, **kwargs):
        self.messages.append(("info", msg))

    def warning(self, msg, **kwargs):
        self.messages.append(("warning", msg))

    def debug(self, msg, **kwargs):
        self.messages.append(("debug", msg))

    def error(self, msg=None, traceback=None, stack_name="", **kwargs):
        # Real AFC_logger.error() signature is (message, traceback=None, stack_name=""),
        # accepting traceback/stack_name positionally or by keyword -- match that here
        # so tests hitting either calling convention don't get a spurious TypeError.
        message = msg if msg is not None else kwargs.get("message", "")
        self.messages.append(("error", message))

    def raw(self, msg, **kwargs):
        self.messages.append(("raw", msg))

    def set_debug(self, val):
        pass


class MockMoonraker:
    """Minimal AFC_moonraker stand-in for unit tests."""

    def __init__(self):
        self.logger = MockLogger()
        self._stats: dict = {}
        self.afc_stats_key = "afc_stats"

    def get_afc_stats(self):
        return self._stats or None

    def update_afc_stats(self, key, value):
        self._stats[key] = value

    def remove_database_entry(self, namespace, key):
        pass


class MockAFC:
    """Mock for the main afc object that most extras modules depend on."""

    def __init__(self):
        self.logger = MockLogger()
        self.reactor = MockReactor()
        self.gcode = MockGcode()
        self.error_state = False
        self.current_state = "Idle"
        self.hubs: dict = {}
        self.lanes: dict = {}
        self.tools: dict = {}
        self.units: dict = {}
        self.buffers: dict = {}
        self.led_obj: dict = {}
        self.led_buffer_advancing = "0,0,1,0"
        self.led_buffer_trailing = "0,1,0,0"
        self.led_buffer_neutral = "1,1,1,1"
        self.led_buffer_disabled = "0,0,0,0.25"
        self.current = None
        self.enable_sensors_in_gui = False
        self.debounce_delay = 0.1
        self.enable_hub_runout = False
        self.load_to_hub = True
        self.enable_tool_runout = True
        self.enable_runout_in_bypass = False
        self.show_macros = True
        self.message_queue: list = []
        self.active_led_effects: list[str] = []
        self.log_frame_data = True
        self.position_saved = False
        self.position_saved_for_pause = False
        self.in_toolchange = False
        self.error_timeout = 600
        self.td1_defined = False
        self.td1_present = False
        self.testing = False
        self.moonraker = MockMoonraker()
        self.function = MagicMock()
        self.afc_stats = MagicMock()
        self.error = MagicMock()
        self.spool = MagicMock()
        self.short_moves_speed = 50.0
        self.short_moves_accel = 400.0
        self.long_moves_speed = 100.0
        self.long_moves_accel = 400.0
        self.z_hop = 0.5
        self.last_gcode_position = [0.0, 0.0, 0.0, 0.0]
        self.gcode_move = MagicMock()
        self.limit_z_height = MagicMock(side_effect=lambda z_pos: z_pos)
        self.prep_done = False
        self.spoolman = None
        self.disable_weight_check = False
        self.u1_outside_map_enable = False
        self.ignore_spoolman_material_temps = False
        self.auto_spool_switch = False
        self.auto_spool_switch_threshold = 25.0
        self.default_material_type = "PLA"
        self.bypass = MagicMock()
        self.save_vars = MagicMock()
        self.tool_cmds: dict = {}
        self.VarFile = "/tmp/afc_test_vars"
        # LED colour defaults
        self.led_fault = "1,0,0,0"
        self.led_ready = "0,1,0,0"
        self.led_not_ready = "0,0,0,0.25"
        self.led_loading = "0,0,1,0"
        self.led_unloading = "0,0,1,0"
        self.led_tool_loaded = "0,1,0,0"
        self.led_tool_loaded_idle = "0.4,0.4,0,0"
        self.led_tool_unloaded = "1,0,0,0"
        self.led_spool_illum = "1,1,1,1"
        self.led_off = "0,0,0,0"
        self.led_use_filament_color = False
        # afcUnit.__init__ movement/behavior defaults (mirrors extras/AFC.py)
        self.short_move_dis = 10
        self.max_move_dis = 999999
        self.load_then_home_var = True
        self.load_undershoot = 20
        self.rev_long_moves_speed_factor = 1.0
        self.tool_max_unload_attempts = 4
        self.n20_break_delay_time = 0.200
        self.enable_assist = True
        self.enable_assist_weight = 500.0
        self.assisted_unload = True
        self.unload_on_runout = False
        self.finish_tail_on_runout = False
        self.tail_size = 0.0
        self.purge_tail = True
        self.td1_when_loaded = False
        self.home_to_tool = True
        self.homing_enabled = True
        # function mock helpers
        self.function.HexConvert = lambda x: x
        self.toolhead = MagicMock()

        self.save_pos = MagicMock()
        self.move_z_pos = MagicMock()
        self.CHANGE_TOOL = MagicMock()
        self.TOOL_LOAD = MagicMock(return_value=True)
        self.TOOL_UNLOAD = MagicMock(return_value=True)
        self.restore_pos = MagicMock()
        self._check_extruder_temp = MagicMock(return_value=False)

        self.snapmaker_printer = False
        self.enable_multiple_mapping = False
        self.manual_home_has_probe_pos_param = False
        self.manual_home_requires_gcmd = False

        self._rsfc_accepts_gcmd = "gcmd" in inspect.signature(
            self.gcode.run_script_from_command).parameters

    # Real afc.run_script only touches self.gcode, so it runs unmodified here
    # instead of being duplicated.
    run_script = _AFC.run_script


class MockPrinter:
    """Mock for Klipper's printer object."""
    command_error = Exception
    def __init__(self, afc=None):
        self._afc = afc or MockAFC()
        self._reactor = MockReactor()
        self.reactor = self._reactor  # AFC_logger accesses printer.reactor directly
        self._gcode = MockGcode()
        self._objects: dict = {}
        self.state_message = "Printer is ready"
        self.start_args: dict = {}
        # Real Klipper keeps a single objects dict backing both attribute
        # names; alias them so writes through either name (lookup_object's
        # cache vs. code that reaches into printer.objects directly, like
        # afc_lib.sensors.add_filament_switch) are visible from the other.
        self.objects: dict = self._objects
        self._event_handlers: dict = {}
    
    def lookup_object(self, name, default=None):
        mapping = {
            "AFC": self._afc,
            "gcode": self._gcode,
        }
        magic_mock_objects = (
            "webhooks", "toolhead", "heaters", "pins", "buttons", "extruder", "mcu"
        )
        val = default
        if name in mapping:
            return mapping[name]
        if name in self._objects:
            return self._objects[name]
        if name in magic_mock_objects:
            val = MagicMock()
        if name == "pause_resume":
            obj = MagicMock()
            obj.send_pause_command = MagicMock()
            val = obj
        if name == "idle_timeout":
            obj = MagicMock()
            obj.idle_timeout = 600
            val = obj
        if val is not default:
            self._objects[name] = val
        return val

    def lookup_objects(self, module=None):
        """Mirrors real Klipper's Printer.lookup_objects: with no module,
        every registered object; with one, every "<module> <name>" section
        plus a bare "<module>" section if one was registered under that
        exact name."""
        if module is None:
            return list(self._objects.items())
        prefix = module + ' '
        objs = [(name, self._objects[name]) for name in self._objects
                if name.startswith(prefix)]
        if module in self._objects:
            return [(module, self._objects[module])] + objs
        return objs

    _NO_DEFAULT = object()

    def load_object(self, config, name, default=_NO_DEFAULT):
        result = self.lookup_object(name)
        if result is None:
            if default is not self._NO_DEFAULT:
                return default
            result = self._objects[name] = MagicMock()

        return result

    def get_reactor(self):
        return self._reactor

    def register_event_handler(self, event, callback):
        self._event_handlers.setdefault(event, []).append(callback)

    def send_event(self, event, *args):
        for handler in self._event_handlers.get(event, []):
            handler(*args)

    def get_start_args(self):
        return self.start_args


class _MockConfigSentinel:
    """Distinguishes "caller passed no default" from "caller explicitly
    passed default=None" -- mirrors configfile.sentinel in real Klipper.
    Needed because get(option, None) is a legitimate, common call (an
    explicit optional value) that must NOT raise, while get(option) with no
    default at all means the option is required and missing config must
    raise, exactly like real Klipper does."""


_MOCK_CONFIG_SENTINEL = _MockConfigSentinel()


class MockConfig:
    """Mock for Klipper's ConfigWrapper, used to construct extras objects."""

    def __init__(self, name="test_section", printer=None, values=None, sections=None):
        self._name = name
        self._printer = printer or MockPrinter()
        self._values: dict = values or {}
        # Other config sections by name, each a MockConfig, for getsection()/has_section()
        self._sections: dict = sections or {}
        self.fileconfig = _make_fileconfig()
        self.section = "Test"
        self.fileconfig.add_section(self.section)

    def get_printer(self):
        return self._printer

    def get_name(self):
        return self._name

    def has_section(self, section):
        return section in self._sections

    def getsection(self, section):
        return self._sections[section]

    def get_prefix_options(self, prefix):
        return [option for option in self._values if option.startswith(prefix)]

    def _require(self, option, default):
        """Raises like real Klipper's ConfigWrapper when `option` isn't set
        anywhere and the caller didn't pass a default; otherwise returns the
        resolved value (config value if present, else the given default)."""
        if option in self._values:
            return self._values[option]
        if default is _MOCK_CONFIG_SENTINEL:
            from configfile import error as KlipperError
            error_str = f"Option '{option}' in section '{self.section}' must be specified"
            raise KlipperError(error_str)
        return default

    def get(self, option, default=_MOCK_CONFIG_SENTINEL):
        try:
            return self.fileconfig.get(self.section, option)
        except Exception:
            pass
        return self._require(option, default)

    def getfloat(self, option, default=_MOCK_CONFIG_SENTINEL, **kwargs):
        val = self._require(option, default)
        if val is None:
            return None
        return float(val)

    def getboolean(self, option, default=_MOCK_CONFIG_SENTINEL, **kwargs):
        val = self._require(option, default)
        if val is None:
            return None
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.lower() in ("true", "1", "yes")
        return bool(val)

    def getint(self, option, default=_MOCK_CONFIG_SENTINEL, **kwargs):
        val = self._require(option, default)
        if val is None:
            return None
        return int(val)

    def getlist(self, option, default=_MOCK_CONFIG_SENTINEL, **kwargs):
        val = self._require(option, default)
        return val if val is not None else []

    def getlists(self, option, default=_MOCK_CONFIG_SENTINEL, **kwargs):
        val = self._require(option, default)
        return val if val is not None else ()

    def getfloatlist(self, option, default=_MOCK_CONFIG_SENTINEL, sep=',', count=None, **kwargs):
        try:
            val = self.fileconfig.get(self.section, option)
        except Exception:
            val = self._require(option, default)
        if val is None:
            return None
        parts = val.split(sep) if isinstance(val, str) else list(val)
        result = tuple(float(p.strip()) for p in parts)
        if count is not None and len(result) != count:
            from configfile import error as KlipperError
            error_str = f"Option '{option}' in section '{self.section}' must have {count} elements"
            raise KlipperError(error_str)
        return result

    def error(self, msg):
        from configfile import error as KlipperError
        raise KlipperError(msg)

    def deprecate(self, option):
        pass


# ── pytest fixtures ───────────────────────────────────────────────────────────

@pytest.fixture
def mock_reactor():
    return MockReactor()


@pytest.fixture
def mock_gcode():
    return MockGcode()


@pytest.fixture
def mock_logger():
    return MockLogger()


@pytest.fixture
def mock_moonraker():
    return MockMoonraker()


@pytest.fixture
def mock_afc():
    return MockAFC()


@pytest.fixture
def mock_printer(mock_afc):
    return MockPrinter(afc=mock_afc)


@pytest.fixture
def mock_config(mock_printer):
    return MockConfig(printer=mock_printer)


# ── Klippy integration-test session hooks ─────────────────────────────────────
# Sets up the Klipper environment by symlinking AFC extras and the testing
# plugin into the cloned Klipper tree before any .test files are collected.

_ROOT = pathlib.Path(__file__).parent.parent
_KLIPPER_PATH = pathlib.Path(os.environ.get("KLIPPER_PATH", str(_ROOT / "klipper")))
_AFC_EXTRAS = _ROOT / "extras"
_TESTING_PLUGIN_SRC = _ROOT / "tests" / "klippy_testing_plugin.py"


def pytest_sessionstart(session):
    """Link AFC extras and the testing plugin into Klipper for integration tests."""
    if not _KLIPPER_PATH.exists():
        return  # Klipper not cloned yet — klippy tests will be skipped

    klippy_dir = _KLIPPER_PATH / "klippy"
    if not klippy_dir.exists():
        return

    klippy_extras = klippy_dir / "extras"
    linked: list[pathlib.Path] = []

    # Symlink each AFC_*.py module into Klipper's extras directory so that
    # "from extras.AFC_xxx import ..." resolves correctly inside klippy.
    if klippy_extras.exists():
        for src in sorted(_AFC_EXTRAS.glob("AFC*.py")):
            dst = klippy_extras / src.name
            if not dst.exists():
                os.symlink(src.resolve(), dst)
                linked.append(dst)

    # Symlink the testing plugin (provides the ASSERT gcode command) into
    # Klipper's extras directory so it loads when [testing] appears in a config.
    plugin_link = klippy_extras / "testing.py"
    if not plugin_link.exists() and _TESTING_PLUGIN_SRC.exists():
        os.symlink(_TESTING_PLUGIN_SRC.resolve(), plugin_link)
        linked.append(plugin_link)

    session._afc_klippy_links = linked


def pytest_sessionfinish(session, exitstatus):
    """Remove symlinks created during the test session."""
    for link in getattr(session, "_afc_klippy_links", []):
        try:
            link.unlink()
        except FileNotFoundError:
            pass
