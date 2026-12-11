# Design: moving AFC's pure-helper modules into a pip-installable library

Status: proposal, not started. Written up after the v1.3.0 release push so the idea
doesn't get lost; intentionally not acted on yet.

## Goal

Today every file in `extras/*.py` is individually symlinked into Klipper's
`klippy/extras/` directory by the installer (`installer/platform_core/klipper_links.py`).
Most of those files are real Klipper config sections (`AFC_ACE.py` at 6505 lines,
`AFC.py` at 3410, `AFC_functions.py` at 3775, `AFC_CFS.py` at 3611, `AFC_OpenAMS.py` at
4062, and more) and have to stay exactly where they are, fully implemented, for
Klipper to find them. A handful of files are different: pure helper modules that
never define their own config section and are only ever imported by other
`extras/*.py` files. Splitting up the large config-bound files is not this proposal's
goal and is explicitly out of scope; see "What this actually buys us" below.

The idea: move only the pure-helper modules, the ones never exposed to users as their own
`[section_name]`, into a normal, pip-installable Python package (`afc_lib`), installed
into Klipper's venv. Every config-bound file stays a complete, real implementation in
`extras/`, not a shim over a class defined in `afc_lib`: only code a user's config can
never directly reference is a candidate for the move. That includes not just the 7
module-level pure helpers, but also any helper class used internally by a specific
unit's config-bound file, as long as that class is never itself constructed by
`load_config`/`load_config_prefix`; the config-bound class stays in `extras/` and
imports the helper class from `afc_lib` the same way it already imports anything
else. Once a pure-helper module or class lives in a real package, it can be split
into as many internal modules as makes sense, since nothing in `extras/` needs to
resolve it by exact path the way Klipper resolves a config section.

## What was verified before writing this

Checked directly against Klipper's source (`klippy.py`, `load_object()`):

```python
py_name = os.path.join(os.path.dirname(__file__), 'extras', module_name + '.py')
py_dirname = os.path.join(os.path.dirname(__file__), 'extras', module_name, '__init__.py')
if not os.path.exists(py_name) and not os.path.exists(py_dirname):
    ...
mod = importlib.import_module('extras.' + module_name)
```

So every `[section_name ...]` in a user's `.cfg` requires a real file (or package dir)
to exist at that exact path in `klippy/extras/`, checked via direct filesystem
existence, before any import happens. There is no way to make Klipper resolve a
config section through a pip-installed package directly. A per-section file in
`extras/` is unavoidable. Klipper does support `extras/<name>/__init__.py` (a package
directory) as an alternative to a flat `.py` file, which is worth keeping in mind but
doesn't change the core conclusion.

Also checked which of the current 37 files in `extras/` actually define
`load_config`/`load_config_prefix` (i.e. are real Klipper config sections) vs. are
pure helper modules only ever imported by other `extras/*.py` files:

- **Config-bound, must stay as files Klipper can find (29 files):** everything except
  the seven below.
- **Pure helpers, not config-bound (7 files):** `AFC_assist.py`, `AFC_logger.py`,
  `AFC_respond.py`, `AFC_stats.py`, `AFC_unit.py` (base class, always subclassed, never
  its own section), `AFC_utils.py`, `temperature_cfs.py` (registers via
  `heaters.add_sensor_factory()`, not `load_config`).

And confirmed the installer currently symlinks every one of those ~36 non-`__init__`
files individually (`_extension_files()` in `klipper_links.py`), which is the thing
this proposal shrinks.

## What this actually buys us

Given the above, the win is **not** "far fewer symlinks" and **not** "every big file
gets split up": most files are real config sections, must stay directly discoverable
by Klipper, and stay fully implemented in `extras/` exactly as today, with no
`afc_lib` counterpart and no thin-shim wrapper for the config-bound class itself. The
win is narrower: the seven module-level pure-helper files disappear from `extras/`
entirely and move into `afc_lib`, and any unit-specific helper class that a
config-bound file uses internally but never constructs through `load_config` can
move there too, leaving only the actual Klipper-facing class behind in `extras/`. Once
in `afc_lib`, each of these can be split into as many internal modules as makes
sense, since nothing needs to find them by exact path anymore. The config-bound
classes themselves, in `AFC_ACE.py`, `AFC_CFS.py`, `AFC_OpenAMS.py` and the rest, are
out of scope for this move; splitting those up, if it ever happens, is a separate
problem with a separate design, not something this restructure attempts.

## Target shape

The seven module-level pure-helper files move unconditionally. Beyond that, any
unit-specific helper class a config-bound file uses internally, but never constructs
through `load_config`/`load_config_prefix`, is also eligible to move, case by case as
each unit's file is reviewed. The config-bound classes themselves never move.

