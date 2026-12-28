# AFC coding standard

This is the coding standard for [AFC-Klipper-Add-On](https://github.com/AFCProject/AFC-Klipper-Add-On). Start with the quick reference; the sections after it hold the detail and examples.

**How to read the rules.** Rules in the **Must** column, and every section not labeled *recommended*, are mandatory. Sections labeled *recommended* describe the preferred way to write code here: follow them unless a mandatory rule says otherwise.

## Quick reference

| Area | Must | Never |
| --- | --- | --- |
| Line length | 100 characters max; fill the line, then align to the open parenthesis | Leave one short token dangling on its own line |
| Line endings | LF in every file | CRLF, except in byte-exact test fixtures |
| Boolean logic | One comparison per line, operator first | Pack several conditions on one line |
| Strings | Use f-strings; build error text in a variable, then `raise` | `.format()` except to fill a predefined template string like `ERROR_STR`, or a string built inside `raise` |
| Typing | Annotate every parameter and return; `Optional[float]` | `float = None`; spelling out the `AFCGcmd` union |
| Running gcode | `self.afc.run_script(script, gcmd)` | `gcode.run_script` or `run_script_from_command` directly |
| gcmd | Thread the real `gcmd` or literal down from where it originates | Hardcode `"callback"` in a helper, or default `gcmd` |
| Runtime errors | `self.afc.error.AFC_error` or `handle_lane_failure` | Bare `except:` outside import guards |
| Comments | Short; say what and why | Caller lists, parentheticals, decorative dividers, em-dashes |
| Docstrings | Sphinx style on every new or changed method; `Usage` and `Example` on `cmd_*` | Restating the method name |
| New files | AFCProject GPLv3 header first | Any code above the header |
| Tests | Real `__init__`, exact log lists, full branch coverage, one test class per method | `SomeClass.__new__(SomeClass)`; `in` checks on log messages |
| Pull requests | Follow the PR template; the author fills out every section in their own words | An AI-written PR title or description |

## Scope and precedence

The standard applies to Python in `extras/` and `installer/`, and to tests in `tests/`. When two sources disagree, the higher one wins:

1. `AGENTS.md` rules, restated in this document.
2. The conventions of the file being edited. Match the surrounding code rather than reformatting it.
3. The recommended patterns in this document.
4. PEP 8, as `CONTRIBUTING.md` asks.

Keep changes focused. Don’t reformat or retype unrelated code in a file you are touching, except to remove em-dashes from documentation you are already editing.

## File structure

Every `extras/*.py` module follows the same top-to-bottom order.

1. License header.
2. `from __future__ import annotations` (*recommended*: present in the typed modules, and required for the `X | None` and forward-reference annotations they use).
3. Standard library imports, then Klipper imports such as `configfile`, `gcode` and `configparser`.
4. `typing` imports, including `TYPE_CHECKING`.
5. An `if TYPE_CHECKING:` block holding imports used only in annotations.
6. Guarded imports of other AFC modules.
7. Module constants and enums, then classes.
8. `load_config` or `load_config_prefix` at the bottom.

### Header

New files start with this exact header, before any other code, docstring or import:

```python
# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
```

Existing files carry the older `Armored Turtle Automated Filament Changer` header. Leave those headers alone unless a change specifically targets them.

### Guarded AFC imports

Imports of other AFC modules are wrapped so a broken install fails with an actionable message. Use the shared `ERROR_STR` template from `afc_lib.utils`, and build the message before raising:

```python
try: from extras.AFC_lane import MoveDirection, SpeedMode, AssistActive
except:
    err_str = ERROR_STR.format(import_lib="AFC_lane", trace=traceback.format_exc())
    raise config_error(err_str)
```

The `afc_lib.utils` import itself can’t use `ERROR_STR`, so it builds its own f-string message. `ERROR_STR` is a predefined template, the one case where `.format()` is allowed.

### Type-only imports

Imports needed only for annotations go under `TYPE_CHECKING` to avoid runtime cycles between modules such as `AFC`, `AFC_lane`, `AFC_hub` and `AFC_unit`:

```python
if TYPE_CHECKING:
    from configfile import ConfigWrapper
    from gcode import GCodeCommand
    from afc_lib.utils import AFCGcmd
    from extras.AFC_lane import AFCLane
```

## Formatting

### Line length and wrapping

Lines are 100 characters or fewer. When a statement doesn’t fit, fill the first line as far as the limit allows, then align continuation lines to the column after the opening parenthesis:

```python
self.gcode.register_mux_command('AFC_ACE_DRY', "UNIT", self.name, self.cmd_AFC_ACE_DRY,
                                desc=self.cmd_AFC_ACE_DRY_help)
```

Break earlier when that reads clearly better, for example to avoid one short token dangling after a long line. Fall back to a plain hanging indent of 4 spaces when parenthesis alignment would push a line past 100 characters, or would split an f-string or other string literal.

### Multi-condition boolean logic

Put one comparison per line. Continuation lines start with the operator and align with the content after the opening parenthesis. This applies even when the whole condition would fit on one line.

```python
if (self.enable
    and has_stepper
    and not getattr(self, "_correction_running", False)):
```

### Aligned attribute blocks (*recommended*)

`__init__` methods in `AFC_lane.py`, `AFC_hub.py`, `AFC_buffer.py` and the unit drivers line up the `=` of related assignments into a column, with a trailing comment explaining each config option:

```python
self.printer            = config.get_printer()
self.afc: afc           = self.printer.load_object(config, 'AFC')
self.gcode              = self.printer.load_object(config, 'gcode')
self.reactor            = self.printer.get_reactor()
```

Keep that alignment when adding to an aligned block. Don’t introduce it into files or methods that don’t use it, and don’t realign a whole block just to fit one longer name. Trailing config comments still count toward the 100 character limit; put a long explanation on the line above instead.

### Quotes and blank lines (*recommended*)

Both single and double quotes appear, often in the same file. Match the surrounding code. In a new file use double quotes, which is what `pyproject.toml` configures for `ruff format`. Separate methods with one blank line and top-level definitions with at least one.

### Line endings

Every file in the repository uses LF (Unix) line endings, never CRLF. This covers Python, config, templates, tests, scripts and docs. The only exception is the byte-exact fixtures under `tests/installer/fixtures/`, which `.gitattributes` marks `-text`.

Set your editor to save with LF. On Windows, run `git config core.autocrlf input` so Git converts CRLF to LF on commit.

## Naming

Class names in `extras/` are mixed today: `AFCLane`, `AFCBuffer` and `AFCFPSBuffer` sit next to `afcUnit`, `afc_hub`, `AFC_HTLF` and `afcBoxTurtle`. New code uses the forms in the table. Existing classes keep their names, since config sections, tests and other modules depend on them.

| Item | Convention | Examples from extras/ |
| --- | --- | --- |
| Modules | `AFC_<Name>.py`; hardware drivers named after the unit | `AFC_lane.py`, `AFC_BoxTurtle.py`, `AFC_OpenAMS.py` |
| New classes | `AFC` prefix plus CapWords | `AFCLane`, `AFCExtruder`, `AFCFPSBuffer`, `AFCSpool` |
| Enums | CapWords, subclassing `str` or `float` with `Enum` when values are compared or serialized | `AFCLaneState(str, Enum)`, `MoveDirection(float, Enum)`, `SpeedMode` |
| Class constants | UPPER\_SNAKE\_CASE at the top of the class body, with a unit comment when relevant | `UPDATE_WEIGHT_DELAY`, `PREP_GUARD_WINDOW = 2.0  # seconds` |
| Module constants | UPPER\_SNAKE\_CASE; leading underscore when private | `ERROR_STR`, `FPS_PSF_TYPES`, `_NATURAL_SORT_RE` |
| Methods and attributes | snake\_case | `handle_connect`, `get_status`, `tool_loaded` |
| Private members | Leading underscore | `_handle_ready`, `_move_lane`, `_map` |
| Gcode handlers | `cmd_` plus the exact command name in capitals | `cmd_AFC_QUIET_MODE`, `cmd_SET_BUFFER_MULTIPLIER` |
| Handler help text | `<handler>_help` class attribute, defined right above the handler | `cmd_AFC_SET_ERROR_SENSITIVITY_help` |
| Handler GUI options | `<handler>_options` dict, keyed by parameter | `cmd_AFC_RESET_options = {"DISTANCE": {"default": "30", "type": "float"}}` |
| Gcode commands | `AFC_` prefix for new commands, upper snake case | `AFC_CALIBRATION`, `AFC_SET_FPS_SET_POINT` |
| Events | `afc:<event>` for AFC-fired events | `afc:moonraker_connect` |

Use the full lane, unit and hub names users see. `self.fullname` holds the config section name and `self.name` the last word of it, as in `AFCLane.__init__`.

## Typing

`mypy.ini` runs `extras/` and `installer/` with `disallow_untyped_defs`, `check_untyped_defs`, `disallow_any_generics`, `warn_return_any` and `disallow_any_unimported`. Klipper types come from `klipper_stubs/`.

mypy does not pass on the full codebase yet. The existing modules are being updated so it can run as a PR check. Until then, code you add or change must not introduce new mypy errors.

- Annotate every parameter and the return type of every method in `extras/` and `installer/`, including `-> None`. Test methods may be annotated but don’t have to be.
- Write `Optional[float]`, never `float = None`. Don’t wrap a union that already includes `None` in `Optional`: write `Optional[AFCBuffer]`, not `Optional[AFCBuffer|None]`.
- Generics carry their element types: `Dict[str, Any]`, `List[str]`, `Tuple[bool, str, float]`.
- Annotate locals and attributes only where mypy can’t infer them, such as an attribute first set to `None` and later to an object, or an empty `{}` or `[]`.
- Use the shared `AFCGcmd` alias from `afc_lib.utils` for any gcode context parameter. Don’t spell out the union inline.

*Recommended* patterns, as used in the typed modules:

```python
def get_status(self, eventtime: Optional[float] = None) -> Dict[str, Any]:

def load_config_prefix(config: ConfigWrapper) -> AFC_Claymore:

self.hub_obj: Optional[afc_hub] = None
self.spool_id: Optional[Union[int, str]] = None
```

Pass `gcmd` as a keyword-only argument when it follows optional parameters, as `AFC_error(self, msg, pause=True, stack_name=None, *, gcmd)` does. This stops a positional call from silently landing it in the wrong slot.

## Strings, errors and logging

### Strings

Use f-strings: `f"Lane {self.name}"`, not `"Lane {}".format(self.name)`.

The only valid use of `.format()` is substituting values into a predefined template string stored in a variable or constant, such as `ERROR_STR`. The template is written once with named placeholders and filled in at each use:

```python
err_str = ERROR_STR.format(import_lib="AFC_lane", trace=traceback.format_exc())
```

### Raising exceptions

Build the message in a variable, then raise it as its own statement:

```python
error_str = f"Lane {self.name}: [filament_feed {self.feed_module}] not found"
raise error(error_str)
```

Config problems found at load time raise `configfile.error` (the same class as `configparser.Error`), which Klipper reports to the user and refuses to start on.

### Runtime failures

At runtime, report problems through the AFC error object rather than raising, so the print pauses cleanly and the message reaches the console:

| Situation | Call |
| --- | --- |
| General AFC failure, optionally pausing | `self.afc.error.AFC_error(msg, pause=True, gcmd=gcmd)` |
| A specific lane failed; disables its stepper and marks it `AFCLaneState.ERROR` | `self.afc.error.handle_lane_failure(cur_lane, message, gcmd=gcmd)` |
| Pause the print only | `self.afc.error.pause_print(gcmd)` |

Catch `Exception`, not everything. A bare `except:` is only acceptable in the module import guards, where any failure must turn into the install message. When you catch and continue, log the traceback at debug or error level.

### Logging

Each object keeps `self.logger = self.afc.logger`, an `AFC_logger` that writes to `AFC.log` and the console. Pick the level by audience:

| Method | Use for |
| --- | --- |
| `info(message, console_only=False)` | Normal user-facing status, such as a lane loaded or a calibration result |
| `warning(message)` | Something the user should act on but that doesn’t stop the print |
| `error(message, traceback=None, stack_name="")` | A failure; pass `traceback=traceback.format_exc()` when inside `except` |
| `debug(message, only_debug=False, traceback=None)` | Detail for troubleshooting, written to `AFC.log` |
| `raw(message)` | Verbatim console output with no level handling, such as prompt or table text |

Write messages that name the object involved (lane, unit, hub, buffer) so a log line stands on its own. Every log call added or changed needs a test that asserts its exact text.

Keep `info` calls limited to information that is actually useful to the user, such as a lane loading, a calibration result or another normal status change they would want to see. If a message exists to help with debugging rather than to inform the user of something happening, use `debug` instead of `info`.

## Klipper integration patterns (*recommended*)

These are the shapes the existing modules share. New modules should fit them so other code can rely on them.

### Object lifecycle

1. `__init__(self, config)` reads every config option, grabs core objects and registers event handlers. It doesn’t look up other AFC objects, which may not exist yet.
2. `klippy:connect` (usually `handle_connect`) looks up related objects such as the unit, hub, buffer and extruder, and registers per-object macros.
3. `klippy:ready` (`handle_ready` or `_handle_ready`) starts timers and anything that needs a running reactor.
4. `afc:moonraker_connect` handles work that needs Moonraker, such as spool and lane data.

The usual `__init__` preamble:

```python
self.printer = config.get_printer()
self.afc: afc = self.printer.load_object(config, 'AFC')
self.gcode = self.printer.load_object(config, 'gcode')
self.reactor = self.printer.get_reactor()
self.logger = self.afc.logger
self.fullname: str = config.get_name()
self.name: str = self.fullname.split()[-1]
self.printer.register_event_handler("klippy:ready", self._handle_ready)
```

### Reading config

Use the typed getters: `getfloat`, `getboolean`, `getint`, `getlist`, `getchoice`. Default to `None` when the value can be inherited from a parent section; lanes inherit from their unit, and units from `[AFC]`. Use `get_led_color` from `afc_lib.utils` for LED options.

### Registering gcode commands

- Global AFC commands go through `self.afc.function.register_commands(show_macros, name, handler, help, options)`. Use the `show_macros` flag sparingly: set it only when the command is useful to the user as a macro in their UI of choice, such as Mainsail or Fluidd, since it adds a button there. Otherwise pass `False`.
- Per-object commands use `register_mux_command` keyed by `LANE`, `UNIT` or `BUFFER` and the object’s name, so Klipper rejects unknown names.
- Every handler has a `<handler>_help` string, and an `<handler>_options` dict when the GUI should prompt for parameters.

### Status and config entry points

- `get_status(self, eventtime: Optional[float] = None) -> Dict[str, Any]` returns plain JSON-safe values: names instead of objects, `bool()` instead of sensor objects.
- Each module ends with `load_config` or `load_config_prefix`, typed and documented, returning the new object.

### Unit drivers

Hardware drivers such as `AFC_BoxTurtle`, `AFC_HTLF`, `AFC_vivid` and `AFC_Claymore` subclass the unit base class and override its hooks: `handle_connect` (setting `self.logo` and `self.logo_error`), `_move_lane`, `system_Test`, `calibrate_lane` and `calibration_lane_message`. Call `super()` first in overrides that extend behaviour. Keep each override’s signature identical to the base, including `gcmd`, and say in the docstring when a parameter is unused.

### Time and timers

Use `self.reactor.monotonic()` for timestamps and `register_timer` with `reactor.NOW` or `reactor.NEVER` for scheduled work. Never block the reactor thread with `time.sleep`; use `self.reactor.pause(...)`.

The only `time.sleep` calls today are in the ACE serial helpers in `AFC_ACE.py` and `AFC_ACE2.py`, which wait on a serial port. Keep any new blocking wait in that kind of helper and off the reactor.

## Running gcode: afc.run\_script and gcmd threading

Never call `gcode.run_script_from_command` or `gcode.run_script` directly. Always call `self.afc.run_script(script, gcmd)`. It is the single place that selects the run path from the gcmd literal and the Klipper capability. Calling either Klipper method directly can deadlock Klipper or raise `CommandError`.

`gcmd` is required. It is a real `GCodeCommand` or one of three literals, never `None` and never defaulted:

| Value | Use when |
| --- | --- |
| Real `GCodeCommand` | Inside any `cmd_*` handler, and anything reached synchronously from one |
| `"callback"` | A true async context with no held mutex: hardware and sensor callbacks, reactor timers, deferred HTTP or Moonraker completions. On newer Kalico, acquires the mutex fresh. On older Klipper or Kalico, runs through `run_script_from_command` without acquiring the mutex. |
| `"sub_command"` | An event handler fired synchronously inside another command’s gcode context, such as Kalico’s `extruder:activate_extruder` firing inside `ACTIVATE_EXTRUDER`. Borrows the held mutex. Use only after reading where Klipper or Kalico fires the event. |
| `"force_acquire"` | Same context as `"callback"`, where `"callback"` could fall through to the unsafe legacy path on older Klipper or Kalico. Always uses `gcode.run_script()`. Verify it as carefully as `"sub_command"`. |

### Threading rules

- A literal may only originate in the function Klipper or Kalico registers directly: the sensor callback, timer callback, completion lambda or `register_event_handler` target.
- From there, pass it down the chain exactly as a real `gcmd` is passed down from a `cmd_*` handler.
- Every method in between takes `gcmd: AFCGcmd` as a required parameter and only passes it through.
- Never hardcode a literal in an intermediate or ending helper.
- Never write a fallback such as `gcmd if gcmd is not None else "callback"`.

Both of the last two let a method run from a synchronous context with the wrong literal, which can deadlock on new Kalico. The same `gcmd` also flows into `AFC_error`, `handle_lane_failure` and `pause_print`, which is why those take it too.

## Comments and docstrings

### Comments

- Keep comments short, and write one only when the code doesn’t explain itself.
- Describe what the code does and why. Don’t name its callers (“called from PREP”, “shared by X and Y”); that goes stale and find-references answers it. Do state a call-time constraint, such as needing to run off the gcode mutex.
- Avoid parentheticals. Write the aside as its own clause unless it is a true aside such as a unit, an acronym or a cross-reference.
- No em-dashes anywhere: comments, docstrings, commit messages or docs. Use a period, comma or colon.
- Section dividers are plain labels: `# Calibration commands`, not `# ── Calibration commands ──`.
- *Recommended*: config attributes carry a trailing comment saying what the option does and what it overrides, such as `# Hub name(AFC_hub) that belongs to this stepper, overrides hub that is set in unit`.

### Method docstrings

Every new or changed method gets a Sphinx-style docstring: a short description, a blank line, one `:param name:` per parameter except `self`, and a return line when the method returns something meaningful. No blank line before the closing `"""`. Use single backticks for code names.

```python
def register_lane_macros(self, lane_obj: AFCLane) -> None:
    """
    Callback function to register macros with proper lane names.

    :param lane_obj: object for lane to register
    """
```

*Recommended:* return lines name the type, then describe it, for example `:return bool: Returns lane's current load_state`. Multi-value returns list each part:

```python
:return tuple: bool: Returns True/False if calibration succeed or failed,
               str: Calibration message for when calibration failed,
               float: Calibration distance for when calibration failed
```

Keep the description to a line or two unless the reason is genuinely non-obvious. An unused parameter kept for interface parity says so: `:param gcmd: command context, unused here but accepted for interface parity`.

### Gcode handler docstrings

`cmd_*` handlers use the existing user-facing format: description, then `Usage` and `Example` sections. Match `cmd_AFC_QUIET_MODE` in `extras/AFC.py`:

````python
def cmd_AFC_QUIET_MODE(self, gcmd):
    """
    Set lower speed on any filament moves.

    Mainly this would be used to turn down motor noise during quiet runs.

    Usage
    -------
    `AFC_QUIET_MODE SPEED=<new quietmode speed> ENABLE=<1 or 0>`

    Example
    -------
    ```
    AFC_QUIET_MODE SPEED=75 ENABLE=1
    ```
    """
````

Test methods don’t need docstrings; their names should already say what they check.

## Unit tests

All new code ships with unit tests in `tests/test_<module>.py`. The rules below apply together: a test written for one rule still has to satisfy the others.

### Rules

1. **Assert state changes.** When code changes an attribute, assert the new value, not only that a method ran.
2. **Assert every log message exactly.** Compare the whole list, `logger.messages == [("info", "...")]`. An `in` check passes even when unexpected messages also fire.
3. **Full branch coverage** of new or changed code, measured with `--cov-branch`. Pre-existing untested code in the same file is out of scope unless the task asks for it.
4. **Check ternaries by hand.** Coverage doesn’t flag an `a if cond else b` that only ever took one side. For each one, find a test driving it each way with an assertion that would fail under the other outcome.
5. **Test each condition of a multi-condition `if` on its own.** For `if A and B:`, prove A alone and B alone can’t satisfy it.
6. **One test class per method,** named after it: `_apply_staged` becomes `TestAFCU1LaneApplyStaged`. A class that gains a method gets its test class in the same change.
7. **Build objects through the real `__init__`.** Mock config, printer and reactor; never use `SomeClass.__new__(SomeClass)` to skip the constructor.
8. **Assertions must tell branches apart.** An assertion has to be false if the other branch ran, not true either way.
9. **Compute expected values independently.** Re-derive formulas and format strings in the test rather than copying the source’s own.
10. **No line numbers** in test comments or docstrings. Point at the method, the condition or a quoted snippet.

```python
# Bad: passes whether or not the early return fired
espooler.assist(1.0)
espooler.break_espooler.assert_not_called()

# Good: proves the early return fired
espooler.assist(1.0)
assert espooler.afc_motor_fwd.last_value == original_fwd_value
```

### Test infrastructure (*recommended*)

- `tests/conftest.py` installs mocks for Klipper’s own modules (`configfile`, `gcode`, `webhooks`, `queuelogger`) at import time, so `extras.*` imports work without Klipper.
- Use the shared doubles from `conftest.py`, such as `MockAFC`, `MockPrinter`, `MockConfig` and `MockLogger`. `MockConfig` returns the caller’s default for any value not in `values`, so tests get the real source defaults.
- Each file has `_make_<object>()` helpers that build the object through its real `__init__`, then fire events such as `printer.send_event("klippy:connect")` to run the lifecycle. `_make_hub` in `test_AFC_hub.py` is the model to copy.
- Patch only true hardware boundaries, such as `add_filament_switch`, with `unittest.mock.patch` on the name in the module under test.
- Import guards are tested in a `TestModuleImportGuards` class that blocks a dependency and asserts the install error.
- Name test classes `Test<ClassOrMethod>` and test functions `test_<behaviour>`, matching `pyproject.toml`.
- Mark tests that need hardware or manual setup with `@pytest.mark.manual`; the normal run excludes them.

## Tooling and pull requests

Run these before opening a PR. CI runs the tests and they must pass before merge.

| Check | Command | Covers |
| --- | --- | --- |
| Lint | `ruff check .` (add `--fix` for auto-fixable issues) | `extras/` and `installer/` only |
| Types | `mypy` (reads `mypy.ini`) | `extras/` and `installer/`, with `klipper_stubs/` |
| Unit tests | `./run-tests.sh --unit` | `tests/`, excluding `manual` tests |
| Branch coverage | `pytest tests/ --ignore=tests/klippy --cov=extras --cov-branch` | New and changed code must reach full branch coverage |
| Integration | `./run-tests.sh --klippy` | Klippy tests against Klipper and Kalico |

`mypy` is not a PR check yet, because the full codebase doesn’t pass. Run it anyway and make sure the files you changed add no new errors.

### Pull requests

- Keep each PR focused on one change; split large work into smaller PRs.
- Link related issues and write meaningful commit messages, with no em-dashes.
- The author fills out `.github/pull_request_template.md` personally, in their own words. AI tools must not draft, generate or rewrite the PR title or description, including a summary meant to be pasted into it. See `AI_USAGE_POLICY.md`.
- Bash scripts should be POSIX-compliant where practical, start with a `#!/bin/bash` or `#!/usr/bin/env bash` shebang, and comment non-obvious logic.

## Where the current code differs from this standard

Much of `extras/` predates `AGENTS.md`. These gaps were counted on the default branch on 2026-12-17. Fix them only in code you are already changing, per the scope rule; a dedicated cleanup PR is the place for anything wider.

| Gap | Extent in extras/ | What to do when touching it |
| --- | --- | --- |
| Lines over 100 characters | 1,326 lines | Rewrap lines you edit |
| `.format()` calls outside `ERROR_STR` | 262 lines | Convert to f-strings in edited code |
| Bare `except:` outside import guards | 41 lines | Catch `Exception` and log the traceback |
| Em-dashes in comments and docstrings | 15, in `AFC_buffer.py`, `AFC_spool.py`, `AFC_lane.py` and `AFC_functions.py` | Replace with a period, comma or colon |
| Modules without `from __future__ import annotations` | 4 files | Add it when adding modern annotations |
| Older `Armored Turtle` license header | 26 files | Leave as is; new files use the AFCProject header |
| Mixed class name styles (`afcUnit`, `afc_hub`, `AFC_HTLF`) | Many classes | Keep existing names; use `AFC` plus CapWords for new classes |
| Untyped legacy methods, such as `AFC.get_status(self, eventtime=None)` and `AFC_functions.register_commands` | Older modules | Annotate methods you change |
| Test files still using `__new__` to skip constructors | 10 files | Move tests you touch to a `_make_*` helper that uses the real `__init__` |
| Files with CRLF line endings | 19 outside test fixtures, including AFC\_ACE.py, AFC\_ACE2.py, AFC\_EMU.py and temperature\_ace.py in extras/ | Convert to LF; a whole-file conversion goes in its own commit so the diff stays readable |

### Config conflicts to settle

- `pyproject.toml` sets ruff’s `line-length = 88`, while `AGENTS.md` sets 100. The selected lint rules don’t include `E501`, so neither limit is enforced. Setting ruff to 100 would keep `ruff format` from rewrapping to 88 if someone runs it.
- `AGENTS.md` asks for a “`:return type:` line”, which some code reads literally (`:return type: hub state...` in `AFC_hub.get_status`) and other code reads as a placeholder (`:return bool: ...` in `AFC_Claymore`). Picking one form in `AGENTS.md` would end the split.
- `ruff` ignores `E722` (bare except) and `E701` (one-line `if`) while the codebase is cleaned up. Once the bare `except:` count outside import guards reaches zero, `E722` can be re-enabled for everything except the guard lines.

## Instructions for AI agents

Follow these whenever you write or change code in this repository.

1. Read the file you are changing first and match its conventions. Precedence: `AGENTS.md`, then the surrounding file, then the *recommended* patterns here, then PEP 8.
2. Change only what the task needs. Don’t reformat, rename or retype unrelated code, and don’t add tests for unrelated untested code.
3. Every method you add or change gets full type annotations and a docstring in the formats below.
4. Before you pass `"sub_command"` or `"force_acquire"` to `run_script`, read where Klipper or Kalico fires the triggering event. Don’t use either as a fallback when `"callback"` misbehaves.
5. Every code change ships with unit tests that satisfy all ten test rules together.
6. Run `ruff check .`, `mypy` and `./run-tests.sh --unit` before calling the work done, and report anything that fails. mypy doesn’t pass on the full codebase yet, so report only new errors in files you changed.
7. Never use em-dashes in code, comments, docstrings, commit messages or docs.
8. Never draft, generate or rewrite a pull request title or description, even as a summary for the user to paste.

---

*This document was written with help from an LLM.*