```
lib/                               # new pip package, src layout
  pyproject.toml
  src/afc_lib/
    __init__.py                   # __version__
    utils.py, logger.py, respond.py, assist.py   # from the 4 pure-helper files
    stats/                        # AFC_stats split up
    unit/base.py                  # AFC_unit.py's afcUnit base class
    temperature_cfs.py            # or a small package, if it's worth splitting
    units/ace_helpers.py          # example: a non-config-bound helper class used
                                   # only internally by AFC_ACE.py, moved out once
                                   # identified; the ACE unit class itself stays put

extras/                           # stays symlinked, unchanged except these removals:
  AFC_ACE.py           -> unchanged Klipper-facing class, stays a complete file;
                          may import a helper class from afc_lib.units.ace_helpers
  AFC_lane.py          -> unchanged, stays a complete file, no afc_lib counterpart
  AFC_logger.py        -> REMOVED (no symlink; afc_lib.logger used directly)
  AFC_utils.py         -> REMOVED
  AFC_respond.py       -> REMOVED
  AFC_assist.py        -> REMOVED
  AFC_unit.py          -> REMOVED (base class only, never its own section)
  AFC_stats.py         -> REMOVED
  temperature_cfs.py   -> REMOVED
  ... (29 config-bound files remain, 7 fewer symlinked files than today, each one
       possibly a little smaller if a helper class moved out of it)
```

## Install mechanism

- `afc_lib` installed via `pip install -e <repo>/afc_lib` into Klipper's venv
  (`klippy-env`), the same venv AFC already assumes exists for its other pip
  dependencies. Need to confirm which existing venv-detection code the installer
  already has and reuse it rather than duplicating it.
- Editable install matters: a `git pull` should make `afc_lib` changes live
  immediately without a separate reinstall for every commit. The update script
  should unconditionally re-run the pip install step (idempotent, cheap) rather than
  only on first install, so a version bump that changes `pyproject.toml` dependencies
  is always picked up.
- `installer/platform_core/klipper_links.py`'s `_extension_files()` needs to stop
  treating every `extras/*.py` as symlink-worthy. It becomes a maintained list (or a
  convention, e.g. skip any file that has no corresponding standalone implementation
  anymore) of the files that still need a symlink.

## Risks / open questions to resolve before writing any code

1. **Package name collision**: `afc_lib` is generic; even though it won't be
   published to PyPI, a user's venv could already have an unrelated `afc_lib`
   installed from something else. Consider a more specific name like
   `afc_lib`.
2. **Version skew**: someone `git pull`s but an install/update script doesn't
   re-run `pip install -e`. Each `extras/*.py` file that imports from `afc_lib` should
   check `afc_lib.__version__` against an expected minimum at import time and fail
   with a clear message through the existing `ERROR_STR` import-guard pattern, not a
   confusing deep traceback.
3. **pip/setuptools version on SBC images**: editable installs via `pyproject.toml`
   (PEP 660) need a reasonably modern pip. Need a fallback (non-editable reinstall
   every update, or vendoring) for older images that ship an old pip.
4. **Mechanical scope**: every `from extras.AFC_X import Y` across the whole
   codebase *and* `tests/test_AFC_*.py` changes when a module moves. This should be
   scripted, not hand-edited, and done module-by-module rather than as one giant diff.
5. **mypy/pyright**: `klipper_stubs/`, `mypy.ini`, `pyrightconfig.json` all need new
   paths for `afc_lib`.
6. **Stale leftovers on upgrade**: the update script must remove old symlinks for
   files that no longer exist in `extras/` (the 7 module-level files that move to
   `afc_lib`), or a stale copy could shadow the new code on an existing install.
7. **Moonraker side**: not yet checked whether any Moonraker component imports
   `extras.AFC_*` directly; needs confirming before this proceeds.

## Suggested sequencing

Treat this as its own post-release effort, not part of the current DEV→main push:

1. Land this doc as a GitHub issue/design doc first.
2. Prove the pipeline end-to-end with the lowest-risk module only (`AFC_logger.py`,
   which has no `load_config` and few dependents): package it, wire up the installer,
   confirm it works on real hardware, confirm mypy/tests still pass.
3. Migrate the rest of the 7 module-level pure-helpers. Nothing else moves yet: every
   config-bound file, including the largest ones (`AFC_ACE.py`, `AFC_CFS.py`,
   `AFC_OpenAMS.py`), stays a complete implementation in `extras/`.
4. Review each config-bound file case by case for non-config-bound helper classes
   that could move to `afc_lib`, migrating them where it's a clean win. The
   config-bound class itself never moves; splitting it up further is out of scope
   for this restructure.
5. Update tests alongside each migrated module or class (not as a separate pass) so
   branch coverage never lapses, per the existing Unit Test Rules in `AGENTS.md`.
